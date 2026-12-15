"""每日人生：每日行情、生活環境、每日引擎（docs/spec/architecture_daily.md 第 4–8 節；純計算，不用資料庫）。"""

from collections.abc import Callable

import pytest

from shared.life import cards, daily_env, days, engine, market, review
from shared.life import rules as life_rules
from shared.life.market import DailyData, LifeMarket
from shared.life.models import LifePlan, OrderInput
from shared.plan.models import Allocation, ExpenseItem, PlanProfile
from shared.plan.personas import load_persona
from shared.plan.rules import load_rules as load_plan_rules
from shared.sim.models import CostParams

COSTS = CostParams(fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
                   annualize_min_months=12)
PLAN = LifePlan(allocation=Allocation(debt_extra=4000, emergency=2000, invest=2000), dca_code="0050")


@pytest.fixture(scope="module")
def mk() -> LifeMarket:
    """2022 年行情（含日資料）。"""
    return market.load_market("exercises/life/market.yaml", "data/history")


@pytest.fixture(scope="module")
def env() -> daily_env.DailyEnv:
    """台灣生活環境。"""
    return daily_env.load_env("exercises/life/daily_env.yaml")


def _ctx(mk: LifeMarket, env: daily_env.DailyEnv, persona: str = "plan_xiaochen", plan: LifePlan = PLAN,
         pid: str = "t-daily") -> tuple[days.DayContext, PlanProfile]:
    """角色的每日引擎環境。"""
    profile = load_persona(persona).to_profile(pid)
    person = daily_env.load_people("exercises/life/people.yaml")[persona]
    eng = engine.context_for(profile, mk, life_rules.load_rules("rules/life_rules_2026.yaml"),
                             load_plan_rules("rules/plan_rules_2026.yaml"), COSTS)
    ctx = days.DayContext(engine=eng, env=env, person=person, budget=daily_env.split_budget(profile, env, person),
                          plan=plan, profile_id=pid, deck=cards.load_deck("exercises/life/cards.yaml"),
                          salary=profile.incomes[0].monthly)
    return ctx, profile


def _first(pending: days.PendingChoice) -> days.ChoiceInput:
    """選第一個選項。"""
    return days.ChoiceInput(option_id=pending.options[0]["id"])


def _last_real(pending: days.PendingChoice) -> days.ChoiceInput:
    """選「其他（自己寫）」之前的最後一個選項（通常是不花錢的）。"""
    return days.ChoiceInput(option_id=pending.options[-2]["id"])


def _play(ctx: days.DayContext, profile: PlanProfile, until: int,
          chooser: Callable[[days.PendingChoice], days.ChoiceInput] = _first,
          actions: dict[int, list[days.DayAction]] | None = None):
    """跑到第 until 天；回傳（狀態, 各天紀錄, 月結紀錄）。"""
    state = days.start(profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))
    logs, months = [], []
    while state.day < until:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if result.month_log:
            months.append(result.month_log)
        if state.pending:
            state, log = days.resolve_choice(state, log, chooser(state.pending), ctx)
        for action in (actions or {}).get(state.day, []):
            state, log = days.apply_action(state, log, action, ctx)
        logs.append(log)
    return state, logs, months


# ---------------------------------------------------------------- 每日行情


def test_calendar_and_trading_days(mk: LifeMarket) -> None:
    """365 天；第 1 天是星期六（休市）；春節休市；月底判斷。"""
    assert mk.day_count() == 365 and mk.month_day(1) == (1, 1, 5) and mk.month_day(365) == (12, 31, 5)
    assert not mk.is_trading(1) and mk.is_trading(3)
    assert [d for d in range(27, 37) if not mk.is_trading(d) and mk.month_day(d)[2] < 5] == [27, 28, 31, 32, 33, 34, 35]
    assert mk.last_day_of_month(31) and not mk.last_day_of_month(30)
    assert sum(mk.is_trading(d) for d in range(1, 366)) == 246


def test_daily_closes_match_monthly(mk: LifeMarket) -> None:
    """每月最後一天的收盤等於月收盤；休市日沿用前一個交易日；第 1 天之前用起始價。"""
    month_ends = [d for d in range(1, 366) if mk.last_day_of_month(d)]
    for code in mk.codes():
        assert [mk.close(code, d) for d in month_ends] == [mk.price(code, n) for n in range(1, 13)]
        assert mk.close(code, 1) == mk.close(code, 2) == mk.price(code, 0)
    assert mk.day_change("0050", 1) == 0 and mk.day_change("0050", 3) == pytest.approx(146.4 / 145.5 - 1)
    assert [d for d in range(1, 366) if mk.ex_dividend("2330", d)] == [75, 167, 258, 349]


