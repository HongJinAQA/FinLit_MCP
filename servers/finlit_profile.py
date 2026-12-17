"""finlit-profile MCP Server：理財檔案的摘要、試算、檢查、原始金額與變更提議（docs/spec/architecture_plan.md 第 6.4 節）。

- cap（能力憑證）與 caller 是綁定參數：由 Coordinator 注入，LLM 看不到也改不了。工具沒有 profile_id 參數，
  只從憑證取得，所以 LLM 無法讀取別人的資料。
- 權限等級：D 讀取衍生數值；R 讀取原始金額（使用者同意時憑證才有 R）；W 只能提出變更（待使用者確認）。
- view 也是綁定參數（docs/spec/architecture_client.md 第 2.1 節）：Coordinator 替輔助 Agent 選擇回傳內容的格式，
  不放寬權限；沒有 R 時，任何 view 都不含原始金額（文字中的金額也換掉）。
- 每次呼叫都寫一筆存取紀錄（plan_access_log）。
- 計算一律呼叫 shared/plan（與畫面同一套）；資料庫操作經 shared/plan/service 與 shared/db。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_profile
"""

from typing import Literal

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, run_stdio, tool_function
from servers.plan_common import (CLIENT_PROFILE_REFUSED, REFUSED_PURPOSES, SELF_ONLY_MODES, Capability, CapabilityError,
                                 PlanCaller, authorize, brief_summary, derived_summary, formulas_view, has_raw,
                                 hide_amounts, log_access)
from shared.plan import calc, report, service
from shared.plan.models import Allocation, Withdrawal, WithdrawUse
from shared.schemas import ToolResult

SERVER_NAME = "finlit-profile"
SOURCE = "plan:profile"
Caller = PlanCaller
SummaryView = Literal["", "report"]                          # report：給輔助 Agent 的七項指標、目標、排序與擔心
ScenarioView = Literal["", "alt", "tradeoff", "grader"]      # 方案設計員、取捨草擬員、評分員的輸入
ProfileView = Literal["", "intake"]                          # 資料蒐集員：已蒐集摘要與缺少項目
RawField = Literal["income", "expenses", "assets", "debts"]
AmountSource = Literal["none", "message", "order"]
AMOUNT_MAX = 100_000_000
# 知識問答與投資練習讀取時，存取紀錄的用途（docs/spec/architecture_profile.md 第 4.4 節）
MODE_PURPOSES = {"qa": "知識問答：回答前對照財務摘要", "coach": "投資練習：回答前對照財務摘要"}
SUMMARY_ROWS = (3, 6, 12)
UNUSED_SLOTS = ("debt_extra", "insurance")      # 已從第 4 步拿掉的用途（決策 D-139）
WITHDRAWAL_FIELDS = ("withdraw_use", "withdraw_amount", "withdrawal", "recovery_month", "recovered")
# 客戶模式第 1、2 步的客戶資料表只有事實、沒有指標：避免教練在規劃師自己判斷之前說出系統的結論
FACT_ONLY_STEPS = 2
FACT_FIELDS = ("month", "income_stability", "client", "monthly_income", "annual_income", "cash", "total_assets",
               "total_debt")
DERIVED_FORMULAS = ("每月結餘", "儲蓄率", "預備金月數", "每月還款負擔", "高利負債月息",
                    "投入占流動資產", "投入占總資產", "相當於幾個月結餘", "投入後預備金月數")


def _forbidden(tool: str, exc: CapabilityError) -> ToolResult:
    """憑證問題一律回傳 FORBIDDEN。"""
    return failed(tool, SOURCE, str(exc) if str(exc).startswith("FORBIDDEN") else f"FORBIDDEN: {exc}")


def _compact(item: dict, has_withdrawal: bool) -> dict:
    """客戶模式的方案結果加上了客戶要求，答案卷的長度有限：拿掉第 4 步已不使用的用途（值為 0）與沒有動用存款時的空欄位。"""
    def slots(values: dict) -> dict:
        """只留三個用途，以及舊方案裡還有金額的用途。"""
        return {k: v for k, v in values.items() if v or k not in UNUSED_SLOTS}

    result = {k: slots(v) if k in ("shares", "allocation") and isinstance(v, dict) else v for k, v in item.items()}
    return result if has_withdrawal else {k: v for k, v in result.items() if k not in WITHDRAWAL_FIELDS}


