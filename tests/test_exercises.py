"""練習 YAML 的測試：格式與盲測驗證、target 路徑寫法，以及用模擬行情重播 scripted_student。

只用純函式（new_account、apply_orders、close_round）與 tests/fixtures/history_demo，不碰資料庫、不連網。
每個起始月份選項都重播一次（對應 run_sim.py 的 start_month_options[(run_no − 1) % 選項數]）。
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import PROJECT_ROOT, load_config
from shared.sim.costs import shares_for_amount
from shared.sim.engine import apply_orders, close_round, new_account, preview_orders, round_month
from shared.sim.exercises import (
    ExerciseError,
    list_exercises,
    load_exercise,
    read_exercise,
    start_month_options,
    validate_exercise,
)
from shared.sim.history import MarketData, month_add, read_history_csv, validate_history
from shared.sim.metrics import max_drawdown
from shared.sim.models import CASH_CODE, Exercise, Order, ScriptedOrder, Snapshot, TradePreview
from tests.sim_helpers import PARAMS

EXERCISE_DIR = PROJECT_ROOT / "exercises"
DEMO_DIR = Path(__file__).parent / "fixtures" / "history_demo"
EXPECTED_IDS = ["ex01", "ex02"]
DEMO_SOURCE = "synthetic（非真實行情，僅供開發）"

_TARGET = re.compile(
    r"^(?:preview\.fee_total"
    r"|snapshot\.weights\.(?P<weight_code>[A-Za-z0-9_]+)"
    r"|snapshot\.(?P<field>[a-z_]+)"
    r"|trades\.round(?P<trade_round>[1-9]\d*)\.(?P<trade_code>[A-Za-z0-9_]+)\.shares)$"
)
# snapshot.<欄位> 只允許數值欄位
_SNAPSHOT_NUMBERS = {
    name for name, field in Snapshot.model_fields.items()
    if field.annotation in (int, float, int | None, float | None) and name != "round_no"
}


@pytest.fixture(autouse=True)
def fake_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰，讓 load_config() 不需要真正的 .env。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def _exercises() -> list[Exercise]:
    """直接讀取 exercises/ 下全部 YAML（不經過設定檔）。"""
    return [read_exercise(path) for path in sorted(EXERCISE_DIR.glob("*.yaml"))]


def _market() -> MarketData:
    """讀取模擬行情。"""
    return MarketData.from_csv(DEMO_DIR)


def _to_order(order: ScriptedOrder, price: float) -> Order:
    """把腳本下單轉成引擎的 Order：amount 依當月價格換算成「金額加手續費不超過 amount」的最大股數。"""
    if order.shares is not None:
        return Order(code=order.code, side=order.side, shares=order.shares)
    assert order.amount is not None, f"{order.code} 的下單沒有 shares 也沒有 amount"
    shares = shares_for_amount(price, order.amount, PARAMS.fee_rate, PARAMS.fee_discount, PARAMS.fee_min)
    return Order(code=order.code, side=order.side, shares=shares)


def _replay(
    exercise: Exercise, market: MarketData, start_month: str
) -> tuple[list[Snapshot], dict[int, TradePreview]]:
    """依 scripted_student 逐回合試算、下單、結束回合；回傳每回合 Snapshot 與有下單回合的試算。"""
    script = {step.round: step for step in exercise.scripted_student}
    state = new_account("script", exercise, market, PARAMS, start_month=start_month)
    navs = [1.0]
    snapshots: list[Snapshot] = []
    previews: dict[int, TradePreview] = {}
    for round_no in range(1, exercise.rounds + 1):
        assert state.current_round == round_no and state.month == round_month(state, round_no)
        step = script.get(round_no)
        if step is not None and step.orders:
            orders = [_to_order(o, market.price(o.code, state.month)) for o in step.orders]
            assert all(o.shares > 0 for o in orders)
            preview = preview_orders(state, orders, exercise, market, PARAMS)
            assert preview.ok, f"{exercise.id}（{start_month}）第 {round_no} 回合試算失敗：{preview.reason}"
            result = apply_orders(state, orders, exercise, market, PARAMS)
            assert result.ok, f"{exercise.id}（{start_month}）第 {round_no} 回合下單失敗：{result.reason}"
            previews[round_no] = preview
            state = result.account
        snapshot, state = close_round(state, exercise, market, PARAMS, navs)
        navs.append(snapshot.nav)
        snapshots.append(snapshot)
    assert state.status == "finished"
    return snapshots, previews


def _resolve(target: str, round_no: int, snapshots: list[Snapshot], previews: dict[int, TradePreview]) -> float:
    """依 target 路徑從重播結果取出標準答案（本測試只用來確認路徑取得到數字）。"""
    match = _TARGET.match(target)
    assert match, f"target 寫法不合法：{target}"
    snapshot = snapshots[round_no - 1]
    if target == "preview.fee_total":
        return previews[round_no].fee_total
    if match["weight_code"]:
        return snapshot.weights[match["weight_code"]]
    if match["field"]:
        return getattr(snapshot, match["field"])
    trades = snapshots[int(match["trade_round"]) - 1].trades
    return sum(t.shares for t in trades if t.code == match["trade_code"])


def _closes(market: MarketData, code: str, start: str, rounds: int) -> list[float]:
    """回傳某標的從 start 起連續 rounds 個月的收盤價。"""
    return [market.price(code, month_add(start, i)) for i in range(rounds)]


def test_demo_history_passes_validation() -> None:
    """模擬行情通過匯入驗證（含跳動檢查）、只用證交所上市標的，且來源都註明是模擬資料。"""
    instruments, prices, dividends, splits = read_history_csv(DEMO_DIR)
    assert validate_history(instruments, prices, dividends, splits) == []
    assert {p.source for p in prices} == {DEMO_SOURCE}
    assert all("模擬" in i.name for i in instruments if i.code != CASH_CODE)
    assert {i.market for i in instruments} <= {"TWSE", "NONE"}


def test_exercises_load_and_validate() -> None:
    """兩個練習都能讀取並通過驗證（含以行情檢查每個起始月份），list_exercises() 與 load_exercise() 讀得到。"""
    market = _market()
    assert [e.id for e in _exercises()] == EXPECTED_IDS
    assert [e.id for e in list_exercises()] == EXPECTED_IDS
    for exercise in _exercises():
        assert validate_exercise(exercise, market) == []
    assert load_exercise("ex01").title == "定期定額與單筆投入"


def test_leaking_text_is_rejected(tmp_path: Path) -> None:
    """intro 出現真實代號或年份時載入失敗並列出問題。"""
    text = (EXERCISE_DIR / "ex01_dca_vs_lump.yaml").read_text(encoding="utf-8")
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace("你有 60,000 元", "2020 年你有 60,000 元買 ETF_A"), encoding="utf-8")
    with pytest.raises(ExerciseError) as info:
        read_exercise(bad)
    assert len(info.value.problems) == 2


@pytest.mark.parametrize("exercise", _exercises(), ids=lambda e: e.id)
def test_exercise_fields_consistent(exercise: Exercise) -> None:
    """盲測、12 回合、3 個起始月份；事件與腳本回合在範圍內；number 題都有 unit 與 target。"""
    assert exercise.blind and exercise.rounds == 12 and len(start_month_options(exercise)) == 3
    assert exercise.learning_goals and exercise.intro.strip() and exercise.events
    assert CASH_CODE in exercise.instruments
    assert exercise.benchmark is None or exercise.benchmark in exercise.instruments
    assert all(1 <= e.round <= exercise.rounds for e in exercise.events)
    rounds = [step.round for step in exercise.scripted_student]
    assert rounds == sorted(set(rounds)) and all(1 <= r <= exercise.rounds for r in rounds)
    for step in exercise.scripted_student:
        for ask in step.asks:
            if ask.kind == "number":
                assert ask.unit is not None and ask.target is not None
            if ask.kind == "sign":
                assert ask.target is not None
            if ask.kind in ("fraud", "advice"):
                assert ask.target is None


@pytest.mark.parametrize("exercise", _exercises(), ids=lambda e: e.id)
def test_target_paths_valid(exercise: Exercise) -> None:
    """target 的寫法合法：代號在練習清單中、引用的回合不晚於提問回合、preview 只用在有下單的回合。"""
    for step in exercise.scripted_student:
        for ask in step.asks:
            if ask.target is None:
                continue
            match = _TARGET.match(ask.target)
            assert match, f"{exercise.id} target 寫法不合法：{ask.target}"
            if ask.target.startswith("preview."):
                assert step.orders
            if match["weight_code"]:
                assert match["weight_code"] in exercise.instruments
            if match["field"]:
                assert match["field"] in _SNAPSHOT_NUMBERS, ask.target
            if match["trade_code"]:
                assert match["trade_code"] in exercise.instruments
                assert int(match["trade_round"]) <= step.round


@pytest.mark.parametrize("exercise", _exercises(), ids=lambda e: e.id)
def test_scripted_student_replays(exercise: Exercise) -> None:
    """每個起始月份都重播：全部下單可執行、每回合都走得到、每個 target 都取得到數字、事件出現在對應回合。"""
    market = _market()
    for start in start_month_options(exercise):
        snapshots, previews = _replay(exercise, market, start)
        assert [s.month for s in snapshots] == [month_add(start, i) for i in range(exercise.rounds)]
        for step in exercise.scripted_student:
            for ask in step.asks:
                if ask.target is not None:
                    assert isinstance(_resolve(ask.target, step.round, snapshots, previews), int | float)
        for event in exercise.events:
            assert event in snapshots[event.round - 1].events


def test_ex01_start_options_shapes() -> None:
    """ex01 的三個起始月份依序是先跌後漲、持續上漲、盤整（以標的收盤價判斷）。"""
    exercise, market = load_exercise("ex01"), _market()
    fall_rise, rising, sideways = (_closes(market, "ETF_A", s, 12) for s in start_month_options(exercise))
    assert min(fall_rise) < fall_rise[0] * 0.85 and fall_rise[-1] > fall_rise[0]
    assert rising[-1] > rising[0] * 1.15 and max_drawdown(rising) == 0
    assert abs(sideways[-1] / sideways[0] - 1) < 0.05 and max(sideways) / min(sideways) < 1.1


def test_ex01_numbers() -> None:
    """ex01 第一個選項：第 1 回合用 60,000 元單筆買進，手續費與成交股數與成本公式一致。"""
    exercise, market = load_exercise("ex01"), _market()
    start = start_month_options(exercise)[0]
    snapshots, previews = _replay(exercise, market, start)
    price = market.price("ETF_A", start)
    shares = snapshots[0].trades[0].shares
    assert shares == shares_for_amount(price, 60_000, PARAMS.fee_rate, PARAMS.fee_discount, PARAMS.fee_min)
    assert previews[1].fee_total == int(shares * price * PARAMS.fee_rate)
    assert snapshots[0].cash == 60_000 - round(shares * price) - previews[1].fee_total


def test_ex02_drawdown_every_option() -> None:
    """ex02 每個起始月份：兩個標的的價格跌幅都至少 20%、最深在第 10 回合；腳本學生的投資組合跌幅也至少 20%。"""
    exercise, market = load_exercise("ex02"), _market()
    for start in start_month_options(exercise):
        for code in ("ETF_A", "STK_A"):
            closes = _closes(market, code, start, 12)
            assert max_drawdown(closes) <= -0.20, (start, code)
            assert closes.index(min(closes)) == 9, (start, code)
        snapshots, _ = _replay(exercise, market, start)
        assert snapshots[-1].max_drawdown <= -0.20, start
        assert [e.type for e in snapshots[8].events] == ["news"]
        assert [e.type for e in snapshots[10].events] == ["fraud_message"]
