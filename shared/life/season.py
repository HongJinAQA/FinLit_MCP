"""規則版本 2 的一年安排與自動選項（docs/spec/architecture_client.md 第 4.2、4.3 節）。

純函式、決定性：種子為 profile_id，相同輸入一定得到相同結果；不呼叫 LLM、不連網、不讀寫資料庫。
規劃師全年回答的題目 = 月度決策卡 + 2 個節日 + 大跌、大漲各一 + 補充題，合計為目標題數 T（16–19）。
後續事件取代一個還沒出現的補充題（由 days.py 在到期時處理），所以不管怎麼選，全年都是 15–20 題。
"""

import hashlib
from typing import TYPE_CHECKING

from pydantic import BaseModel

from shared.life.daily_env import EventOption, EventWhen, FixedEvent, Person, RandomEvent, option_cost
from shared.plan.client import cash_floor, requirement

if TYPE_CHECKING:
    from shared.life.days import DayContext

TARGET_MIN, TARGET_SPAN = 16, 4      # 目標題數 T 為 16–19
MAX_CHOICES = 20                     # 全年最多幾題（後續事件沒有可取代的補充題時的上限）
FESTIVALS = 2                        # 5 個節日題中挑幾個給規劃師選
MIN_GAP = 7                          # 補充題彼此至少隔幾天
FIRST_FILLER_DAY = 8
MEETING_MONTHS = (3, 6, 9)           # 季度會議在這些月份的最後一天
MARKET_EVENTS = {"down": "market_dip", "up": "market_rally"}


class YearPlan(BaseModel):
    """一年的安排；questions 為大跌、大漲與補充題（天數 → 事件 id），不含卡片與節日。"""

    target: int
    cards: dict[int, str]              # 天數 → 卡片 id（含直接生效的事件卡）
    decision_days: list[int]           # 決策卡的天數
    festivals: list[str]               # 給規劃師選的節日題
    market: dict[int, str]             # 天數 → market_dip／market_rally
    fillers: dict[int, str]            # 天數 → 補充題
    meetings: list[int]                # 季度會議的天數

    def question(self, day: int) -> str | None:
        """第 day 天安排的大跌、大漲或補充題；沒有時為 None。"""
        return self.market.get(day) or self.fillers.get(day)


def _hash(ctx: "DayContext", salt: str) -> int:
    """以 profile_id 與用途為種子的整數。"""
    return int.from_bytes(hashlib.sha256(f"{ctx.profile_id}:season:{salt}".encode()).digest()[:8], "big")


def _shuffled(ctx: "DayContext", items: list[str], salt: str) -> list[str]:
    """依種子排列。"""
    return sorted(items, key=lambda i: _hash(ctx, f"{salt}:{i}"))


def person_fits(when: EventWhen, person: Person) -> bool:
    """事件的個人條件（通勤、租屋、學生、有雇主）是否符合。"""
    if when.commute and person.commute not in when.commute:
        return False
    for key in ("renter", "student", "employed", "overtime"):
        need = getattr(when, key)
        if need is not None and need != getattr(person, key):
            return False
    return True


def year_plan(ctx: "DayContext") -> YearPlan:
    """依種子安排這一年（第 4.2 節）；同一個 ctx 只算一次。"""
    key = (ctx.profile_id, id(ctx.env), id(ctx.deck), ctx.person.renter, ctx.person.student, ctx.person.employed,
           ctx.person.commute)
    if ctx.season_cache is None or ctx.season_cache[0] != key:
        ctx.season_cache = (key, _build(ctx))
    return ctx.season_cache[1]


