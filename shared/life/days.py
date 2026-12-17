"""每日人生的引擎（docs/spec/architecture_daily.md 第 8 節）。

全部是純函式：相同輸入一定得到相同輸出；不呼叫 LLM、不連網、不讀寫資料庫。
金額一律為整數元。計息、交易成本與循環沿用 shared/life/engine.py；月底由每日累計產生 MonthLog（D-70）。

規則版本（docs/spec/architecture_client.md 第 4.1 節）：DayContext.version 為 1 時行為和改版前完全相同（舊存檔）；
2 為重要事件、自動事件、每月聚會與季度會議（安排見 season.py，會議見 meetings.py）。
"""

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.life import cards, engine, season
from shared.life.behaviors import BEHAVIOR_LABELS
from shared.life.cards import Card, Deck
from shared.life.daily_env import (
    MEAL_SLOTS,
    Budget,
    DailyEnv,
    EventOption,
    FixedEvent,
    Person,
    RandomEvent,
    daily_other,
    meal_price,
    option_cost,
    option_scaled,
    overtime_income,
    scaled,
)
from shared.life.engine import EngineContext
from shared.life.models import (
    BehaviorEvent,
    CardEffect,
    LifeDebt,
    LifePlan,
    LifeState,
    MeetingInput,
    MeetingRecord,
    MonthLog,
    MonthMark,
    OrderInput,
    RepaymentResult,
    TradeResult,
)
from shared.plan import calc
from shared.plan.client import ClientInfo, reserve_amount
from shared.plan.models import Allocation, PlanProfile
from shared.sim import costs

WEEKDAYS = "一二三四五六日"
LineKind = Literal["summary", "meal", "bill", "income", "event", "invest", "debt", "market", "info", "action"]
FreeKind = Literal["expense", "income", "none"]
PayFrom = Literal["cash", "goal"]
PAY_FROM_LABELS: dict[str, str] = {"cash": "現金（含預備金）", "goal": "目標儲蓄"}
FREE_OPTION = "free"
FREE_LABEL = "其他（自己寫）"
FREE_TEXT_MAX = 50


class DayError(Exception):
    """操作不合法（例如休市日下單、現金不足）；訊息可以直接顯示給使用者。"""


# ---------------------------------------------------------------- 資料結構


