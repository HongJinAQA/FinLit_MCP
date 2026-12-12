"""助教與教練 Agent：以 tool calling 寫草稿（架構書 v3 第 5.6 節）。

- 第一版草稿：依模式開放工具（MODE_TOOLS）。第 1 次呼叫若回傳 tool_calls，依序執行（每輪最多
  MAX_TOOL_CALLS_PER_ROUND 個），結果以原生 tool 訊息加入；工具輪數用完（max_tool_rounds）後以
  tool_choice="none" 再呼叫一次產生文字。
- 重試：沿用上一版的訊息與工具結果，加上一則系統區訊息「上一版草稿未通過檢查：……請修正」，
  tool_choice="none"，只呼叫 1 次（Coordinator 要求時改為再開放一輪工具，D-121）。
  回饋只包含規則代號與程式產生的原因，不轉貼使用者內容。
- 每次 Agent 工具呼叫得到新的 ref，接在答案卷之後編號。

訊息（資料區、歷史、學生訊息）由 Coordinator 以 system2/context.py 組好再交給這裡；
LLM 的例外（例如 QuotaExceededError）不在這裡攔截，交給 Coordinator 處理。
"""

import json
from typing import Literal

from pydantic import BaseModel

from servers.common import failed
from shared.llm_client import LLMFn, LLMToolResult, LLMUsage, ToolCall
from shared.schemas import ToolCallRecord
from system2.context import render_tool_message
from system2.mcp_client import ToolCaller, call_record

Mode = Literal["qa", "coach"]
MAX_TOOL_CALLS_PER_ROUND = 4
FEEDBACK_HEAD = "上一版草稿未通過檢查："
FEEDBACK_TAIL = "請修正以上問題，重新寫出完整的回答；不要提到這段檢查說明。"
SKIPPED_CALL = "SKIPPED: 每輪最多 {n} 個工具呼叫，這個請求沒有執行"
NOT_ALLOWED = "NOT_ALLOWED: 這個工具在本模式不開放"

# 開放給 LLM 的工具（架構書 v3 5.6）；coach 不開放市場工具，避免盲測洩漏真實行情
MODE_TOOLS: dict[str, list[str]] = {
    "qa": ["search_docs", "get_chunk", "fv_monthly", "required_annual_rate", "annualized_return",
           "recovery_gain", "trade_cost", "resolve_name", "get_quote", "get_valuation", "get_policy_rate",
           "update_profile"],
    "coach": ["get_snapshot", "preview_trade", "trade_cost", "recovery_gain", "search_docs", "update_profile"],
}


class DraftState(BaseModel):
    """一版草稿與產生它的對話狀態；重試時當作 prior 傳回來。"""

    messages: list[dict]                 # 送給 LLM 的訊息（不含本版草稿本身）
    tools: list[dict] = []               # 本輪提供過的工具定義（重試時仍要附上，tool 訊息才有效）
    text: str = ""                       # 本版草稿
    attempt: int = 0                     # 第幾版，0 起算
    records: list[ToolCallRecord] = []   # 到目前為止 Agent 的全部工具呼叫
    new_records: list[ToolCallRecord] = []  # 本版新增的工具呼叫
    calls: int = 0                       # 本版用掉的 LLM 呼叫次數
    usage: LLMUsage = LLMUsage()         # 本版的用量
    tool_rounds: int = 0


def feedback_message(feedback: list[str]) -> str:
    """重試用的系統區訊息；feedback 為「規則代號：原因」清單。"""
    items = "\n".join(f"- {item}" for item in feedback) or "- 未通過查核"
    return f"{FEEDBACK_HEAD}\n{items}\n{FEEDBACK_TAIL}"


def _assistant_tool_message(result: LLMToolResult, calls: list[ToolCall]) -> dict:
    """把模型的工具請求寫成 OpenAI 格式的 assistant 訊息。"""
    return {
        "role": "assistant",
        "content": result.text or "",
        "tool_calls": [
            {"id": c.id, "type": "function",
             "function": {"name": c.name, "arguments": c.raw_arguments or json.dumps(c.arguments, ensure_ascii=False)}}
            for c in calls
        ],
    }


