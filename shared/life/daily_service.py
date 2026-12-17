"""每日人生的服務（docs/spec/architecture_daily.md 第 9 節）：開始、前進、選擇、調整、快轉、流水帳與年終。

讀寫一律透過 shared/db.py；計算一律透過 shared/life/days.py。畫面與 MCP Server 只呼叫這裡與 shared/life/service.py。
所有寫入都帶 expected_day（或 version），兩個分頁同時操作時後到的會收到 VersionConflict。
"""

import re

from pydantic import BaseModel, Field

from shared import db
from shared.db import VersionConflict
from shared.life import daily_env, days, meetings, replay
from shared.life import review as life_review
from shared.life import service as life
from shared.life.daily_env import Budget, DailyEnv, Person
from shared.life.days import ChoiceInput, DayAction, DayContext, DayLog, DayState
from shared.life.models import LifePlan, LifeState, MeetingInput, OrderInput, QuarterData, TradeResult
from shared.plan import calc, flow
from shared.plan import service as plan_service
from shared.plan.client import ClientInfo, client_for
from shared.plan.models import PlanProfile

__all__ = ["VersionConflict", "DailySetup", "start_daily", "today", "next_day", "choose", "act", "meet",
           "quarter_view", "fast_forward", "feed", "is_daily"]

DAILY_MODE = "daily"
ENGINE_VERSION = 2               # 新的模擬用的規則版本（docs/spec/architecture_client.md 第 4.1 節）
TREND_DAYS = 30
HIDDEN_AMOUNT = "（金額見畫面）"
_AMOUNT = re.compile(r"[+-]?\d[\d,]*\s*元")
_AMOUNT_NOTE = re.compile(r"（[^（）]*\d[\d,]*\s*元[^（）]*）")
CF_LIST_MAX = 10
CLIENT_FREE_ERROR = "替客戶規劃時，只能從選項中選一個建議"
CLIENT_ACT_ERROR = "客戶的帳戶由客戶自己操作；計畫只能在季度會議調整"


class DailySetup(BaseModel):
    """開始頁選的生活條件（第 16.6 節）。

    self 模式沒有選的欄位用預設值；練習角色沒有選（None）的欄位沿用 people.yaml，職業一律沿用角色。
    """

    city: str | None = None
    commute: str | None = None
    occupation: str | None = None
    festival_bonus: int | None = Field(default=None, ge=0, le=1_000_000)


class SetupPreview(BaseModel):
    """開始頁的預覽：角色細節、預算拆分、預設三餐與每月花費。"""

    person: Person
    budget: Budget
    habits: dict[str, str]
    meals_month: int
    other_day: int


class MarketRow(BaseModel):
    """今天的一檔標的（只用代稱）。"""

    code: str
    alias: str
    kind_label: str
    close: float
    change: float
    trend: list[float]
    shares: int = 0
    value: int = 0
    cost: int = 0                     # 持股的買進成本（含手續費，Y6）
    profit: int = 0                   # 目前報酬：市值 − 成本（未扣賣出的手續費與證交稅）
    profit_rate: float | None = None  # 目前報酬率：profit / cost；沒有持股時為 None


class LifeSummary(BaseModel):
    """隨時可以看的總結（docs/spec/architecture_daily.md 第 18.3 節）：到今天為止的資產、收支、投資與暫定燈號。"""

    day: int
    days: int
    date_label: str
    months_closed: int
    start_net_worth: int
    net_worth: int
    cash: int
    goal: int
    market_value: int
    debt_total: int
    high_interest_left: int
    income_total: int
    spending_total: int
    emergency_months: float | None
    emergency_target: float
    invest_cost: int
    invest_profit: int
    invest_rate: float | None
    dividends: int
    holdings: list[MarketRow]
    indicators: list[life_review.Indicator]
    reference_grade: str | None
    total_points: float | None = None      # 規則版本 2 的暫定合計
    max_points: float | None = None
    behaviors: list[tuple[int, str]]
    choices: int
    free_choices: int
    top_events: list[dict]


class TodayView(BaseModel):
    """畫面資料：最新一天的帳面、紀錄與行情。"""

    state: DayState
    log: DayLog | None
    version: int
    days: int
    finished: bool
    cash: int
    goal: int
    market_value: int
    debt_total: int
    net_worth: int
    emergency_months: float | None
    market: list[MarketRow]
    person: Person
    engine_version: int = 1
    client: bool = False              # 客戶模式（DayContext.client 不是 None，architecture_client.md 第 12 節）


def _env(version: int = 1, name: str = "你") -> DailyEnv:
    """某個規則版本的生活環境；版本 2 的事件文字用 name 稱呼客戶。城市、三餐等兩個版本相同。"""
    return daily_env.load_env_v2(life.v2_files().events_file, name) if version >= 2 else daily_env.load_env()


def _settings():  # noqa: ANN202 — LifeSettings
    """config.yaml 的 life 區塊。"""
    from shared.config import load_config

    return load_config().life


def is_daily(profile_id: str) -> bool:
    """這次模擬是不是每日人生（舊的每月模擬沒有 mode，D-76）。"""
    run = db.get_life_run(profile_id)
    return run is not None and run["plan"].get("mode") == DAILY_MODE