def test_daily_data_mismatch_is_rejected(mk: LifeMarket) -> None:
    """日資料的月底收盤和月資料不同時，載入失敗。"""
    daily = mk.daily.model_copy(deep=True)
    daily.closes["0050"][-1] += 1
    with pytest.raises(ValueError, match="不一致"):
        LifeMarket(mk.spec, mk.data, daily)
    with pytest.raises(ValueError, match="沒有日資料"):
        LifeMarket(mk.spec, mk.data, None).is_trading(3)
    assert isinstance(mk.daily, DailyData)


# ---------------------------------------------------------------- 生活環境


def test_split_budget_keeps_monthly_total(env: daily_env.DailyEnv) -> None:
    """預算拆分後合計不變；家用 60% 算餐飲；沒有日用品時從其他移出。"""
    people = daily_env.load_people("exercises/life/people.yaml")
    for pid in ("plan_xiaochen", "plan_amei", "plan_xiaoya", "plan_zhiming"):
        profile = load_persona(pid).to_profile("t")
        b = daily_env.split_budget(profile, env, people[pid])
        assert b.food + b.goods + b.fixed + b.other == sum(e.monthly for e in profile.expenses), pid
    zhiming = daily_env.split_budget(load_persona("plan_zhiming").to_profile("t"), env, people["plan_zhiming"])
    assert zhiming.food == 15000 and zhiming.fixed_items == ["育兒"]
    assert daily_env.classify("生活費", env) == "household" and daily_env.classify("餐飲", env) == "food"


def test_split_budget_without_food(env: daily_env.DailyEnv) -> None:
    """沒有餐飲項目時從其他取 35%；連其他都沒有時，三餐用預設餐費另計。"""
    profile = PlanProfile(profile_id="t", expenses=[ExpenseItem(name="房租", monthly=10000),
                                                    ExpenseItem(name="娛樂", monthly=10000)])
    b = daily_env.split_budget(profile, env)
    assert b.food == 3500 and not b.food_from_default and b.food + b.goods + b.other == 10000
    only_rent = daily_env.split_budget(PlanProfile(profile_id="t", expenses=[ExpenseItem(name="房租", monthly=9000)]), env)
    assert only_rent.food_from_default and only_rent.fixed == 9000


def test_meal_calibration_and_prices(env: daily_env.DailyEnv) -> None:
    """三餐習慣的月成本接近餐飲預算；城市係數與用餐人數；事件價格。"""
    person = daily_env.load_people("exercises/life/people.yaml")["plan_xiaochen"]
    habits = daily_env.calibrate_meals(env, person, 8000)
    assert abs(daily_env.meals_cost(env, habits, person) * 30 - 8000) <= 8000 * 0.02
    taipei = person.model_copy(update={"city": "taipei", "eaters": 2})
    assert daily_env.meal_price(env, "lunch", "bento", taipei) == 230
    gift = daily_env.EventOption(id="g", label="g", income_factor=0.17)
    assert daily_env.option_cost(env, gift, person, 36000) == 6100
    service = next(e for e in env.random_events if e.id == "vehicle_service").options[0]
    assert daily_env.option_cost(env, service, person.model_copy(update={"commute": "car"}), 36000) == 3500
    assert daily_env.overtime_income(next(e for e in env.random_events if e.id == "overtime").options[0], 36000) == 402


# ---------------------------------------------------------------- 每日引擎


def test_schedule_bills_payday_debt(mk, env) -> None:
    """1 日帳單、發薪日收入與目標儲蓄、15 日繳款（和月制引擎的計息一致）。"""
    plan = LifePlan(allocation=Allocation(debt_extra=4000, goal=1000, emergency=3000))
    ctx, profile = _ctx(mk, env, plan=plan)
    state, logs, _ = _play(ctx, profile, 15, chooser=_last_real)
    assert logs[0].lines[0].text.startswith("固定帳單") and logs[0].lines[0].amount == -13000
    assert logs[4].income == 36000 and state.life.goal == 1000
    start = engine.start_state(profile, ctx.engine.plan_rules)
    debts, interest, paid = engine._pay_debts(list(start.debts), 4000)
    assert state.acc.interest == interest and state.acc.debt_paid == paid
    assert [d.balance for d in state.life.debts] == [d.balance for d in debts]