def run_tool_calls(calls: list[ToolCall], allowed: list[str], caller: ToolCaller, bound: dict,
                   next_ref: int) -> tuple[list[ToolCallRecord], list[dict]]:
    """執行一輪工具請求：最多 MAX_TOOL_CALLS_PER_ROUND 個，不開放的工具不執行。

    回傳（新的工具紀錄, tool 訊息）；每個 tool_call 都有對應的 tool 訊息（超過上限的寫明沒有執行）。
    """
    records: list[ToolCallRecord] = []
    messages: list[dict] = []
    for index, call in enumerate(calls):
        if index >= MAX_TOOL_CALLS_PER_ROUND:
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": SKIPPED_CALL.format(n=MAX_TOOL_CALLS_PER_ROUND)})
            continue
        ref = next_ref + len(records)
        if call.name in allowed:
            rec = call_record(caller, ref, call.name, call.arguments, bound, "agent")
        else:
            rec = ToolCallRecord(ref=ref, caller="agent", server="unknown", tool=call.name,
                                 args=dict(call.arguments), result=failed(call.name, "mcp", NOT_ALLOWED),
                                 latency_ms=0)
        records.append(rec)
        messages.append({"role": "tool", "tool_call_id": call.id, "content": render_tool_message(rec)})
    return records, messages


def _retry_with_tools(convo: list[dict], prior: DraftState, allowed: list[str], caller: ToolCaller, llm: LLMFn,
                      bound: dict, next_ref: int, usage: LLMUsage) -> DraftState:
    """重試時再開放一輪工具（決策 D-121）：先 tool_choice="auto"，有工具請求就執行後再寫文字。"""
    tools = caller.openai_tools(allowed)
    result = llm(convo, tools, "auto")
    usage.add(result)
    calls, rounds = 1, prior.tool_rounds
    new: list[ToolCallRecord] = []
    if result.tool_calls:
        new, tool_messages = run_tool_calls(result.tool_calls, allowed, caller, bound, next_ref)
        convo = [*convo, _assistant_tool_message(result, result.tool_calls), *tool_messages]
        result = llm(convo, tools, "none")
        usage.add(result)
        calls, rounds = 2, rounds + 1
    return DraftState(messages=convo, tools=tools, text=result.text, attempt=prior.attempt + 1,
                      records=[*prior.records, *new], new_records=new, calls=calls, usage=usage,
                      tool_rounds=rounds)


def draft(messages: list[dict], mode: Mode, caller: ToolCaller, llm: LLMFn, bound: dict, next_ref: int,
          feedback: list[str] | None = None, prior: DraftState | None = None, max_tool_rounds: int = 1,
          calls_left: int = 2, allowed_tools: list[str] | None = None, retry_tools: bool = False) -> DraftState:
    """寫一版草稿。

    prior 為 None 時是第一版：messages 是 Coordinator 組好的訊息；開放 allowed_tools（預設依 mode），
    剩餘呼叫數至少 2 次時才開放工具（保留產生文字的那一次）。
    prior 有值時是重試：沿用 prior 的訊息與工具結果，加上 feedback，tool_choice="none"，只呼叫 1 次；
    retry_tools 為 True 且剩餘呼叫數至少 2 次時，改為再開放一輪工具（D-121）。
    next_ref：下一個 Agent 工具呼叫的 ref（答案卷與先前 Agent 呼叫之後）。
    """
    usage = LLMUsage()
    allowed = MODE_TOOLS.get(mode, []) if allowed_tools is None else allowed_tools
    if prior is not None:
        convo = [*prior.messages, {"role": "assistant", "content": prior.text},
                 {"role": "system", "content": feedback_message(feedback or [])}]
        if retry_tools and allowed and calls_left >= 2:
            return _retry_with_tools(convo, prior, allowed, caller, llm, bound, next_ref, usage)
        result = llm(convo, prior.tools or None, "none")
        usage.add(result)
        return DraftState(messages=convo, tools=prior.tools, text=result.text, attempt=prior.attempt + 1,
                          records=list(prior.records), new_records=[], calls=1, usage=usage,
                          tool_rounds=prior.tool_rounds)

    tools = caller.openai_tools(allowed) if allowed and max_tool_rounds > 0 else []
    convo = list(messages)
    records: list[ToolCallRecord] = []
    calls = 0
    rounds = 0
    used_tools = False
    while True:
        offer = bool(tools) and rounds < max_tool_rounds and calls_left - calls >= 2
        if offer:
            result = llm(convo, tools, "auto")
        else:
            result = llm(convo, tools if used_tools else None, "none")
        calls += 1
        usage.add(result)
        if offer and result.tool_calls:
            new, tool_messages = run_tool_calls(result.tool_calls, allowed, caller, bound,
                                                next_ref + len(records))
            convo.append(_assistant_tool_message(result, result.tool_calls))
            convo.extend(tool_messages)
            records.extend(new)
            rounds += 1
            used_tools = True
            continue
        return DraftState(messages=convo, tools=tools if used_tools else [], text=result.text, attempt=0,
                          records=records, new_records=list(records), calls=calls, usage=usage,
                          tool_rounds=rounds)
