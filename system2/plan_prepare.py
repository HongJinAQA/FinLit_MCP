"""Coordinator 的 plan 模式：步驟允許清單、並行預先呼叫與 FALLBACK 文字
（docs/spec/architecture_flow.md 第 11 節；原 docs/spec/architecture_plan.md 第 6.3、7.3、8.2 節）。

- 能力憑證由這裡依同意項目與步驟簽發（D 一律有；R 需要使用者同意；W 在第 3–5 步）。
- PREPARE 以執行緒池同時呼叫各工具；結果依固定順序編號，與完成先後無關。每個工具有時間預算，
  逾時則略過並記錄（知識檢索逾時時回答不附參考來源）。
"""

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from pydantic import BaseModel

from shared.plan import capability, flow, service
from shared.plan.flow import LIFE_STEP
from shared.schemas import ToolCallRecord
from system2.mcp_client import CallerRole, ToolCaller, call_record

BASE_TOOLS = ["validate_plan_profile", "search_docs"]
CALC_TOOLS = ["get_plan_summary", "plan_cashflow", "plan_emergency_fund", "plan_debt_payoff"]
SCENARIO_TOOLS = ["try_allocation", "get_plan_scenarios"]
STEP_NOTES: dict[int, str] = {
    1: "使用者在第 1 步「界定範圍」：說明這次只處理收支、負債與緊急預備金，保險、退休與投資之後再談。",
    2: "使用者在第 2 步「蒐集資料」，資料由畫面上的資料蒐集員處理；請他在對話中說明或直接填寫資料確認表。",
    3: "使用者在第 3 步「初步分析報告」：畫面上已有系統產生的報告。說明數字的意義、用提問引導；"
       "不要說他應該先做什麼，也不要評論他的優先順序。",
    4: "使用者在第 4 步「方案試算與比較」：他把每月結餘分到預備金、目標儲蓄、投資三個用途，設計一個方案，"
       "畫面上另有 AI 依他的資產與負債提出的第二個方案；選定後畫面會顯示這個方案的取捨，接著進入模擬財務人生。"
       "說明兩個方案在預備金、目標、利息與衝擊測試上的差異；不要說哪個方案比較好，用提問幫他看清楚取捨。投資以本金計算，不假設報酬。",
    5: "使用者在第 5 步「我的規劃書」：他要分三欄寫下理由（目標、為什麼選這個方案、接受的取捨；取捨由 AI 草擬、他可以修改）。"
       "針對還沒寫清楚的欄位提問，不替他寫。",
}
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
    blind_terms: list[str] = []      # 模擬財務人生（盲測）：不得出現的真實代號、名稱、年份
    blind_replacements: dict[str, str] = {}


def levels_for(profile_id: str, step: int) -> list[capability.Level]:
    """依同意項目與步驟決定憑證的權限等級。"""
    levels: list[capability.Level] = ["D"]
    if service.raw_allowed(profile_id):
        levels.append("R")
    if 3 <= step < LIFE_STEP:     # 第 2 步由資料蒐集員處理；模擬財務人生不能修改檔案
        levels.append("W")
    return levels


def allowed_tools(step: int, levels: list[str]) -> list[str]:
    """依步驟開放給 LLM 的工具（docs/spec/architecture_flow.md 第 11.2 節）；模擬財務人生見 life_prepare。"""
    if step >= LIFE_STEP:
        from system2 import life_prepare

        return life_prepare.allowed_tools(levels)
    tools = list(BASE_TOOLS)
    if step >= 3:
        tools += CALC_TOOLS
    if step >= 4:
        tools += SCENARIO_TOOLS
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
    if step in (4, 5):
        specs.append(("get_plan_scenarios", {}, True))
    if step == 5:
        allocation = flow.chosen_allocation(profile_id)
        if allocation is not None:
            withdrawal = flow.chosen_withdrawal(profile_id)
            extra = ({"withdraw_amount": withdrawal.amount, "withdraw_use": withdrawal.use}
                     if withdrawal is not None and withdrawal.amount > 0 else {})
            specs.append(("try_allocation", {**allocation.model_dump(), "months": 12, **extra}, True))
    if wants_search:
        specs.append(("search_docs", {"query": message, "k": 3}, True))
    return specs


def run_specs(caller: ToolCaller, specs: list[tuple], bound: dict, ctx: PlanContext, next_ref: int,
              tool_timeout_s: float, search_timeout_s: float, top_k: int,
              budgets: dict[str, float] | None = None, who: CallerRole = "coordinator",
              tool_bound: dict[str, dict] | None = None) -> None:
    """以執行緒池並行呼叫 specs，依固定順序編號寫進 ctx；逾時的工具略過並記在 ctx.skipped。

    budgets 可以替個別工具指定時間預算（例如重跑一年的 replay_counterfactual，D-117）。
    who 是記在 ToolCallRecord 的呼叫者；tool_bound 替個別工具加上綁定參數（輔助 Agent 的 view，見 helper_prepare）。
    """
    # 不用 with：離開 with 會等所有呼叫結束，逾時就失去意義
    pool = ThreadPoolExecutor(max_workers=max(1, len(specs)), thread_name_prefix="plan-prepare")
    try:
        futures = [(tool, args, numbered, pool.submit(call_record, caller, 0, tool,
                                                      {**args, "k": top_k} if tool == "search_docs" else args,
                                                      {**bound, **(tool_bound or {}).get(tool, {})}, who))
                   for tool, args, numbered in specs]
        start = time.perf_counter()
        for tool, _args, numbered, future in futures:
            budget = (budgets or {}).get(tool, search_timeout_s if tool == "search_docs" else tool_timeout_s)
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
                 top_k: int = 3, counterfactual: dict | None = None) -> PlanContext:
    """plan 模式的 PREPARE：並行預先呼叫，依固定順序編號。模擬財務人生交給 system2/life_prepare.py
    （counterfactual 為平行人生的 {"day", "option_id"}，只有模擬財務人生使用）。"""
    if step >= LIFE_STEP:
        from system2 import life_prepare

        return life_prepare.prepare_life(caller, profile_id, message, trigger, cap, levels, next_ref,
                                         tool_timeout_s, search_timeout_s, top_k, counterfactual)
    _, state = flow.load_state(profile_id)
    wants_search = (trigger or "chat") == "chat" and len(message.strip()) >= 4
    specs = _specs(step, state, profile_id, message, wants_search)
    bound = {"cap": cap, "caller": "coordinator", "user_id": profile_id}
    ctx = PlanContext(step=step, allowed_tools=allowed_tools(step, levels))
    run_specs(caller, specs, bound, ctx, next_ref, tool_timeout_s, search_timeout_s, top_k)
    ctx.notes.append(STEP_NOTES[step])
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
