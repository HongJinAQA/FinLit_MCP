"""shared/sim/engine.py 純函式的測試：架構書 v2 第 6.1 節的案例 A、C、防呆與性質測試。"""

import random

import pytest

from shared.sim.engine import SimError, apply_orders, close_round, new_account, preview_orders
from shared.sim.models import CASH_CODE, Order, Snapshot
from shared.sim.history import MarketData
from tests.sim_helpers import FIXTURE_DIR, PARAMS, fixture_exercise, fixture_market

MARKET = fixture_market()


def _buy(code: str, shares: int) -> Order:
    """建立買單。"""
    return Order(code=code, side="buy", shares=shares)


def _sell(code: str, shares: int) -> Order:
    """建立賣單。"""
    return Order(code=code, side="sell", shares=shares)


def _run(exercise, orders_by_round: dict[int, list[Order]]):
    """依每回合的下單走完練習，回傳每回合的 Snapshot 與最後的帳戶。"""
    state = new_account("u1", exercise, MARKET, PARAMS)
    navs = [1.0]
    snapshots: list[Snapshot] = []
    for round_no in range(1, exercise.rounds + 1):
        if round_no in orders_by_round:
            result = apply_orders(state, orders_by_round[round_no], exercise, MARKET, PARAMS)
            assert result.ok, result.reason
            state = result.account
        snapshot, state = close_round(state, exercise, MARKET, PARAMS, navs)
        navs.append(snapshot.nav)
        snapshots.append(snapshot)
    return snapshots, state


def _case_a():
    """案例 A：回合 1 買 ETF1 500 股與 STK1 400 股，回合 2 賣出 STK1 400 股。"""
    return _run(
        fixture_exercise(), {1: [_buy("ETF1", 500), _buy("STK1", 400)], 2: [_sell("STK1", 400)]}
    )


def test_case_a_cash_and_value_each_round() -> None:
    """案例 A：每回合的手續費、證交稅、股利、現金與市值。"""
    (r1, r2, r3, r4), _ = _case_a()
    assert [(t.code, t.fee) for t in r1.trades] == [("ETF1", 71), ("STK1", 28)]
    assert (r1.cash, r1.value) == (29_901, 99_901)
    assert [(t.fee, t.tax) for t in r2.trades] == [(34, 72)]
    assert (r2.cash, r2.value) == (53_795, 98_795)
    assert [d.amount for d in r3.dividends] == [1000]
    assert (r3.cash, r3.value) == (54_795, 109_795)
    assert r4.value == 107_295


def test_case_a_round4_metrics() -> None:
    """案例 A 第 4 回合的單位淨值、報酬、跌幅、波動度與權重。"""
    snapshots, state = _case_a()
    r4 = snapshots[-1]
    assert [s.nav for s in snapshots] == pytest.approx([0.99901, 0.98795, 1.09795, 1.07295])
    assert r4.cum_return == pytest.approx(0.07295)
    assert r4.max_drawdown == pytest.approx(-0.022770, abs=1e-6)
    assert r4.volatility == pytest.approx(0.215179, abs=1e-6)
    assert r4.annualized_return is None
    assert r4.weights["ETF1"] == pytest.approx(0.489305, abs=1e-6)
    assert r4.weights[CASH_CODE] == pytest.approx(0.510695, abs=1e-6)
    assert r4.costs_total == 71 + 28 + 34 + 72
    assert r4.recovery_gain == pytest.approx(1.09795 / 1.07295 - 1)
    assert state.status == "finished"


def test_case_a_average_cost() -> None:
    """平均成本含買進手續費：ETF1 為 (50,000 + 71) ÷ 500。"""
    snapshots, _ = _case_a()
    etf = next(h for h in snapshots[0].holdings if h.code == "ETF1")
    assert etf.avg_cost == pytest.approx(50_071 / 500)


def test_cannot_advance_after_last_round() -> None:
    """最後一回合結束後不可再前進。"""
    _, state = _case_a()
    with pytest.raises(SimError):
        close_round(state, fixture_exercise(), MARKET, PARAMS, [1.0] * 5)


def test_case_c_contribution_keeps_nav() -> None:
    """案例 C：只有定期投入、不買標的時，單位淨值恆為 1.0，單位數等於累計投入。"""
    exercise = fixture_exercise(initial_cash=10_000, monthly_contribution=10_000, rounds=3)
    snapshots, _ = _run(exercise, {})
    for snapshot in snapshots:
        assert snapshot.nav == pytest.approx(1.0)
        assert snapshot.cum_return == pytest.approx(0.0)
        assert snapshot.units == pytest.approx(snapshot.invested)


@pytest.mark.parametrize(
    ("orders", "keyword"),
    [
        ([_buy("ETF1", 2000)], "現金不足"),
        ([_sell("ETF1", 1)], "超過持股"),
        ([_buy("ETF1", 0)], "大於 0"),
        ([_buy("IDX1", 1)], "不在本練習"),
        ([_buy("CASH", 10)], "不在本練習"),
    ],
)
def test_guard_rejects_and_keeps_account(orders: list[Order], keyword: str) -> None:
    """現金不足、賣超過持股、股數為 0、標的不在練習清單，都回傳錯誤且帳戶不變。"""
    exercise = fixture_exercise()
    state = new_account("u1", exercise, MARKET, PARAMS)
    result = apply_orders(state, orders, exercise, MARKET, PARAMS)
    assert not result.ok
    assert keyword in (result.reason or "")
    assert result.account == state