def legacy_unfinished(profile_id: str) -> bool:
    """是不是還沒完成的舊版每月模擬。"""
    return life.started(profile_id) and not is_daily(profile_id) and not life.finished(profile_id)


def person_from_setup(profile: PlanProfile, setup: DailySetup, env: DailyEnv) -> Person:
    """self 模式的角色細節：職業類型、城市、通勤、三節獎金；用餐人數 = 1 + 0.5 × 扶養人數。"""
    occupation = next((o for o in env.occupations if o.id == setup.occupation), env.occupations[0])
    city = setup.city or "new_taipei"
    env.city(city)
    return Person(occupation=occupation.label, overtime=occupation.overtime, city=city,
                  renter=any("租" in e.name for e in profile.expenses), employed=occupation.id != "freelance",
                  commute=setup.commute or "mrt", payday=env.schedule.default_payday,
                  festival_bonus=setup.festival_bonus or 0, eaters=daily_env.default_eaters(profile))


def preview_setup(profile_id: str, setup: DailySetup | None = None) -> SetupPreview:
    """開始頁：依檔案與選擇算出預算拆分與預設三餐。

    客戶的生活條件是客戶資料的一部分，固定用角色的值，忽略 setup（architecture_client.md 第 20 節）；setup 只給 self 模式。
    """
    env = _env()
    profile = plan_service.require_profile(profile_id)
    persona = daily_env.person_for(profile)
    person = persona if persona else person_from_setup(profile, setup or DailySetup(), env)
    budget = daily_env.split_budget(profile, env, person)
    habits = daily_env.calibrate_meals(env, person, budget.food)
    return SetupPreview(person=person, budget=budget, habits=habits,
                        meals_month=daily_env.meals_cost(env, habits, person) * 30, other_day=daily_env.daily_other(budget))


def start_daily(profile_id: str, dca_code: str | None = None, setup: DailySetup | None = None) -> LifePlan:
    """規劃書完成後開始每日人生：鎖定計畫 v1、角色細節與三餐習慣，寫入第 0 天；重複呼叫回傳既有的計畫。

    客戶模式一律用客戶資料的 dca_code（忽略參數）；self 模式用 dca_code 參數。
    """
    existing = db.get_life_run(profile_id)
    if existing is not None:
        return LifePlan(**existing["plan"])
    _, state = flow.load_state(profile_id)
    if flow.LIFE_STEP - 1 not in state.completed:
        raise life.LifeError("請先選定一個方案，並完成第 5 步的規劃書")
    allocation = flow.chosen_allocation(profile_id)
    if allocation is None:
        raise life.LifeError("請先在第 4 步選定一個方案")
    profile = plan_service.require_profile(profile_id)
    client = client_for(profile)
    if client is not None:
        dca_code = client.dca_code          # 客戶的標的寫在客戶資料，規劃師只決定每月投入多少（第 12.2 節）
    if dca_code is not None and dca_code not in life._market(ENGINE_VERSION).codes():
        raise life.LifeError("定期定額的標的不存在")
    preview = preview_setup(profile_id, setup)
    withdrawal = flow.chosen_withdrawal(profile_id)
    plan = LifePlan(allocation=allocation, dca_code=dca_code, emergency_target_months=flow.target_months(state),
                    **({"withdrawal": withdrawal} if withdrawal else {}))
    stored = plan.model_dump() | {"profile": profile.model_dump(), "mode": DAILY_MODE,
                                  "person": preview.person.model_dump(), "habits": preview.habits}
    if ENGINE_VERSION >= 2:
        # 客戶的要求和檔案一樣存快照：之後修改角色檔不會影響進行中的模擬與重跑
        stored |= {"engine_version": ENGINE_VERSION, "client": client.model_dump() if client else None,
                   "values": list(profile.values) if client is None else []}   # self 的「我在意的事」快照（D-203）
    ctx = _context_for(profile_id, stored)
    day0 = days.start(profile, ctx, preview.habits)
    db.create_life_run(profile_id, stored, day0.life.model_dump())
    db.insert_life_day(profile_id, 0, f"start-{profile_id}", day0.model_dump(), {})
    return plan


def _context_for(profile_id: str, stored: dict) -> DayContext:
    """由 life_runs 的 plan_json 建立每日引擎的環境。"""
    profile = PlanProfile(**stored["profile"])
    version = life.version_of(stored)
    env = _env(version, life.name_for(profile))
    person = Person(**stored["person"])
    settings = _settings()
    client = stored.get("client")
    return DayContext(engine=life._context(profile, version), env=env, person=person, version=version, profile=profile,
                      client=ClientInfo(**client) if client else None, values=stored.get("values", []),
                      budget=daily_env.split_budget(profile, env, person), plan=LifePlan(**stored),
                      profile_id=profile_id, deck=life._deck(version, life.name_for(profile)),
                      salary=profile.incomes[0].monthly if profile.incomes else 0,
                      event_rate=settings.daily_event_rate)


def context(profile_id: str) -> DayContext:
    """已開始的每日人生的引擎環境；還沒開始或不是每日人生時丟出 LifeError。"""
    run = db.get_life_run(profile_id)
    if run is None or run["plan"].get("mode") != DAILY_MODE:
        raise life.LifeError("還沒開始每日人生")
    return _context_for(profile_id, run["plan"])


