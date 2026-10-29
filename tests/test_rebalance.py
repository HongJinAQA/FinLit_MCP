"""shared/sim/rebalance.py 與 strategies.py 的測試：案例 B 與策略比較。"""

import pytest

from shared.sim.engine import SimError
from shared.sim.history import MarketData
from shared.sim.models import CASH_CODE, AccountState, Holding, Instrument, PriceRow
from shared.sim.rebalance import plan_rebalance
from shared.sim.strategies import compare_with_market
from tests.sim_helpers import PARAMS, fixture_market

CASE_B_MARKET = MarketData(
    [
        Instrument(code="ETF1", name="ETF1", type="etf", market="TWSE", tradable=True),
        Instrument(code="BOND1", name="BOND1", type="bond_etf", market="TPEx", tradable=True),
    ],
    [
        PriceRow(month="2024-05", code="ETF1", close=120, source="test"),
        PriceRow(month="2024-05", code="BOND1", close=95, source="test"),
    ],
    [],
)


def _case_b_state() -> AccountState:
    """案例 B 的帳戶：ETF1 600 股、BOND1 400 股、現金 0。"""
    return AccountState(
        user_id="u1", exercise_id="fx", current_round=1, month="2024-05", cash=0, units=110_000,
        invested=110_000,
        holdings={
            "ETF1": Holding(code="ETF1", shares=600, cost_total=60_000),
            "BOND1": Holding(code="BOND1", shares=400, cost_total=38_000),
        },
    )


def test_case_b_rebalance() -> None:
    """案例 B：賣 ETF1 50 股、買 BOND1 62 股，剩餘現金 64，試算後權重與規格一致。"""
    plan = plan_rebalance(_case_b_state(), {"ETF1": 0.6, "BOND1": 0.4}, CASE_B_MARKET, PARAMS)
    sell, buy = plan.trades
    assert (sell.code, sell.side, sell.shares, sell.amount, sell.fee, sell.tax) == (
        "ETF1", "sell", 50, 6000, 20, 6
    )
    assert (buy.code, buy.side, buy.shares, buy.amount, buy.fee) == ("BOND1", "buy", 62, 5890, 20)
    assert plan.cash_after == 64
    assert plan.weights_after["ETF1"] == pytest.approx(0.600251, abs=1e-6)
    assert plan.weights_after["BOND1"] == pytest.approx(0.399167, abs=1e-6)
    assert plan.weights_after[CASH_CODE] == pytest.approx(0.000582, abs=1e-6)


def test_rebalance_does_not_change_account() -> None:
    """再平衡只試算，不改變帳戶。"""
    state = _case_b_state()
    before = state.model_copy(deep=True)
    plan_rebalance(state, {"ETF1": 0.6, "BOND1": 0.4}, CASE_B_MARKET, PARAMS)
    assert state == before


def test_rebalance_unlisted_holding_is_sold() -> None:
    """未列出的持股目標為 0，全部賣出。"""
    plan = plan_rebalance(_case_b_state(), {"BOND1": 1.0}, CASE_B_MARKET, PARAMS)
    assert ("ETF1", "sell", 600) in [(t.code, t.side, t.shares) for t in plan.trades]


def test_rebalance_rejects_weights_over_one() -> None:
    """目標權重加總超過 1 時丟出錯誤。"""
    with pytest.raises(SimError):
        plan_rebalance(_case_b_state(), {"ETF1": 0.7, "BOND1": 0.4}, CASE_B_MARKET, PARAMS)


def test_compare_strategies_on_fixture() -> None:
    """以假行情比較 ETF1 單筆與 4 個月定期定額 40,000 元。"""
    result = compare_with_market("ETF1", "2024-01", 4, 40_000, fixture_market(), PARAMS)
    lump, dca = result.lump_sum, result.dca
    # 單筆：100 元買 399 股（39,900 + 56 = 39,956），剩 44 元；2024-03 股利 798 元
    assert (lump.shares, lump.total_cost) == (399, 56)
    assert lump.final_value == 399 * 105 + 44 + 798
    # 定期定額每月 10,000 加前月零頭：
    # 99 股@100（9,920，剩 80）、111 股@90（10,010，剩 70）、91 股@110（10,030，剩 40）、
    # 95 股@105（9,995，剩 45）；2024-03 除息時持有 210 股，股利 420 元
    assert dca.shares == 396
    assert dca.total_cost == 20 * 4
    assert dca.cash_left == 45 + 420
    assert dca.avg_cost == pytest.approx(39_955 / 396)
    assert dca.final_value == 396 * 105 + 465
    assert dca.max_drawdown <= 0 and lump.max_drawdown <= 0
