"""finlit-practice MCP Server：規劃步驟、解鎖條件與月份回顧（docs/spec/architecture_plan.md 第 6.4 節）。

- 只提供查詢（等級 D）。送出答案、推進月份等會改變狀態的動作只能從畫面發動（shared/plan/flow.py），
  不是 MCP 工具，LLM 無從呼叫。
- cap 與 caller 為綁定參數；沒有原始金額權限時，月份回顧的收入與生活支出只給差異，不給金額。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_practice
"""

from typing import Literal

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, run_stdio, tool_function
from servers.plan_common import CapabilityError, authorize, has_raw, log_access
from shared.plan import flow, service
from shared.schemas import ToolResult

SERVER_NAME = "finlit-practice"
SOURCE = "plan:practice"
Caller = Literal["agent", "coordinator"]
RAW_KEYS = ("income", "living")


def _forbidden(tool: str, exc: CapabilityError) -> ToolResult:
    """憑證問題一律回傳 FORBIDDEN。"""
    return failed(tool, SOURCE, str(exc) if str(exc).startswith("FORBIDDEN") else f"FORBIDDEN: {exc}")


@tool_function(SOURCE)
def get_plan_step(cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取使用者目前在理財規劃的哪一步、完成了哪些步驟、練習到第幾個月、是否已解鎖投資練習。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_plan_step", exc)
    _, state = flow.load_state(capability.pid)
    data = {"step": state.step, "step_title": flow.STEP_TITLES[state.step], "completed": state.completed,
            "month": state.month, "unlocked": state.unlocked, "finished": state.finished,
            "ranking_submitted": state.ranking_submitted, "badges": state.badges,
            "problem_grade": state.problem_grade}
    log_access(capability, "get_plan_step", "D", ["step"], None, caller)
    return ok("get_plan_step", SOURCE, data)


@tool_function(SOURCE)
def check_unlock(cap: str = "", caller: Caller = "agent") -> ToolResult:
    """檢查投資練習的解鎖條件（緊急預備金月數、高利負債是否還清）以及還差什麼。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("check_unlock", exc)
    status = flow.unlock_status(service.require_profile(capability.pid))
    if not has_raw(capability):
        for c in status["conditions"]:
            if c["name"] == "高利負債還清":
                c.pop("current", None)
    log_access(capability, "check_unlock", "D", ["unlock"], None, caller)
    return ok("check_unlock", SOURCE, status)


@tool_function(SOURCE)
def get_month_review(month: int | None = None, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取某個月份（省略時為最近一個月）的計畫與實際、事件與差異。

    Args:
        month: 月份（1 起算）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_month_review", exc)
    review = flow.month_review(capability.pid, month)
    if review is None:
        return failed("get_month_review", SOURCE, "NOT_FOUND: 還沒有任何月份的紀錄")
    items = review["variance"]["items"]
    raw = has_raw(capability)
    if not raw:
        for key in RAW_KEYS:
            if key in items:
                items[key] = {"diff": items[key]["diff"], "diff_rate": items[key]["diff_rate"]}
    balances = review["balances"]
    data = {"month": review["month"], "event": review["event"], "variance": items,
            "emergency_months": balances.get("emergency_months"), "interest": balances.get("interest"),
            "high_interest_cleared": balances.get("high_interest_left", 0) == 0}
    if raw:
        data["balances"] = balances
    log_access(capability, "get_month_review", "R" if raw else "D", ["month"], None, caller)
    return ok("get_month_review", SOURCE, data)


TOOLS = [get_plan_step, check_unlock, get_month_review]


def build_server() -> FastMCP:
    """建立 finlit-practice 的 FastMCP Server；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)
    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
