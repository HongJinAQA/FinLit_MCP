"""平行人生的重跑（docs/spec/architecture_daily.md 第 17.4、17.8 節；暫存資料庫，不呼叫 LLM）。

模組共用一位跑完 365 天的使用者：過程中有一般選項、自己寫的選項、指定付款帳戶、交易日依金額買進、賣出、
休市日預約（成交、取消、沒有成交）、存提、還款、改分配、改三餐與改付款帳戶。
"""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from shared import db
from shared.config import PROJECT_ROOT, load_config
from shared.life import daily_env, days, replay
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import FREE_OPTION, ChoiceInput, DayAction, DayContext, DayInput, DayLog, DayState
from shared.life.models import OrderInput
from shared.plan import service as plan_service
from tests.fakes import use_temp_config
from tests.plan_helpers import ready_for_life


class Year:
    """跑完一年的使用者與重跑需要的資料。"""

    def __init__(self, pid: str) -> None:
        """從資料庫讀出。"""
        self.pid = pid
        self.ctx, self.day0, self.logs, self.end = daily.replay_inputs(pid)
        self.rows = db.list_life_days(pid)


def _choice_for(day: int, pending: days.PendingChoice, count: int) -> ChoiceInput:
    """輪流選不同的選項；偶爾自己寫、偶爾從目標儲蓄付款。"""
    options = [o["id"] for o in pending.options if o["id"] != FREE_OPTION]
    if count % 9 == 4:
        return ChoiceInput(option_id=FREE_OPTION, free_text="自己的做法", free_kind="expense", free_amount=120)
    pay_from = "goal" if count % 7 == 3 else None
    return ChoiceInput(option_id=options[day % len(options)], pay_from=pay_from)


def _actions(pid: str, ctx: DayContext, view: daily.TodayView, done: set[str]) -> list[tuple[str, DayAction]]:
    """這一天要做的調整（每種只做一次，依天數與是否交易日決定）。"""
    day, trading, code = view.state.day, view.log.trading, ctx.market.codes()[0]
    plan: list[tuple[str, DayAction]] = []

    def once(name: str, cond: bool, action: DayAction) -> None:
        if cond and name not in done:
            plan.append((name, action))

    shares = daily.shares_for_amount(pid, code, "buy", 3000)
    once("buy_amount", trading and day >= 3 and shares > 0,
         DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=max(shares, 1)), order_amount=3000))
    once("reserve_fill", not trading and day >= 10, DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=1)))
    once("reserve_cancel", not trading and day >= 20,
         DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=2)))
    once("cancel", not trading and day >= 20 and "reserve_cancel" in done, DayAction(kind="cancel_orders"))
    once("reserve_fail", not trading and day >= 30,
         DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=1_000_000)))
    once("save", day >= 40, DayAction(kind="save", amount=1000))
    once("withdraw", day >= 45, DayAction(kind="withdraw", amount=500))
    debts = view.state.life.debts
    once("repay", day >= 50 and bool(debts), DayAction(kind="repay", amount=100, debt_name=debts[0].name if debts else None))
    once("allocation", day >= 55, DayAction(kind="set_allocation", allocation=ctx.plan.allocation))
    breakfast = [o.id for o in ctx.env.meals["breakfast"].options]
    other = next((b for b in breakfast if b != view.log.meals.get("breakfast")), breakfast[0])
    once("meals", day >= 60, DayAction(kind="set_meals", meals={"breakfast": other}))
    once("pay_goal", day >= 65, DayAction(kind="set_pay_from", pay_from="goal"))
    once("pay_cash", day >= 70, DayAction(kind="set_pay_from", pay_from="cash"))
    once("sell", trading and day >= 100, DayAction(kind="trade", order=OrderInput(code=code, side="sell", shares=1)))
    return plan