def test_dca_waits_for_trading_day(mk, env) -> None:
    """發薪日休市時，定期定額在之後第一個交易日買進（第 2 個月 5 日是春節連假）。"""
    ctx, profile = _ctx(mk, env)
    _, logs, months = _play(ctx, profile, 40, chooser=_last_real)
    dca_days = [log.day for log in logs if any("定期定額" in line.text for line in log.lines)]
    assert dca_days == [5, 38]
    assert not mk.is_trading(36) and mk.is_trading(38)
    assert months[0].trades[0].source == "dca"


def test_full_year_is_reproducible_and_reviewable(mk, env) -> None:
    """365 天跑完：12 筆月結、同樣的種子結果相同、年終盤點可以計算。"""
    ctx, profile = _ctx(mk, env)
    first, logs, months = _play(ctx, profile, 365)
    final, last_month, _ = days.close_month(first, ctx)
    months.append(last_month)
    again, _, _ = _play(ctx, profile, 365)
    assert again.life == first.life and again.stats == first.stats
    assert [m.month for m in months] == list(range(1, 13)) and final.life.month == 12
    assert sum(log.spending for log in logs) > 0 and first.stats.choices > 50
    start = engine.start_state(profile, ctx.engine.plan_rules)
    result = review.build_review(months, start, final.life, mk, ctx.engine.rules)
    assert len(result.indicators) == 5 and result.reference_grade in result.allowed_grades
    other, _, _ = _play(_ctx(mk, env, pid="t-other")[0], profile, 60)
    assert other.stats.events != _play(ctx, profile, 60)[0].stats.events


def test_month_log_matches_daily_totals(mk, env) -> None:
    """月結的生活支出、事件支出、收入等於當月每天的加總；儲蓄率依公式。"""
    ctx, profile = _ctx(mk, env)
    _, logs, months = _play(ctx, profile, 32)
    jan = [log for log in logs if log.month == 1]
    m = months[0]
    living = sum(-line.amount for log in jan for line in log.lines if line.kind in ("meal", "bill")) - m.premium
    assert m.living == living
    assert m.income == sum(log.income for log in jan) - m.dividends
    expected = (m.income - m.living - m.premium - m.card_spending - m.interest) / m.income
    assert m.savings_rate == pytest.approx(expected, abs=1e-4)


def test_pending_choice_blocks_and_free_text(mk, env) -> None:
    """有選擇事件時不能前進；自己寫的支出與收入只影響現金；金額上限與空白文字。"""
    ctx, profile = _ctx(mk, env)
    state = days.start(profile, ctx, daily_env.calibrate_meals(env, ctx.person, ctx.budget.food))
    while state.pending is None:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
    with pytest.raises(days.DayError, match="選擇"):
        days.open_day(state, ctx)
    assert state.pending.options[-1] == {"id": days.FREE_OPTION, "label": days.FREE_LABEL, "cost": 0}
    with pytest.raises(days.DayError, match="最多"):
        days.resolve_choice(state, log, days.ChoiceInput(option_id="free", free_text="x", free_amount=999999), ctx)
    with pytest.raises(days.DayError, match="寫下"):
        days.resolve_choice(state, log, days.ChoiceInput(option_id="free", free_amount=100), ctx)
    spent, slog = days.resolve_choice(state, log, days.ChoiceInput(option_id="free", free_text="找朋友借", free_amount=300), ctx)
    assert spent.life.cash == state.life.cash - 300 and slog.event.free_text == "找朋友借" and spent.stats.free_choices == 1
    earned, _ = days.resolve_choice(state, log, days.ChoiceInput(option_id="free", free_text="接案",
                                                                 free_kind="income", free_amount=500), ctx)
    assert earned.life.cash == state.life.cash + 500 and earned.acc.income == state.acc.income + 500


def test_fraud_card_free_text(mk, env) -> None:
    """詐騙卡自己寫：有支出視為受騙，沒有支出視為識破（D-73）。"""
    ctx, profile = _ctx(mk, env)
    card, _, cday = days.month_card(ctx, 9)
    assert card.category == "fraud"
    state, logs, _ = _play(ctx, profile, cday - 1, chooser=_last_real)
    result = days.open_day(state, ctx)
    assert result.state.pending.source == "card" and result.state.pending.id == card.id
    victim, _ = days.resolve_choice(result.state, result.log, days.ChoiceInput(
        option_id="free", free_text="先匯一點試試", free_amount=5000), ctx)
    safe, _ = days.resolve_choice(result.state, result.log, days.ChoiceInput(
        option_id="free", free_text="打 165", free_kind="none"), ctx)
    assert victim.acc.fraud == "victim" and safe.acc.fraud == "avoided"


