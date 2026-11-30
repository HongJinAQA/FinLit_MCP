"""定期定額與單筆投入的比較。

規格沒有規定配息的處理；這裡把期間內的現金股利當作現金加入期末市值，兩種策略採用同一規則。
股票分割與引擎相同：分割當月先把持股乘以 ratio，再計算股利與買進。
"""

from shared.sim.costs import cost_params, floor_int, round_half_up, shares_for_amount, trade_cost
from shared.sim.engine import Market
from shared.sim.history import MarketData, month_add
from shared.sim.metrics import max_drawdown
from shared.sim.models import CostParams, StrategyComparison, StrategyResult


def _max_affordable(budget: int, code: str, price: float, market: Market, params: CostParams) -> tuple[int, int]:
    """回傳「成交金額加手續費不超過預算」的最大股數，以及實際花費。"""
    shares = shares_for_amount(price, budget, params.fee_rate, params.fee_discount, params.fee_min)
    if shares == 0:
        return 0, 0
    amount, fee, _ = trade_cost("buy", market.instrument(code).type, shares, price, params)
    return shares, amount + fee


def _run(
    name: str,
    budgets: list[int],
    code: str,
    months: list[str],
    total_amount: int,
    market: Market,
    params: CostParams,
    carry_over: bool,
) -> StrategyResult:
    """依每月預算買進並逐月計算市值；carry_over 為 True 時，未用完的預算累加到下個月。"""
    shares = 0
    spent = 0
    fees = 0
    dividends = 0
    carry = 0
    values: list[float] = []
    for month, budget in zip(months, budgets):
        price = market.price(code, month)
        shares *= market.split(code, month)
        dividends += round_half_up(shares * market.dividend(code, month))
        available = budget + carry
        bought, cost = _max_affordable(available, code, price, market, params)
        if bought:
            amount, fee, _ = trade_cost("buy", market.instrument(code).type, bought, price, params)
            fees += fee
        shares += bought
        spent += cost
        carry = available - cost if carry_over else 0
        values.append(total_amount - spent + dividends + shares * price)

    final_price = market.price(code, months[-1])
    final_value = round_half_up(shares * final_price) + total_amount - spent + dividends
    return StrategyResult(
        name=name,
        shares=shares,
        cash_left=total_amount - spent + dividends,
        final_value=final_value,
        avg_cost=spent / shares if shares else None,
        cum_return=final_value / total_amount - 1.0,
        max_drawdown=max_drawdown([float(total_amount), *values]),
        total_cost=fees,
    )


def compare_with_market(
    code: str, start_month: str, months: int, total_amount: int, market: Market, params: CostParams
) -> StrategyComparison:
    """以指定的行情比較單筆與定期定額；純函式，不讀資料庫。"""
    if months <= 0 or total_amount <= 0:
        raise ValueError("月數與總金額都必須大於 0")
    month_list = [month_add(start_month, i) for i in range(months)]
    monthly = floor_int(total_amount / months)
    # 定期定額：每月 floor(總額 ÷ 月數)，最後一個月補上除不盡的零頭
    dca_budgets = [monthly] * (months - 1) + [total_amount - monthly * (months - 1)]
    lump_budgets = [total_amount] + [0] * (months - 1)
    return StrategyComparison(
        code=code,
        start_month=start_month,
        months=months,
        total_amount=total_amount,
        lump_sum=_run("lump_sum", lump_budgets, code, month_list, total_amount, market, params, False),
        dca=_run("dca", dca_budgets, code, month_list, total_amount, market, params, True),
    )


def compare_strategies(code: str, start_month: str, months: int, total_amount: int) -> StrategyComparison:
    """以資料庫中的歷史行情比較單筆與定期定額。"""
    return compare_with_market(code, start_month, months, total_amount, MarketData.from_db(), cost_params())