def _play_year(pid: str) -> set[str]:
    """跑完 365 天並結束；回傳成功做過的調整名稱。"""
    ctx = daily.context(pid)
    done: set[str] = set()
    count = 0
    while True:
        view = daily.today(pid)
        if view.state.pending is not None:
            if count % 4 == 1 and view.cash > 500:     # D-113：有待選擇的事件時先調整，再選擇
                daily.act(pid, view.state.day, view.version, DayAction(kind="save", amount=200))
                view = daily.today(pid)
            daily.choose(pid, view.state.day, view.version, _choice_for(view.state.day, view.state.pending, count))
            count += 1
            continue
        if view.log is not None and view.state.day not in {int(n.split("@")[1]) for n in done if "@" in n}:
            for name, action in _actions(pid, ctx, view, done):
                try:
                    daily.act(pid, view.state.day, daily.today(pid).version, action)
                    done.add(name)
                except life.LifeError:
                    pass
            done.add(f"day@{view.state.day}")
        if daily.next_day(pid, view.state.day, f"d-{view.state.day}") is None:
            break
    return {n for n in done if "@" not in n}


@pytest.fixture(scope="module")
def year(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Year]:
    """跑完一年的使用者（模組共用）。"""
    with pytest.MonkeyPatch.context() as mp:
        use_temp_config(mp, tmp_path_factory.mktemp("replay"))
        load_config.cache_clear()
        plan_service.clear_cache()
        mp.setattr(daily, "ENGINE_VERSION", 1)      # 舊規則的重跑；版本 2 見 tests/test_life_v2_service.py
        pid = ready_for_life("plan_xiaochen")
        daily.start_daily(pid, "0050")
        done = _play_year(pid)
        assert life.finished(pid)
        assert {"buy_amount", "reserve_fill", "cancel", "reserve_fail", "save", "withdraw", "allocation", "meals",
                "pay_goal", "pay_cash", "sell"} <= done
        yield Year(pid)
        load_config.cache_clear()


def _event_days(year: Year) -> list[DayLog]:
    """有選擇事件、而且有其他非自填選項的日子。"""
    return [log for log in year.logs if log.event is not None and log.event.option_id != FREE_OPTION]


def _pending_on(year: Year, route: replay.Route, day: int) -> days.PendingChoice:
    """第 day 天開始時的選擇事件。"""
    pending = replay._pending_on(year.ctx, year.day0, route, day)
    assert pending is not None
    return pending


# ---------------------------------------------------------------- 決定性


def test_replaying_original_inputs_matches_every_stored_day(year: Year) -> None:
    """照原本的 inputs 重跑：每一天的 DayState 與 DayLog 都和存檔完全一致。"""
    route = replay.replay(year.ctx, year.day0, year.logs)
    assert len(route.states) == len(year.rows) - 1 == year.ctx.days
    for row, state, log in zip(year.rows[1:], route.states, route.logs, strict=True):
        assert log.model_dump() == row["log"], f"第 {row['day']} 天的紀錄不同"
        assert state.model_dump() == row["state"], f"第 {row['day']} 天的狀態不同"
    assert route.notes.skipped == [] and route.notes.defaults_used == [] and route.notes.legacy_days == 0


def test_logs_record_inputs_in_order(year: Year) -> None:
    """新版引擎的每一天都標示 inputs_recorded；依金額下單存下金額；自己寫與付款帳戶完整保存。"""
    assert all(log.inputs_recorded for log in year.logs)
    actions = [i.action for log in year.logs for i in log.inputs if i.kind == "action"]
    assert any(a.kind == "trade" and a.order_amount == 3000 for a in actions if a)
    choices = [i.choice for log in year.logs for i in log.inputs if i.kind == "choice"]
    assert any(c and c.option_id == FREE_OPTION and c.free_amount == 120 for c in choices)
    assert any(c and c.pay_from == "goal" for c in choices)


