"""Coordinator 的 plan 模式：步驟允許清單、並行預先呼叫與 FALLBACK 文字（docs/spec/architecture_plan.md 第 6.3、7.3、8.2 節）。

- 能力憑證由這裡依同意項目與步驟簽發（D 一律有；R 需要使用者同意；W 在步驟 2 以後）。
- PREPARE 以執行緒池同時呼叫各工具；結果依固定順序編號，與完成先後無關。每個工具有時間預算，
  逾時則略過並記錄（知識檢索逾時時回答不附參考來源）。
"""

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from pydantic import BaseModel

from shared.plan import capability, flow, service
from shared.plan.models import PRIORITY_LABELS
from shared.schemas import ToolCallRecord
from system2.mcp_client import ToolCaller, call_record

BASE_TOOLS = ["validate_plan_profile", "search_docs"]
CALC_TOOLS = ["get_plan_summary", "plan_cashflow", "plan_emergency_fund", "plan_debt_payoff"]
STEP_NOTES: dict[int, str] = {
    1: "使用者在第 1 步「界定範圍」：說明這次只處理收支、負債與緊急預備金，保險、退休與投資之後再談。",
    2: "使用者在第 2 步「蒐集資料」：依 validate_plan_profile 的缺漏與異常值追問，一次只問一項；"
       "使用者要改數字時，用 propose_plan_update 提出變更。",
    3: "使用者在第 3 步「財務健檢」：他已經先寫下自己認為最大的問題，再看儀表板。依摘要回饋，指出最需要注意的紅燈。",
    4: "使用者在第 4 步「優先順序」：他要自己排出五個項目的處理順序。",
    5: "使用者在第 5 步「方案試算」：比較方案時說明利息、還清月份與預備金的差異；投資以本金計算，不假設報酬。",
    6: "使用者在第 6 步「我的規劃書」：針對他寫下的理由追問，幫他把順序、數字與取捨說清楚。",
}
HIDDEN_NOTE = "使用者還沒送出排序：不要直接說出或依序列出五個項目的建議順序，用提問引導他思考。"
SHOWN_NOTE = "使用者已經送出排序，可以依 get_plan_priorities 說明建議順序與理由。"
TRIGGER_NOTES: dict[str, str] = {
    "step_opening": "觸發方式：step_opening。使用者剛進入這一步，請用兩三句話說明這一步要做什麼，再問一個問題。",
    "step_feedback": "觸發方式：step_feedback。使用者剛在畫面上送出這一步的作答，內容在 <user_message>，請針對他的作答回饋。",
}
DEFAULT_MESSAGES = {"step_opening": "（進入這一步）", "step_feedback": "（送出作答）"}


class PlanContext(BaseModel):
    """plan 模式 PREPARE 的結果（Coordinator 放進 AnswerSheet）。"""

    records: list[ToolCallRecord] = []
    aux_records: list[ToolCallRecord] = []
    notes: list[str] = []
    allowed_tools: list[str] = []
    hidden_order: list[list[str]] = []
    skipped: list[str] = []          # 逾時而略過的工具
    step: int = 1
    blind_terms: list[str] = []      # 第 7 步（盲測）：不得出現的真實代號、名稱、年份
    blind_replacements: dict[str, str] = {}


def levels_for(profile_id: str, step: int) -> list[capability.Level]:
    """依同意項目與步驟決定憑證的權限等級。"""
    levels: list[capability.Level] = ["D"]
    if service.raw_allowed(profile_id):
        levels.append("R")
    if 2 <= step <= 6:            # 第 7 步（模擬財務人生）不能修改檔案
        levels.append("W")
    return levels


def allowed_tools(step: int, ranking_submitted: bool, levels: list[str]) -> list[str]:
    """依步驟開放給 LLM 的工具（第 6.3 節的允許清單）；第 7 步見 system2/life_prepare.py。"""
    if step >= 7:
        from system2 import life_prepare

        return life_prepare.allowed_tools(levels)
    tools = list(BASE_TOOLS)
    if step >= 3:
        tools += CALC_TOOLS
    if step >= 5 or (step == 4 and ranking_submitted):
        tools.append("get_plan_priorities")
    if step >= 5:
        tools.append("try_allocation")
    if "W" in levels:
        tools.append("propose_plan_update")
    if "R" in levels:
        tools.append("get_plan_raw")
    return tools


def _specs(step: int, state: flow.StepState, profile_id: str, message: str, wants_search: bool) -> list[tuple]:
    """本步驟要預先呼叫的工具：(工具, 參數, 是否編號)；順序就是編號順序。"""
    specs: list[tuple] = [("get_plan_summary", {}, True)]
    if step <= 2:
        specs.append(("validate_plan_profile", {}, True))
    if step >= 5 or (step == 4 and state.ranking_submitted):
        specs.append(("get_plan_priorities", {}, True))
    if step in (5, 6):
        allocation = flow.chosen_allocation(profile_id)
        if allocation is not None:
            specs.append(("try_allocation", {**allocation.model_dump(), "months": 12}, True))
    if wants_search:
        specs.append(("search_docs", {"query": message, "k": 3}, True))
    return specs


