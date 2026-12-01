"""finlit-plan MCP Server：理財規劃的純計算（docs/spec/architecture_plan.md 第 6.4 節）。

- 權限等級 C：不碰資料庫、不連網，只用呼叫時帶入的數字計算；與畫面使用同一套 shared/plan/calc。
- 給 LLM 回答「如果……會怎樣」的試算，例如使用者自己說出的金額。
- Resource：plan://rules（目前的規則檔與版本）。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_plan
"""

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, resource_json, run_stdio, tool_function
from shared.plan import calc
from shared.plan.rules import load_rules
from shared.schemas import ToolResult

SERVER_NAME = "finlit-plan"
SOURCE = "plan:calc"
MAX_MONEY = 100_000_000


def _money_arg(name: str, value: int, allow_zero: bool = True) -> int:
    """金額參數的範圍檢查。"""
    if value < 0 or value > MAX_MONEY or (not allow_zero and value == 0):
        raise ValueError(f"{name} 必須介於 {'0' if allow_zero else '1'} 與 {MAX_MONEY:,}")
    return value


def _with_formulas(result) -> dict:
    """計算結果加上公式、calc_id 與規則版本。"""
    return {**result.data, "calc_id": result.calc_id, "rule_version": result.rule_version,
            "formulas": [f.model_dump() for f in result.formulas]}


@tool_function(SOURCE)
def plan_cashflow(monthly_income: int, monthly_living: int, monthly_debt_payments: int = 0) -> ToolResult:
    """計算每月結餘與儲蓄率：結餘 = 收入 − 生活支出 − 每月還款；儲蓄率 = 結餘 ÷ 收入。

    Args:
        monthly_income: 每月收入（元）
        monthly_living: 每月生活支出（元）
        monthly_debt_payments: 每月負債還款（元）
    """
    _money_arg("monthly_income", monthly_income)
    _money_arg("monthly_living", monthly_living)
    _money_arg("monthly_debt_payments", monthly_debt_payments)
    result = calc.cashflow(monthly_income, monthly_living, monthly_debt_payments, load_rules())
    return ok("plan_cashflow", SOURCE, _with_formulas(result))


@tool_function(SOURCE)
def plan_emergency_fund(liquid_assets: int, monthly_outflow: int) -> ToolResult:
    """計算緊急預備金可以支撐幾個月，以及距離 3 個月、6 個月還差多少。

    Args:
        liquid_assets: 隨時可動用的存款（元）
        monthly_outflow: 每月必要流出：生活支出 + 每月還款（元）
    """
    _money_arg("liquid_assets", liquid_assets)
    _money_arg("monthly_outflow", monthly_outflow, allow_zero=False)
    return ok("plan_emergency_fund", SOURCE, _with_formulas(calc.emergency_fund(liquid_assets, monthly_outflow,
                                                                               load_rules())))


@tool_function(SOURCE)
def plan_debt_payoff(balance: int, annual_rate: float, monthly_payment: int) -> ToolResult:
    """計算一筆負債以固定月付金還清需要幾個月、總共付多少利息；付款小於利息時無法還清（NO_PAYOFF）。

    Args:
        balance: 負債餘額（元）
        annual_rate: 年利率（小數，例如 15% 填 0.15）
        monthly_payment: 每月還款（元）
    """
    _money_arg("balance", balance, allow_zero=False)
    _money_arg("monthly_payment", monthly_payment, allow_zero=False)
    if not 0 <= annual_rate <= 1:
        raise ValueError("annual_rate 必須介於 0 與 1（15% 填 0.15）")
    try:
        result = calc.debt_payoff(balance, annual_rate, monthly_payment, load_rules())
    except calc.NoPayoffError as exc:
        return failed("plan_debt_payoff", SOURCE, str(exc))
    return ok("plan_debt_payoff", SOURCE, _with_formulas(result))


@tool_function(SOURCE)
def plan_variance(planned: dict[str, int], actual: dict[str, int]) -> ToolResult:
    """比較計畫與實際的金額：差異 = 實際 − 計畫，差異率 = 差異 ÷ 計畫。

    Args:
        planned: 計畫的金額，例如 {"餐飲": 8000}
        actual: 實際的金額，例如 {"餐飲": 9500}
    """
    if len(planned) + len(actual) > 40:
        raise ValueError("項目太多（最多 20 項）")
    for value in (*planned.values(), *actual.values()):
        _money_arg("金額", abs(value))
    return ok("plan_variance", SOURCE, _with_formulas(calc.variance(planned, actual, load_rules())))


@tool_function("plan:rules")
def plan_rules() -> ToolResult:
    """目前的理財規劃規則（高利負債門檻、預備金月數、燈號門檻、優先順序與解鎖條件）與版本。"""
    rules = load_rules()
    return ok("plan_rules", "plan:rules", rules.model_dump(), data_date=rules.effective_date)


TOOLS = [plan_cashflow, plan_emergency_fund, plan_debt_payoff, plan_variance]


def build_server() -> FastMCP:
    """建立 finlit-plan 的 FastMCP Server，註冊工具與 plan://rules；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)

    @mcp.resource("plan://rules", name="plan_rules", mime_type="application/json",
                  description="理財規劃的規則檔內容與版本；內容為 ToolResult JSON")
    def rules_resource() -> str:
        """plan://rules。"""
        return resource_json(plan_rules())

    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
