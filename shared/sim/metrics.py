"""帳戶指標：市值、權重、報酬、最大跌幅、波動度與平均成本；採單位淨值法。"""

import math
import statistics

from shared.sim.costs import round_half_up
from shared.sim.models import CASH_CODE, Holding


def holding_value(holding: Holding, price: float) -> int:
    """持股市值 = 股數 × 價格，四捨五入到元。"""
    return round_half_up(holding.shares * price)


def market_value(cash: int, holdings: dict[str, Holding], prices: dict[str, float]) -> int:
    """市值 V = 現金 + Σ 持股數 × 價格。"""
    return cash + sum(holding_value(h, prices[code]) for code, h in holdings.items())


def weights(cash: int, holdings: dict[str, Holding], prices: dict[str, float]) -> dict[str, float]:
    """各標的權重與現金權重（鍵 CASH），加總為 1；市值為 0 時全部為 0。"""
    value = market_value(cash, holdings, prices)
    if value <= 0:
        return {**{code: 0.0 for code in holdings}, CASH_CODE: 0.0}
    result = {code: holding_value(h, prices[code]) / value for code, h in holdings.items()}
    result[CASH_CODE] = cash / value
    return result


def avg_cost(holding: Holding) -> float | None:
    """平均成本 = 持股總成本（含買進手續費）÷ 股數；沒有持股時為 None。"""
    if holding.shares <= 0:
        return None
    return holding.cost_total / holding.shares


def nav(value: int, units: float) -> float:
    """單位淨值 u = 市值 ÷ 單位數；單位數為 0 時視為 1.0。"""
    if units <= 0:
        return 1.0
    return value / units


def cum_return(current_nav: float) -> float:
    """累積報酬率（時間加權）= u(t) − 1。"""
    return current_nav - 1.0


def annualized_return(current_nav: float, months: int, min_months: int) -> float | None:
    """年化報酬率 = u(t)^(12 ÷ 月數) − 1；月數少於 min_months 時回傳 None。"""
    if months < min_months or months <= 0:
        return None
    return current_nav ** (12 / months) - 1.0


def max_drawdown(navs: list[float]) -> float:
    """最大跌幅：序列中 min(u(t) ÷ 截至 t 的最高值 − 1)；沒有下跌時為 0。"""
    peak = -math.inf
    worst = 0.0
    for value in navs:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst


def volatility(navs: list[float]) -> float | None:
    """年化波動度 = 每期報酬率的樣本標準差 × √12；報酬率少於 2 個時回傳 None。"""
    returns = [b / a - 1.0 for a, b in zip(navs, navs[1:]) if a > 0]
    if len(returns) < 2:
        return None
    return statistics.stdev(returns) * math.sqrt(12)


def recovery_gain(navs: list[float]) -> float:
    """回本所需漲幅：目前低於最高點時為 最高 ÷ 目前 − 1，否則為 0。"""
    if not navs or navs[-1] <= 0:
        return 0.0
    peak = max(navs)
    return peak / navs[-1] - 1.0 if navs[-1] < peak else 0.0