def run_specs(caller: ToolCaller, specs: list[tuple], bound: dict, ctx: PlanContext, next_ref: int,
              tool_timeout_s: float, search_timeout_s: float, top_k: int) -> None:
    """以執行緒池並行呼叫 specs，依固定順序編號寫進 ctx；逾時的工具略過並記在 ctx.skipped。"""
    # 不用 with：離開 with 會等所有呼叫結束，逾時就失去意義
    pool = ThreadPoolExecutor(max_workers=max(1, len(specs)), thread_name_prefix="plan-prepare")
    try:
        futures = [(tool, args, numbered, pool.submit(call_record, caller, 0, tool,
                                                      {**args, "k": top_k} if tool == "search_docs" else args,
                                                      bound, "coordinator"))
                   for tool, args, numbered in specs]
        start = time.perf_counter()
        for tool, _args, numbered, future in futures:
            budget = search_timeout_s if tool == "search_docs" else tool_timeout_s
            remaining = max(0.0, budget - (time.perf_counter() - start))
            try:
                rec = future.result(timeout=remaining)
            except FutureTimeout:
                ctx.skipped.append(tool)
                continue
            if numbered:
                rec.ref = next_ref + len(ctx.records)
                ctx.records.append(rec)
            else:
                ctx.aux_records.append(rec)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)   # 逾時的呼叫不等它結束（不阻塞回答）


def prepare_plan(caller: ToolCaller, profile_id: str, step: int, message: str, trigger: str | None,
                 cap: str, levels: list[str], next_ref: int, tool_timeout_s: float, search_timeout_s: float,
                 top_k: int = 3) -> PlanContext:
    """plan 模式的 PREPARE：並行預先呼叫，依固定順序編號。第 7 步交給 system2/life_prepare.py。"""
    if step >= 7:
        from system2 import life_prepare

        return life_prepare.prepare_life(caller, profile_id, message, trigger, cap, levels, next_ref,
                                         tool_timeout_s, search_timeout_s, top_k)
    _, state = flow.load_state(profile_id)
    wants_search = (trigger or "chat") == "chat" and len(message.strip()) >= 4
    specs = _specs(step, state, profile_id, message, wants_search)
    bound = {"cap": cap, "caller": "coordinator", "user_id": profile_id}
    ctx = PlanContext(step=step, allowed_tools=allowed_tools(step, state.ranking_submitted, levels))
    run_specs(caller, specs, bound, ctx, next_ref, tool_timeout_s, search_timeout_s, top_k)
    ctx.notes.append(STEP_NOTES[step])
    if step == 4:
        ctx.notes.append(SHOWN_NOTE if state.ranking_submitted else HIDDEN_NOTE)
    if step <= 4 and not state.ranking_submitted:
        recommended = service.priorities(service.require_profile(profile_id)).data["recommended"]
        ctx.hidden_order = [[PRIORITY_LABELS[k], *flow.ITEM_KEYWORDS[k]] for k in recommended]
    if trigger in TRIGGER_NOTES:
        ctx.notes.append(TRIGGER_NOTES[trigger])
    if ctx.skipped:
        ctx.notes.append("部分資料暫時無法取得（" + "、".join(ctx.skipped) + "），不要猜測這些資料。")
    return ctx


def fallback_text(records: list[ToolCallRecord]) -> str:
    """plan 模式的 FALLBACK：列出系統算出的主要數字（降級階梯的模板回覆），使用者仍能繼續操作。"""
    from system2 import life_prepare

    life_text = life_prepare.fallback_text(records)
    if life_text:
        return life_text
    summary = next((r.result.data for r in records if r.tool == "get_plan_summary" and r.result.status == "ok"), None)
    if not summary:
        return "我暫時無法產生說明，請先參考畫面上的數字，稍後再問我一次。"
    parts = [f"每月結餘 {summary['surplus']:,} 元", f"儲蓄率 {summary['savings_rate'] * 100:.1f}%"]
    if summary.get("emergency_months") is not None:
        parts.append(f"緊急預備金約 {summary['emergency_months']:.1f} 個月")
    if summary.get("high_interest_monthly_interest"):
        parts.append(f"高利負債每月利息約 {summary['high_interest_monthly_interest']:,} 元")
    return "我暫時無法產生說明，以下是系統算出的數字：" + "；".join(parts) + "。你可以點數字旁的 ⓘ 看計算式。"
