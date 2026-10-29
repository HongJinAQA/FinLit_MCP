"""再平衡試算：依目標權重算出建議的賣出與買進股數；只試算、不成交。"""

from shared.sim.costs import cost_params, floor_int, trade_cost
from shared.sim.engine import Market, SimError, _require, current_prices
from shared.sim.exercises import load_exercise
from shared.sim.history import MarketData
from shared.sim.metrics import market_value, weights
from shared.sim.models import CASH_CODE, AccountState, CostParams, Holding, RebalanceLine, RebalancePlan

_TOLERANCE = 1e-9


def plan_rebalance(
    state: AccountState,
    target_weights: dict[str, float],
    market: Market,
    params: CostParams,
    allowed: list[str] | None = None,
) -> RebalancePlan:
    """依架構書 v2 第 5.5 節的步驟試算再平衡：先減碼、再依不足金額由大到小加碼。

    target_weights 可省略 CASH；未列出的持股目標為 0。加總超過 1 或標的不在 allowed 時丟出 SimError。
    """
    targets = {code: w for code, w in target_weights.items() if code != CASH_CODE}
    if any(w < 0 for w in targets.values()):
        raise SimError("目標權重不可為負數")
    if sum(targets.values()) > 1 + _TOLERANCE:
        raise SimError("目標權重加總不可超過 1")
    if allowed is not None:
        unknown = [code for code in targets if code not in allowed]
        if unknown:
            raise SimError(f"{'、'.join(unknown)} 不在本練習允許的標的清單")

    codes = sorted(set(state.holdings) | set(targets))
    prices = {code: market.price(code, state.month) for code in codes}
    total = market_value(state.cash, state.holdings, current_prices(state, market))
    holdings = {code: h.model_copy() for code, h in state.holdings.items()}
    cash = state.cash
    trades: list[RebalanceLine] = []

    def current_value(code: str) -> float:
        """回傳某標的目前的持股市值。"""
        held = holdings.get(code)
        return held.shares * prices[code] if held else 0.0

    # 減碼：賣出股數 = floor(超出金額 ÷ 價格)
    for code in codes:
        excess = current_value(code) - total * targets.get(code, 0.0)
        held = holdings.get(code)
        if excess <= 0 or held is None:
            continue
        shares = min(floor_int(excess / prices[code]), held.shares)
        if shares <= 0:
            continue
        amount, fee, tax = trade_cost("sell", market.instrument(code).type, shares, prices[code], params)
        cash += amount - fee - tax
        held.shares -= shares
        trades.append(RebalanceLine(code=code, side="sell", shares=shares, price=prices[code],
                                    amount=amount, fee=fee, tax=tax))

    # 加碼：依不足金額由大到小，付不起金額加手續費時股數逐次減 1
    deficits = sorted(
        ((total * targets.get(code, 0.0) - current_value(code), code) for code in codes),
        key=lambda item: (-item[0], item[1]),
    )
    for deficit, code in deficits:
        if deficit <= 0:
            continue
        shares = floor_int(deficit / prices[code])
        while shares > 0:
            amount, fee, tax = trade_cost("buy", market.instrument(code).type, shares, prices[code], params)
            if amount + fee <= cash:
                break
            shares -= 1
        if shares <= 0:
            continue
        cash -= amount + fee
        held = holdings.setdefault(code, Holding(code=code, shares=0, cost_total=0))
        held.shares += shares
        trades.append(RebalanceLine(code=code, side="buy", shares=shares, price=prices[code],
                                    amount=amount, fee=fee, tax=tax))

    remaining = {code: h for code, h in holdings.items() if h.shares > 0}
    return RebalancePlan(
        trades=trades,
        fee_total=sum(t.fee for t in trades),
        tax_total=sum(t.tax for t in trades),
        cash_after=cash,
        weights_after=weights(cash, remaining, {code: prices[code] for code in remaining}),
    )


def preview_rebalance(account_id: int, target_weights: dict[str, float]) -> RebalancePlan:
    """讀出帳戶後試算再平衡；只試算、不成交。"""
    state = _require(account_id)
    exercise = load_exercise(state.exercise_id)
    return plan_rebalance(state, target_weights, MarketData.from_db(), cost_params(), exercise.instruments)