def test_actions_trade_save_repay_meals_allocation(mk, env) -> None:
    """調整：休市下單改成預約單（可以取消）、存錢與領錢、額外還款、改三餐並保留習慣、改分配下個發薪日生效。"""
    ctx, profile = _ctx(mk, env, plan=LifePlan(allocation=Allocation(debt_extra=6000, emergency=2000)))
    state, logs, _ = _play(ctx, profile, 1, chooser=_last_real)
    log = logs[-1]
    buy = days.DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=1))
    reserved, rlog = days.apply_action(state, log, buy, ctx)
    assert reserved.orders == [buy.order] and reserved.life.cash == state.life.cash and rlog.actions[-1].kind == "reserve"
    with pytest.raises(days.DayError, match="持股不足"):
        days.apply_action(state, log, days.DayAction(kind="trade", order=OrderInput(code="0050", side="sell", shares=1)), ctx)
    cancelled, _ = days.apply_action(reserved, rlog, days.DayAction(kind="cancel_orders"), ctx)
    assert cancelled.orders == []
    s, log = days.apply_action(state, log, days.DayAction(kind="save", amount=5000), ctx)
    assert s.life.goal == 5000 and s.life.cash == state.life.cash - 5000
    with pytest.raises(days.DayError, match="目標儲蓄只有"):
        days.apply_action(s, log, days.DayAction(kind="withdraw", amount=6000), ctx)
    s, log = days.apply_action(s, log, days.DayAction(kind="repay", debt_name="卡債", amount=3000), ctx)
    assert s.life.debts[0].balance == 37000 and s.acc.high_repaid
    before = s.life.cash
    s, log = days.apply_action(s, log, days.DayAction(kind="set_meals", meals={"lunch": "lunchbox", "dinner": "cook"},
                                                      keep_meals=True), ctx)
    assert s.habits["lunch"] == "lunchbox" and s.life.cash > before and log.actions[-1].kind == "set_meals"
    s, log = days.apply_action(s, log, days.DayAction(kind="set_allocation", allocation=Allocation(goal=8000)), ctx)
    s.day, s.pending = 1, None
    while s.day < 5:
        result = days.open_day(s, ctx)
        s = result.state
        if s.pending:
            s, _ = days.resolve_choice(s, result.log, _last_real(s.pending), ctx)
    assert s.acc.allocation_used == Allocation(goal=8000) and s.life.goal == 13000


def test_trade_on_trading_day_and_unprepared_once(mk, env) -> None:
    """交易日以收盤價成交；預備金不足時記錄 invest_unprepared，每月最多一次（目標 0 個月則不記）。"""
    buys = {3: [days.DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=10))],
            4: [days.DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=10))]}
    no_debt = LifePlan(allocation=Allocation(debt_extra=6000), emergency_target_months=3)
    ctx, profile = _ctx(mk, env, "plan_amei", plan=no_debt)
    state, logs, _ = _play(ctx, profile, 4, chooser=_last_real, actions=buys)
    trades = [t for t in state.acc.trades if t.source == "user"]
    assert [t.price for t in trades] == [mk.close("0050", 3), mk.close("0050", 4)]
    assert [b.id for b in state.acc.behaviors] == ["invest_unprepared"] and state.acc.behaviors[0].detail["day"] == 3
    low = LifePlan(allocation=Allocation(debt_extra=6000), emergency_target_months=0)
    ctx_low, _ = _ctx(mk, env, "plan_amei", plan=low)
    state_low, _, _ = _play(ctx_low, profile, 4, chooser=_last_real, actions=buys)
    assert state_low.acc.behaviors == []


def test_panic_sell_detected(mk, env) -> None:
    """賣出價低於成本，且標的月初至今跌超過 10%：記錄 panic_sell。"""
    code = "2609"
    sell_day = next(d for d in range(40, 366) if mk.is_trading(d) and mk.month_to_date(code, d) <= -0.10)
    buy_day = next(d for d in range(sell_day - 1, 0, -1) if mk.is_trading(d) and mk.close(code, d) > mk.close(code, sell_day))
    actions = {buy_day: [days.DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=10))],
               sell_day: [days.DayAction(kind="trade", order=OrderInput(code=code, side="sell", shares=10))]}
    ctx, profile = _ctx(mk, env, "plan_zhiming", plan=LifePlan(allocation=Allocation(emergency=8000)))
    state, _, months = _play(ctx, profile, sell_day, chooser=_last_real, actions=actions)
    found = [b for m in months for b in m.behaviors] + state.acc.behaviors
    assert any(b.id == "panic_sell" and b.detail["day"] == sell_day for b in found)