def _view_data(data: dict, raw: bool) -> dict:
    """輔助 Agent 的檢視內容：沒有 R 時換掉文字中的金額，並標出資料的層級。"""
    return {**(data if raw else hide_amounts(data)), "detail_level": "raw" if raw else "derived"}


@tool_function(SOURCE)
def get_plan_summary(amount: int = 0, amount_source: AmountSource = "none", brief: bool = False,
                     cap: str = "", caller: Caller = "agent", view: SummaryView = "") -> ToolResult:
    """讀取使用者的財務健檢摘要：每月結餘、儲蓄率、緊急預備金月數與差額、每月還款負擔、高利負債月息、各指標燈號。

    沒有原始金額權限時只回傳衍生數值與比率。amount 大於 0 時另外回傳 invest_check（這筆錢占流動資產、總資產的比例、
    投入後的預備金月數等）。brief 時只回傳比率、月數與燈號，不含任何金額。

    Args:
        amount: 使用者打算投入的金額（元），0 代表不比較
        amount_source: 金額的來源：none、message（使用者訊息）、order（下單試算）
        brief: 只回傳不含金額的欄位
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
        view: 檢視方式（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_plan_summary", exc)
    if not 0 <= amount <= AMOUNT_MAX:
        raise ValueError(f"amount 必須介於 0 與 {AMOUNT_MAX:,}")
    profile = service.require_profile(capability.pid)
    if capability.mode in SELF_ONLY_MODES and profile.is_client:
        # 規則放在 Server 端（role_separation_plan.md 第 3.8 節）：依簽章內的 mode 判斷，caller 字串由呼叫端填寫不採信
        log_access(capability, "get_plan_summary", "D", [], REFUSED_PURPOSES[capability.mode], caller)
        return failed("get_plan_summary", SOURCE, CLIENT_PROFILE_REFUSED)
    raw = has_raw(capability) and not brief
    if view == "report":
        data = report.report_input(profile, service.rules(), raw)
        data = _view_data(data, raw)
        log_access(capability, "get_plan_summary", "R" if raw else "D", ["report"], None, caller)
        return ok("get_plan_summary", SOURCE, data)
    result = service.summary(profile)
    data = dict(result.data) if raw else derived_summary(result.data)
    formulas = result.formulas if raw else [f for f in result.formulas if f.name in DERIVED_FORMULAS]
    fields = ["summary"]
    if amount > 0:
        check = calc.investment_check(profile, amount, service.rules())
        data["invest_check"] = {"amount_source": amount_source, **check.data}
        formulas = list(formulas) + list(check.formulas)
        fields.append("invest_check")
    if brief:
        data = brief_summary(data)
    data.update({"detail_level": "raw" if raw else "derived", "calc_id": result.calc_id,
                 "rule_version": result.rule_version})
    if not brief:
        data["formulas"] = formulas_view(formulas, raw)
    log_access(capability, "get_plan_summary", "R" if raw else "D", fields, MODE_PURPOSES.get(capability.mode), caller)
    return ok("get_plan_summary", SOURCE, data)


@tool_function(SOURCE)
def try_allocation(debt_extra: int = 0, emergency: int = 0, insurance: int = 0, goal: int = 0, invest: int = 0,
                   months: int = 12, withdraw_amount: int = 0, withdraw_use: WithdrawUse = "debt_extra",
                   cap: str = "", caller: Caller = "agent") -> ToolResult:
    """試算一種每月結餘分配（額外還債、存預備金、保費、目標儲蓄、投資，單位：元／月）在 months 個月後的結果。

    可以加上一次性動用現有存款（含預備金），在第 1 個月月初發生。分配合計不得超過每月結餘，動用不得超過流動存款。
    投資以投入本金計算，不假設任何報酬。替客戶規劃時另有 requirements：客戶的每項要求是否符合。

    Args:
        debt_extra: 每月額外還債金額
        emergency: 每月存入預備金的金額
        insurance: 每月保費
        goal: 每月為目標儲蓄的金額
        invest: 每月投資金額
        months: 試算月數（1–60）
        withdraw_amount: 一次性動用現有存款的金額（元），0 代表不動用
        withdraw_use: 動用的用途（debt_extra 額外還債、goal 目標儲蓄、invest 投資）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("try_allocation", exc)
    from shared.plan import flow

    if not 1 <= months <= 60:
        raise ValueError("months 必須介於 1 與 60")
    allocation = Allocation(debt_extra=debt_extra, emergency=emergency, insurance=insurance, goal=goal,
                            invest=invest)
    profile = service.require_profile(capability.pid)
    raw = has_raw(capability)
    withdrawal = Withdrawal(amount=withdraw_amount, use=withdraw_use)
    errors = calc.withdrawal_errors(profile, withdrawal)
    if errors:
        # 錯誤訊息含流動存款或負債合計：沒有 R 權限時不能給（決策 D-65）
        raise ValueError(errors[0] if raw else "動用金額超過可動用的存款或負債合計，或沒有負債可以還")
    result = calc.simulate(profile, allocation, months, service.rules(), withdrawal=withdrawal,
                           reserved=calc.reserved_amount(profile))
    d = result.data
    data = {
        "allocation": d["allocation"], "months": months, "interest_paid_total": d["interest_paid_total"],
        "high_interest_free_month": d["high_interest_free_month"], "debt_free_month": d["debt_free_month"],
        "emergency_months_end": d["emergency_months_end"], "net_worth_change": d["net_worth_end"] - d["net_worth_start"],
        "unallocated": d["unallocated"], "calc_id": result.calc_id, "rule_version": result.rule_version,
        "coverage_after": d["coverage_after"], "has_withdrawal": withdrawal.amount > 0,
        "withdraw_use": withdrawal.use if withdrawal.amount > 0 else None,
    }
    requirements = calc.requirement_checks(profile, allocation, service.rules(), withdrawal, horizon=flow._horizon())
    data["requirements"] = requirements if raw else hide_amounts(requirements)
    if raw:
        data["reserved"] = d["reserved"]
        data["withdrawal"] = d["withdrawal"]
        data["rows"] = [r for r in d["rows"] if r["month"] in SUMMARY_ROWS or r["month"] == months]
        data["net_worth_end"] = d["net_worth_end"]
    if profile.is_client:
        data = _compact(data, withdrawal.amount > 0)
    log_access(capability, "try_allocation", "R" if raw else "D", ["allocation"], None, caller)
    return ok("try_allocation", SOURCE, data)