def _latest(profile_id: str) -> tuple[DayState, DayLog | None, int]:
    """最新一天的（狀態, 紀錄, version）。"""
    row = db.latest_life_day(profile_id)
    if row is None:
        raise life.LifeError("還沒開始每日人生")
    return DayState(**row["state"]), (DayLog(**row["log"]) if row["log"] else None), row["version"]


def _emergency(state: DayState, ctx: DayContext) -> float | None:
    """目前的預備金月數。"""
    outflow = days.monthly_outflow(state, ctx)
    return calc.ratio(state.life.cash / outflow) if outflow > 0 else None


def today(profile_id: str) -> TodayView:
    """畫面資料：最新一天的帳面、紀錄、行情（今日收盤、漲跌與近 30 個交易日）。"""
    ctx = context(profile_id)
    state, log, version = _latest(profile_id)
    day = max(state.day, 1)
    rows = []
    for code in ctx.market.codes():
        close = ctx.market.close(code, day)
        shares = state.life.shares(code)
        value = calc.money(shares * close)
        cost = sum(h.cost_total for h in state.life.holdings if h.code == code) if shares else 0
        rows.append(MarketRow(code=code, alias=ctx.market.alias(code), kind_label=ctx.market.kind_label(code),
                              close=close, change=ctx.market.day_change(code, state.day) if state.day else 0.0,
                              trend=ctx.market.recent_closes(code, day, TREND_DAYS), shares=shares,
                              value=value, cost=cost, profit=value - cost if shares else 0,
                              profit_rate=calc.ratio((value - cost) / cost) if shares and cost else None))
    market_value = sum(r.value for r in rows)
    lf = state.life
    if client_mode(ctx) and state.pending is not None:
        state.pending.options = client_options(state.pending)     # 只是畫面資料，不寫回
    return TodayView(state=state, log=log, version=version, days=ctx.days, finished=life.finished(profile_id),
                     cash=lf.cash, goal=lf.goal, market_value=market_value, debt_total=lf.debt_total,
                     net_worth=lf.cash + lf.goal + lf.other_assets + market_value - lf.debt_total,
                     emergency_months=_emergency(state, ctx), market=rows, person=ctx.person, engine_version=ctx.version,
                     client=client_mode(ctx))


def client_mode(ctx: DayContext) -> bool:
    """這次模擬是不是客戶模式（有客戶資料的快照，規則版本 2）：規劃師不能自己寫做法、不能操作客戶的帳戶（第 12 節）。"""
    return ctx.client is not None


def client_options(pending: days.PendingChoice) -> list[dict]:
    """客戶模式的待選事件選項：事件本身的選項，不含「其他（自己寫）」（architecture_client.md 第 12.1 節）。"""
    return [o for o in pending.options if o["id"] != days.FREE_OPTION]


def next_day(profile_id: str, expected_day: int, idem_key: str) -> DayLog | None:
    """前進到第 expected_day + 1 天（冪等）；第 365 天之後改為完成年終（回傳 None）。"""
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    if state.day != expected_day:
        existing = db.list_life_days(profile_id, expected_day + 1, expected_day + 1)
        if existing and existing[0]["idem_key"] == idem_key:
            return DayLog(**existing[0]["log"])
        raise VersionConflict(f"畫面已過時：目前是第 {state.day} 天")
    if state.pending is not None:
        raise life.LifeError("請先完成今天的選擇")
    if state.meeting is not None:
        raise life.LifeError("請先完成季度會議")
    if state.day >= ctx.days:
        finish(profile_id)
        return None
    try:
        result = days.open_day(state, ctx)
    except days.DayError as exc:
        raise life.LifeError(str(exc)) from exc
    month = None
    if result.month_log is not None:
        assert result.month_state is not None
        month = (result.month_log.month, result.month_card, result.month_state.model_dump(),
                 result.month_log.model_dump())
    row, _ = db.insert_life_day(profile_id, result.state.day, idem_key, result.state.model_dump(),
                                result.log.model_dump(), month)
    return DayLog(**row["log"])


def finish(profile_id: str) -> None:
    """第 365 天之後：月結最後一個月、產生年終盤點並把模擬財務人生標為完成（重複呼叫沒有作用）。"""
    if life.finished(profile_id):
        return
    ctx = context(profile_id)
    state, log, version = _latest(profile_id)
    if state.day < ctx.days or state.pending is not None or state.meeting is not None:
        raise life.LifeError("還沒過完全部的天數")
    closed, month_log, card = days.close_month(state, ctx)
    db.insert_life_month(profile_id, month_log.month, f"finish-{profile_id}", {"daily": True}, card,
                         closed.life.model_dump(), month_log.model_dump())
    assert log is not None
    db.update_life_day(profile_id, state.day, version, closed.model_dump(), log.model_dump())
    life._finish(profile_id)


def _update(profile_id: str, day: int, version: int, state: DayState, log: DayLog) -> DayLog:
    """寫回當天。"""
    return DayLog(**db.update_life_day(profile_id, day, version, state.model_dump(), log.model_dump())["log"])