def test_invoice_festival_bonus_and_card_days(mk, env) -> None:
    """發票在單數月 25 日開獎後歸零；端午前最後一個工作日發三節獎金；卡片在指定日出現。"""
    ctx, profile = _ctx(mk, env)
    state, logs, _ = _play(ctx, profile, 160, chooser=_last_real)
    draws = [log.day for log in logs if any(line.text.startswith("統一發票開獎") for line in log.lines)]
    assert draws == [84, 145]
    assert any("三節獎金" in line.text and line.amount == 2000 for line in logs[152].lines)
    for month in (1, 3, 5):
        card, _, cday = days.month_card(ctx, month)
        log = logs[cday - 1]
        assert (log.event and log.event.id == card.id) or any(card.title in line.text for line in log.lines), month
    assert days.month_card(ctx, 1)[2] == 20 and days.month_card(ctx, 5)[2] == 120 + 25


# ---------------------------------------------------------------- Y4：試玩回饋（architecture_daily.md 第 15 節）


def _with_pending(state: days.DayState, ctx: days.DayContext, event_id: str) -> days.DayState:
    """把今天的選擇事件換成指定的隨機事件（測試選項效果用）。"""
    event = next(e for e in ctx.env.random_events if e.id == event_id)
    pending = days._pending_from_options("random", event.id, event.title, event.text, event.options, ctx)
    return state.model_copy(update={"pending": pending})


def test_option_payment_matches_pay_account(mk, env) -> None:
    """選項的 cost（K2）：所有卡片、日用品、固定與隨機事件的選項都和實際扣款一致——
    cost 為 0 時，付款帳戶選現金或目標儲蓄結果完全相同；大於 0 且沒有機率支出時，剛好從目標儲蓄付出 cost。"""
    ctx, profile = _ctx(mk, env)
    result = days.open_day(days.start(profile, ctx, daily_env.calibrate_meals(env, ctx.person, ctx.budget.food)), ctx)
    base = result.state
    base.life.cash, base.life.goal = 500_000, 300_000
    pendings = [days._pending_from_options("fixed", e.id, e.title, e.text, e.options, ctx)
                for e in ctx.env.fixed_events if e.options]
    pendings += [days._pending_from_options("random", e.id, e.title, e.text, e.options, ctx)
                 for e in ctx.env.random_events]
    pendings.append(days.PendingChoice(source="goods", id="goods", title="", text="",
                                       options=[{"id": o.id, "label": o.label} for o in ctx.env.goods.options]))
    pendings += [days.PendingChoice(source="card", id=c.id, title=c.title, text="", amount=3000,
                                    options=[{"id": o.id, "label": o.label} for o in c.options])
                 for c in ctx.deck.cards if c.kind == "decision"]
    free = paid = 0
    for pending in pendings:
        state = base.model_copy(deep=True, update={"pending": pending})
        for option_id in [o["id"] for o in pending.options if o["id"] != days.FREE_OPTION]:
            cost = days.option_payment(state, ctx, pending, option_id)
            ends = {pay: days.resolve_choice(state, result.log, days.ChoiceInput(option_id=option_id, pay_from=pay), ctx)[0]
                    for pay in ("cash", "goal")}
            paid_by_goal = ends["cash"].life.goal - ends["goal"].life.goal
            if cost == 0:
                assert ends["cash"] == ends["goal"], (pending.id, option_id)
                free += 1
                continue
            paid += 1
            chance = 0
            if pending.source in ("fixed", "random"):
                option = days._event_option(ctx, pending, option_id)
                chance = days.option_scaled(ctx.env, option, option.chance_cost, ctx.person) if option.chance else 0
            assert paid_by_goal in {cost, cost - chance}, (pending.id, option_id)
    assert free > 20 and paid > 50


def test_price_history_has_lead_in(mk: LifeMarket) -> None:
    """第 1 天就有第 1 天以前約半年的日收盤：走勢不是一條直線；序號以今天為 0、之前為負數，不含日期。"""
    for code in mk.codes():
        history = mk.price_history(code, 1, 120)
        assert len(history) >= 100 and history[-1] == (0, mk.close(code, 1))
        assert [k for k, _ in history] == list(range(-len(history) + 1, 1))
        assert len({c for _, c in history}) > 5
    assert len(mk.recent_closes("0050", 1, 30)) == 30
    assert mk.price_history("0050", 3, 120)[-1] == (0, mk.close("0050", 3))


