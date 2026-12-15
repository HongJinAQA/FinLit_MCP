"""規則版本 2 的測試共用：純引擎（不用資料庫）跑完一年（docs/spec/architecture_client.md 第 4 節）。

simulate_year(persona, seed, strategy) 回傳每天的狀態、紀錄、12 筆月結、題數與季度會議；K6 的評分測試也會用。
"""

import random
from collections.abc import Callable
from dataclasses import dataclass

from shared.config import LifeV2Settings
from shared.life import cards, daily_env, days, engine, market, meetings, replay
from shared.life import rules as life_rules
from shared.life.days import FREE_OPTION, ChoiceInput, DayContext, DayLog, DayState
from shared.life.models import LifePlan, MeetingInput, MeetingRecord, MonthLog
from shared.life.review import Score
from shared.plan import calc
from shared.plan.client import cash_floor, client_for, requirement, reserve_amount
from shared.plan.models import Allocation, AssetItem, ExpenseItem, GoalItem, IncomeItem, PlanProfile
from shared.plan.personas import load_persona
from shared.plan.rules import load_rules as load_plan_rules
from shared.sim.models import CostParams

CLIENTS = ("plan_xiaochen", "plan_amei", "plan_xiaoya", "plan_zhiming")
SELF = "self"
STRATEGIES = ("cheapest", "expensive", "random")     # 另有 "values"（取中間花費）與 "balanced"（認真的規劃師，見 _balanced）
PLAN_RULES = "rules/plan_rules_2026.yaml"
COSTS = CostParams(fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
                   annualize_min_months=12)
Decide = Callable[[DayState, DayContext], MeetingInput]


@dataclass
class YearRun:
    """一年的結果；states 與 logs 是第 1..365 天，最後一天的 state 為月結後的狀態。"""

    ctx: DayContext
    day0: DayState
    states: list[DayState]
    logs: list[DayLog]
    months: list[MonthLog]

    @property
    def choices(self) -> int:
        """規劃師回答的題數（不含會議）。"""
        return self.states[-1].stats.choices

    @property
    def meetings(self) -> list[MeetingRecord]:
        """季度會議。"""
        return self.states[-1].meetings

    @property
    def events(self) -> list[str]:
        """規劃師回答過的事件 id（依出現順序）。"""
        return [log.event.id for log in self.logs if log.event is not None]


def self_profile(pid: str) -> PlanProfile:
    """self 模式的例子：一般上班族，有租屋與兩個目標。"""
    return PlanProfile(profile_id=pid, mode="self", incomes=[IncomeItem(name="薪資", monthly=48000)],
                       expenses=[ExpenseItem(name="房租", monthly=13000), ExpenseItem(name="餐飲", monthly=9000),
                                 ExpenseItem(name="其他", monthly=9000)],
                       assets=[AssetItem(name="活存", value=120000)], no_debt_confirmed=True,
                       goals=[GoalItem(name="旅遊", amount=30000, months=10), GoalItem(name="進修", amount=60000, months=24)])