def _current(profile_id: str, day: int, version: int) -> tuple[DayContext, DayState, DayLog]:
    """取得當天並檢查天數與 version。"""
    ctx = context(profile_id)
    state, log, current = _latest(profile_id)
    if state.day != day or current != version or log is None:
        raise VersionConflict("畫面已過時，請重新整理")
    return ctx, state, log


def choose(profile_id: str, day: int, version: int, choice: ChoiceInput) -> DayLog:
    """回答今天的選擇事件。

    客戶模式（ctx.client 不是 None）不能自己寫（FREE_OPTION 丟出 LifeError），付款帳戶一律用預設（pay_from 設為 None）；
    限制放在這裡、不放在引擎，改版前的存檔重跑時照原樣套用（D-198）。
    """
    ctx, state, log = _current(profile_id, day, version)
    if client_mode(ctx):
        if choice.option_id == days.FREE_OPTION:
            raise life.LifeError(CLIENT_FREE_ERROR)
        choice = choice.model_copy(update={"pay_from": None})
    try:
        state, log = days.resolve_choice(state, log, choice, ctx)
    except days.DayError as exc:
        raise life.LifeError(str(exc)) from exc
    return _update(profile_id, day, version, state, log)


def act(profile_id: str, day: int, version: int, action: DayAction) -> DayLog:
    """暫停時的調整（買賣、存錢與領錢、還款、分配、三餐）；有待選擇的事件時也可以（D-113，記在選擇之前）。

    客戶模式沒有「暫停並調整」，全部的 kind 都丟出 LifeError（architecture_client.md 第 12.2、12.3 節）。
    """
    ctx, state, log = _current(profile_id, day, version)
    if client_mode(ctx):
        raise life.LifeError(CLIENT_ACT_ERROR)
    try:
        state, log = days.apply_action(state, log, action, ctx)
    except days.DayError as exc:
        raise life.LifeError(str(exc)) from exc
    return _update(profile_id, day, version, state, log)


def meet(profile_id: str, day: int, version: int, data: MeetingInput) -> DayLog:
    """完成今天的季度會議（docs/spec/architecture_client.md 第 4.5 節）：維持或調整計畫，並寫下理由。

    理由長度不符、分配和目前相同或超過目前每月結餘時丟出 LifeError；畫面過時丟出 VersionConflict。
    """
    ctx, state, log = _current(profile_id, day, version)
    try:
        state, log = meetings.resolve_meeting(state, log, data, ctx)
    except days.DayError as exc:
        raise life.LifeError(str(exc)) from exc
    return _update(profile_id, day, version, state, log)


def meeting_due(profile_id: str) -> bool:
    """是否已經有到期的季度會議（待完成或已完成）；版本 1 與還沒開始時為 False。"""
    if not is_daily(profile_id):
        return False
    state, _, _ = _latest(profile_id)
    return state.meeting is not None or bool(state.meetings)


def meeting_limit(profile_id: str) -> int:
    """季度會議調整時，每月分配合計的上限（目前每月結餘，最少為 0）。"""
    state, _, _ = _latest(profile_id)
    return max(0, days.current_surplus(state, context(profile_id)))


def quarter_view(profile_id: str, quarter: int | None = None, raw: bool = False) -> dict:
    """季度會議的當季摘要（docs/spec/architecture_client.md 第 2.5 節）；省略 quarter 時為最近一次到期的會議。

    沒有 R 權限時不含金額（要求文字中的金額也換掉）；玩家寫的理由與投資漲跌都不放進結果。
    還沒到會議、舊規則的模擬或沒有這一季時丟出 LifeError。
    """
    if not is_daily(profile_id) or not meeting_due(profile_id):
        raise life.LifeError("還沒到季度會議")
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    done = {m.quarter: m for m in state.meetings}
    n = quarter if quarter is not None else (state.meeting or max(done))
    record = done.get(n)
    if record is None and n != state.meeting:
        raise life.LifeError(f"沒有第 {n} 次季度會議的資料")
    data: QuarterData = record.data if record is not None else meetings.quarter_data(state, ctx, n)
    total = data.allocation.total()
    view: dict = {
        "quarter": data.quarter, "month": data.month, "status": "done" if record is not None else "pending",
        "emergency_months_start": data.emergency_months_start, "emergency_months_now": data.emergency_months_now,
        "emergency_target_months": data.emergency_target_months, "savings_rate_avg": data.savings_rate_avg,
        "high_interest": data.high_interest,
        "requirements": [{**r, "text": _hide(r["text"], raw)} for r in data.requirements], "goals": data.goals,
        "flags": [{"key": k, "label": meetings.FLAG_LABELS[k]} for k in data.flags],
        "allocation_share": {k: calc.ratio(v / total) for k, v in data.allocation.model_dump().items() if v},
        "auto_events": {"count": data.auto_count, "top": data.auto_top},
        "previous": [{"quarter": m.quarter, "decision": m.decision, "prepaid": m.prepaid > 0}
                     for m in state.meetings if m.quarter < n],
    }
    if record is not None:
        view["decision"] = record.decision
    if raw:
        view |= {"cash": data.cash, "goal": data.goal, "debt_total": data.debt_total,
                 "allocation": data.allocation.model_dump()}
    return view