@tool_function(SOURCE)
def get_plan_scenarios(cap: str = "", caller: Caller = "agent", view: ScenarioView = "") -> ToolResult:
    """讀取使用者在第 4 步存的方案（最多 3 個）與同一組比較指標：各用途佔可分配金額的比例、是否動用存款、預備金覆蓋
    月數（動用後、最低點、回補與達到使用者目標的月份）、目標與高利負債的月份、突發支出的影響、是否符合客戶的每項要求，以及哪些方案幾乎相同。不比較好壞。

    沒有原始金額權限時只回傳比例與月份；有權限時加上每月金額、動用金額、利息與現金缺口。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
        view: 檢視方式（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_plan_scenarios", exc)
    from shared.plan import flow

    if view:
        # 三種檢視本來就只有比例與月份，有沒有 R 都不含金額
        try:
            data = _view_data(_scenario_view(capability.pid, view), False)
        except flow.StepError as exc:
            return failed("get_plan_scenarios", SOURCE, f"NOT_FOUND: {exc}")
        log_access(capability, "get_plan_scenarios", "D", ["scenarios"], None, caller)
        return ok("get_plan_scenarios", SOURCE, data)
    profile = service.require_profile(capability.pid)
    raw = has_raw(capability)
    rules = service.rules()
    base = calc.allocatable(profile, rules)
    items = []
    for s in flow.scenarios(capability.pid):
        alloc = s["allocation"].model_dump()
        m = s["metrics"] or {}
        shock = m.get("shock") or {}
        item = {
            "slot": s["slot"], "name": s["name"], "chosen": s["chosen"], "feasible": not s["errors"],
            "shares": {k: calc.ratio(v / base) if base > 0 else None for k, v in alloc.items()},
            **flow.coverage_view(s), "requirements": s["requirements"],
            "high_interest_free_month": m.get("high_interest_free_month"),
            "goals": [{k: g[k] for k in ("name", "deadline", "reach_month", "within_deadline")}
                      for g in m.get("goals", [])],
            "shock": {"month": shock.get("month"), "emergency_months_after": shock.get("emergency_months_after"),
                      "has_cash_shortfall": bool(shock.get("cash_shortfall")),
                      "goal_delays": [{"name": g["name"], "delay_months": g["delay_months"]}
                                      for g in shock.get("goals", [])]},
        }
        if raw:
            item.update({"allocation": alloc, "withdraw_amount": s["withdrawal"].amount, "interest_12": m.get("interest_12"),
                         "shock_amount": shock.get("amount"), "cash_shortfall": shock.get("cash_shortfall")})
        items.append(_compact(item, s["withdrawal"].amount > 0) if profile.is_client else item)
    data = {"scenarios": items, "warnings": flow.scenario_warnings(capability.pid),
            "scenario_min": rules.scenario_min, "scenario_max": rules.scenario_max,
            "detail_level": "raw" if raw else "derived", "rule_version": rules.version}
    if not raw:
        data = hide_amounts(data)      # 使用者取的方案、目標名稱可能寫了金額
    log_access(capability, "get_plan_scenarios", "R" if raw else "D", ["scenarios"], None, caller)
    return ok("get_plan_scenarios", SOURCE, data)


def _scenario_view(profile_id: str, view: ScenarioView) -> dict:
    """方案設計員、取捨草擬員、評分員的輸入（都不含金額）；還沒有方案可用時丟出 flow.StepError。"""
    from shared.plan import flow

    if view == "alt":
        # 指標、目標與排序由 get_plan_summary 的 report 檢視提供，這裡只給其餘欄位
        return {k: v for k, v in flow.alt_input(profile_id).items() if k not in ("metrics", "goals", "ranking")}
    if view == "tradeoff":
        return flow.tradeoff_input(profile_id)
    return flow.grader_input(profile_id)


@tool_function(SOURCE)
def validate_plan_profile(cap: str = "", caller: Caller = "agent", view: ProfileView = "") -> ToolResult:
    """檢查使用者的理財資料是否完整、有沒有可疑的數字（完整度、缺少的項目、需要確認的異常值）。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
        view: 檢視方式（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("validate_plan_profile", exc)
    profile = service.require_profile(capability.pid)
    raw = has_raw(capability)
    if view == "intake":
        from shared.plan import flow, intake

        # 第 2 步的草稿還沒確認寫入，但已經算蒐集到：摘要與缺少項目都以「檔案＋草稿」計算
        current = intake.effective(profile, flow.load_state(capability.pid)[1].intake_draft)
        data = _view_data({**service.validate(current).data, "collected": intake.collected_summary(current)}, raw)
        log_access(capability, "validate_plan_profile", "R" if raw else "D", ["completeness", "collected"], None, caller)
        return ok("validate_plan_profile", SOURCE, data)
    data = service.validate(profile).data
    if not raw:
        data = hide_amounts(data)      # 異常值的說明可能含收入金額
    log_access(capability, "validate_plan_profile", "R" if raw else "D", ["completeness"], None, caller)
    return ok("validate_plan_profile", SOURCE, data)


