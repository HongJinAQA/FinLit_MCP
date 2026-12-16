"""finlit-practice MCP Server：規劃步驟與模擬財務人生的查詢（docs/spec/architecture_plan.md 第 6.4 節、
docs/spec/architecture_life.md 第 12 節）。

- 只提供查詢（等級 D）。送出答案、月結、下單、選卡片等會改變狀態的動作只能從畫面發動，
  不是 MCP 工具，LLM 無從呼叫。
- cap 與 caller 為綁定參數；沒有原始金額權限（R）時，只給比例、月數與燈號等衍生數值，不給金額。
- 模擬財務人生是盲測：工具結果只用代稱與「第 n 個月」，不含真實代號、名稱、年份與卡片效果。
- get_quarter_review（季度會議，docs/spec/architecture_client.md 第 2.5 節）只有規則版本 2 的模擬有資料。
- replay_counterfactual（平行人生，docs/spec/architecture_daily.md 第 17.5 節）每次都從資料庫重跑，不保存狀態。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_practice
"""

from typing import Literal

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, run_stdio, tool_function
from servers.plan_common import CapabilityError, PlanCaller, authorize, has_raw, hide_amounts, log_access
from shared.life import review as life_review
from shared.life import service as life
from shared.plan import flow
from shared.schemas import ToolResult

SERVER_NAME = "finlit-practice"
SOURCE = "plan:practice"
Caller = PlanCaller
ReviewView = Literal["", "reviewer"]      # reviewer：年終評等，加上燈號門檻（docs/spec/architecture_client.md 第 2.1 節）
QuarterView = Literal["", "brief"]       # brief：會議摘要員，加上客戶名稱與之前會議的落差（第 13.1 節）


def _forbidden(tool: str, exc: CapabilityError) -> ToolResult:
    """憑證問題一律回傳 FORBIDDEN。"""
    return failed(tool, SOURCE, str(exc) if str(exc).startswith("FORBIDDEN") else f"FORBIDDEN: {exc}")