def test_index_not_tradable_even_if_listed() -> None:
    """指數即使列在練習清單中也不可交易。"""
    exercise = fixture_exercise(instruments=["ETF1", "IDX1"])
    state = new_account("u1", exercise, MARKET, PARAMS)
    assert not apply_orders(state, [_buy("IDX1", 1)], exercise, MARKET, PARAMS).ok


def test_batch_rejected_when_one_order_fails() -> None:
    """一批下單中有一筆不可執行時全部拒絕。"""
    exercise = fixture_exercise()
    state = new_account("u1", exercise, MARKET, PARAMS)
    result = apply_orders(state, [_buy("ETF1", 10), _sell("STK1", 1)], exercise, MARKET, PARAMS)
    assert not result.ok
    assert result.account.holdings == {}


def test_sells_processed_before_buys() -> None:
    """同一批先賣後買：賣出的錢可以用來買進。"""
    exercise = fixture_exercise(initial_cash=10_000)
    state = new_account("u1", exercise, MARKET, PARAMS)
    state = apply_orders(state, [_buy("ETF1", 99)], exercise, MARKET, PARAMS).account
    result = apply_orders(state, [_buy("STK1", 150), _sell("ETF1", 99)], exercise, MARKET, PARAMS)
    assert result.ok, result.reason
    assert [line.side for line in result.lines] == ["sell", "buy"]


def test_preview_does_not_change_account() -> None:
    """試算回傳每筆金額、手續費、下單後現金與權重，但不改變帳戶。"""
    exercise = fixture_exercise()
    state = new_account("u1", exercise, MARKET, PARAMS)
    before = state.model_copy(deep=True)
    preview = preview_orders(state, [_buy("ETF1", 500)], exercise, MARKET, PARAMS)
    assert preview.ok
    assert (preview.lines[0].amount, preview.fee_total, preview.cash_after) == (50_000, 71, 49_929)
    assert sum(preview.weights_after.values()) == pytest.approx(1.0)
    assert state == before


def test_case_d_split() -> None:
    """指南 v3 案例 D：一拆四時股數乘以 4、累計成本不變，股利以分割後股數計算。"""
    market = MarketData.from_csv(FIXTURE_DIR.parent / "history_split")
    exercise = fixture_exercise(initial_cash=10_000, rounds=3, instruments=["ETF1", "CASH"])
    state = new_account("u1", exercise, market, PARAMS)
    state = apply_orders(state, [_buy("ETF1", 50)], exercise, market, PARAMS).account
    navs = [1.0]
    snapshots = []
    for _ in range(3):
        snapshot, state = close_round(state, exercise, market, PARAMS, navs)
        navs.append(snapshot.nav)
        snapshots.append(snapshot)
    r1, r2, r3 = snapshots
    assert ([(t.amount, t.fee) for t in r1.trades], r1.cash, r1.value) == ([(5000, 20)], 4980, 9980)
    assert r1.nav == pytest.approx(0.998)
    assert [(s.ratio, s.shares_before, s.shares_after) for s in r2.splits] == [(4, 50, 200)]
    assert (r2.holdings[0].shares, r2.value) == (200, 10_180)
    assert r2.nav == pytest.approx(1.018)
    assert r2.holdings[0].avg_cost == pytest.approx(25.1)
    assert [d.amount for d in r3.dividends] == [100]
    assert (r3.cash, r3.value) == (5080, 10_480)
    assert r3.nav == pytest.approx(1.048)


def test_start_month_must_be_an_option() -> None:
    """指定的起始月份必須在選項中；未指定時從選項中選一個。"""
    exercise = fixture_exercise(start_month=None, start_month_options=["2024-01", "2024-02"], rounds=2)
    assert new_account("u1", exercise, MARKET, PARAMS, start_month="2024-02").month == "2024-02"
    assert new_account("u1", exercise, MARKET, PARAMS).start_month in ("2024-01", "2024-02")
    with pytest.raises(ValueError):
        new_account("u1", exercise, MARKET, PARAMS, start_month="2024-03")


@pytest.mark.parametrize("seed", range(20))
def test_properties_weights_sum_and_cash_non_negative(seed: int) -> None:
    """性質測試：隨機下單時，任何回合權重加總為 1，現金永不為負。"""
    rng = random.Random(seed)
    exercise = fixture_exercise(monthly_contribution=5_000)
    state = new_account("u1", exercise, MARKET, PARAMS)
    navs = [1.0]
    for _ in range(exercise.rounds):
        for _ in range(3):
            order = Order(
                code=rng.choice(["ETF1", "STK1", "BOND1"]),
                side=rng.choice(["buy", "sell"]),
                shares=rng.randint(1, 400),
            )
            state = apply_orders(state, [order], exercise, MARKET, PARAMS).account
            assert state.cash >= 0
        snapshot, state = close_round(state, exercise, MARKET, PARAMS, navs)
        navs.append(snapshot.nav)
        assert sum(snapshot.weights.values()) == pytest.approx(1.0, abs=1e-9)
        assert snapshot.cash >= 0