@tool_function(SOURCE)
def get_plan_raw(fields: list[RawField], purpose: str, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取使用者的原始金額明細（收入、支出、資產、負債的每一項）。只有在使用者同意時可用，並且會記錄用途。

    Args:
        fields: 要讀取的項目：income、expenses、assets、debts
        purpose: 為什麼需要原始金額（2 到 100 字，使用者看得到）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "R")
    except CapabilityError as exc:
        return _forbidden("get_plan_raw", exc)
    text = purpose.strip()
    if not 2 <= len(text) <= 100:
        raise ValueError("purpose 必須是 2 到 100 字")
    if not fields:
        raise ValueError("fields 至少要一項")
    profile = service.require_profile(capability.pid)
    mapping = {"income": "incomes", "expenses": "expenses", "assets": "assets", "debts": "debts"}
    data = {f: [item.model_dump() for item in getattr(profile, mapping[f])] for f in dict.fromkeys(fields)}
    log_access(capability, "get_plan_raw", "R", list(data), text, caller)
    return ok("get_plan_raw", SOURCE, data)


@tool_function(SOURCE)
def propose_plan_update(field: str, value: float, reason: str, cap: str = "", caller: Caller = "agent") -> ToolResult:
    """提出修改建議。不會直接修改：畫面會顯示確認卡，使用者按「確認」後才生效。

    替客戶規劃時：客戶的資料唯讀，只能調整規劃師自己的方案（方案 1）的每月分配，field 用 allocation:emergency（預備金）、
    allocation:goal（目標儲蓄）或 allocation:invest（投資）。分配合計有上下限，增加一個用途時通常要再呼叫一次、減少另一個用途；
    同時提出的調整會合併成一張確認卡。結果的 feasible 為 false 時，合併後還不可行，problem 說明原因。
    使用者用自己的數字規劃時：field 用收支、資產、負債的欄位，不能用 allocation:。

    Args:
        field: 要修改的欄位。替客戶規劃：allocation:emergency、allocation:goal、allocation:invest。自己的數字：income:名稱、
            expense:名稱、asset:名稱、debt:名稱:balance、debt:名稱:annual_rate、debt:名稱:min_payment（名稱必須是已有的項目）
        value: 新的值，不是增減的差額（金額為元，分配為每月金額；annual_rate 為小數，例如 0.15）
        reason: 修改理由（2 到 100 字，使用者看得到）
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "W")
    except CapabilityError as exc:
        return _forbidden("propose_plan_update", exc)
    text = reason.strip()
    if not 2 <= len(text) <= 100:
        raise ValueError("reason 必須是 2 到 100 字")
    if service.require_profile(capability.pid).is_client:
        return _propose_allocation(capability, field, value, text, caller)
    stored = value if field.endswith(":annual_rate") else int(round(value))
    pending_id = service.propose_change(capability.pid, field, stored, text)
    log_access(capability, "propose_plan_update", "W", [field], text, caller)
    return ok("propose_plan_update", SOURCE, {"pending_id": pending_id, "field": field, "value": stored,
                                              "status": "pending", "note": "使用者在畫面上按「確認」後才會生效"})


def _propose_allocation(capability: Capability, field: str, value: float, reason: str, caller: Caller) -> ToolResult:
    """客戶模式：提議調整規劃師自己方案的一個用途；鎖定、用途不對或還沒有方案時為 BAD_ARGS。"""
    from shared.plan import flow

    amount = int(round(value))
    try:
        result = flow.propose_allocation(capability.pid, field, amount, reason)
    except flow.StepError as exc:
        raise ValueError(str(exc)) from exc
    problem = result["errors"][0] if result["errors"] else None
    if problem is not None and not has_raw(capability):
        problem = hide_amounts(problem)
    log_access(capability, "propose_plan_update", "W", [field], reason, caller)
    return ok("propose_plan_update", SOURCE, {
        "pending_id": result["pending_id"], "field": field, "value": amount, "status": "pending",
        "feasible": problem is None, "problem": problem, "note": "規劃師在畫面上按「確認」後才會生效"})


@tool_function(SOURCE)
def get_fact_sheet(cap: str = "", caller: Caller = "agent") -> ToolResult:
    """讀取客戶資料表：客戶的背景、在意的事、要求與目標，以及收入穩定度、負債比、資產組成、儲蓄率、預備金月數、
    計畫 v1 的分配比例與行為紀錄；使用者同意讀取原始金額時，另外提供年薪、總資產、總負債與淨值。

    Args:
        cap: 能力憑證（由系統綁定）
        caller: 呼叫者（由系統綁定）
    """
    try:
        capability = authorize(cap, "D")
    except CapabilityError as exc:
        return _forbidden("get_fact_sheet", exc)
    from shared.life import service as life

    raw = has_raw(capability)
    data = life.fact_sheet(capability.pid, raw)
    if "client" in data:
        if capability.step <= FACT_ONLY_STEPS:
            data = {k: data[k] for k in FACT_FIELDS if k in data}
        if not raw:
            data["client"] = hide_amounts(data["client"])
    log_access(capability, "get_fact_sheet", "R" if raw else "D", ["fact_sheet"], None, caller)
    return ok("get_fact_sheet", SOURCE, data)


TOOLS = [get_plan_summary, get_plan_scenarios, try_allocation, validate_plan_profile, get_plan_raw,
         propose_plan_update, get_fact_sheet]


def build_server() -> FastMCP:
    """建立 finlit-profile 的 FastMCP Server；不提供任何個人資料的 Resource（URI 無法綁定使用者）。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)
    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