def test_counterfactual_is_repeatable(year: Year) -> None:
    """同一個平行人生問兩次，結果完全相同。"""
    log = _event_days(year)[0]
    route = replay.replay(year.ctx, year.day0, year.logs)
    other = next(o["id"] for o in _pending_on(year, route, log.day).options
                 if o["id"] not in (FREE_OPTION, log.event.option_id))
    first = daily.counterfactual(year.pid, log.day, other)
    second = daily.counterfactual(year.pid, log.day, other)
    assert first.model_dump() == second.model_dump()
    assert first.exact and first.legacy_days == 0


# ---------------------------------------------------------------- 分歧


def _choice(log: days.DayLog) -> ChoiceInput | None:
    """這一天記錄的選擇（沒有時為 None）。"""
    return next((i.choice for i in log.inputs if i.kind == "choice"), None)


def test_divergence_rules(year: Year) -> None:
    """第 N 天之前完全相同；之後同一事件沿用原選擇，不同事件用預設選項；diverged_days 正確。"""
    original = replay.replay(year.ctx, year.day0, year.logs)
    log = _event_days(year)[len(_event_days(year)) // 4]
    n = log.day
    other = next(o["id"] for o in _pending_on(year, original, n).options if o["id"] not in (FREE_OPTION, log.event.option_id))
    alt = replay.replay(year.ctx, year.day0, year.logs, (n, other))
    for i in range(n - 1):
        assert alt.states[i].model_dump() == original.states[i].model_dump()
    assert alt.logs[n - 1].event.option_id == other
    by_day = {log.day: log for log in year.logs}
    defaults = {d.day: d for d in alt.notes.defaults_used}
    diverged: list[int] = []
    for alt_log in alt.logs[n:]:
        orig = by_day[alt_log.day]
        same = (orig.event is not None and alt_log.event is not None
                and (orig.event.source, orig.event.id) == (alt_log.event.source, alt_log.event.id))
        if alt_log.event is not None and same:
            # 選擇之前可能有下單或調整（D-113），所以比對 kind 為 choice 的那一筆，不是 inputs[0]
            assert _choice(alt_log) == _choice(orig)
            assert alt_log.day not in defaults
        elif alt_log.event is not None:
            assert alt_log.day in defaults
            event = alt_log.event
            assert defaults[alt_log.day].option_id == event.option_id == replay.default_option(
                year.ctx, days.PendingChoice(source=event.source, id=event.id, title=event.title, text="", options=[]))
        if not same and (alt_log.event is not None or orig.event is not None):
            diverged.append(alt_log.day)
    assert sorted(set(alt.notes.diverged_days)) == diverged
    result = daily.counterfactual(year.pid, n, other)
    assert result.diverged_days == diverged
    assert result.new_option["id"] == other and result.original_option["id"] == log.event.option_id
    assert result.diff["net_worth"] == result.alternative.net_worth - result.original.net_worth
    assert len(result.original.curve) == len(result.alternative.curve) == year.ctx.days
    assert result.original.curve[: n - 1] == result.alternative.curve[: n - 1]


def _cash_after(year: Year, route: replay.Route, day: int, option_id: str) -> int:
    """第 day 天選 option_id 之後的現金。"""
    before = year.day0 if day == 1 else route.states[day - 2]
    opened = days.open_day(before, year.ctx)
    state, _ = days.resolve_choice(opened.state, opened.log, ChoiceInput(option_id=option_id), year.ctx)
    return state.life.cash


def _split_days(year: Year, route: replay.Route, trading: bool) -> Iterator[tuple[int, str, str, int, int]]:
    """依序產生（天, 多現金的選項, 少現金的選項, 兩者選完後的現金）：是否交易日依 trading，兩個選項的現金差距大於 1,000 元。

    使用者的 profile_id 每次不同，事件也不同，所以測試要找出符合條件的日子，而不是固定某一天。
    """
    for log in route.logs:
        if log.event is None or log.trading != trading or log.day >= year.ctx.days - 5:
            continue
        pending = _pending_on(year, route, log.day)
        if pending.source not in ("random", "fixed"):
            continue
        cash = {o["id"]: _cash_after(year, route, log.day, o["id"]) for o in pending.options if o["id"] != FREE_OPTION}
        rich, poor = max(cash, key=cash.get), min(cash, key=cash.get)
        if cash[rich] - cash[poor] > 1000 and cash[poor] > 0:
            yield log.day, rich, poor, cash[rich], cash[poor]


def _with_inputs(logs: list[DayLog], day: int, choice: str, extra: list[DayAction]) -> list[DayLog]:
    """改寫第 day 天的輸入：選 choice，之後做 extra 的調整（其他天不變）。"""
    out = [log.model_copy(deep=True) for log in logs]
    log = out[day - 1]
    log.inputs = [DayInput(kind="choice", choice=ChoiceInput(option_id=choice))] + [
        DayInput(kind="action", action=a) for a in extra]
    return out


def _cheapest(year: Year, day: int) -> str:
    """當天收盤最便宜的標的。"""
    return min(year.ctx.market.codes(), key=lambda c: year.ctx.market.close(c, day))


def test_failed_trade_is_skipped(year: Year) -> None:
    """原本選多現金的選項後花光現金買進；改選少現金的選項時現金不足，這筆買進被跳過並回報。"""
    base = replay.replay(year.ctx, year.day0, year.logs)
    day, rich, poor, cash, _ = next(_split_days(year, base, trading=True))
    code = _cheapest(year, day)
    shares = days.shares_for_budget(code, cash, day, year.ctx)
    buy = DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=shares))
    original = replay.replay(year.ctx, year.day0, _with_inputs(year.logs, day, rich, [buy]))
    assert not [s for s in original.notes.skipped if s.day == day]
    alt = replay.replay(year.ctx, year.day0, original.logs, (day, poor))
    skipped = [s for s in alt.notes.skipped if s.day == day]
    assert skipped and skipped[0].kind == "trade" and "股" in skipped[0].text and skipped[0].reason


