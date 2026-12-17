"""輔助 Agent 的資料準備（docs/spec/architecture_client.md 第 2.1、13.1 節）：Coordinator 替輔助 Agent 經 MCP 讀資料。

- 每個 Agent 的工具、檢視方式（view）與是否可以讀原始金額都寫在 HELPERS；憑證只給最低權限，都沒有 W。
- 工具並行呼叫，總時間不超過 plan.helper_timeout_s；任一個工具失敗、逾時或憑證無效時回傳 None，
  呼叫端改用既有的範本或規則，不得改成直接讀 shared/ 的資料給 LLM。
- 每次讀取都由 Server 寫進 plan_access_log，caller 是 Agent 的名稱。
"""

import logging

from pydantic import BaseModel

from shared.config import load_config
from shared.plan import capability, service
from shared.schemas import HelperName, ToolCallRecord
from system2.mcp_client import ToolCaller, get_caller
from system2.plan_prepare import PlanContext, run_specs

DATA_UNAVAILABLE = "無法取得資料"          # 寫進 failed_checks／failed，說明為什麼用範本
META_KEYS = ("detail_level",)              # 工具結果中不給 LLM 的欄位
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_CAP_TTL_S = 60
_logger = logging.getLogger(__name__)


class HelperPlan(BaseModel):
    """一個輔助 Agent 要讀的資料：工具 → view，以及是否可以在使用者同意時讀原始金額。"""

    tools: dict[str, str]
    may_read_raw: bool = False


HELPERS: dict[HelperName, HelperPlan] = {
    "intake": HelperPlan(tools={"validate_plan_profile": "intake"}, may_read_raw=True),
    "report_writer": HelperPlan(tools={"get_plan_summary": "report"}, may_read_raw=True),
    "alt_planner": HelperPlan(tools={"get_plan_summary": "report", "get_plan_scenarios": "alt"}),
    "tradeoff_writer": HelperPlan(tools={"get_plan_summary": "report", "get_plan_scenarios": "tradeoff"}),
    "plan_grader": HelperPlan(tools={"get_plan_summary": "report", "get_plan_scenarios": "grader"}),
    "life_reviewer": HelperPlan(tools={"get_life_review": "reviewer"}),
    # 會議摘要員（architecture_client.md 第 13.1 節）：只有 D；不帶 quarter，工具取待完成的那一次會議
    "meeting_brief": HelperPlan(tools={"get_quarter_review": "brief"}),
}


class HelperData(BaseModel):
    """準備好的資料：records 為工具呼叫紀錄（依 HELPERS 的順序）。"""

    agent: HelperName
    records: list[ToolCallRecord]

    def of(self, tool: str) -> dict:
        """某個工具的結果（去掉不給 LLM 的欄位）。"""
        data = next(r.result.data for r in self.records if r.tool == tool)
        return {k: v for k, v in data.items() if k not in META_KEYS}


def _settings() -> tuple[float, int]:
    """時間預算與憑證有效秒數（讀不到設定時用預設值）。"""
    try:
        plan = load_config().plan
        return plan.helper_timeout_s, plan.cap_ttl_s
    except Exception:  # noqa: BLE001
        return DEFAULT_TIMEOUT_S, DEFAULT_CAP_TTL_S


def levels_for(agent: HelperName, profile_id: str) -> list[capability.Level]:
    """最低權限：D；資料蒐集員與報告撰寫員在使用者同意時加上 R。"""
    if HELPERS[agent].may_read_raw and service.raw_allowed(profile_id):
        return ["D", "R"]
    return ["D"]


def fetch(caller: ToolCaller | None, agent: HelperName, profile_id: str, step: int) -> HelperData | None:
    """替輔助 Agent 讀資料；任一個工具沒有成功時回傳 None。永遠不丟例外。

    caller 為 None 時用行程內共用的 MCP Client。第一次取得時要等 Server 啟動，這段不算進時間預算：
    憑證與計時都在啟動完成之後才開始。
    """
    try:
        client = caller if caller is not None else get_caller()
        timeout_s, ttl_s = _settings()
        tools = HELPERS[agent].tools
        ctx = PlanContext(step=step)
        cap = capability.issue(profile_id, levels_for(agent, profile_id), step, ttl_s)
        run_specs(client, [(tool, {}, True) for tool in tools], {"cap": cap, "caller": agent}, ctx, 1,
                  timeout_s, timeout_s, 0, who=agent, tool_bound={tool: {"view": view} for tool, view in tools.items()})
    except Exception as exc:  # noqa: BLE001 — 例如 Server 無法啟動、資料庫錯誤
        _logger.warning("%s 無法取得資料：%s", agent, type(exc).__name__)
        return None
    problems = [f"{tool} 逾時" for tool in ctx.skipped]
    problems += [f"{r.tool} {(r.result.error or '').split(':', 1)[0]}" for r in ctx.records if r.result.status != "ok"]
    if problems:
        _logger.warning("%s 無法取得資料：%s", agent, "、".join(problems))
        return None
    return HelperData(agent=agent, records=ctx.records)


# ---------------------------------------------------------------- 把工具結果組成各 Agent 的輸入


def alt_input(data: HelperData) -> dict:
    """方案設計員的輸入：指標、目標、排序，加上可用的用途、預備金目標與使用者方案的比例（不含擔心的事）。"""
    report = data.of("get_plan_summary")
    return {**{k: report[k] for k in ("metrics", "goals", "ranking")}, **data.of("get_plan_scenarios")}


def grader_summary(data: HelperData) -> dict:
    """評分員的摘要：指標與選定方案的衍生摘要。"""
    return {"metrics": data.of("get_plan_summary")["metrics"], "chosen_scenario": data.of("get_plan_scenarios")}
