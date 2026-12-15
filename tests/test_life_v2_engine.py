"""規則版本 2 的引擎（docs/spec/architecture_client.md 第 4 節；純計算，不用資料庫）：一年的安排、自動事件、
每月聚會與季度會議。"""

import datetime as dt

import pytest

from shared.life import cards, daily_env, days, market, meetings, season
from shared.life.days import ActionRecord, ChoiceInput, DayAction, DayContext, DayError, DayState
from shared.life.models import MeetingInput
from shared.plan.client import VALUE_LABELS, cash_floor, reserve_amount
from shared.plan.models import Allocation
from tests.life_v2_helpers import CLIENTS, SELF, STRATEGIES, YearRun, build_context, keep, simulate_year

PLAYERS = (*CLIENTS, SELF)
SEEDS = range(8)


def _start(ctx: DayContext) -> DayState:
    """第 0 天。"""
    return days.start(ctx.profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))


def _event(ctx: DayContext, eid: str) -> daily_env.RandomEvent:
    """依 id 取事件。"""
    return next(e for e in ctx.env.random_events if e.id == eid)


@pytest.mark.parametrize("persona", PLAYERS)
@pytest.mark.parametrize("strategy", STRATEGIES)
def test_year_has_15_to_20_choices_and_rules_hold(monkeypatch: pytest.MonkeyPatch, persona: str, strategy: str) -> None:
    """四位客戶與 self × 8 個種子 × 3 種選法：15–20 題、會議剛好 3 次、同一事件不重複；自動事件守住客戶的現金底線、
    不替客戶推掉朋友的邀約；保留足額又有錢時每個月都有聚會。"""
    made: list[tuple] = []
    original = season.auto_option

    def spy(ctx: DayContext, event: object, cash: int) -> daily_env.EventOption:
        option = original(ctx, event, cash)
        made.append((ctx, event, cash, option))
        return option

    monkeypatch.setattr(season, "auto_option", spy)
    for seed in SEEDS:
        made.clear()
        run = simulate_year(persona, seed, strategy)
        assert 15 <= run.choices <= 20, (seed, run.choices)
        assert [m.quarter for m in run.meetings] == [1, 2, 3]
        assert len(set(run.events)) == len(run.events) == run.choices
        auto_ids = set(run.states[-1].stats.auto_events)
        assert auto_ids and not auto_ids & set(run.events)
        assert not [log for log in run.logs if log.event and log.event.source == "goods"]
        for ctx, event, cash, option in made:
            _check_auto(ctx, event, cash, option)
        _check_gatherings(run)
        assert len(run.months) == 12 and len(run.states[-1].marks) == 12


def _check_auto(ctx: DayContext, event: daily_env.RandomEvent, cash: int, option: daily_env.EventOption) -> None:
    """第 4.3 節第 1–3 點：付款後現金 ≥ min_cash 要求的金額（沒有這項要求時 ≥ 0）；沒有符合的候選時用花費最低的選項；
    有 monthly_reserve 的客戶，有同標籤而且付得起的選項時一定選它。"""
    def cost(o: daily_env.EventOption) -> int:
        return daily_env.option_cost(ctx.env, o, ctx.person, ctx.engine.income)

    candidates = [o for o in event.options if not (o.monthly or o.buy or o.chance_cost or o.follow)]
    assert option in candidates
    fits = [o for o in candidates if cash - cost(o) >= cash_floor(ctx.client)]
    if fits:
        assert cash - cost(option) >= cash_floor(ctx.client)
    else:
        assert cost(option) == min(cost(o) for o in candidates)
    if reserve_amount(ctx.client) and any("friends" in o.tags for o in fits):
        assert "friends" in option.tags, event.id