def test_failed_reservation_is_reported_as_order(year: Year) -> None:
    """休市日的預約單：原本的路線成交，改選之後現金不足沒有成交，記為 kind = "order"。"""
    base = replay.replay(year.ctx, year.day0, year.logs)
    for day, rich, poor, cash, poor_cash in _split_days(year, base, trading=False):
        code = _cheapest(year, day)
        shares = days.shares_for_budget(code, (cash + poor_cash) // 2, day, year.ctx)
        reserve = DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=shares))
        original = replay.replay(year.ctx, year.day0, _with_inputs(year.logs, day, rich, [reserve]))
        fill = next(log for log in original.logs if log.day > day and log.trading)
        if any(a.kind == "order_failed" for a in fill.actions):
            continue                     # 原本的路線也沒成交（例如中間扣了帳單），換一天
        alt = replay.replay(year.ctx, year.day0, original.logs, (day, poor))
        alt_fill = alt.logs[fill.day - 1]
        if not any(a.kind == "order_failed" for a in alt_fill.actions):
            continue                     # 改選之後仍然成交（例如中間發薪），換一天
        orders = [s for s in alt.notes.skipped if s.kind == "order" and s.day == fill.day]
        assert orders and code_alias(year, code) in orders[0].text
        return
    raise AssertionError("找不到原本成交、改選後沒有成交的預約單")


def code_alias(year: Year, code: str) -> str:
    """標的的代稱。"""
    return year.ctx.market.alias(code)


# ---------------------------------------------------------------- 舊紀錄