def test_reserved_order_fills_on_next_trading_day(mk, env) -> None:
    """休市日的預約單在下一個交易日以收盤價成交；現金不足的預約單不成交並記在流水帳。"""
    ctx, profile = _ctx(mk, env, "plan_amei", plan=LifePlan(allocation=Allocation(debt_extra=6000)))
    orders = {1: [days.DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=10)),
                  days.DayAction(kind="trade", order=OrderInput(code="2330", side="buy", shares=100_000))]}
    state, logs, _ = _play(ctx, profile, 3, chooser=_last_real, actions=orders)
    assert state.orders == [] and state.life.shares("0050") == 10 and state.life.shares("2330") == 0
    texts = [line.text for line in logs[2].lines]
    assert any(t.startswith("預約單成交：買進 ETF A 10 股") for t in texts)
    assert any(t.startswith("預約單沒有成交（現金不足）") for t in texts)
    trade = next(t for t in state.acc.trades if t.code == "0050")
    assert trade.price == mk.close("0050", 3) and trade.source == "user"


def test_events_are_varied(mk, env) -> None:
    """事件至少 30 個；幾乎都有 3 個以上的選項；選項效果不只支出；買進的代稱都存在；文字沒有盲測詞。"""
    assert len(env.random_events) >= 30
    reserved = [(e.id, o.id) for e in env.random_events + env.fixed_events for o in e.options if o.id == days.FREE_OPTION]
    reserved += [("goods", o.id) for o in env.goods.options if o.id == days.FREE_OPTION]
    reserved += [(c.id, o.id) for c in cards.load_deck("exercises/life/cards.yaml").cards for o in c.options
                 if o.id == days.FREE_OPTION]
    assert not reserved, reserved                   # 「free」是「其他（自己寫）」專用的 id
    assert sum(len(e.options) >= 3 for e in env.random_events) >= len(env.random_events) - 1
    options = [o for e in env.random_events for o in e.options]
    kinds = {"cost": any(o.cost for o in options), "income": any(o.income for o in options),
             "save": any(o.save for o in options), "buy": any(o.buy for o in options),
             "chance": any(o.chance for o in options), "monthly": any(o.monthly for o in options),
             "overtime": any(o.overtime_hours for o in options)}
    assert all(kinds.values()), kinds
    for option in options:
        if option.buy:
            mk.code_of(option.buy)
    terms, _ = mk.blind_terms()
    texts = [t for e in env.random_events for t in [e.title, e.text, *e.texts]
             + [o.label for o in e.options] + [o.chance_text for o in e.options] + [o.miss_text for o in e.options]]
    assert not [t for t in texts if any(term in t for term in terms)]


def test_option_effects_income_save_buy_chance(mk, env) -> None:
    """選項效果：一次性收入、轉入目標儲蓄、以收盤價買進代稱的標的、機率結果（以種子決定，可重現）。"""
    ctx, profile = _ctx(mk, env, "plan_amei", plan=LifePlan(allocation=Allocation(debt_extra=6000)))
    state, logs, _ = _play(ctx, profile, 3, chooser=_last_real)
    log = logs[-1]
    s, out = days.resolve_choice(_with_pending(state, ctx, "weekend_gig"), log, days.ChoiceInput(option_id="full"), ctx)
    assert s.life.cash == state.life.cash + 1600 and s.acc.income == state.acc.income + 1600
    s, out = days.resolve_choice(_with_pending(state, ctx, "bank_promo"), log, days.ChoiceInput(option_id="small"), ctx)
    assert s.life.goal == state.life.goal + 3000 and s.life.cash == state.life.cash - 3000
    s, out = days.resolve_choice(_with_pending(state, ctx, "stock_tip"), log, days.ChoiceInput(option_id="follow"), ctx)
    code = mk.code_of("股票 B")
    bought = s.life.shares(code)
    assert bought == days.shares_for_budget(code, min(5000, state.life.cash), 3, ctx) > 0 and s.acc.trades[-1].price == mk.close(code, 3)
    assert out.event.option_id == "follow" and "選項" not in out.event.option_label
    first, _ = days.resolve_choice(_with_pending(state, ctx, "lottery"), log, days.ChoiceInput(option_id="scratch"), ctx)
    again, _ = days.resolve_choice(_with_pending(state, ctx, "lottery"), log, days.ChoiceInput(option_id="scratch"), ctx)
    assert first.life.cash == again.life.cash and first.life.cash in (state.life.cash - 200, state.life.cash)
    labels = [o["label"] for o in _with_pending(state, ctx, "weekend_gig").pending.options]
    assert labels[0] == "去幫忙一整天（收入 1,600 元）" and labels[-1] == days.FREE_LABEL