def _check_gatherings(run: YearRun) -> None:
    """每月第 3 個週六：有要求、分配有保留足額、現金夠時花掉保留的錢；否則寫明沒有留下聚會的錢。"""
    amount = reserve_amount(run.ctx.client)
    for log, state in zip(run.logs, run.states):
        third = log.weekday == 5 and 15 <= log.mday <= 21
        held = [ln for ln in log.lines if ln.text.startswith("每月聚會")]
        missed = [ln for ln in log.lines if ln.text == "這個月沒有留下聚會的錢"]
        assert len(held) + len(missed) == (1 if amount and third else 0)
        if held:
            assert held[0].amount == -amount and run.months[log.month - 1].reserve_paid == amount
        if missed:
            assert run.months[log.month - 1].reserve_paid == 0


def test_gathering_every_month_when_reserved() -> None:
    """阿美的計畫保留 2,000 元、沒有新增持續性支出、現金也夠時，12 個月都有聚會；全部分配掉就一次都沒有。"""
    def play(allocation: Allocation) -> list[int]:
        ctx = build_context("plan_amei", "gather", allocation)
        state = _start(ctx)
        state.life.cash = 300_000
        paid = []
        while state.day < ctx.days:
            result = days.open_day(state, ctx)
            state, log = result.state, result.log
            if result.month_log:
                paid.append(result.month_log.reserve_paid)
            if state.pending is not None:      # 一律自己寫、不花錢：不會新增持續性支出
                state, log = days.resolve_choice(state, log, ChoiceInput(option_id="free", free_text="先不處理",
                                                                         free_kind="none"), ctx)
            if state.meeting is not None:
                state, log = meetings.resolve_meeting(state, log, keep(state, ctx), ctx)
        return [*paid, days.close_month(state, ctx)[1].reserve_paid]

    assert play(Allocation(goal=1000)) == [2000] * 12
    assert play(Allocation(goal=2000, emergency=1000)) == [0] * 12


def test_year_plan_is_deterministic_spread_and_fits_the_client() -> None:
    """一年的安排：相同種子相同結果；16–19 題；補充題隔 7 天以上、不和卡片、節日、會議同一天，主題不和卡片與節日重複；
    會議在第 3、6、9 個月最後一天；學生沒有績效面談、自有住宅沒有房東漲租。"""
    seen: set[str] = set()
    targets = set()
    for persona in PLAYERS:
        for seed in range(40):
            ctx = build_context(persona, f"plan-{seed}")
            plan = season.year_plan(ctx)
            assert plan == season.year_plan(build_context(persona, f"plan-{seed}"))
            assert 16 <= plan.target <= 19 and plan.meetings == [90, 181, 273]
            assert len(plan.festivals) == 2 and sorted(plan.market.values()) == ["market_dip", "market_rally"]
            assert plan.target == len(plan.decision_days) + 2 + 2 + len(plan.fillers)
            fillers = sorted(plan.fillers)
            assert all(b - a >= 7 for a, b in zip(fillers, fillers[1:]))
            festivals = {e.id: e for e in ctx.env.fixed_events if e.id in plan.festivals}
            dates = {(dt.date.fromisoformat(e.date) - ctx.market.start_date).days + 1 for e in festivals.values()}
            assert not set(fillers) & (set(plan.cards) | set(plan.market) | set(plan.meetings) | dates)
            assert not set(plan.market) & (set(plan.cards) | set(plan.meetings) | dates)
            used = {ctx.deck.get(c).topic for c in plan.cards.values()} | {e.topic for e in festivals.values()}
            topics = [_event(ctx, e).topic for e in plan.fillers.values()]
            assert not used & set(topics) and len(set(plan.cards.values())) == 12
            seen |= set(plan.fillers.values())
            targets.add(plan.target)
            if persona == "plan_xiaoya":
                assert "performance_talk" not in plan.fillers.values()
            if persona == "plan_zhiming":
                assert "rent_up" not in plan.fillers.values()
    assert targets == {16, 17, 18, 19}
    major = {e.id for e in ctx.env.random_events if not e.auto and not e.chain and e.when.market is None}
    assert seen == major                                  # 每個重要事件都有機會出現