class DayContext(BaseModel):
    """每日引擎需要的外部資料。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    engine: EngineContext
    env: DailyEnv
    person: Person
    budget: Budget
    plan: LifePlan
    profile_id: str
    deck: Deck
    salary: int                   # 主要收入（加班費的基準）
    event_rate: float = Field(default=0.25, ge=0, le=1)
    version: int = 1                     # 規則版本；1 為舊存檔
    client: ClientInfo | None = None     # 客戶資料；self 模式為 None
    values: list[str] = []               # self 的「我在意的事」（開始時的快照，D-203）；客戶模式以 client.values 為準
    profile: PlanProfile | None = None   # 開始時的檔案快照（季度會議算目標與要求用）
    season_cache: tuple[tuple, season.YearPlan] | None = Field(default=None, exclude=True, repr=False)

    @property
    def market(self):  # noqa: ANN201 — LifeMarket
        """行情。"""
        return self.engine.market

    @property
    def days(self) -> int:
        """模擬的總天數。"""
        return self.engine.market.day_count(self.engine.rules.months)


class DayLine(BaseModel):
    """流水帳的一行；amount 為現金變化（支出為負）。"""

    text: str
    amount: int = 0
    kind: LineKind = "info"


class PendingChoice(BaseModel):
    """等待使用者選擇的事件（不含效果，畫面與工具可以直接顯示）。"""

    source: Literal["card", "fixed", "random", "goods"]
    id: str
    title: str
    text: str
    options: list[dict]           # [{"id", "label", "cost"}]，最後一項是「其他（自己寫）」；cost 見 option_payment，舊存檔沒有
    amount: int = 0               # 卡片金額（已縮放）
    category: str = ""


class EventRecord(BaseModel):
    """選擇事件的結果。free_text 只存在資料庫，不送進教練與工具（D-74）。"""

    source: str
    id: str
    title: str
    option_id: str
    option_label: str
    free_text: str | None = None
    free_kind: FreeKind | None = None
    cash: int = 0
    tags: list[str] = []          # 選到的選項的標籤（規則版本 2）
    offered_tags: list[str] = []  # 這一題全部選項出現過的標籤（規則版本 2）


class ActionRecord(BaseModel):
    """暫停時做的一個調整。"""

    kind: str
    text: str
    amount: int = 0


class ChoiceInput(BaseModel):
    """使用者對選擇事件的回答；option_id 為 FREE_OPTION 時用 free_text、free_kind、free_amount。

    pay_from 為這一次的付款帳戶（None 用 DayState.pay_from；第 16.5 節）。
    """

    option_id: str
    free_text: str = Field(default="", max_length=FREE_TEXT_MAX)
    free_kind: FreeKind = "expense"
    free_amount: int = Field(default=0, ge=0)
    pay_from: PayFrom | None = None


class DayAction(BaseModel):
    """暫停時的調整（第 8.5 節）。"""

    kind: Literal["trade", "save", "withdraw", "repay", "set_allocation", "set_meals", "cancel_orders",
                  "set_pay_from", "set_dca"]
    order: OrderInput | None = None
    amount: int = Field(default=0, ge=0)
    debt_name: str | None = None
    allocation: Allocation | None = None
    meals: dict[str, str] = {}
    keep_meals: bool = False
    pay_from: PayFrom = "cash"
    order_amount: int | None = None   # 「依金額」下單時輸入的金額（只供顯示；成交與重跑都用 order.shares，D-102）
    dca_code: str | None = None       # set_dca：之後的定期定額標的；None 代表不設定（決策 D-142）


class DayInput(BaseModel):
    """使用者在某一天的一個輸入（依發生順序）；平行人生重跑時照順序重新套用（第 17.2 節）。"""

    kind: Literal["choice", "action", "meeting"]
    choice: ChoiceInput | None = None
    action: DayAction | None = None
    meeting: MeetingInput | None = None


class DayLog(BaseModel):
    """一天的明細。"""

    day: int
    month: int
    mday: int
    weekday: int
    trading: bool
    holiday: str | None = None
    headline: str = ""
    lines: list[DayLine] = []
    spending: int = 0             # 當天支出合計（正數）
    income: int = 0
    meals: dict[str, str] = {}
    event: EventRecord | None = None
    actions: list[ActionRecord] = []
    market_moves: list[dict] = []
    inputs: list[DayInput] = []        # 使用者當天的每個輸入，依發生順序（第 17.2 節）
    inputs_recorded: bool = False      # 新版引擎產生的紀錄為 True；舊紀錄為 False（D-106）

    @property
    def date_label(self) -> str:
        """「第 m 個月第 d 天・星期 w」（盲測：不顯示年份）。"""
        return f"第 {self.month} 個月第 {self.mday} 天・星期{WEEKDAYS[self.weekday]}"


class MonthAcc(BaseModel):
    """本月累計，月底產生 MonthLog 後歸零。"""

    income: int = 0
    living: int = 0
    card_cash: int = 0
    card_spending: int = 0
    premium: int = 0
    interest: int = 0
    debt_paid: int = 0
    goal_in: int = 0
    dividends: int = 0
    trades: list[TradeResult] = []
    repayments: list[RepaymentResult] = []
    revolving_added: int = 0
    behaviors: list[BehaviorEvent] = []
    allocation_used: Allocation | None = None
    over_plan: bool = False
    fraud: Literal["avoided", "victim"] | None = None
    high_repaid: bool = False
    card: dict | None = None
    reserve_paid: int = 0                  # 每月聚會實際花掉的金額（規則版本 2）
    plan_used: Allocation | None = None    # 發薪日當時同意的計畫（規則版本 2；判斷偏離用）
    auto: dict[str, int] = {}              # 自動事件次數（規則版本 2）


class Stats(BaseModel):
    """一整年的生活統計（年終回顧用）。"""

    meals_cost: int = 0
    meals_out: int = 0
    invoices: int = 0
    invoice_prizes: int = 0
    invoice_wins: int = 0
    choices: int = 0
    free_choices: int = 0
    events: dict[str, int] = {}
    auto_events: dict[str, int] = {}       # 自動事件（不是選擇，規則版本 2）


class Followup(BaseModel):
    """排定的連鎖事件（D-96）：第 day 天（之後第一個沒有其他選擇的日子）出現事件 event。"""

    day: int = Field(ge=1)
    event: str
    origin: str = ""              # 觸發它的事件 id


class DayState(BaseModel):
    """每日的帳面與進度；day 為已處理的天數（0 為開始前）。"""

    day: int = Field(default=0, ge=0)
    life: LifeState
    acc: MonthAcc = MonthAcc()
    allocation: Allocation
    habits: dict[str, str]
    goods_next_day: int
    invoices: int = 0
    dca_pending: bool = False
    dca_extra: int = 0
    last_event: str | None = None
    pending: PendingChoice | None = None
    stats: Stats = Stats()
    orders: list[OrderInput] = []     # 休市日送出的預約單：下一個交易日以收盤價成交（Y4）
    pay_from: PayFrom = "cash"        # 付款帳戶（Y5，第 16.5 節）：cash 現金（含預備金）或 goal 目標儲蓄
    followups: list[Followup] = []    # 排定的連鎖事件（D-96）
    recurring: dict[str, int] = {}    # 事件 id → 該事件加上的每月持續性支出（取消時用，D-96）
    dca_set: bool = False             # 模擬中改過定期定額標的（決策 D-142）；False 時沿用計畫的 dca_code
    dca_code: str | None = None       # dca_set 為 True 時的定期定額標的（None 代表不設定）
    # 以下為規則版本 2（docs/spec/architecture_client.md 第 4 節）
    meeting: int | None = None        # 今天待完成的季度會議（1、2、3）
    meetings: list[MeetingRecord] = []
    plan_allocation: Allocation | None = None   # 目前同意的計畫；None 代表開始時的計畫 v1
    marks: list[MonthMark] = []       # 已月結月份的重點
    dropped: list[str] = []           # 被後續事件取代、不再出現的補充題
    extra_choices: int = 0            # 沒有補充題可以取代時，多出來的後續題數


def dca_code(state: DayState, ctx: "DayContext") -> str | None:
    """目前的定期定額標的：模擬中設定過就用設定的，否則用開始時計畫的（舊紀錄）。"""
    return state.dca_code if state.dca_set else ctx.plan.dca_code


class DayResult(BaseModel):
    """open_day 的回傳；month_log 是在這一天開始前完成的月結（沒有時為 None）。"""

    state: DayState
    log: DayLog
    month_log: MonthLog | None = None
    month_card: dict | None = None
    month_state: LifeState | None = None      # 月底的帳面（life_months 的 state）


# ---------------------------------------------------------------- 工具函式


def _rand(ctx: DayContext, day: int, salt: str) -> float:
    """以 profile_id、天數與用途為種子的亂數（0 ≤ x < 1），同一位使用者重玩結果相同。"""
    digest = hashlib.sha256(f"{ctx.profile_id}:{day}:{salt}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _money(n: int) -> str:
    """金額文字。"""
    return f"{n:,} 元"


def holiday_of(ctx: DayContext, day: int) -> str | None:
    """國定假日的名稱；平日休市但沒有列在環境檔時為「國定假日」。"""
    name = ctx.env.holidays.get(ctx.market.date_of(day).isoformat())
    if name:
        return name
    _, _, weekday = ctx.market.month_day(day)
    return "國定假日" if weekday < 5 and not ctx.market.is_trading(day) else None


def is_workday(ctx: DayContext, day: int) -> bool:
    """工作日：星期一到五且不是國定假日。"""
    return ctx.market.month_day(day)[2] < 5 and holiday_of(ctx, day) is None


def monthly_outflow(state: DayState, ctx: DayContext) -> int:
    """每月必要流出：檔案生活支出 + 持續性支出 + 保費 + 最低還款（預備金月數的分母）。"""
    life = state.life
    return ctx.engine.living + life.living_delta + state.allocation.insurance + sum(
        d.min_payment for d in life.debts if d.balance > 0)


def current_surplus(state: DayState, ctx: DayContext) -> int:
    """目前每月結餘：收入 − 生活支出 − 新增的持續性支出 − 仍有餘額負債的最低還款（含新的分期）；可能為負。

    信用卡循環是現金週轉不足的暫時狀態，不算持續性支出，所以不扣它的最低還款。"""
    return ctx.engine.income - ctx.engine.living - state.life.living_delta - sum(
        d.min_payment for d in state.life.debts if d.balance > 0 and d.kind != "revolving")


def agreed_plan(state: DayState, ctx: DayContext) -> Allocation:
    """目前同意的計畫：季度會議調整過就用調整後的，否則為開始時的計畫 v1。"""
    return state.plan_allocation or ctx.plan.allocation


def target_months(ctx: DayContext) -> float:
    """計畫的預備金目標月數（D-68）。"""
    t = ctx.plan.emergency_target_months
    return ctx.engine.plan_rules.emergency_months_min if t is None else t


def card_day(ctx: DayContext, month: int, card: Card) -> int:
    """月度卡片出現在第幾天（第 8.3 節）。"""
    first = next(d for d in range(1, ctx.days + 1) if ctx.market.month_day(d)[0] == month)
    last = max(d for d in range(first, min(first + 31, ctx.days + 1)) if ctx.market.month_day(d)[0] == month)
    if card.category == "yearend":
        return first + 19
    if card.category == "tax":
        return first + 24
    if card.category == "market":
        return max(d for d in range(first, last + 1) if ctx.market.is_trading(d))
    fixed = {e.date for e in ctx.env.fixed_events}
    choices = [d for d in range(first + 7, first + 24) if ctx.market.month_day(d)[1] != ctx.env.schedule.debt_day
               and ctx.market.date_of(d).isoformat() not in fixed]
    digest = hashlib.sha256(f"{ctx.profile_id}:card-day:{month}".encode()).digest()
    return choices[int.from_bytes(digest[:4], "big") % len(choices)]


def month_card(ctx: DayContext, month: int) -> tuple[Card, int, int]:
    """第 month 個月的卡片、縮放後的金額與出現的天數。"""
    card = cards.draw(ctx.deck, ctx.profile_id, month)
    amount = cards.scaled_amount(card, ctx.engine.income, ctx.engine.living)
    return card, amount, card_day(ctx, month, card)


def bonus_day(ctx: DayContext, festival: str) -> int | None:
    """三節獎金的發放日：節日前最後一個工作日（以交易日判斷）。"""
    import datetime as dt

    target = dt.date.fromisoformat(festival)
    day = (target - ctx.market.start_date).days + 1
    for d in range(day - 1, 0, -1):
        if ctx.market.is_trading(d):
            return d
    return None


# ---------------------------------------------------------------- 開始


def start(profile: PlanProfile, ctx: DayContext, habits: dict[str, str]) -> DayState:
    """第 0 天：起始帳面（含一次性動用存款）、分配＝計畫 v1、三餐習慣。"""
    life = engine.start_state(profile, ctx.engine.plan_rules, ctx.plan.withdrawal)
    extra = ctx.plan.withdrawal.amount if ctx.plan.withdrawal.use == "invest" else 0
    return DayState(life=life, allocation=ctx.plan.allocation, habits=dict(habits),
                    goods_next_day=ctx.env.goods.first_day, dca_extra=extra)


# ---------------------------------------------------------------- 交易與行為


def quote_day(code: str, side: str, shares: int, day: int, ctx: DayContext) -> TradeResult:
    """以第 day 天（休市時為最近交易日）的收盤價試算一筆交易。"""
    price = ctx.market.close(code, day)
    amount = costs.trade_amount(shares, price)
    fee = costs.trade_fee(amount, ctx.engine.costs)
    tax = engine._tax(code, side, amount, ctx.engine)
    change = amount - fee - tax if side == "sell" else -(amount + fee)
    return TradeResult(code=code, side=side, shares=shares, price=price, amount=amount, fee=fee, tax=tax,
                       cash_change=change)


def shares_for_budget(code: str, budget: int, day: int, ctx: DayContext) -> int:
    """budget 元（含手續費）在第 day 天最多可以買幾股（零股）。"""
    c = ctx.engine.costs
    return costs.shares_for_amount(ctx.market.close(code, day), budget, c.fee_rate, c.fee_discount, c.fee_min)


def shares_to_raise(code: str, amount: int, held: int, day: int, ctx: DayContext) -> int:
    """賣出後（扣手續費與證交稅）至少拿到 amount 元需要賣幾股；持股不夠時回傳全部持股（D-97）。"""
    if amount <= 0 or held <= 0:
        return 0
    price = ctx.market.close(code, day)
    shares = min(held, max(1, int(amount // price)))
    while shares < held and quote_day(code, "sell", shares, day, ctx).cash_change < amount:
        shares += 1
    return shares


def _behavior(state: DayState, bid: str, month: int, detail: dict) -> None:
    """加一筆行為紀錄。"""
    state.acc.behaviors.append(BehaviorEvent(id=bid, month=month, detail=detail))


def _check_buy(state: DayState, ctx: DayContext, day: int, month: int, code: str) -> None:
    """買進前的預備金與高利負債（invest_unprepared，每月最多一次）。"""
    if any(b.id == "invest_unprepared" for b in state.acc.behaviors):
        return
    outflow = monthly_outflow(state, ctx)
    months = calc.ratio(state.life.cash / outflow) if outflow > 0 else None
    target = target_months(ctx)
    high = state.life.high_interest_left > 0
    if (months is not None and months < target) or high:
        _behavior(state, "invest_unprepared", month, {"emergency_months": months, "target_months": target,
                                                      "high_interest": high, "aliases": [ctx.market.alias(code)],
                                                      "day": day})


def _check_sell(state: DayState, ctx: DayContext, day: int, month: int, trade: TradeResult) -> None:
    """賣出價低於平均成本，且標的或大盤月初至今跌幅達門檻（panic_sell）。"""
    held = next((h for h in state.life.holdings if h.code == trade.code), None)
    if held is None or held.shares == 0 or trade.price >= held.cost_total / held.shares:
        return
    own = ctx.market.month_to_date(trade.code, day)
    bench = ctx.market.month_to_date(ctx.market.spec.benchmark, day)
    rules = ctx.engine.rules
    if own <= rules.panic_drop_instrument or bench <= rules.panic_drop_market:
        _behavior(state, "panic_sell", month, {"alias": ctx.market.alias(trade.code), "change": calc.ratio(own),
                                               "market_change": calc.ratio(bench), "day": day})


def _trade(state: DayState, log: DayLog, order: OrderInput, ctx: DayContext,
           source: Literal["dca", "user", "card"]) -> TradeResult:
    """執行一筆交易（現金或持股不足時不成交），記錄行為與流水帳。"""
    trade = quote_day(order.code, order.side, order.shares, log.day, ctx).model_copy(update={"source": source})
    if order.code not in ctx.market.codes():
        trade = trade.model_copy(update={"ok": False, "reason": "不是可交易的標的"})
    elif order.side == "sell" and order.shares > state.life.shares(order.code):
        trade = trade.model_copy(update={"ok": False, "reason": "持股不足"})
    elif order.side == "buy" and state.life.cash + trade.cash_change < 0:
        trade = trade.model_copy(update={"ok": False, "reason": "現金不足"})
    if trade.ok:
        if trade.side == "buy":
            _check_buy(state, ctx, log.day, log.month, trade.code)
        else:
            _check_sell(state, ctx, log.day, log.month, trade)
        state.life = engine._apply_trade(state.life, trade)
        verb = "買進" if trade.side == "buy" else "賣出"
        label = {"dca": "定期定額", "user": "", "card": ""}[source]
        log.lines.append(DayLine(text=f"{label}{verb} {ctx.market.alias(trade.code)} {trade.shares:,} 股，"
                                      f"每股 {trade.price:g} 元", amount=trade.cash_change, kind="invest"))
    state.acc.trades.append(trade)
    return trade


# ---------------------------------------------------------------- 一天


def _spend(state: DayState, log: DayLog, amount: int, text: str, kind: LineKind, bucket: str) -> None:
    """扣一筆支出並記帳：bucket 為 living（生活支出）或 event（事件支出）。

    付款帳戶是目標儲蓄時先從目標儲蓄付，不夠的部分從現金付；本月 goal_in 減少同樣金額（決策 D-86）。
    """
    if amount <= 0:
        return
    if state.pay_from == "goal" and state.life.goal > 0:
        take = min(amount, state.life.goal)
        state.life.goal -= take
        state.life.cash += take
        state.acc.goal_in -= take
        text += f"（目標儲蓄支付 {_money(take)}）"
    state.life.cash -= amount
    log.spending += amount
    if bucket == "living":
        state.acc.living += amount
    else:
        state.acc.card_spending += amount
        state.acc.card_cash -= amount
    log.lines.append(DayLine(text=text, amount=-amount, kind=kind))


def _earn(state: DayState, log: DayLog, amount: int, text: str, kind: LineKind = "income") -> None:
    """一筆收入入帳。"""
    if amount <= 0:
        return
    state.life.cash += amount
    state.acc.income += amount
    log.income += amount
    log.lines.append(DayLine(text=text, amount=amount, kind=kind))


def _payday(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """發薪日：收入、保費、目標儲蓄，定期定額待執行。"""
    _earn(state, log, ctx.engine.income, f"發薪日：薪水 {_money(ctx.engine.income)}入帳")
    alloc = state.allocation
    state.acc.allocation_used = alloc
    state.acc.plan_used = agreed_plan(state, ctx)
    if alloc.insurance:
        state.life.cash -= alloc.insurance
        state.acc.premium += alloc.insurance
        log.spending += alloc.insurance
        log.lines.append(DayLine(text=f"保費 {_money(alloc.insurance)}", amount=-alloc.insurance, kind="bill"))
        if alloc.insurance >= ctx.engine.rules.insurance_min_premium:
            state.life.insured = True
    if alloc.goal:
        state.life.cash -= alloc.goal
        state.life.goal += alloc.goal
        state.acc.goal_in += alloc.goal
        log.lines.append(DayLine(text=f"轉入目標儲蓄 {_money(alloc.goal)}", amount=-alloc.goal, kind="action"))
    if alloc.emergency:
        log.lines.append(DayLine(text=f"預備金 {_money(alloc.emergency)}留在帳戶裡", kind="info"))
    if dca_code(state, ctx) and alloc.invest + state.dca_extra > 0:
        state.dca_pending = True


def _dca(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """定期定額：發薪日或之後第一個交易日，以收盤價買進（預算含當月動用存款的投資）。"""
    code = dca_code(state, ctx)
    if not (state.dca_pending and log.trading and code):
        return
    budget = min(state.allocation.invest + state.dca_extra, max(state.life.cash, 0))
    state.dca_pending = False
    state.dca_extra = 0
    shares = shares_for_budget(code, budget, log.day, ctx)
    if shares > 0:
        _trade(state, log, OrderInput(code=code, side="buy", shares=shares), ctx, "dca")


def _debt_day(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """繳款日：計息、最低還款與分配中的額外還款（avalanche）。"""
    if not state.life.debts:
        return
    alloc = state.acc.allocation_used or state.allocation
    debts, interest, paid = engine._pay_debts(list(state.life.debts), alloc.debt_extra)
    state.life.debts = debts
    state.life.cash -= paid
    state.life.cum_interest += interest
    state.acc.interest += interest
    state.acc.debt_paid += paid
    log.spending += paid
    if paid:
        log.lines.append(DayLine(text=f"繳款日：還款 {_money(paid)}（其中利息 {_money(interest)}）", amount=-paid,
                                 kind="debt"))


def _dividends(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """除息：持股 × 每股現金股利（D-71：除息日入帳）。"""
    for h in state.life.holdings:
        cash = calc.money(h.shares * ctx.market.ex_dividend(h.code, log.day))
        if cash > 0:
            state.life.cash += cash
            state.life.cum_dividends += cash
            state.acc.dividends += cash
            log.income += cash
            log.lines.append(DayLine(text=f"{ctx.market.alias(h.code)} 除息，股利 {_money(cash)}入帳", amount=cash,
                                     kind="invest"))


def _meals(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """三餐依習慣扣款，記發票張數與外食次數。"""
    log.meals = dict(state.habits)
    total = 0
    for slot in MEAL_SLOTS:
        option = ctx.env.meals[slot].get(state.habits[slot])
        total += meal_price(ctx.env, slot, option.id, ctx.person)
        if option.invoice:
            state.invoices += 1
            state.stats.invoices += 1
            state.stats.meals_out += 1
    state.stats.meals_cost += total
    labels = "、".join(ctx.env.meals[s].get(state.habits[s]).label for s in MEAL_SLOTS)
    _spend(state, log, total, f"三餐：{labels}", "meal", "living")


def _invoice_draw(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """統一發票開獎（單數月 25 日，從 first_month 起）：每張依機率決定獎項（D-72）。"""
    inv = ctx.env.invoice
    if log.mday != inv.draw_day or log.month % 2 == 0 or log.month < inv.first_month:
        return
    count, won, prizes = state.invoices, 0, 0
    ordered = sorted(inv.prizes, key=lambda p: p.chance)
    for i in range(count):
        r = _rand(ctx, log.day, f"invoice:{i}")
        cumulative = 0.0
        for prize in ordered:
            cumulative += prize.chance
            if r < cumulative:
                won += 1
                prizes += prize.amount
                break
    state.invoices = 0
    state.stats.invoice_wins += won
    state.stats.invoice_prizes += prizes
    if prizes:
        _earn(state, log, prizes, f"統一發票開獎：{count} 張發票中了 {won} 張，共 {_money(prizes)}")
    else:
        log.lines.append(DayLine(text=f"統一發票開獎：{count} 張發票都沒中。", kind="info"))
    log.lines.append(DayLine(text=f"小知識：{inv.tip}", kind="info"))


def _pending_from_options(source: str, eid: str, title: str, text: str, options: list[EventOption],
                          ctx: DayContext, amount: int = 0, category: str = "") -> PendingChoice:
    """把事件選項轉成畫面用的選擇（金額已換算），最後加上「其他（自己寫）」。"""
    shown = []
    for option in options:
        label = option.label
        cost = option_cost(ctx.env, option, ctx.person, ctx.engine.income)
        if option.overtime_hours:
            label += f"（加班費約 {_money(overtime_income(option, ctx.salary))}）"
        elif option.monthly:
            label += f"（每月 {_money(option_scaled(ctx.env, option, option.monthly, ctx.person))}）"
        elif cost:
            label += f"（{_money(cost)}）"
        elif option.income:
            label += f"（收入 {_money(option.income)}）"
        elif option.save:
            label += f"（存 {_money(option.save)}）"
        elif option.buy_amount:
            label += f"（約 {_money(option.buy_amount)}）"
        shown.append({"id": option.id, "label": label})
    shown.append({"id": FREE_OPTION, "label": FREE_LABEL})
    return PendingChoice(source=source, id=eid, title=title, text=text, options=shown, amount=amount,
                         category=category)  # type: ignore[arg-type]


def _fixed_event(ctx: DayContext, day: int) -> FixedEvent | None:
    """當天的固定事件。"""
    date = ctx.market.date_of(day).isoformat()
    return next((e for e in ctx.env.fixed_events if e.date == date), None)


def _eligible(event: RandomEvent, state: DayState, ctx: DayContext, day: int) -> bool:
    """隨機事件的條件是否符合。"""
    w = event.when
    month = ctx.market.month_day(day)[0]
    if w.weekday is not None and w.weekday != is_workday(ctx, day):
        return False
    if w.months and month not in w.months:
        return False
    if w.commute and ctx.person.commute not in w.commute:
        return False
    if w.market is not None:
        if not ctx.market.is_trading(day):
            return False
        change = ctx.market.day_change(ctx.market.spec.benchmark, day)
        if (change if w.market == "up" else -change) < ctx.env.market_event_move:
            return False
    if w.holding is not None and w.holding != any(h.shares > 0 for h in state.life.holdings):
        return False
    return not (w.overtime and not ctx.person.overtime)


def event_text(event: RandomEvent, ctx: DayContext, day: int) -> str:
    """隨機事件的文字：有 texts 時以種子從 text 與 texts 中選一個（Y4）。"""
    pool = [event.text, *event.texts]
    return pool[int(_rand(ctx, day, f"text:{event.id}") * len(pool)) % len(pool)]


def _due_followup(state: DayState, ctx: DayContext, day: int) -> None:
    """到期的連鎖事件（D-96）：取最早到期的一個變成今天的選擇；其他的留到之後的日子。"""
    due = sorted((f for f in state.followups if f.day <= day), key=lambda f: f.day)
    if not due:
        return
    follow = due[0]
    state.followups.remove(follow)
    event = next(e for e in ctx.env.random_events if e.id == follow.event)
    state.pending = _pending_from_options("random", event.id, event.title, event_text(event, ctx, day),
                                          event.options, ctx)


def _random_event(state: DayState, ctx: DayContext, day: int) -> RandomEvent | None:
    """依機率與權重抽出當天的隨機選擇事件（不和上一個隨機事件相同）。

    大盤大漲大跌的交易日，先以 market_event_rate 的機率抽「股市大漲／大跌」事件（Y4）。
    """
    market = [e for e in ctx.env.random_events
              if not e.chain and e.when.market is not None and _eligible(e, state, ctx, day)]
    if market and _rand(ctx, day, "market_event") < ctx.env.market_event_rate:
        return market[int(_rand(ctx, day, "market_pick") * len(market)) % len(market)]
    if _rand(ctx, day, "event") >= ctx.event_rate:
        return None
    pool = [e for e in ctx.env.random_events
            if not e.chain and _eligible(e, state, ctx, day) and e.id != state.last_event]
    if not pool:
        return None
    total = sum(e.weight for e in pool)
    pick = _rand(ctx, day, "pick") * total
    for event in pool:
        pick -= event.weight
        if pick < 0:
            return event
    return pool[-1]


def _apply_card_event(state: DayState, log: DayLog, ctx: DayContext, card: Card, amount: int) -> None:
    """沒有選項的卡片（事件卡）：當天直接生效。"""
    effect = cards.effect(card, None, amount, state.life.insured)
    view = cards.view(card, amount, ctx.market, log.month)
    log.lines.append(DayLine(text=f"【{view.title}】{view.text}", kind="event"))
    _apply_effect(state, log, ctx, effect)
    state.acc.card = {"id": card.id, "option_id": None, "title": card.title}


def option_payment(state: DayState, ctx: DayContext, pending: PendingChoice, option_id: str) -> int:
    """選這個選項時，要從付款帳戶付出的金額：一次性支出＋第一次的每月扣款＋可能的機率支出；0 代表不用付錢。

    只算經過 _spend 的支出，因為只有它會看 pay_from；存錢、買標的、分期與借款都固定走現金，選付款帳戶沒有作用，不計入。
    「其他（自己寫）」的金額由使用者填，這裡是 0（畫面依支出／收入決定要不要問）。
    """
    if option_id == FREE_OPTION:
        return 0
    if pending.source == "card":
        effect = cards.effect(ctx.deck.get(pending.id), option_id, pending.amount, state.life.insured)
        return effect.spending + max(effect.living_delta, 0)
    if pending.source == "goods":
        return scaled(ctx.env.goods.get(option_id).price, ctx.env.city(ctx.person.city).factor)
    option = _event_option(ctx, pending, option_id)
    later = (option.monthly, option.chance_cost if option.chance else 0)     # 分開換算，和實際扣款的四捨五入一致
    return (option_cost(ctx.env, option, ctx.person, ctx.engine.income)
            + sum(option_scaled(ctx.env, option, base, ctx.person) for base in later))


def _card_today(state: DayState, log: DayLog, ctx: DayContext, card: Card, amount: int) -> None:
    """月度卡片出現的日子：事件卡直接生效，決策卡等使用者選擇（當天已有其他選擇事件時不出現）。"""
    if card.kind == "event":
        _apply_card_event(state, log, ctx, card, amount)
    elif state.pending is None:
        view = cards.view(card, amount, ctx.market, log.month)
        options = view.options + [{"id": FREE_OPTION, "label": FREE_LABEL}]
        state.pending = PendingChoice(source="card", id=card.id, title=view.title, text=view.text,
                                      options=options, amount=amount, category=view.category_label)


def _lottery(state: DayState, log: DayLog, ctx: DayContext, fixed: FixedEvent) -> None:
    """固定日期的抽獎：依種子決定中不中。"""
    log.lines.append(DayLine(text=f"【{fixed.title}】{fixed.text}", kind="event"))
    if _rand(ctx, log.day, fixed.id) < fixed.chance:
        _earn(state, log, fixed.prize, fixed.win_text.replace("{amount}", f"{fixed.prize:,}"))
    else:
        log.lines.append(DayLine(text=fixed.lose_text, kind="event"))


def _festival_bonus(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """三節獎金：節日前最後一個工作日入帳。"""
    for festival in ctx.env.festival_bonus:
        if ctx.person.festival_bonus and bonus_day(ctx, festival) == log.day:
            name = ctx.env.holidays.get(festival, "節日")
            _earn(state, log, ctx.person.festival_bonus, f"{name}快到了，公司發三節獎金 {_money(ctx.person.festival_bonus)}")


# ---------------------------------------------------------------- 規則版本 2 的一天（architecture_client.md 第 4 節）


def _ask(state: DayState, ctx: DayContext, event: RandomEvent | FixedEvent, source: str) -> None:
    """把重要事件變成今天的選擇。"""
    state.pending = _pending_from_options(source, event.id, event.title, event.text, event.options, ctx)


def _auto(state: DayState, log: DayLog, ctx: DayContext, event: RandomEvent | FixedEvent) -> None:
    """自動事件（第 4.3 節）：引擎挑選項、記流水帳、不暫停；不算選擇。"""
    goal = max(state.life.goal, 0) if state.pay_from == "goal" else 0
    option = season.auto_option(ctx, event, state.life.cash + goal)
    # self 模式：「照你的習慣：…」（D-204）；只改文字，不影響帳面與重跑
    text = (f"{event.title}：{client_name(ctx)}{option.label}" if ctx.client is not None
            else f"照你的習慣：{event.title}，{option.label}")
    cost = option_cost(ctx.env, option, ctx.person, ctx.engine.income)
    if cost:
        _spend(state, log, cost, text, "event", "event")
    else:
        log.lines.append(DayLine(text=text, kind="event"))
    if option.invoice:
        state.invoices += 1
        state.stats.invoices += 1
    _option_extras(state, log, ctx, PendingChoice(source="random", id=event.id, title=event.title, text="", options=[]),
                   option)
    state.acc.auto[event.id] = state.acc.auto.get(event.id, 0) + 1
    state.stats.auto_events[event.id] = state.stats.auto_events.get(event.id, 0) + 1


def client_name(ctx: DayContext) -> str:
    """流水帳中對客戶的稱呼；self 模式為「你」。"""
    return ctx.profile.display_name if ctx.client is not None and ctx.profile is not None else "你"


def _followup_v2(state: DayState, log: DayLog, ctx: DayContext, plan: season.YearPlan) -> None:
    """到期的後續事件（第 4.2 節第 5 點）：取代最近一個還沒出現的補充題；沒有可取代的、又已達上限時自動處理。"""
    due = sorted((f for f in state.followups if f.day <= log.day), key=lambda f: f.day)
    if not due:
        return
    state.followups.remove(due[0])
    event = next(e for e in ctx.env.random_events if e.id == due[0].event)
    left = [eid for d, eid in sorted(plan.fillers.items()) if d > log.day and eid not in state.dropped]
    if left:
        state.dropped.append(left[0])
    elif plan.target + state.extra_choices < season.MAX_CHOICES:
        state.extra_choices += 1
    else:
        _auto(state, log, ctx, event)
        return
    _ask(state, ctx, event, "random")


def _gathering(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """每月第 3 個週六的聚會（第 4.3 節）：目前的分配有保留足額、而且現金夠時花掉客戶要求保留的金額。"""
    amount = reserve_amount(ctx.client)
    if amount <= 0 or log.weekday != 5 or not 15 <= log.mday <= 21:
        return
    used = state.acc.allocation_used or state.allocation
    if current_surplus(state, ctx) - used.total() >= amount and state.life.cash >= amount:
        _spend(state, log, amount, f"每月聚會：{client_name(ctx)}用保留的錢和朋友聚會", "event", "event")
        state.acc.reserve_paid += amount
    else:
        log.lines.append(DayLine(text="這個月沒有留下聚會的錢", kind="event"))


def _random_auto(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """依機率與權重抽出當天的自動事件（不和上一個相同）。"""
    if _rand(ctx, log.day, "auto") >= ctx.env.auto_event_rate:
        return
    pool = [e for e in ctx.env.random_events if e.auto and e.id != state.last_event
            and season.person_fits(e.when, ctx.person) and _eligible(e, state, ctx, log.day)]
    if not pool:
        return
    pick = _rand(ctx, log.day, "auto_pick") * sum(e.weight for e in pool)
    event = pool[-1]
    for candidate in pool:
        pick -= candidate.weight
        if pick < 0:
            event = candidate
            break
    _auto(state, log, ctx, event)
    state.last_event = event.id


def _restock(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """日用品到期時自動以預設方式補貨。"""
    if log.day < state.goods_next_day:
        return
    option = ctx.env.goods.get(ctx.env.goods.default)
    _spend(state, log, scaled(option.price, ctx.env.city(ctx.person.city).factor), f"日用品補貨：{option.label}", "bill",
           "living")
    state.goods_next_day = log.day + option.days
    if option.invoice:
        state.invoices += 1
        state.stats.invoices += 1


def _events_v2(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """規則版本 2 的一天：會議 → 節日 → 獎金與發票 → 日用品與聚會 → 卡片 → 大跌、大漲或補充題 → 後續事件 → 自動事件。"""
    day = log.day
    plan = season.year_plan(ctx)
    if day in plan.meetings:
        state.meeting = plan.meetings.index(day) + 1
    fixed = _fixed_event(ctx, day)
    if fixed is not None and fixed.kind == "lottery":
        _lottery(state, log, ctx, fixed)
    elif fixed is not None and fixed.id in plan.festivals:
        _ask(state, ctx, fixed, "fixed")
    elif fixed is not None:
        _auto(state, log, ctx, fixed)
    _festival_bonus(state, log, ctx)
    _invoice_draw(state, log, ctx)
    _restock(state, log, ctx)
    _gathering(state, log, ctx)
    if day in plan.cards:
        card, amount, _ = month_card(ctx, log.month)
        _card_today(state, log, ctx, card, amount)
    question = plan.question(day)
    if question is not None and question not in state.dropped:
        _ask(state, ctx, next(e for e in ctx.env.random_events if e.id == question), "random")
    if state.pending is None and state.meeting is None and day not in plan.cards:
        _followup_v2(state, log, ctx, plan)
    if state.pending is None and state.meeting is None and fixed is None and day not in plan.cards:
        _random_auto(state, log, ctx)


def _events(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """固定事件 → 三節獎金 → 發票 → 月度卡片 → 日用品 → 隨機事件；最多一個選擇事件。"""
    day = log.day
    fixed = _fixed_event(ctx, day)
    if fixed is not None and fixed.kind == "lottery":
        _lottery(state, log, ctx, fixed)
    elif fixed is not None:
        state.pending = _pending_from_options("fixed", fixed.id, fixed.title, fixed.text, fixed.options, ctx)
    _festival_bonus(state, log, ctx)
    _invoice_draw(state, log, ctx)
    card, amount, cday = month_card(ctx, log.month)
    if cday == day:
        _card_today(state, log, ctx, card, amount)
    if state.pending is None:
        _due_followup(state, ctx, day)
    if state.pending is None and day >= state.goods_next_day:
        goods = ctx.env.goods
        factor = ctx.env.city(ctx.person.city).factor
        state.pending = PendingChoice(
            source="goods", id="goods", title="日用品補貨", text="衛生紙、洗衣精、牙膏快用完了，要去哪裡補貨？",
            options=[{"id": o.id, "label": f"{o.label}（{_money(scaled(o.price, factor))}，大約用 {o.days} 天）"}
                     for o in goods.options] + [{"id": FREE_OPTION, "label": FREE_LABEL}])
    if state.pending is None and not (fixed is not None or cday == day):
        event = _random_event(state, ctx, day)
        if event is not None:
            state.pending = _pending_from_options("random", event.id, event.title, event_text(event, ctx, day),
                                                  event.options, ctx)
            state.last_event = event.id


def _mark_costs(state: DayState, ctx: DayContext) -> None:
    """待選擇事件的每個選項標上要付的金額（畫面決定要不要問付款帳戶；兩個規則版本都用）。"""
    if state.pending is not None:
        for shown in state.pending.options:
            shown["cost"] = option_payment(state, ctx, state.pending, shown["id"])


def _market_moves(log: DayLog, ctx: DayContext) -> None:
    """大盤當日漲跌超過門檻時，流水帳多一行。"""
    if not log.trading:
        return
    bench = ctx.market.spec.benchmark
    change = ctx.market.day_change(bench, log.day)
    if abs(change) >= ctx.env.market_move:
        word = "大漲" if change > 0 else "大跌"
        log.market_moves.append({"alias": ctx.market.alias(bench), "change": calc.ratio(change)})
        log.lines.append(DayLine(text=f"今天 {ctx.market.alias(bench)} {word} {abs(change) * 100:.1f}%。", kind="market"))


def _settle_negative(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """現金小於 0 時轉信用卡循環（沿用 engine._add_revolving）。"""
    if state.life.cash >= 0:
        return
    short = -state.life.cash
    state.life.debts = engine._add_revolving(list(state.life.debts), short, ctx.engine.rules)
    state.life.cash = 0
    state.acc.revolving_added += short
    log.lines.append(DayLine(text=f"現金不夠，{_money(short)}變成信用卡循環（年利率 "
                                  f"{ctx.engine.rules.revolving_rate * 100:g}%）", kind="debt"))


NOTABLE_KINDS = {"income", "event", "invest", "debt", "market", "action"}


def is_notable(log: DayLog, state: DayState, ctx: DayContext | None = None) -> bool:
    """有事的日子（D-94）：有選擇事件、國定假日，或有收入、事件、投資、負債、行情、調整的明細；
    只有三餐、帳單與日常花費的日子是平淡的日子，自動前進時一次帶過。

    規則版本 2（architecture_client.md 第 4.6 節）：只停在有選擇題、會議、發薪日、國定假日與大漲大跌的日子。"""
    if ctx is not None and ctx.version >= 2:
        return (state.pending is not None or state.meeting is not None or log.holiday is not None
                or log.mday == ctx.person.payday or bool(log.market_moves))
    return state.pending is not None or log.holiday is not None or any(
        line.kind in NOTABLE_KINDS for line in log.lines)


def headline(log: DayLog, ctx: DayContext) -> str:
    """普通事件的一句話（依平日、週末、國定假日輪替）。"""
    texts = ctx.env.plain_texts
    if log.holiday:
        pool = texts["holiday"]
    elif log.weekday >= 5:
        pool = texts["weekend"]
    else:
        pool = texts["workday"]
    digest = hashlib.sha256(f"{ctx.profile_id}:{log.day}:headline".encode()).digest()
    text = pool[int.from_bytes(digest[:4], "big") % len(pool)]
    return text.replace("{total}", f"{log.spending:,}").replace("{holiday}", log.holiday or "")


def open_day(state: DayState, ctx: DayContext) -> DayResult:
    """前進一天（第 8.2 節）；有待選擇的事件、待完成的季度會議或已經過完全部天數時丟出 DayError。"""
    if state.pending is not None:
        raise DayError("請先完成今天的選擇")
    if state.meeting is not None:
        raise DayError("請先完成季度會議")
    day = state.day + 1
    if day > ctx.days:
        raise DayError(f"模擬只有 {ctx.days} 天")
    state = state.model_copy(deep=True)
    month_log = month_record = month_state = None
    if state.day > 0 and ctx.market.last_day_of_month(state.day):
        state, month_log, month_record = close_month(state, ctx)
        month_state = state.life.model_copy(deep=True)
    month, mday, weekday = ctx.market.month_day(day)
    log = DayLog(day=day, month=month, mday=mday, weekday=weekday, trading=ctx.market.is_trading(day),
                 holiday=holiday_of(ctx, day), inputs_recorded=True)
    state.day = day
    sched = ctx.env.schedule
    if mday == sched.bills_day:
        bills = ctx.budget.fixed + state.life.living_delta
        items = "、".join(ctx.budget.fixed_items + (["訂閱與持續性支出"] if state.life.living_delta else []))
        _spend(state, log, bills, f"固定帳單：{items or '固定支出'}", "bill", "living")
    if mday == ctx.person.payday:
        _payday(state, log, ctx)
    if mday == sched.debt_day:
        _debt_day(state, log, ctx)
    _dividends(state, log, ctx)
    _dca(state, log, ctx)
    _run_orders(state, log, ctx)
    _meals(state, log, ctx)
    other = daily_other(ctx.budget)
    _spend(state, log, other, "交通與其他日常花費", "bill", "living")
    (_events_v2 if ctx.version >= 2 else _events)(state, log, ctx)
    _mark_costs(state, ctx)
    _market_moves(log, ctx)
    _settle_negative(state, log, ctx)
    log.headline = headline(log, ctx)
    return DayResult(state=state, log=log, month_log=month_log, month_card=month_record, month_state=month_state)


# ---------------------------------------------------------------- 選擇


def _apply_effect(state: DayState, log: DayLog, ctx: DayContext, effect: CardEffect) -> None:
    """卡片效果在當天生效（第 8.3 節）。"""
    if effect.income:
        _earn(state, log, effect.income, f"收入 {_money(effect.income)}")
    if effect.cash < 0:
        _spend(state, log, -effect.cash, f"支出 {_money(-effect.cash)}", "event", "event")
    elif effect.cash > 0:
        _earn(state, log, effect.cash, f"收入 {_money(effect.cash)}")
    if effect.living_delta:
        state.life.living_delta += effect.living_delta
        if effect.living_delta > 0:
            _spend(state, log, effect.living_delta, f"之後每月多 {_money(effect.living_delta)}（本月先扣一次）",
                   "bill", "living")
    if effect.debt is not None:
        d = effect.debt
        state.life.debts.append(LifeDebt(name=d.name, balance=d.principal, annual_rate=d.annual_rate,
                                         min_payment=engine.installment_payment(d.principal, d.annual_rate, d.months),
                                         kind="installment",
                                         high_interest=d.annual_rate >= ctx.engine.plan_rules.high_interest_rate))
        log.lines.append(DayLine(text=f"新增分期「{d.name}」{_money(d.principal)}，分 {d.months} 期", kind="debt"))
    if effect.insure:
        state.life.insured = True
    if effect.order_code and effect.order_amount > 0:
        shares = shares_for_budget(effect.order_code, min(effect.order_amount, max(state.life.cash, 0)), log.day, ctx)
        if shares > 0:
            _trade(state, log, OrderInput(code=effect.order_code, side="buy", shares=shares), ctx, "card")
    if effect.fraud:
        state.acc.fraud = effect.fraud
    if effect.over_plan:
        state.acc.over_plan = True


def _free(state: DayState, log: DayLog, ctx: DayContext, choice: ChoiceInput) -> int:
    """「其他（自己寫）」：只有一次性的現金增減（D-73）；回傳現金變化。"""
    cap = ctx.engine.income * 3
    if choice.free_amount > cap:
        raise DayError(f"金額最多 {_money(cap)}")
    if not choice.free_text.strip():
        raise DayError("請寫下你的做法")
    if choice.free_kind == "expense" and choice.free_amount > 0:
        _spend(state, log, choice.free_amount, f"你的做法：支出 {_money(choice.free_amount)}", "event", "event")
        return -choice.free_amount
    if choice.free_kind == "income" and choice.free_amount > 0:
        _earn(state, log, choice.free_amount, f"你的做法：收入 {_money(choice.free_amount)}")
        return choice.free_amount
    return 0


def _event_option(ctx: DayContext, pending: PendingChoice, option_id: str) -> EventOption:
    """固定或隨機事件的選項；不存在時丟出 DayError。"""
    if pending.source == "fixed":
        options = next(e for e in ctx.env.fixed_events if e.id == pending.id).options
    else:
        options = next(e for e in ctx.env.random_events if e.id == pending.id).options
    option = next((o for o in options if o.id == option_id), None)
    if option is None:
        raise DayError("請選擇一個選項")
    return option


def _option_extras(state: DayState, log: DayLog, ctx: DayContext, pending: PendingChoice,
                   option: EventOption, with_chance: bool = True) -> None:
    """選項的其他效果（Y4）：一次性收入、轉入目標儲蓄、買進標的、機率結果（試算時 with_chance 為 False，不含）。"""
    if option.income:
        _earn(state, log, option.income, f"收入 {_money(option.income)}")
    if option.save:
        amount = min(option.save, max(state.life.cash, 0))
        if amount > 0:
            state.life.cash -= amount
            state.life.goal += amount
            state.acc.goal_in += amount
            log.lines.append(DayLine(text=f"轉入目標儲蓄 {_money(amount)}", amount=-amount, kind="action"))
    if option.buy and option.buy_amount:
        code = ctx.market.code_of(option.buy)
        shares = shares_for_budget(code, min(option.buy_amount, max(state.life.cash, 0)), log.day, ctx)
        if shares > 0:
            _trade(state, log, OrderInput(code=code, side="buy", shares=shares), ctx, "card")
        else:
            log.lines.append(DayLine(text=f"現金不夠，沒有買進 {option.buy}", kind="invest"))
    if option.chance and with_chance:
        if _rand(ctx, log.day, f"chance:{pending.id}:{option.id}") < option.chance:
            if option.chance_cost:
                cost = option_scaled(ctx.env, option, option.chance_cost, ctx.person)
                _spend(state, log, cost, option.chance_text.replace("{amount}", f"{cost:,}"), "event", "event")
            elif option.chance_income:
                _earn(state, log, option.chance_income,
                      option.chance_text.replace("{amount}", f"{option.chance_income:,}"))
            else:
                log.lines.append(DayLine(text=option.chance_text, kind="event"))
        elif option.miss_text:
            log.lines.append(DayLine(text=option.miss_text, kind="event"))


def _tags(ctx: DayContext, pending: PendingChoice, option_id: str) -> dict:
    """選項的標籤與這一題全部的標籤（規則版本 2 的評分用；版本 1 的事件沒有標籤）。"""
    if pending.source == "goods":
        return {}
    if pending.source == "card":
        options: list = ctx.deck.get(pending.id).options
    else:
        events = ctx.env.fixed_events if pending.source == "fixed" else ctx.env.random_events
        options = next(e for e in events if e.id == pending.id).options
    return {"tags": next((list(o.tags) for o in options if o.id == option_id), []),
            "offered_tags": sorted({t for o in options for t in o.tags})}


def resolve_choice(state: DayState, log: DayLog, choice: ChoiceInput, ctx: DayContext,
                   with_chance: bool = True) -> tuple[DayState, DayLog]:
    """回答今天的選擇事件；效果立即生效，之後可以繼續前進。with_chance 為 False 時不套用機率結果（只給 preview_choice）。"""
    pending = state.pending
    if pending is None:
        raise DayError("今天沒有需要選擇的事件")
    state, log = state.model_copy(deep=True), log.model_copy(deep=True)
    label = next((o["label"] for o in pending.options if o["id"] == choice.option_id), None)
    if label is None:
        raise DayError("請選擇一個選項")
    before = state.life.cash
    default_pay = state.pay_from
    if choice.pay_from is not None:
        state.pay_from = choice.pay_from
    free = choice.option_id == FREE_OPTION
    log.lines.append(DayLine(text=f"【{pending.title}】{pending.text}", kind="event"))
    if free:
        _free(state, log, ctx, choice)
        if pending.source == "card":
            card = ctx.deck.get(pending.id)
            if card.category == "fraud":
                state.acc.fraud = "victim" if choice.free_kind == "expense" and choice.free_amount > 0 else "avoided"
            state.acc.card = {"id": card.id, "option_id": None, "title": card.title, "free": True}
        elif pending.source == "goods":
            state.goods_next_day = log.day + ctx.env.goods.get(ctx.env.goods.default).days
    elif pending.source == "card":
        card = ctx.deck.get(pending.id)
        _apply_effect(state, log, ctx, cards.effect(card, choice.option_id, pending.amount, state.life.insured))
        state.acc.card = {"id": card.id, "option_id": choice.option_id, "title": card.title}
    elif pending.source == "goods":
        option = ctx.env.goods.get(choice.option_id)
        cost = scaled(option.price, ctx.env.city(ctx.person.city).factor)
        _spend(state, log, cost, f"日用品補貨：{option.label}", "bill", "living")
        state.goods_next_day = log.day + option.days
        if option.invoice:
            state.invoices += 1
            state.stats.invoices += 1
    else:
        option = _event_option(ctx, pending, choice.option_id)
        cost = option_cost(ctx.env, option, ctx.person, ctx.engine.income)
        _spend(state, log, cost, f"你選擇：{option.label}", "event", "event")
        if option.overtime_hours:
            _earn(state, log, overtime_income(option, ctx.salary), f"加班費 {_money(overtime_income(option, ctx.salary))}")
        if option.monthly:
            monthly = option_scaled(ctx.env, option, option.monthly, ctx.person)
            state.life.living_delta += monthly
            state.recurring[pending.id] = state.recurring.get(pending.id, 0) + monthly
            _spend(state, log, monthly, f"之後每月多 {_money(monthly)}（本月先扣一次）", "bill", "living")
        if option.cancel_monthly:
            cancel = min(state.recurring.pop(option.cancel_monthly, 0), state.life.living_delta)
            if cancel > 0:
                state.life.living_delta -= cancel
                log.lines.append(DayLine(text=f"取消之後每月 {_money(cancel)}的扣款", kind="action"))
        if option.insure:
            state.life.insured = True
        if option.follow:
            state.followups.append(Followup(day=log.day + option.follow_days, event=option.follow, origin=pending.id))
        if option.invoice:
            state.invoices += 1
            state.stats.invoices += 1
        _option_extras(state, log, ctx, pending, option, with_chance)
    log.event = EventRecord(source=pending.source, id=pending.id, title=pending.title, option_id=choice.option_id,
                            option_label=label, free_text=choice.free_text.strip() if free else None,
                            free_kind=choice.free_kind if free else None, cash=state.life.cash - before,
                            **_tags(ctx, pending, choice.option_id))
    state.stats.choices += 1
    state.stats.free_choices += 1 if free else 0
    state.stats.events[pending.id] = state.stats.events.get(pending.id, 0) + 1
    state.pending = None
    state.pay_from = default_pay
    log.inputs.append(DayInput(kind="choice", choice=choice.model_copy(deep=True)))
    _settle_negative(state, log, ctx)
    log.headline = headline(log, ctx)
    return state, log


def preview_choice(state: DayState, log: DayLog, option_id: str, ctx: DayContext) -> DayState | None:
    """試算選了某個選項之後的狀態，不改變帳面（architecture_client.md 第 19.2 節）。

    和實際作答用同一個 resolve_choice，但不含機率結果，避免提前透露。
    「其他（自己寫）」與詐騙卡回傳 None（不提供試算）。
    """
    pending = state.pending
    if pending is None or option_id == FREE_OPTION:
        return None
    if pending.source == "card" and ctx.deck.get(pending.id).category == "fraud":
        return None
    return resolve_choice(state, log, ChoiceInput(option_id=option_id), ctx, with_chance=False)[0]


# ---------------------------------------------------------------- 調整


def _order_text(order: OrderInput, ctx: DayContext) -> str:
    """一張委託的文字（只用代稱）。"""
    verb = "買進" if order.side == "buy" else "賣出"
    return f"{verb} {ctx.market.alias(order.code)} {order.shares:,} 股"


def _reserve(state: DayState, order: OrderInput | None, ctx: DayContext) -> ActionRecord:
    """休市日的委託改成預約單，下一個交易日以收盤價成交（Y4）；賣出不能超過持股扣掉已預約賣出的股數。"""
    if order is None:
        raise DayError("請輸入要買賣的標的與股數")
    if order.code not in ctx.market.codes():
        raise DayError("不是可交易的標的")
    if order.side == "sell":
        queued = sum(o.shares for o in state.orders if o.code == order.code and o.side == "sell")
        if order.shares + queued > state.life.shares(order.code):
            raise DayError("持股不足（已扣掉預約賣出的股數）")
    state.orders.append(order)
    return ActionRecord(kind="reserve", text=f"預約下一個交易日以收盤價{_order_text(order, ctx)}")


def _run_orders(state: DayState, log: DayLog, ctx: DayContext) -> None:
    """交易日：依序執行預約單（現金或持股不足時不成交，記在流水帳）。"""
    if not (log.trading and state.orders):
        return
    orders, state.orders = state.orders, []
    for order in orders:
        trade = _trade(state, log, order, ctx, "user")
        if trade.ok:
            log.lines[-1] = log.lines[-1].model_copy(update={"text": "預約單成交：" + log.lines[-1].text})
            log.actions.append(ActionRecord(kind="trade", text=log.lines[-1].text, amount=trade.cash_change))
        else:
            state.acc.trades.pop()
            text = f"預約單沒有成交（{trade.reason}）：{_order_text(order, ctx)}"
            log.lines.append(DayLine(text=text, kind="invest"))
            log.actions.append(ActionRecord(kind="order_failed", text=text))


def _repay(state: DayState, debt_name: str | None, amount: int) -> ActionRecord:
    """從現金額外還款給一筆負債（暫停時的「存錢與還款」與季度會議的提前還款共用，architecture_client.md 第 12.5 節）。

    實際金額為 min(amount, 現金, 餘額)；找不到負債或金額不大於 0 時丟出 DayError。直接修改 state。
    """
    life = state.life
    idx = next((i for i, d in enumerate(life.debts) if d.name == debt_name), None)
    if idx is None:
        raise DayError("找不到這筆負債")
    paid = min(amount, life.cash, life.debts[idx].balance)
    if paid <= 0:
        raise DayError("還款金額要大於 0，且不能超過現金與負債餘額")
    debt = life.debts[idx]
    life.debts[idx] = debt.model_copy(update={"balance": debt.balance - paid})
    life.cash -= paid
    state.acc.repayments.append(RepaymentResult(debt_name=debt.name, requested=amount, paid=paid))
    if debt.high_interest:
        state.acc.high_repaid = True
    return ActionRecord(kind="repay", text=f"額外還款給「{debt.name}」{_money(paid)}", amount=-paid)


def apply_action(state: DayState, log: DayLog, action: DayAction, ctx: DayContext) -> tuple[DayState, DayLog]:
    """暫停時的調整（第 8.5 節）；不合法時丟出 DayError。"""
    state, log = state.model_copy(deep=True), log.model_copy(deep=True)
    life = state.life
    if action.kind == "trade" and not log.trading:
        record = _reserve(state, action.order, ctx)
    elif action.kind == "cancel_orders":
        if not state.orders:
            raise DayError("目前沒有預約單")
        state.orders = []
        record = ActionRecord(kind="cancel_orders", text="取消全部預約單")
    elif action.kind == "trade":
        if action.order is None:
            raise DayError("請輸入要買賣的標的與股數")
        trade = _trade(state, log, action.order, ctx, "user")
        if not trade.ok:
            state.acc.trades.pop()
            raise DayError(f"沒有成交：{trade.reason}")
        record = ActionRecord(kind="trade", text=log.lines[-1].text, amount=trade.cash_change)
    elif action.kind in ("save", "withdraw"):
        if action.amount <= 0:
            raise DayError("請輸入金額")
        if action.kind == "save":
            if action.amount > life.cash:
                raise DayError(f"現金只有 {_money(life.cash)}")
            life.cash, life.goal = life.cash - action.amount, life.goal + action.amount
            state.acc.goal_in += action.amount
            record = ActionRecord(kind="save", text=f"多存 {_money(action.amount)}到目標儲蓄", amount=-action.amount)
        else:
            if action.amount > life.goal:
                raise DayError(f"目標儲蓄只有 {_money(life.goal)}")
            life.cash, life.goal = life.cash + action.amount, life.goal - action.amount
            state.acc.goal_in -= action.amount
            record = ActionRecord(kind="withdraw", text=f"從目標儲蓄領出 {_money(action.amount)}", amount=action.amount)
    elif action.kind == "repay":
        record = _repay(state, action.debt_name, action.amount)
    elif action.kind == "set_pay_from":
        state.pay_from = action.pay_from
        record = ActionRecord(kind="set_pay_from", text=f"之後的支出從「{PAY_FROM_LABELS[action.pay_from]}」付款")
    elif action.kind == "set_allocation":
        if action.allocation is None:
            raise DayError("請輸入新的分配")
        state.allocation = action.allocation
        record = ActionRecord(kind="set_allocation", text="修改之後每月的分配（下一個發薪日起生效）")
    elif action.kind == "set_dca":
        set_dca(state, action.dca_code, ctx)
        shown = ctx.market.alias(action.dca_code) if action.dca_code else "不設定（投資金額留在現金）"
        record = ActionRecord(kind="set_dca", text=f"定期定額改為：{shown}（下一個發薪日起生效）")
    else:
        record = _set_meals(state, log, action, ctx)
    log.actions.append(record)
    log.inputs.append(DayInput(kind="action", action=action.model_copy(deep=True)))
    log.lines.append(DayLine(text=f"調整：{record.text}", amount=record.amount, kind="action"))
    _settle_negative(state, log, ctx)
    log.headline = headline(log, ctx)
    return state, log


def set_dca(state: DayState, code: str | None, ctx: DayContext) -> None:
    """設定之後的定期定額標的（code 為 None 代表不設定）；標的不存在時丟出 DayError。

    已經排定、還沒成交的這一期（dca_pending）改用新的標的；不設定時這一期的投資金額留在現金。
    """
    if code is not None and code not in ctx.market.codes():
        raise DayError("定期定額的標的不存在")
    state.dca_set = True
    state.dca_code = code
    if code is None:
        state.dca_pending = False


def _set_meals(state: DayState, log: DayLog, action: DayAction, ctx: DayContext) -> ActionRecord:
    """改今天的三餐（差額立即退補）；keep_meals 時也改之後的習慣。"""
    new = {**log.meals, **action.meals}
    try:
        for slot in MEAL_SLOTS:
            ctx.env.meals[slot].get(new[slot])
    except KeyError as exc:
        raise DayError("沒有這個三餐選項") from exc
    old_cost = sum(meal_price(ctx.env, s, log.meals[s], ctx.person) for s in MEAL_SLOTS)
    new_cost = sum(meal_price(ctx.env, s, new[s], ctx.person) for s in MEAL_SLOTS)
    diff = new_cost - old_cost
    old_out = sum(ctx.env.meals[s].get(log.meals[s]).invoice for s in MEAL_SLOTS)
    new_out = sum(ctx.env.meals[s].get(new[s]).invoice for s in MEAL_SLOTS)
    state.life.cash -= diff
    state.acc.living += diff
    log.spending += diff
    state.invoices += new_out - old_out
    state.stats.invoices += new_out - old_out
    state.stats.meals_out += new_out - old_out
    state.stats.meals_cost += diff
    log.meals = new
    if action.keep_meals:
        state.habits = dict(new)
    labels = "、".join(ctx.env.meals[s].get(new[s]).label for s in MEAL_SLOTS)
    keep = "，之後都這樣吃" if action.keep_meals else ""
    return ActionRecord(kind="set_meals", text=f"今天三餐改成 {labels}{keep}", amount=-diff)


# ---------------------------------------------------------------- 月底


def _month_end_behaviors(state: DayState, ctx: DayContext, month: int, last_day: int, deviated: bool) -> None:
    """月底判斷：concentration、revolving、sell_to_repay、fraud、deviation。"""
    acc, rules = state.acc, ctx.engine.rules
    values = {h.code: h.shares * ctx.market.close(h.code, last_day) for h in state.life.holdings}
    total = sum(values.values())
    if total >= rules.concentration_min_value:
        for code, value in values.items():
            share = value / total
            if ctx.market.instrument_type(code) == "stock" and share > rules.concentration_share:
                _behavior(state, "concentration", month, {"alias": ctx.market.alias(code), "share": calc.ratio(share)})
    if acc.revolving_added > 0:
        _behavior(state, "revolving", month, {})
    if any(t.ok and t.side == "sell" for t in acc.trades) and acc.high_repaid:
        _behavior(state, "sell_to_repay", month, {})
    if acc.fraud is not None:
        _behavior(state, f"fraud_{acc.fraud}", month, {})
    if deviated:
        _behavior(state, "deviation", month, {"reason": "卡片的選擇超出計畫" if acc.over_plan else "調整了本月分配"})


def close_month(state: DayState, ctx: DayContext) -> tuple[DayState, MonthLog, dict | None]:
    """月底：由本月累計產生 MonthLog（第 8.4 節），累計歸零；回傳（新狀態, MonthLog, 卡片紀錄）。"""
    state = state.model_copy(deep=True)
    month = ctx.market.month_day(state.day)[0]
    acc = state.acc
    used = acc.allocation_used or state.allocation
    # 季度會議調整後以新計畫判斷；已經發過薪水的月份用發薪日當時同意的計畫（版本 1 永遠是計畫 v1）
    plan = acc.plan_used or agreed_plan(state, ctx)
    deviated = engine.deviated(plan, used, ctx.engine.rules) or acc.over_plan
    _month_end_behaviors(state, ctx, month, state.day, deviated)
    life = state.life.model_copy(update={"month": month})
    market_value = sum(calc.money(h.shares * ctx.market.close(h.code, state.day)) for h in life.holdings)
    outflow = monthly_outflow(state, ctx)
    income = acc.income
    savings = calc.ratio((income - acc.living - acc.premium - acc.card_spending - acc.interest) / income) \
        if income > 0 else None
    log = MonthLog(
        month=month, market_month=ctx.market.month_of(month), income=income, living=acc.living,
        card_cash=acc.card_cash, card_spending=acc.card_spending, premium=acc.premium, interest=acc.interest,
        debt_paid=acc.debt_paid, goal_in=acc.goal_in, dividends=acc.dividends, trades=acc.trades,
        repayments=acc.repayments, revolving_added=acc.revolving_added, allocation_used=used, deviated=deviated,
        behaviors=acc.behaviors, cash_end=life.cash, goal_end=life.goal, reserve_paid=acc.reserve_paid,
        emergency_months=engine.emergency_months(life.cash, outflow),
        market_value=market_value, debt_total=life.debt_total,
        net_worth=life.cash + life.goal + life.other_assets + market_value - life.debt_total,
        high_interest_left=life.high_interest_left, savings_rate=savings,
    )
    card = acc.card
    if ctx.version >= 2:
        state.marks.append(MonthMark(auto=acc.auto, **log.model_dump(include=set(MonthMark.model_fields) - {"auto"})))
    state.life = life
    state.acc = MonthAcc()
    return state, log, card


def behavior_label(bid: str) -> str:
    """行為的中文名稱。"""
    return BEHAVIOR_LABELS.get(bid, bid)
