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
    for pid in ("plan_xiaochen", "plan_amei", "plan_zhiming"):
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
    assert state.pending.options[-1] == {"id": days.FREE_OPTION, "label": days.FREE_LABEL}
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
    """調整：休市不能下單、存錢與領錢、額外還款、改三餐並保留習慣、改分配下個發薪日生效。"""
    ctx, profile = _ctx(mk, env, plan=LifePlan(allocation=Allocation(debt_extra=6000, emergency=2000)))
    state, logs, _ = _play(ctx, profile, 1, chooser=_last_real)
    log = logs[-1]
    with pytest.raises(days.DayError, match="休市"):
        days.apply_action(state, log, days.DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=1)), ctx)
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