def quarter_brief(profile_id: str, view: dict) -> dict:
    """會議摘要員的 brief view（architecture_client.md 第 13.1 節）：在 quarter_view 的結果上加客戶名稱（self 沒有），
    previous 每項改為 {quarter, decision, flags: [落差文字], prepaid}。不含玩家寫的理由；不會加入金額。"""
    state, _, _ = _latest(profile_id)
    ctx = context(profile_id)
    data = dict(view)
    # 摘要與範本同為一位小數，保留引擎原值供評分。
    for key in ("emergency_months_start", "emergency_months_now"):
        if data.get(key) is not None:
            data[key] = round(data[key], 1)
    if ctx.client is not None and ctx.profile is not None:
        data["client"] = ctx.profile.display_name          # 程式資料，不是玩家輸入
    data["previous"] = [{"quarter": m.quarter, "decision": m.decision,
                         "flags": [meetings.FLAG_LABELS[f] for f in m.flags],
                         "prepaid": int(getattr(m, "prepaid", 0) or 0) > 0}        # K10 的提前還款；沒有欄位時為 False
                        for m in state.meetings if m.quarter < view["quarter"]]
    return data


def current_dca(profile_id: str) -> str | None:
    """目前的定期定額標的（真實代號；畫面顯示時要換成代稱）；沒有設定時為 None。"""
    state, _, _ = _latest(profile_id)
    return days.dca_code(state, context(profile_id))


def set_dca(profile_id: str, day: int, version: int, code: str | None) -> None:
    """模擬中設定定期定額標的（決策 D-142）。

    第 0 天（還沒過第 1 天）直接改第 0 天的狀態，平行人生重跑時從這個狀態開始；
    之後的日子記成當天的調整（set_dca），重跑時照順序套用。客戶模式一律丟出 LifeError（第 12.3 節）。
    """
    if day > 0:
        act(profile_id, day, version, DayAction(kind="set_dca", dca_code=code))
        return
    ctx = context(profile_id)
    if client_mode(ctx):
        raise life.LifeError(CLIENT_ACT_ERROR)
    state, _, current = _latest(profile_id)
    if state.day != 0 or current != version:
        raise VersionConflict("畫面已過時，請重新整理")
    try:
        days.set_dca(state, code, ctx)
    except days.DayError as exc:
        raise life.LifeError(str(exc)) from exc
    db.update_life_day(profile_id, 0, version, state.model_dump(), {})


def fast_forward(profile_id: str, expected_day: int, idem_key: str, max_days: int | None = None) -> int:
    """連續前進，直到出現選擇事件或季度會議、過完全部天數或前進 max_days 天；回傳前進的天數。"""
    ctx = context(profile_id)
    # 版本 2 的題目間隔可能超過一個月；每季的會議本來就會停下來，不另外設上限
    limit = max_days if max_days is not None else (ctx.days if ctx.version >= 2 else _settings().fast_forward_max_days)
    moved = 0
    day = expected_day
    while moved < limit:
        log = next_day(profile_id, day, f"{idem_key}:{moved}")
        if log is None:
            break
        moved += 1
        day += 1
        state, _, _ = _latest(profile_id)
        if state.pending is not None or state.meeting is not None or state.day >= ctx.days:
            break
    return moved


def advance(profile_id: str, expected_day: int, idem_key: str, skip_quiet: bool | None = None) -> int:
    """自動前進的一步（D-94）：前進一天；skip_quiet 時連續帶過平淡的日子，停在有事的日子、
    出現選擇事件或季度會議、過完全部天數或帶過 quiet_max_days 天；回傳前進的天數。"""
    settings = _settings()
    skip = settings.skip_quiet_days if skip_quiet is None else skip_quiet
    limit = settings.quiet_max_days if skip else 1
    ctx = context(profile_id)
    moved = 0
    day = expected_day
    while moved < limit:
        log = next_day(profile_id, day, f"{idem_key}:{moved}")
        if log is None:
            break
        moved += 1
        day += 1
        state, _, _ = _latest(profile_id)
        if state.day >= ctx.days or days.is_notable(log, state, ctx):
            break
    return moved


def feed(profile_id: str, n: int | None = None) -> list[DayLog]:
    """最近 n 天的紀錄（新的在前）。"""
    count = n if n is not None else _settings().feed_days
    state, _, _ = _latest(profile_id)
    rows = db.list_life_days(profile_id, max(1, state.day - count + 1), state.day)
    return [DayLog(**r["log"]) for r in reversed(rows) if r["log"]]


def price_history(profile_id: str, code: str, n: int | None = None) -> list[tuple[int, float]]:
    """走勢圖：今天以前（含）最近 n 個交易日的（距今第幾個交易日, 收盤），含第 1 天以前的前導行情（Y4）。"""
    count = n if n is not None else _settings().chart_days
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    return ctx.market.price_history(code, max(state.day, 1), count)


def max_shares(profile_id: str, code: str) -> int:
    """目前現金（含手續費）最多可以買幾股（以今天或最近交易日的收盤試算）。"""
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    return days.shares_for_budget(code, max(state.life.cash, 0), max(state.day, 1), ctx)