@tool_function(SOURCE)
def get_plan_step(cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取使用者目前在理財規劃的哪一步、完成了哪些步驟、報告是否已確認、存了幾個方案、模擬進行到第幾個月。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_plan_step", exc)
    _, state = flow.load_state(capability.pid)
    started = life.started(capability.pid)
    data = {"step": state.step, "step_title": flow.STEP_TITLES[state.step], "completed": state.completed,
            "report_confirmed": state.report_confirmed, "scenario_count": len(flow.db.list_plan_scenarios(capability.pid)),
            "life_started": started, "life_months_done": len(life.history(capability.pid)) if started else 0,
            "life_day": _life_day(capability.pid),
            "life_finished": life.finished(capability.pid)}
    log_access(capability, "get_plan_step", "D", ["step"], None, caller)
    return ok("get_plan_step", SOURCE, data)


def _life_day(profile_id: str) -> int | None:
    """每日人生進行到第幾天；不是每日人生時為 None。"""
    from shared.life import daily_service as daily

    return daily.today(profile_id).state.day if daily.is_daily(profile_id) else None


def _not_started(tool: str) -> ToolResult:
    """還沒開始模擬時的回應。"""
    return failed(tool, SOURCE, "NOT_FOUND: 還沒開始模擬財務人生")


@tool_function(SOURCE)
def get_life_month(month: int | None = None, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取模擬財務人生某個月（省略時為目前要處理的月份）的卡片、各標的本月漲跌、持股比例與帳面指標。
    標的只用代稱，卡片不含選項的後果。

    Args:
        month: 第幾個月（1 起算）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_life_month", exc)
    if not life.started(capability.pid):
        return _not_started("get_life_month")
    raw = has_raw(capability)
    try:
        data = life.month_view(capability.pid, month, raw)
    except life.LifeError as exc:
        return failed("get_life_month", SOURCE, f"NOT_FOUND: {exc}")
    log_access(capability, "get_life_month", "R" if raw else "D", ["life_month"], None, caller)
    return ok("get_life_month", SOURCE, data)


@tool_function(SOURCE)
def get_life_day(day: int | None = None, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取每日人生某一天（省略時為今天）：日期（第 m 個月第 d 天）、當天發生的事、三餐、選擇事件與結果、
    大漲大跌、預備金月數。標的只用代稱；沒有原始金額權限時不含金額；選項不含後果。

    Args:
        day: 第幾天（1 起算）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    from shared.life import daily_service as daily

    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_life_day", exc)
    if not daily.is_daily(capability.pid):
        return failed("get_life_day", SOURCE, "NOT_FOUND: 還沒開始每日人生")
    raw = has_raw(capability)
    try:
        data = daily.day_view(capability.pid, day, raw)
    except life.LifeError as exc:
        return failed("get_life_day", SOURCE, f"NOT_FOUND: {exc}")
    log_access(capability, "get_life_day", "R" if raw else "D", ["life_day"], None, caller)
    return ok("get_life_day", SOURCE, data)


@tool_function(SOURCE)
def get_behaviors(cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取模擬財務人生到目前為止的行為紀錄（例如預備金不足時投資、大跌時賠錢賣出、偏離計畫），不含金額。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_behaviors", exc)
    if not life.started(capability.pid):
        return _not_started("get_behaviors")
    log_access(capability, "get_behaviors", "D", ["behaviors"], None, caller)
    return ok("get_behaviors", SOURCE, {"behaviors": life.behaviors_view(capability.pid)})


@tool_function(SOURCE)
def get_life_review(cap: str = "", caller: Caller = "agent", view: ReviewView = "") -> ToolResult:
    """讀取年終資產盤點：各項指標（或四個評分面向）的燈號、行為紀錄與參考等第（投資行為在行為紀錄中，不影響等第）（完成 12 個月後才有）。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
        view: 檢視方式（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_life_review", exc)
    if not life.finished(capability.pid):
        return failed("get_life_review", SOURCE, "NOT_FOUND: 還沒完成 12 個月")
    raw = has_raw(capability)
    data = life_review.review_input(life.year_end(capability.pid), raw)
    if view == "reviewer":
        data["thresholds"] = life_review.thresholds(life.rules_for(capability.pid))
        data = data if raw else hide_amounts(data)
        if data.get("total_points") is not None:      # 規則版本 2：評審要知道客戶是誰（self 模式為本人）
            profile = life.profile_of(capability.pid)
            data["client"] = profile.display_name if profile.mode == "persona" else "本人"
    log_access(capability, "get_life_review", "R" if raw else "D", ["life_review"], None, caller)
    return ok("get_life_review", SOURCE, data)


@tool_function(SOURCE)
def replay_counterfactual(day: int, option_id: str, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """每日人生過完一年後，重跑「如果第 day 天改選 option_id」的一年，回傳兩條路線的年終指標與差額。
    標的只用代稱；沒有原始金額權限時不含金額。

    Args:
        day: 改選的那一天（1 起算，必須是有選擇事件的日子）
        option_id: 改選的選項 id（不能是原本的選項，也不能是「其他（自己寫）」）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    from shared.life import daily_service as daily

    tool = "replay_counterfactual"
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden(tool, exc)
    if not daily.is_daily(capability.pid) or not life.finished(capability.pid):
        return failed(tool, SOURCE, "NOT_FOUND: 還沒過完一年，不能比較")
    raw = has_raw(capability)
    try:
        data = daily.counterfactual_view(capability.pid, day, option_id, raw)
    except life.LifeError as exc:
        return failed(tool, SOURCE, f"BAD_ARGS: {exc}")
    log_access(capability, tool, "R" if raw else "D", ["life_counterfactual"], None, caller)
    return ok(tool, SOURCE, data)


@tool_function(SOURCE)
def get_quarter_review(quarter: int | None = None, cap: str = "", caller: Caller = "agent",
                       view: QuarterView = "") -> ToolResult:
    """讀取季度會議的當季摘要：預備金月數、儲蓄率、高利負債、客戶要求是否符合、目標進度與落差項目。
    不含投資漲跌與玩家寫的理由；沒有原始金額權限時不含金額。還沒到會議時回傳 NOT_FOUND。

    Args:
        quarter: 第幾次季度會議（1、2、3；省略時為最近一次）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
        view: 檢視方式（由系統綁定）
    """
    from shared.life import daily_service as daily

    tool = "get_quarter_review"
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden(tool, exc)
    raw = has_raw(capability)
    try:
        data = daily.quarter_view(capability.pid, quarter, raw)
        if view == "brief":
            data = daily.quarter_brief(capability.pid, data)
    except life.LifeError as exc:
        return failed(tool, SOURCE, f"NOT_FOUND: {exc}")
    log_access(capability, tool, "R" if raw else "D", ["life_quarter"], None, caller)
    return ok(tool, SOURCE, data)


TOOLS = [get_plan_step, get_life_month, get_life_day, get_behaviors, get_quarter_review, get_life_review,
         replay_counterfactual]


def build_server() -> FastMCP:
    """建立 finlit-practice 的 FastMCP Server；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)
    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