def _build(ctx: "DayContext") -> YearPlan:
    """year_plan 的計算。"""
    from shared.life.days import month_card   # 延遲匯入：days 匯入了本模組

    months = ctx.engine.rules.months
    cards = {}
    decisions: list[int] = []
    topics: set[str] = set()
    for month in range(1, months + 1):
        card, _, day = month_card(ctx, month)
        cards[day] = card.id
        topics.add(card.topic)
        if card.kind == "decision":
            decisions.append(day)
    meetings = [d for d in range(1, ctx.days + 1)
                if ctx.market.last_day_of_month(d) and ctx.market.month_day(d)[0] in MEETING_MONTHS]
    by_date = {e.date: e for e in ctx.env.fixed_events if e.kind == "choice"}
    chosen = _shuffled(ctx, [e.id for e in by_date.values()], "festival")[:FESTIVALS]
    festival_days = {d: e for d in range(1, ctx.days + 1)
                     if (e := by_date.get(ctx.market.date_of(d).isoformat())) is not None and e.id in chosen}
    topics |= {e.topic for e in festival_days.values()}

    busy = {*cards, *festival_days, *meetings}
    half = next(d for d in range(1, ctx.days + 1) if ctx.market.month_day(d)[0] == months // 2 + 1)
    market: dict[int, str] = {}
    for side, first, last in (("down", 1, half - 1), ("up", half, ctx.days)):
        found = next((d for d in range(first, last + 1) if d not in busy and _moved(ctx, d, side)), None)
        if found is not None:
            market[found] = MARKET_EVENTS[side]
    busy |= set(market)

    asked = len(decisions) + len(festival_days) + len(market)
    wanted = max(0, TARGET_MIN + _hash(ctx, "target") % TARGET_SPAN - asked)
    pool = _filler_pool(ctx, topics)[:wanted]
    fillers = _place(ctx, pool, busy)
    return YearPlan(target=asked + len(fillers), cards=cards, decision_days=decisions, festivals=sorted(chosen),
                    market=market, fillers=fillers, meetings=meetings)


def _moved(ctx: "DayContext", day: int, side: str) -> bool:
    """大盤當天的漲跌是否達 market_event_move。"""
    change = ctx.market.day_change(ctx.market.spec.benchmark, day)
    return (change if side == "up" else -change) >= ctx.env.market_event_move


def _filler_pool(ctx: "DayContext", topics: set[str]) -> list[str]:
    """可以當補充題的重要事件，依種子排列；先用沒有出現過的主題，主題都用過時才重複（例如朋友借錢與老朋友聚會）。"""
    events = {e.id: e for e in ctx.env.random_events
              if not e.auto and not e.chain and e.when.market is None and e.topic not in topics
              and person_fits(e.when, ctx.person)}
    fresh, repeated, seen = [], [], set()
    for eid in _shuffled(ctx, list(events), "filler"):
        (repeated if events[eid].topic in seen else fresh).append(eid)
        seen.add(events[eid].topic)
    return fresh + repeated


def _place(ctx: "DayContext", pool: list[str], busy: set[int]) -> dict[int, str]:
    """把補充題平均放進一年：每段挑離其他題目與會議最遠的一天，彼此至少隔 MIN_GAP 天。

    有後續事件的題目優先放在前面，讓後續來得及在年底前出現。
    """
    if not pool:
        return {}
    events = {e.id: e for e in ctx.env.random_events}
    size = (ctx.days - FIRST_FILLER_DAY + 1) / len(pool)
    slots: list[int] = []
    for i in range(len(pool)):
        first = FIRST_FILLER_DAY + round(i * size)
        last = min(ctx.days, FIRST_FILLER_DAY + round((i + 1) * size) - 1)
        days = [d for d in range(first, last + 1) if d not in busy and (not slots or d - slots[-1] >= MIN_GAP)
                and _weekday(ctx, d)]
        slots.append(max(days, key=lambda d: (min(MIN_GAP, min(abs(d - b) for b in busy)), _hash(ctx, f"slot:{d}"))))
    order = list(pool)
    for i, eid in enumerate(pool):
        wait = max((o.follow_days for o in events[eid].options if o.follow), default=0)
        j = order.index(eid)
        if wait and slots[j] + wait > ctx.days:
            swap = next((k for k in range(j) if slots[k] + wait <= ctx.days
                         and not any(o.follow for o in events[order[k]].options)), None)
            if swap is not None:
                order[j], order[swap] = order[swap], order[j]
    return dict(zip(slots, order))


def _weekday(ctx: "DayContext", day: int) -> bool:
    """星期一到五、而且不是國定假日（績效面談等題目都能放）。"""
    from shared.life.days import is_workday

    return is_workday(ctx, day)


# ---------------------------------------------------------------- 自動選項


def auto_candidates(event: RandomEvent | FixedEvent) -> list[EventOption]:
    """第 4.3 節第 1 點：不含每月扣款、買進、機率支出與後續事件的選項；全部都被排除時用全部選項。"""
    kept = [o for o in event.options if not (o.monthly or o.buy or o.chance_cost or o.follow)]
    return kept or list(event.options)


def auto_option(ctx: "DayContext", event: RandomEvent | FixedEvent, cash: int) -> EventOption:
    """自動事件的選項（第 4.3 節）：先守住客戶的現金底線，再依客戶在意的事與花錢習慣挑；決定性。

    cash 為付款前可以用的現金。self 模式沒有客戶資料：底線為 0、在意的事用第 2 步勾的 ctx.values（D-203）、花費取中間。
    """
    def cost(option: EventOption) -> int:
        return option_cost(ctx.env, option, ctx.person, ctx.engine.income)

    options = auto_candidates(event)
    client = ctx.client
    affordable = [o for o in options if cash - cost(o) >= cash_floor(client)]
    if not affordable:
        return min(options, key=cost)
    options = affordable
    reserve = requirement(client, "monthly_reserve")
    wanted = [reserve.tag] if reserve is not None and reserve.tag else []
    wanted += list(client.values) if client is not None else list(ctx.values)
    for tag in wanted:
        tagged = [o for o in options if tag in o.tags]
        if tagged:
            options = tagged
            break
    options = sorted(options, key=cost)
    if client is not None and client.spending == "frugal":
        return options[0]
    return options[(len(options) - 1) // 2]