def shares_for_amount(profile_id: str, code: str, side: str, amount: int) -> int:
    """依金額下單（D-97）：買進為 amount 元（含手續費）最多可以買的股數；
    賣出為拿到至少 amount 元（扣手續費與證交稅）需要賣的股數，不超過持股。以今天或最近交易日的收盤換算。"""
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    day = max(state.day, 1)
    if side == "buy":
        return days.shares_for_budget(code, max(amount, 0), day, ctx)
    return days.shares_to_raise(code, amount, state.life.shares(code), day, ctx)


def quote(profile_id: str, order: OrderInput) -> TradeResult:
    """下單試算（今天的收盤價，不改變帳面）。"""
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    return days.quote_day(order.code, order.side, order.shares, max(state.day, 1), ctx)


def current_life(profile_id: str) -> LifeState | None:
    """每日人生目前的帳面；不是每日人生時為 None。"""
    row = db.latest_life_day(profile_id)
    return None if row is None else LifeState(**row["state"]["life"])


def _hide(text: str, raw: bool) -> str:
    """沒有 R 權限時把「n 元」換成「（金額見畫面）」。"""
    return text if raw else _AMOUNT.sub(HIDDEN_AMOUNT, text)


def day_view(profile_id: str, day: int | None, raw: bool) -> dict:
    """工具用的某一天（docs/spec/architecture_daily.md 第 11 節 get_life_day）：只用代稱與「第 m 個月第 d 天」。

    沒有 R 權限時不含金額；自己寫的做法只顯示「自行填寫」與類型（D-74）；待選擇的事件列選項文字，
    另以 after_options 列出各選項執行後的預備金月數（有 R 時加上現金與目標儲蓄；見 _after_options）。
    """
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    n = state.day if day is None else day
    if not 1 <= n <= state.day:
        raise life.LifeError(f"沒有第 {n} 天的資料")
    row = db.list_life_days(profile_id, n, n)[0]
    log = DayLog(**row["log"])
    day_state = DayState(**row["state"])
    env = ctx.env
    data: dict = {
        "day": n, "days": ctx.days, "date": log.date_label, "trading_day": log.trading, "holiday": log.holiday,
        "summary": _hide(log.headline, raw), "lines": [_hide(line.text, raw) for line in log.lines],
        "meals": {env.meals[s].label: env.meals[s].get(i).label for s, i in log.meals.items()},
        "market_moves": log.market_moves, "actions": [a.kind for a in log.actions],
        "emergency_months": _emergency(day_state, ctx),
        "emergency_target_months": days.target_months(ctx),
        "high_interest_cleared": day_state.life.high_interest_left == 0,
    }
    if log.event is not None:
        e = log.event
        data["event"] = {"title": e.title, "choice": "自行填寫" if e.free_text is not None else _hide(e.option_label, raw),
                         "free_kind": e.free_kind}
    if n == state.day and day_state.pending is not None:
        p = day_state.pending
        shown = client_options(p) if client_mode(ctx) else p.options
        data["pending"] = {"title": p.title, "text": _hide(p.text, raw),
                           "options": [_hide(o["label"], raw) for o in shown]}
    if n == state.day and day_state.meeting is not None:
        data["meeting_pending"] = day_state.meeting
    if raw:
        data |= {"spending": log.spending, "income": log.income, "cash": day_state.life.cash,
                 "goal": day_state.life.goal, "debt_total": day_state.life.debt_total}
    if "pending" in data:
        after = _after_options(day_state, log, ctx, raw)
        if after:
            data["after_options"] = after
    return data


def _after_options(state: DayState, log: DayLog, ctx: DayContext, raw: bool) -> list[dict]:
    """待選事件各選項執行後的狀態，由引擎試算（architecture_client.md 第 19.2 節），讓教練引用而不必自己估算。

    不含機率結果；詐騙卡與「其他（自己寫）」不列。沒有 R 權限時只有預備金月數。
    *_change 是和作答前的差額：查核不接受用這些欄位重算的數字，所以由程式直接算好。
    """
    assert state.pending is not None
    now = _emergency(state, ctx)
    out: list[dict] = []
    for option in state.pending.options:
        after = days.preview_choice(state, log, option["id"], ctx)
        if after is None:
            continue
        months = _emergency(after, ctx)
        row: dict = {"option": _hide(option["label"], raw), "emergency_months": months,
                     "emergency_months_change": None if months is None or now is None else round(months - now, 4)}
        if raw:
            row |= {"cash": after.life.cash, "cash_change": after.life.cash - state.life.cash, "goal": after.life.goal}
        out.append(row)
    return out