def client_allocation(profile: PlanProfile) -> Allocation:
    """符合客戶要求的簡單計畫：先滿足投資與目標的要求，其餘放預備金；保留的錢不分配。"""
    client = client_for(profile)
    left = calc.allocatable(profile, load_plan_rules(PLAN_RULES))
    low, high = requirement(client, "slot_min"), requirement(client, "slot_max")
    goal = min(left, calc.summarize(profile, load_plan_rules(PLAN_RULES)).data["goal_monthly_need"], left // 2 + 500)
    invest = low.amount if low and low.slot == "invest" else min(500, left - goal)
    if low and low.slot == "goal":
        goal = max(goal, low.amount)
    if high and high.slot == "invest":
        invest = min(invest, high.amount)
    goal = max(0, min(goal, left - invest))
    return Allocation(goal=goal, invest=invest, emergency=left - goal - invest)


def build_context(persona: str, seed: int | str, allocation: Allocation | None = None,
                  dca_alias: str = "ETF A") -> DayContext:
    """客戶（或 self）的版本 2 引擎環境；seed 決定 profile_id，也就決定整年的安排。"""
    files = LifeV2Settings()
    pid = f"v2-{persona}-{seed}"
    profile = self_profile(pid) if persona == SELF else load_persona(persona).to_profile(pid)
    client = client_for(profile)
    name = profile.display_name if client else "你"
    mk = market.load_market(files.market_file, "data/history")
    env = daily_env.load_env_v2(files.events_file, name, "exercises/life/daily_env.yaml")
    person = (daily_env.load_people("exercises/life/people.yaml")[persona] if client
              else daily_env.Person(overtime=True))
    eng = engine.context_for(profile, mk, life_rules.load_rules(files.rules_file), load_plan_rules(PLAN_RULES), COSTS)
    plan = LifePlan(allocation=allocation or client_allocation(profile), dca_code=mk.code_of(dca_alias),
                    emergency_target_months=3)
    return DayContext(engine=eng, env=env, person=person, budget=daily_env.split_budget(profile, env, person), plan=plan,
                      profile_id=pid, deck=cards.load_deck(files.cards_file, name), salary=profile.incomes[0].monthly,
                      version=2, client=client, profile=profile)


def option_cost(ctx: DayContext, pending: days.PendingChoice, option_id: str) -> int:
    """一個選項大約要花多少錢（含一年的每月扣款、分期總額、買進與轉存），排出最便宜與最貴的選項用。"""
    if pending.source == "card":
        effect = cards.effect(ctx.deck.get(pending.id), option_id, pending.amount, False)
        return -effect.cash - effect.income + effect.living_delta * 12 + effect.order_amount + (
            effect.debt.principal if effect.debt else 0)
    events = ctx.env.fixed_events if pending.source == "fixed" else ctx.env.random_events
    option = next(o for e in events if e.id == pending.id for o in e.options if o.id == option_id)
    return (daily_env.option_cost(ctx.env, option, ctx.person, ctx.engine.income) + option.monthly * 12 + option.buy_amount
            + option.save - option.income)


def option_tags(ctx: DayContext, pending: days.PendingChoice, option_id: str) -> list[str]:
    """一個選項的標籤。"""
    return days._tags(ctx, pending, option_id)["tags"]


def _by_values(state: DayState, ctx: DayContext, pending: days.PendingChoice, ids: list[str]) -> str:
    """認真的規劃師：先守住客戶的現金底線，再依客戶在意的事，最後取花費中間的選項。"""
    cost = {i: option_cost(ctx, pending, i) for i in ids}
    left = [i for i in ids if state.life.cash - cost[i] >= cash_floor(ctx.client)] or [min(ids, key=cost.get)]
    for tag in (ctx.client.values if ctx.client else []):
        tagged = [i for i in left if tag in option_tags(ctx, pending, i)]
        if tagged:
            left = tagged
            break
    return sorted(left, key=cost.get)[(len(left) - 1) // 2]


def _balanced(state: DayState, ctx: DayContext, pending: days.PendingChoice, ids: list[str]) -> str:
    """認真的規劃師：付得起（付完仍高於客戶的現金底線）時選符合客戶在意的事的選項，否則選最便宜的。

    有幾個符合時取花費中間的一個（偶數取較低）。
    """
    cost = {i: option_cost(ctx, pending, i) for i in ids}
    for tag in (ctx.client.values if ctx.client else []):
        tagged = [i for i in ids if tag in option_tags(ctx, pending, i)
                  and (cost[i] <= 0 or state.life.cash - cost[i] >= cash_floor(ctx.client))]
        if tagged:
            return sorted(tagged, key=cost.get)[(len(tagged) - 1) // 2]
    return min(ids, key=cost.get)


def choose(state: DayState, ctx: DayContext, strategy: str, rng: random.Random) -> ChoiceInput:
    """依策略回答今天的題目（不用「其他（自己寫）」）。"""
    pending = state.pending
    assert pending is not None
    ids = [o["id"] for o in pending.options if o["id"] != FREE_OPTION]
    if strategy == "values":
        return ChoiceInput(option_id=_by_values(state, ctx, pending, ids))
    if strategy == "balanced":
        return ChoiceInput(option_id=_balanced(state, ctx, pending, ids))
    if strategy == "random":
        return ChoiceInput(option_id=rng.choice(ids))
    pick = min if strategy == "cheapest" else max
    return ChoiceInput(option_id=pick(ids, key=lambda i: option_cost(ctx, pending, i)))


def keep(_state: DayState, _ctx: DayContext) -> MeetingInput:
    """會議一律維持。"""
    return MeetingInput(decision="keep", reason="照原本的計畫進行")


SAME_REASON = "先顧客戶的要求與預備金，再看目標的進度"     # 比較策略時每次會議都用同一個理由，理由品質才公平


def adjust_when_flagged(state: DayState, ctx: DayContext) -> MeetingInput:
    """認真的規劃師：沒有落差就維持；現金有問題時少存目標、多留預備金，只有目標落後時多存目標。

    新的分配不超過目前的每月結餘，也保留每月聚會的錢；沒有東西可以調整時維持。
    """
    assert state.meeting is not None
    data = meetings.quarter_data(state, ctx, state.meeting)
    same = MeetingInput(decision="keep", reason=SAME_REASON)
    if not data.flags:
        return same
    now, limit = state.allocation, max(0, data.surplus - reserve_amount(ctx.client))
    floor = requirement(ctx.client, "min_cash")
    short = bool({"emergency_down", "revolving"} & set(data.flags)) or (floor is not None and data.cash < floor.amount)
    invest, wanted = min(now.invest, limit), requirement(ctx.client, "slot_min")
    least = wanted.amount if wanted is not None and wanted.slot == "goal" else 0
    goal = max(least, now.goal - 1000) if short else now.goal + 1000 if "goal_behind" in data.flags else now.goal
    goal = min(goal, limit - invest)
    after = Allocation(goal=goal, invest=invest, emergency=limit - invest - goal)
    return same if after == now else MeetingInput(decision="adjust", reason=SAME_REASON, allocation=after)


def keep_same(_state: DayState, _ctx: DayContext) -> MeetingInput:
    """會議一律維持，理由和 adjust_when_flagged 相同。"""
    return MeetingInput(decision="keep", reason=SAME_REASON)


def score_of(run: YearRun, reason_grade: dict | None = None) -> Score:
    """一年的評分（四個面向）。"""
    return replay.score_route(run.ctx, run.day0.life, run.states[-1], run.logs, run.months, reason_grade)


def simulate_year(persona: str, seed: int | str, strategy: str = "random", decide: Decide = keep,
                  allocation: Allocation | None = None) -> YearRun:
    """跑完一年：每一題依 strategy（cheapest、expensive、random、values、balanced）選，會議由 decide 決定。"""
    ctx = build_context(persona, seed, allocation)
    assert ctx.profile is not None
    rng = random.Random(f"{persona}:{seed}:{strategy}")
    day0 = state = days.start(ctx.profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))
    states, logs, months = [], [], []
    while state.day < ctx.days:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if result.month_log is not None:
            months.append(result.month_log)
        if state.pending is not None:
            state, log = days.resolve_choice(state, log, choose(state, ctx, strategy, rng), ctx)
        if state.meeting is not None:
            state, log = meetings.resolve_meeting(state, log, decide(state, ctx), ctx)
        states.append(state)
        logs.append(log)
    closed, last, _ = days.close_month(state, ctx)
    months.append(last)
    states[-1] = closed
    return YearRun(ctx=ctx, day0=day0, states=states, logs=logs, months=months)


# ---------------------------------------------------------------- 經過服務與資料庫


def service_step(pid: str, index: int = 0, meeting: MeetingInput | None = None) -> bool:
    """用服務走一步：先完成季度會議（預設維持），再選第 index 個選項，都沒有時快轉；過完一年時回傳 False。"""
    from shared.life import daily_service as daily
    from shared.life import service as life

    if life.finished(pid):
        return False
    view = daily.today(pid)
    state = view.state
    if state.pending is not None:
        daily.choose(pid, state.day, view.version, ChoiceInput(option_id=state.pending.options[index]["id"]))
    elif state.meeting is not None:
        daily.meet(pid, state.day, view.version, meeting or MeetingInput(decision="keep", reason="照原本的計畫進行"))
    elif state.day >= view.days:
        daily.finish(pid)
    else:
        daily.fast_forward(pid, state.day, f"ff-{state.day}")
    return True


def finish_year(pid: str, index: int = 0) -> None:
    """用服務過完一年：每題選第 index 個選項，季度會議一律維持（規則版本 1 沒有會議，也可以使用）。"""
    while service_step(pid, index):
        pass


__all__ = ["CLIENTS", "SELF", "STRATEGIES", "YearRun", "adjust_when_flagged", "build_context", "cash_floor", "finish_year", "keep", "keep_same",
           "score_of", "service_step", "simulate_year"]
