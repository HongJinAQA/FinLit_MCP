"""shared/sim/costs.py 的測試：手續費、證交稅、可買股數與捨入規則。"""

from shared.sim.costs import round_half_up, shares_for_amount, trade_cost
from tests.sim_helpers import PARAMS


def test_fee_minimum_and_floor() -> None:
    """成交 10,000 元手續費 14.25 元未滿 20 元收 20 元；100,000 元為 142.5 元捨去為 142 元。"""
    assert trade_cost("buy", "etf", 100, 100, PARAMS) == (10_000, 20, 0)
    assert trade_cost("buy", "etf", 1000, 100, PARAMS) == (100_000, 142, 0)


def test_tax_only_on_sell_by_type() -> None:
    """證交稅只在賣出時收取：ETF 0.1%、股票 0.3%、債券 ETF 0.1%。"""
    assert trade_cost("sell", "etf", 1000, 100, PARAMS) == (100_000, 142, 100)
    assert trade_cost("sell", "stock", 1000, 100, PARAMS) == (100_000, 142, 300)
    assert trade_cost("sell", "bond_etf", 400, 95, PARAMS)[2] == 38
    assert trade_cost("buy", "stock", 1000, 100, PARAMS)[2] == 0


def test_fee_discount() -> None:
    """手續費折扣在捨去前套用，且仍受最低手續費限制。"""
    discounted = PARAMS.model_copy(update={"fee_discount": 0.6})
    assert trade_cost("buy", "etf", 1000, 100, discounted)[1] == 85   # 142.5 × 0.6 = 85.5
    assert trade_cost("buy", "etf", 100, 100, discounted)[1] == 20


def test_amount_rounds_half_up() -> None:
    """成交金額四捨五入到元：3 股 × 10.5 元 = 31.5 元進位為 32 元。"""
    assert trade_cost("buy", "stock", 3, 10.5, PARAMS)[0] == 32
    assert round_half_up(2.5) == 3


def test_shares_for_amount() -> None:
    """成交金額加手續費不超過預算的最大股數：30,000 元、價格 100 元可買 299 股（29,900 + 42）。"""
    assert shares_for_amount(100, 30_000, 0.001425, 1.0, 20) == 299
    assert shares_for_amount(100, 10_020, 0.001425, 1.0, 20) == 100
    assert shares_for_amount(100, 10_019, 0.001425, 1.0, 20) == 99
    assert shares_for_amount(100, 119, 0.001425, 1.0, 20) == 0