def year_summary(profile_id: str) -> dict:
    """年終的「這一年」回顧：三餐、發票、選擇、自動事件的次數與最常見的事件（含自動事件）。"""
    ctx = context(profile_id)
    state, _, _ = _latest(profile_id)
    s = state.stats
    titles = ({e.id: e.title for e in ctx.env.random_events + ctx.env.fixed_events} | {"goods": "日用品補貨"}
              | {c.id: c.title for c in ctx.deck.cards})
    top = sorted((s.events | s.auto_events).items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return {"meals_cost": s.meals_cost, "meals_out": s.meals_out, "meals_total": 3 * state.day,
            "invoices": s.invoices, "invoice_wins": s.invoice_wins, "invoice_prizes": s.invoice_prizes,
            "choices": s.choices, "free_choices": s.free_choices,
            "auto_events": sum(s.auto_events.values()),
            "top_events": [{"title": titles.get(k, k), "count": v} for k, v in top]}


def _reason_grade(profile_id: str) -> dict | None:
    """第 5 步的理由評分；舊規劃沒有時為 None。"""
    return flow.load_state(profile_id)[1].reason_grade


def score(profile_id: str) -> life_review.Score:
    """到目前為止的評分：規則版本 2 為四個面向（docs/spec/architecture_client.md 第 5 節），版本 1 為五項燈號。

    只用已經月結的月份、已經開過的會議與做過的選擇；還沒有任何月份過完時丟出 LifeError。
    """
    months = life.history(profile_id)
    if not months:
        raise life.LifeError("第 1 個月還沒過完")
    ctx, day0, logs, state = replay_inputs(profile_id)
    return replay.score_route(ctx, day0.life, state, logs, months, _reason_grade(profile_id))


def summary(profile_id: str) -> LifeSummary:
    """到今天為止的總結（第 18.3 節）：資產與淨值變化、收支、投資報酬、預備金與負債、暫定燈號、行為紀錄、選擇。

    暫定燈號只用已經月結的月份計算（至少一個月）；還在進行中的這個月不計入。
    """
    view = today(profile_id)
    ctx = context(profile_id)
    rows = db.list_life_days(profile_id)
    day0 = DayState(**rows[0]["state"]).life
    logs = [DayLog(**r["log"]) for r in rows[1:] if r["log"]]
    months = life.history(profile_id)
    result = replay.score_route(ctx, day0, view.state, logs, months, _reason_grade(profile_id)) if months else None
    held = [r for r in view.market if r.shares]
    cost = sum(r.cost for r in held)
    profit = sum(r.profit for r in held)
    year = year_summary(profile_id)
    return LifeSummary(
        day=view.state.day, days=view.days, date_label=view.log.date_label if view.log else "開始前",
        months_closed=len(months), start_net_worth=life_review.balance_sheet(day0, 0).net_worth,
        net_worth=view.net_worth, cash=view.cash, goal=view.goal, market_value=view.market_value,
        debt_total=view.debt_total, high_interest_left=view.state.life.high_interest_left,
        income_total=sum(log.income for log in logs), spending_total=sum(log.spending for log in logs),
        emergency_months=view.emergency_months, emergency_target=days.target_months(ctx),
        invest_cost=cost, invest_profit=profit, invest_rate=calc.ratio(profit / cost) if cost else None,
        dividends=view.state.life.cum_dividends, holdings=held, indicators=result.indicators if result else [],
        reference_grade=result.reference_grade if result else None,
        total_points=result.total_points if result else None, max_points=result.max_points if result else None,
        behaviors=[(b.month, b.id) for m in months for b in m.behaviors],
        choices=year["choices"], free_choices=year["free_choices"], top_events=year["top_events"])


def replay_inputs(profile_id: str) -> tuple[DayContext, DayState, list[DayLog], DayState]:
    """平行人生需要的資料：（引擎環境, 第 0 天的狀態, 第 1..n 天的紀錄, 存檔的最後狀態）。"""
    ctx = context(profile_id)
    rows = db.list_life_days(profile_id)
    if not rows or rows[0]["day"] != 0:
        raise life.LifeError("還沒開始每日人生")
    return (ctx, DayState(**rows[0]["state"]), [DayLog(**r["log"]) for r in rows[1:]],
            DayState(**rows[-1]["state"]))


def counterfactual(profile_id: str, day: int, option_id: str) -> replay.Counterfactual:
    """平行人生（docs/spec/architecture_daily.md 第 17.4 節）：過完一年後，重跑「如果第 day 天改選 option_id」的一年。

    每次都從資料庫讀第 0 天與全部紀錄重跑，不快取；還沒過完一年或參數不合法時丟出 LifeError。
    """
    if not is_daily(profile_id) or not life.finished(profile_id):
        raise life.LifeError("還沒過完一年，不能比較")
    ctx, day0, logs, stored_end = replay_inputs(profile_id)
    try:
        return replay.counterfactual(ctx, day0, logs, stored_end, day, option_id, _reason_grade(profile_id))
    except replay.ReplayError as exc:
        raise life.LifeError(str(exc)) from exc


def plain_label(text: str) -> str:
    """選項文字去掉括號裡的金額（「當場簽約（每月 3,000 元）」→「當場簽約」），其餘的金額換成「（金額見畫面）」。"""
    return _hide(_AMOUNT_NOTE.sub("", text), False).strip()


def _route_view(route: replay.RouteEnd, raw: bool) -> dict:
    """一條路線的年終指標（review_input 的格式；沒有 R 時負債健康寫成文字）。"""
    review = life_review.YearEndReview.model_construct(indicators=route.indicators, behaviors=[],
                                                       reference_grade=route.reference_grade, allowed_grades=[])
    indicators = life_review.review_input(review, raw)["indicators"]
    if route.total_points is not None:
        # 版本 2 的子項說明很長，兩條路線一起放會超過答案卷的預算（D-110）；對照用的數字在 compare
        indicators = [{k: i[k] for k in ("key", "label", "value", "light")} for i in indicators]
    data: dict = {"indicators": indicators, "reference_grade": route.reference_grade}
    if route.total_points is not None:
        data["total_points"] = route.total_points
    if raw:
        data |= {"net_worth": route.net_worth, "cash": route.cash, "goal": route.goal,
                 "market_value": route.market_value, "debt_total": route.debt_total}
    return data


def _compare(cf: replay.Counterfactual, raw: bool) -> list[dict]:
    """教練直接照寫的對照（D-112）：月數與百分比已換算成畫面上的單位，差額一律是「如果當初 − 原本」。

    連線展示時模型把儲蓄率的比例（−1.0196）寫成「−1.02%」；給換算好的數字與單位，模型不必自己換算。
    規則版本 2 另有每項客戶要求符合的月數、四個面向與合計的分數；沒有 R 時要求文字中的金額換掉。
    """
    def row(item: str, unit: str, original: float | int | None, alternative: float | int | None, digits: int) -> dict:
        def conv(v: float | int | None) -> float | int | None:
            return None if v is None else round(v, digits) if digits else int(v)

        o, a = conv(original), conv(alternative)
        return {"item": item, "original": o, "alternative": a,
                "difference": None if o is None or a is None else round(a - o, digits) if digits else a - o, "unit": unit}

    def percent(v: float | None) -> float | None:
        return None if v is None else v * 100

    o, a = cf.original, cf.alternative
    rows = [row("預備金月數", "個月", o.emergency_months, a.emergency_months, 1),
            row("平均儲蓄率", "%（差額為百分點）", percent(o.savings_rate), percent(a.savings_rate), 1),
            row("偏離計畫的月數", "個月", o.deviated_months, a.deviated_months, 0)]
    rows += [row(f"符合要求「{_hide(x['text'], raw)}」的月數", "個月", x["months_met"], y["months_met"], 0)
             for x, y in zip(o.requirements, a.requirements, strict=True)]
    if o.total_points is not None:
        rows += [row(f"{x.label}的分數", "分", x.value, y.value, 1)
                 for x, y in zip(o.indicators, a.indicators, strict=True)]
        rows.append(row("合計分數", "分", o.total_points, a.total_points, 1))
    return rows


def counterfactual_view(profile_id: str, day: int, option_id: str, raw: bool) -> dict:
    """工具用的平行人生（docs/spec/architecture_daily.md 第 17.5 節）：差額放在最前面；只用代稱與「第 n 天」。

    沒有 R 權限時不含金額（選項文字去掉金額、diff 不含 high_interest_left 與 net_worth）；
    diverged_days 是 Counterfactual.diverged_days 的天數，first_diverged_day 是其中最小的一天（D-108）。
    """
    cf = counterfactual(profile_id, day, option_id)
    label = (lambda t: t) if raw else plain_label
    keep = {"emergency_months", "savings_rate", "execution_months", "net_worth_ratio", "lights_changed",
            "grade_changed", "points"} | ({"high_interest_left", "net_worth"} if raw else set())
    return {
        "day": cf.day, "date": cf.date, "event": cf.event_title,
        "original_choice": label(cf.original_option["label"]), "new_choice": label(cf.new_option["label"]),
        "compare": _compare(cf, raw),
        "diff": {k: v for k, v in cf.diff.items() if k in keep},
        "original": _route_view(cf.original, raw), "alternative": _route_view(cf.alternative, raw),
        "diverged_days": len(cf.diverged_days), "first_diverged_day": min(cf.diverged_days, default=None),
        "defaults_count": len(cf.defaults_used),
        "defaults_used": [{"day": d.day, "event": d.title, "choice": label(d.option_label)}
                          for d in cf.defaults_used[:CF_LIST_MAX]],
        "skipped_count": len(cf.skipped),
        "skipped": [{"day": k.day, "kind": k.kind, "text": _hide(k.text, raw), "reason": _hide(k.reason, raw)}
                    for k in cf.skipped[:CF_LIST_MAX]],
        "legacy_days": cf.legacy_days, "exact": cf.exact,
    }


def choice_days(profile_id: str) -> list[dict]:
    """有選擇事件的日子（平行人生的選單，第 17.7 節）：天數、日期、事件標題、原本的選項（自己寫的顯示「自行填寫」）。"""
    out = []
    for row in db.list_life_days(profile_id, 1):
        event = (row["log"] or {}).get("event")
        if event:
            log = DayLog(**row["log"])
            free = event["option_id"] == days.FREE_OPTION
            out.append({"day": row["day"], "date": log.date_label, "title": event["title"],
                        "option_id": event["option_id"], "choice": "自行填寫" if free else event["option_label"]})
    return out


def other_options(profile_id: str, day: int) -> list[dict]:
    """第 day 天的選擇事件中，原本沒選的選項（不含「其他（自己寫）」）；以前一天的存檔重新開那一天得到。"""
    rows = db.list_life_days(profile_id, day - 1, day)
    if len(rows) != 2 or not (rows[1]["log"] or {}).get("event"):
        raise life.LifeError(f"第 {day} 天沒有選擇事件")
    pending = days.open_day(DayState(**rows[0]["state"]), context(profile_id)).state.pending
    chosen = rows[1]["log"]["event"]["option_id"]
    return [o for o in (pending.options if pending else []) if o["id"] not in (days.FREE_OPTION, chosen)]