def test_legacy_logs_replay_choices_only(year: Year) -> None:
    """沒有 inputs 的舊紀錄：只重跑事件選擇，legacy_days > 0、exact 為 False。"""
    legacy = [log.model_copy(update={"inputs": [], "inputs_recorded": False}) for log in year.logs]
    route = replay.replay(year.ctx, year.day0, legacy)
    assert route.notes.legacy_days > 0
    log = _event_days(year)[0]
    other = next(o["id"] for o in _pending_on(year, route, log.day).options if o["id"] not in (FREE_OPTION, log.event.option_id))
    result = replay.counterfactual(year.ctx, year.day0, legacy, year.end, log.day, other)
    assert result.legacy_days > 0 and not result.exact


def test_new_logs_are_never_legacy(year: Year) -> None:
    """新版引擎的預約單成交日、預約失敗日、沒有任何操作的日子都不算舊紀錄（D-106）。"""
    filled = [log for log in year.logs if any(a.kind == "trade" and a.text.startswith("預約單成交") for a in log.actions)]
    failed = [log for log in year.logs if any(a.kind == "order_failed" for a in log.actions)]
    quiet = [log for log in year.logs if not log.inputs and not log.actions and log.event is None]
    assert filled and failed and quiet
    assert not any(replay.is_legacy(log) for log in filled + failed + quiet)
    assert replay.replay(year.ctx, year.day0, year.logs).notes.legacy_days == 0


# ---------------------------------------------------------------- 驗證、預設、效能


def test_invalid_requests_raise(year: Year) -> None:
    """沒有事件的日子、原本的選項、自己寫、不存在的選項、超出天數都不合法。"""
    quiet = next(log for log in year.logs if log.event is None)
    log = _event_days(year)[0]
    for day, option in [(quiet.day, "x"), (log.day, log.event.option_id), (log.day, FREE_OPTION), (log.day, "nope"),
                        (0, "x"), (year.ctx.days + 1, "x")]:
        with pytest.raises(replay.ReplayError):
            replay.counterfactual(year.ctx, year.day0, year.logs, year.end, day, option)


def test_service_requires_finished_year(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """還沒過完一年時，服務拒絕平行人生。"""
    use_temp_config(monkeypatch, tmp_path)
    load_config.cache_clear()
    plan_service.clear_cache()
    try:
        pid = ready_for_life("plan_xiaochen")
        daily.start_daily(pid, "0050")
        daily.next_day(pid, 0, "d0")
        with pytest.raises(life.LifeError, match="還沒過完一年"):
            daily.counterfactual(pid, 1, "x")
    finally:
        load_config.cache_clear()


def test_every_event_and_card_has_valid_default() -> None:
    """每個有選項的事件、每張決策卡都有 default，而且是自己的選項；缺少時載入失敗。"""
    env = daily._env()
    for event in [*env.random_events, *[e for e in env.fixed_events if e.options]]:
        assert event.default in {o.id for o in event.options}, event.id
    from shared.life import cards

    for card in cards.load_deck().cards:
        if card.kind == "decision":
            assert card.default in {o.id for o in card.options}, card.id
    raw = yaml.safe_load((PROJECT_ROOT / "exercises/life/daily_env.yaml").read_text(encoding="utf-8"))
    del raw["random_events"][0]["default"]
    with pytest.raises(ValueError, match="default"):
        daily_env.DailyEnv(**raw)


def test_two_routes_within_two_seconds(year: Year) -> None:
    """重跑兩條路線（原本＋如果當初）在 2 秒內。"""
    log = _event_days(year)[0]
    route = replay.replay(year.ctx, year.day0, year.logs)
    other = next(o["id"] for o in _pending_on(year, route, log.day).options if o["id"] not in (FREE_OPTION, log.event.option_id))
    t0 = time.perf_counter()
    replay.counterfactual(year.ctx, year.day0, year.logs, year.end, log.day, other)
    assert time.perf_counter() - t0 < 2.0


def test_state_type_is_day_state(year: Year) -> None:
    """存檔的最後狀態是月結後的 DayState（和 daily_service.finish 相同）。"""
    assert isinstance(year.end, DayState)
    assert replay.replay(year.ctx, year.day0, year.logs).states[-1].life == year.end.life