def test_market_events_follow_big_moves(mk, env) -> None:
    """大盤當天跌 1.5% 以上才可能出現「股市大跌」，漲 1.5% 以上才可能出現「股市大漲」；有持股才會「看一下帳戶」。"""
    ctx, profile = _ctx(mk, env)
    state = days.start(profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))
    bench = mk.spec.benchmark
    events = {e.id: e for e in env.random_events}
    trading = [d for d in range(1, 366) if mk.is_trading(d)]
    down = next(d for d in trading if mk.day_change(bench, d) <= -0.015)
    up = next(d for d in trading if mk.day_change(bench, d) >= 0.015)
    calm = next(d for d in trading if abs(mk.day_change(bench, d)) < 0.005)
    assert days._eligible(events["market_dip"], state, ctx, down) and not days._eligible(events["market_rally"], state, ctx, down)
    assert days._eligible(events["market_rally"], state, ctx, up)
    assert not days._eligible(events["market_dip"], state, ctx, calm)
    assert not days._eligible(events["check_portfolio"], state, ctx, calm)
    texts = {days.event_text(events["bubble_tea"], ctx, d) for d in range(1, 60)}
    assert texts <= {events["bubble_tea"].text, *events["bubble_tea"].texts} and len(texts) > 1
    full, _, _ = _play(ctx, profile, 365)
    assert {"market_dip", "market_rally"} & set(full.stats.events)
    assert len(full.stats.events) >= 20


# ---------------------------------------------------------------- 付款帳戶（Y5，第 16.5 節）


def test_pay_from_goal_with_cash_fallback(mk, env) -> None:
    """預設帳戶改成目標儲蓄：支出先從目標儲蓄付、不夠的部分從現金付；goal_in 同步減少；可以改回現金。"""
    ctx, profile = _ctx(mk, env)
    state, logs, _ = _play(ctx, profile, 1, chooser=_last_real)
    log = logs[-1]
    saved, slog = days.apply_action(state, log, days.DayAction(kind="save", amount=1000), ctx)
    goal_pay, glog = days.apply_action(saved, slog, days.DayAction(kind="set_pay_from", pay_from="goal"), ctx)
    assert goal_pay.pay_from == "goal" and glog.actions[-1].kind == "set_pay_from"
    before = goal_pay.model_copy(deep=True)
    days._spend(goal_pay, glog, 600, "測試支出", "event", "event")
    assert goal_pay.life.goal == before.life.goal - 600 and goal_pay.life.cash == before.life.cash
    assert goal_pay.acc.goal_in == before.acc.goal_in - 600 and "目標儲蓄支付 600 元" in glog.lines[-1].text
    days._spend(goal_pay, glog, 1000, "不夠的支出", "event", "event")
    assert goal_pay.life.goal == 0 and goal_pay.life.cash == before.life.cash - 600
    back, _ = days.apply_action(goal_pay, glog, days.DayAction(kind="set_pay_from", pay_from="cash"), ctx)
    assert back.pay_from == "cash"


def test_choice_pay_from_only_this_time(mk, env) -> None:
    """選擇事件指定這一次從目標儲蓄付：只影響這次選擇，預設帳戶不變。"""
    ctx, profile = _ctx(mk, env)
    state = days.start(profile, ctx, daily_env.calibrate_meals(env, ctx.person, ctx.budget.food))
    while state.pending is None:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
    state = state.model_copy(update={"life": state.life.model_copy(update={"goal": 5000})})
    paid, plog = days.resolve_choice(state, log, days.ChoiceInput(option_id="free", free_text="買禮物", free_amount=300,
                                                                  pay_from="goal"), ctx)
    assert paid.life.goal == 4700 and paid.life.cash == state.life.cash and plog.event.cash == 0
    assert paid.pay_from == "cash"


# ---------------------------------------------------------------- fix-life-playtest：連鎖事件、平淡日子、依金額下單（D-94–D-97）