def test_content_is_blind_tagged_and_has_no_placeholder() -> None:
    """版本 2 的文字：{name} 都換掉、沒有真實代號與年份、沒有個股；標籤合法；重要事件每題至少 3 個選項（跨年沿用原本的 2 個）；
    行情只有 3 檔 ETF，代稱和版本 1 相同。"""
    old = market.load_market("exercises/life/market.yaml", "data/history")
    terms, _ = old.blind_terms()
    for persona, name in (("plan_amei", "阿美"), (SELF, "你")):
        ctx = build_context(persona, 0)
        assert [ctx.market.alias(c) for c in ctx.market.codes()] == ["ETF A", "ETF B", "ETF D"]
        assert all(ctx.market.alias(c) == old.alias(c) for c in ctx.market.codes())
        texts = []
        for event in [*ctx.env.random_events, *ctx.env.fixed_events]:
            texts += [event.title, event.text, *[t for o in event.options for t in (o.label, o.chance_text, o.miss_text)]]
            assert all(t in VALUE_LABELS for o in event.options for t in o.tags)
            if not event.auto:
                assert event.topic and len(event.options) >= (2 if event.id == "countdown" else 3) and any(o.tags for o in event.options), event.id
            assert not event.auto or season.auto_candidates(event) == event.options or event.options == [], event.id
        for card in ctx.deck.cards:
            texts += [card.title, card.text, *[o.label for o in card.options]]
            assert card.topic and (card.kind == "event" or any(o.tags for o in card.options)), card.id
        joined = "\n".join(texts)
        assert "{name}" not in joined and name in joined and "股票 " not in joined
        assert not [t for t in terms if t in joined]


def test_followup_replaces_an_upcoming_filler() -> None:
    """選了借錢：60 天後出現「借出去的錢」，取代一個還沒出現的補充題，全年題數不變；沒有補充題可以取代時多一題；
    已經 20 題時自動處理、不再問。"""
    seed = next(s for s in range(200) if any(
        eid == "friend_borrow" and d < 200 for d, eid in season.year_plan(build_context(SELF, f"f{s}")).fillers.items()))
    ctx = build_context(SELF, f"f{seed}")
    plan = season.year_plan(ctx)
    due = next(d for d, e in plan.fillers.items() if e == "friend_borrow") + 60

    def play(setup: object) -> tuple[DayState, list[str]]:
        state, events = _start(ctx), []
        while state.day < ctx.days:
            result = days.open_day(state, ctx)
            state, log = result.state, result.log
            if state.pending is not None:
                events.append(state.pending.id)
                pick = "lend" if state.pending.id == "friend_borrow" else state.pending.options[0]["id"]
                state, log = days.resolve_choice(state, log, ChoiceInput(option_id=pick), ctx)
                if pick == "lend":
                    setup(state)
            if state.meeting is not None:
                state, log = meetings.resolve_meeting(state, log, keep(state, ctx), ctx)
        return state, events

    state, events = play(lambda s: None)
    assert "friend_repay" in events and len(events) == plan.target and "friend_repay" not in state.stats.auto_events
    assert state.dropped and not set(state.dropped) & set(events) and state.extra_choices == 0
    ahead = [e for d, e in plan.fillers.items() if d > due - 60]

    def no_fillers(state: DayState, extra: int) -> None:
        state.dropped, state.extra_choices = list(ahead), extra

    state, events = play(lambda s: no_fillers(s, 0))
    assert events.count("friend_repay") == 1 and state.extra_choices >= 1
    state, events = play(lambda s: no_fillers(s, season.MAX_CHOICES - plan.target))
    assert "friend_repay" not in events and state.stats.auto_events["friend_repay"] == 1


def test_auto_option_follows_client_values_and_spending() -> None:
    """自動選項：小陳跟同事合買一份、阿美和朋友吃平價餐廳、self 取花費中間；現金不足時取花費最低。"""
    chen, amei, me = (build_context(p, 1) for p in ("plan_xiaochen", "plan_amei", SELF))
    assert season.auto_option(chen, _event(chen, "team_tea"), 60_000).id == "share"
    assert season.auto_option(amei, _event(amei, "friends_dinner"), 50_000).id == "cheap"
    assert season.auto_option(me, _event(me, "team_tea"), 50_000).id == "tea_bag"
    assert season.auto_option(chen, _event(chen, "haircut"), 30_100).id == "wait"       # 底線 30,000 元
    assert season.auto_option(amei, _event(amei, "friends_dinner"), 10).id == "decline"


# ---------------------------------------------------------------- 季度會議


def _at_meeting(persona: str = "plan_xiaochen", seed: str = "m", allocation: Allocation | None = None,
                quarter: int = 1) -> tuple[DayContext, DayState, days.DayLog]:
    """走到第 quarter 次會議當天（選擇題選最後一個選項，之前的會議維持）。"""
    ctx = build_context(persona, seed, allocation)
    state = _start(ctx)
    while True:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if state.pending is not None:
            state, log = days.resolve_choice(state, log, ChoiceInput(option_id=state.pending.options[-2]["id"]), ctx)
        if state.meeting == quarter:
            return ctx, state, log
        if state.meeting is not None:
            state, log = meetings.resolve_meeting(state, log, keep(state, ctx), ctx)


def test_meeting_blocks_next_day_and_validates_input() -> None:
    """會議沒完成不能前進；理由 4–200 字；調整必須給不同的分配、合計不超過目前每月結餘；不可行時丟出 DayError，狀態不變。"""
    ctx, state, log = _at_meeting()
    surplus = days.current_surplus(state, ctx)
    assert state.day == 90 and surplus > 0 and days.is_notable(log, state, ctx)
    with pytest.raises(DayError, match="季度會議"):
        days.open_day(state, ctx)
    bad = [MeetingInput(decision="keep", reason=" 好 "), MeetingInput(decision="keep", reason="長" * 201),
           MeetingInput(decision="adjust", reason="想要調整"),
           MeetingInput(decision="adjust", reason="想要調整", allocation=state.allocation),
           MeetingInput(decision="adjust", reason="想要調整", allocation=Allocation(goal=surplus + 1))]
    for answer in bad:
        with pytest.raises(DayError):
            meetings.resolve_meeting(state, log, answer, ctx)
    assert state.meeting == 1 and state.meetings == []
    done, done_log = meetings.resolve_meeting(state, log, MeetingInput(
        decision="adjust", reason="目標落後，多存一點", allocation=Allocation(goal=surplus)), ctx)
    assert done.meeting is None and done.allocation == done.plan_allocation == Allocation(goal=surplus)
    assert done.meetings[0].before == state.allocation and done_log.inputs[-1].kind == "meeting"
    assert isinstance(done_log.actions[-1], ActionRecord) and "目標落後" not in done_log.actions[-1].text
    with pytest.raises(DayError, match="沒有季度會議"):
        meetings.resolve_meeting(done, done_log, keep(done, ctx), ctx)


def _close_next_months(ctx: DayContext, state: DayState, until: int) -> list[bool]:
    """繼續走到第 until 天，回傳之後每個月是否偏離計畫。"""
    out = []
    while state.day < until:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if result.month_log:
            out.append(result.month_log.deviated)
        if state.pending is not None:
            state, log = days.resolve_choice(state, log, ChoiceInput(option_id="free", free_text="先不處理",
                                                                     free_kind="none"), ctx)
    return out