def test_chain_events_are_scheduled_and_not_random(mk, env) -> None:
    """連鎖事件：選了有 follow 的選項會排定後續，到期那天出現；後續事件不會被隨機抽到。"""
    chains = {e.id for e in env.random_events if e.chain}
    assert len(chains) >= 8
    follows = {o.follow for e in env.random_events + env.fixed_events for o in e.options if o.follow}
    assert follows == chains                              # 每個後續都有入口
    ctx, profile = _ctx(mk, env, "plan_amei", plan=LifePlan(allocation=Allocation(debt_extra=6000)))
    state, logs, _ = _play(ctx, profile, 3, chooser=_last_real)
    s, log = days.resolve_choice(_with_pending(state, ctx, "friend_borrow"), logs[-1],
                                 days.ChoiceInput(option_id="big"), ctx)
    assert s.followups == [days.Followup(day=3 + 30, event="friend_repay", origin="friend_borrow")]
    seen = None
    while s.day < 40 and seen is None:
        result = days.open_day(s, ctx)
        s = result.state
        if s.pending is not None and s.pending.id == "friend_repay":
            seen = s.day
        elif s.pending is not None:
            s, _ = days.resolve_choice(s, result.log, _last_real(s.pending), ctx)
    assert seen is not None and seen >= 33 and s.followups == []
    fresh = days.start(profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))
    picked = {e.id for d in range(1, 366) if (e := days._random_event(fresh, ctx.model_copy(update={"event_rate": 1.0}), d))}
    assert picked and not picked & chains


def test_monthly_cancel_removes_recurring_cost(mk, env) -> None:
    """健身房年約：簽約後每月多一筆扣款，後續事件解約時取消（不會扣成負數）。"""
    ctx, profile = _ctx(mk, env, "plan_amei", plan=LifePlan(allocation=Allocation(debt_extra=6000)))
    state, logs, _ = _play(ctx, profile, 3, chooser=_last_real)
    base = state.life.living_delta
    s, log = days.resolve_choice(_with_pending(state, ctx, "gym_offer"), logs[-1],
                                 days.ChoiceInput(option_id="contract"), ctx)
    assert s.life.living_delta > base and s.followups[0].event == "gym_check"
    s2, log2 = days.resolve_choice(_with_pending(s, ctx, "gym_check"), log, days.ChoiceInput(option_id="cancel"), ctx)
    assert s2.life.living_delta == base and any("取消之後每月" in line.text for line in log2.lines)
    s3, _ = days.resolve_choice(_with_pending(state, ctx, "gym_check"), logs[-1], days.ChoiceInput(option_id="cancel"), ctx)
    assert s3.life.living_delta == base


def test_quiet_days_and_event_frequency(mk, env) -> None:
    """平淡的日子只有三餐與帳單；發薪日、事件與國定假日是有事的日子；一年的選擇事件約每週 2 次以上。"""
    ctx, profile = _ctx(mk, env)
    ctx = ctx.model_copy(update={"event_rate": 0.35})
    state, logs, _ = _play(ctx, profile, 365)
    quiet = [log for log in logs if not days.is_notable(log, state.model_copy(update={"pending": None}))]
    assert quiet and all({line.kind for line in log.lines} <= {"meal", "bill", "info", "summary"} for log in quiet)
    payday = next(log for log in logs if log.mday == ctx.person.payday)
    assert days.is_notable(payday, state)
    assert state.stats.choices >= 104
    assert 60 <= len(quiet) <= 250


def test_shares_to_raise(mk, env) -> None:
    """依金額賣出：拿到至少 amount 元需要的最少股數，不超過持股。"""
    ctx, _ = _ctx(mk, env)
    need = days.shares_to_raise("0050", 5000, 1000, 3, ctx)
    assert days.quote_day("0050", "sell", need, 3, ctx).cash_change >= 5000
    assert days.quote_day("0050", "sell", need - 1, 3, ctx).cash_change < 5000
    assert days.shares_to_raise("0050", 10_000_000, 7, 3, ctx) == 7
    assert days.shares_to_raise("0050", 0, 7, 3, ctx) == 0


def test_follow_must_point_to_chain_event(env) -> None:
    """follow 指向不存在或不是 chain 的事件時，環境檔讀取失敗。"""
    data = env.model_dump()
    data["random_events"][0]["options"][0]["follow"] = "bubble_tea"
    data["random_events"][0]["options"][0]["follow_days"] = 3
    with pytest.raises(ValueError, match="follow"):
        daily_env.DailyEnv(**data)