def test_deviation_uses_the_agreed_plan() -> None:
    """會議調整後以新計畫判斷偏離（調整當月也不算偏離）；會議外用「調整分配」仍算偏離。"""
    ctx, state, log = _at_meeting()
    new = Allocation(invest=1000)
    adjusted, _ = meetings.resolve_meeting(state, log, MeetingInput(decision="adjust", reason="先保留現金",
                                                                    allocation=new), ctx)
    assert _close_next_months(ctx, adjusted, 160) == [False, False, False]
    kept, kept_log = meetings.resolve_meeting(state, log, keep(state, ctx), ctx)
    moved, _ = days.apply_action(kept, kept_log, DayAction(kind="set_allocation", allocation=new), ctx)
    assert _close_next_months(ctx, moved, 160) == [False, True, True]


def test_meeting_flags_describe_gaps() -> None:
    """落差旗標：目標落後、要求不符、預備金下降、動用循環、高利負債沒有減少；調整增加相關用途時記為已處理。"""
    ctx, state, _ = _at_meeting("plan_xiaoya", "flag", Allocation(emergency=3000))
    data = meetings.quarter_data(state, ctx, 1)
    assert {"goal_behind", "requirement_unmet"} <= set(data.flags)
    assert data.goals == [{"name": "畢業旅行", "progress": 0.0, "expected": 0.25}]
    assert [r["months"] for r in data.requirements] == [3, 3] and data.high_interest == "none"
    after = Allocation(goal=2500, emergency=500)
    assert {"goal_behind", "requirement_unmet"} <= set(meetings.resolved_flags(data, ctx, state.allocation, after))
    assert meetings.resolved_flags(data, ctx, state.allocation, Allocation(invest=3000)) == []

    poor = state.model_copy(deep=True)
    poor.life.cash = -5000
    days._settle_negative(poor, days.DayLog(day=90, month=3, mday=31, weekday=3, trading=True), ctx)
    flags = meetings.quarter_data(poor, ctx, 1).flags
    assert {"emergency_down", "revolving", "high_interest_left"} <= set(flags)

    ctx, state, _ = _at_meeting("plan_xiaochen", "flag")
    data = meetings.quarter_data(state, ctx, 1)
    assert data.high_interest == "reduced" and "high_interest_left" not in data.flags
    assert data.surplus == 8000 - state.life.living_delta


def test_surplus_ignores_revolving_but_counts_new_costs() -> None:
    """目前每月結餘：扣掉新增的每月支出與新的分期；信用卡循環的最低還款不算持續性支出。"""
    ctx = build_context("plan_amei", "s")
    state = _start(ctx)
    assert days.current_surplus(state, ctx) == 3000
    state.life.living_delta = 500
    state.life.debts.append(days.LifeDebt(name="手機分期", balance=12000, annual_rate=0, min_payment=1000, kind="installment"))
    assert days.current_surplus(state, ctx) == 1500
    state.life.debts.append(days.LifeDebt(name="信用卡循環", balance=5000, annual_rate=0.15, min_payment=1000,
                                          kind="revolving", high_interest=True))
    assert days.current_surplus(state, ctx) == 1500


def test_notable_days_in_version_two() -> None:
    """自動前進只停在有選擇題、會議、發薪日、國定假日與大漲大跌的日子；自動事件不停。"""
    run = simulate_year("plan_amei", 3, "cheapest")
    stops = 0
    for before, log in zip([run.day0, *run.states], run.logs):
        opened = days.open_day(before, run.ctx)
        expected = (opened.state.pending is not None or opened.state.meeting is not None or log.holiday is not None
                    or log.mday == run.ctx.person.payday or bool(log.market_moves))
        assert days.is_notable(opened.log, opened.state, run.ctx) == expected
        stops += expected
    assert stops < 80 and run.states[-1].stats.auto_events


def test_cards_load_with_client_name() -> None:
    """版本 2 的卡片以客戶的稱呼帶入；版本 1 的卡片檔不受影響。"""
    deck = cards.load_deck("exercises/life/cards_2026_2.yaml", "志明")
    assert "志明" in deck.get("phone_broken").text and deck.get("hot_etf").ref_code == "00878"
    old = cards.load_deck("exercises/life/cards.yaml")
    assert old.get("hot_stock").topic == "" and old.schedule == deck.schedule
