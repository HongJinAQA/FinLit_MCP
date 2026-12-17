"""平行人生：從第 0 天重跑每日人生，比較「如果第 N 天改選另一個選項」的一年（docs/spec/architecture_daily.md 第 17.4 節）。

純函式：不呼叫 LLM、不連網、不讀寫資料庫（資料庫讀取在 daily_service.counterfactual）。
兩條路線都用同一個 DayContext 從第 0 天重跑（D-100），所以 _rand、月度卡片與連鎖事件的種子都相同；
改變的只有第 N 天的那個選擇，以及它引起的後果。規則版本由 DayContext.version 決定：版本 2 的自動事件由引擎重新產生，
季度會議照原本的輸入套用，不可行時改為「維持」並記在 skipped（docs/spec/architecture_client.md 第 4.7 節）。
"""

from pydantic import BaseModel

from shared.life import days, meetings, review, scoring
from shared.life.days import (
    FREE_OPTION,
    ChoiceInput,
    DayContext,
    DayError,
    DayInput,
    DayLog,
    DayState,
    PendingChoice,
)
from shared.life.models import LifeState, MeetingInput, MonthLog
from shared.life.review import Indicator, Score
from shared.plan import calc
from shared.plan.client import life_checks


class ReplayError(Exception):
    """平行人生的參數不合法（例如那天沒有選擇事件、選了原本的選項）；訊息可以直接顯示給使用者。"""


class RouteEnd(BaseModel):
    """一條路線的年終結果。"""

    indicators: list[Indicator]
    reference_grade: str
    cash: int
    goal: int
    market_value: int
    debt_total: int
    net_worth: int
    emergency_months: float | None = None      # 以下為對照用（不看評分規則的版本）
    savings_rate: float | None = None          # 平均儲蓄率
    deviated_months: int = 0
    high_interest_left: int = 0
    requirements: list[dict] = []              # 客戶要求符合的月數（規則版本 2）
    total_points: float | None = None          # 規則版本 2 的合計；版本 1 為 None
    max_points: float | None = None
    curve: list[int]                   # 第 1..最後一天每天結束時的淨值（畫面畫資產曲線用）


class SkippedInput(BaseModel):
    """重跑時因為失敗而跳過的操作。"""

    day: int
    kind: str                          # trade／save／withdraw／repay／…；choice（沿用的選擇不能用）；order（預約單沒有成交）；meeting（會議的調整不可行）
    text: str
    reason: str


class DefaultUsed(BaseModel):
    """分歧後用了預設選項的事件。"""

    day: int
    event_id: str
    title: str
    option_id: str
    option_label: str


class ReplayNotes(BaseModel):
    """一次重跑的紀錄。"""

    diverged_days: list[int] = []
    defaults_used: list[DefaultUsed] = []
    skipped: list[SkippedInput] = []
    legacy_days: int = 0


class Route(BaseModel):
    """一次重跑的全部結果。"""

    states: list[DayState]             # 第 1..最後一天結束時的狀態（最後一天是月結後的狀態，和 daily_service.finish 相同）
    logs: list[DayLog]
    months: list[MonthLog]
    notes: ReplayNotes


class Counterfactual(BaseModel):
    """平行人生的比較結果（第 17.4 節）。"""

    day: int
    date: str
    event_id: str
    event_title: str
    original_option: dict
    new_option: dict
    original: RouteEnd
    alternative: RouteEnd
    diff: dict
    diverged_days: list[int]
    defaults_used: list[DefaultUsed]
    skipped: list[SkippedInput]
    legacy_days: int = 0
    exact: bool = True


# ---------------------------------------------------------------- 預設選項與舊紀錄


def default_option(ctx: DayContext, pending: PendingChoice) -> str:
    """事件的預設選項（第 17.3 節）：使用者沒有主動做任何改變時，最接近原本生活的選項。"""
    if pending.source == "goods":
        return ctx.env.goods.default
    if pending.source == "card":
        return ctx.deck.get(pending.id).default
    if pending.source == "fixed":
        return next(e for e in ctx.env.fixed_events if e.id == pending.id).default
    return next(e for e in ctx.env.random_events if e.id == pending.id).default


def is_legacy(log: DayLog) -> bool:
    """舊紀錄（D-106）：不是新版引擎產生的，而且當天有事件或使用者操作。"""
    return not log.inputs_recorded and (log.event is not None or bool(log.actions))


def _legacy_choice(log: DayLog) -> ChoiceInput | None:
    """從舊紀錄的 EventRecord 重建當天的選擇（第 17.2 節）：自己寫的選項以現金變化當金額，付款帳戶用現金。"""
    event = log.event
    if event is None:
        return None
    if event.option_id != FREE_OPTION:
        return ChoiceInput(option_id=event.option_id)
    kind = event.free_kind or "none"
    return ChoiceInput(option_id=FREE_OPTION, free_text=(event.free_text or "（舊紀錄）")[:days.FREE_TEXT_MAX],
                       free_kind=kind, free_amount=abs(event.cash) if kind != "none" else 0)


def recorded_inputs(log: DayLog) -> tuple[ChoiceInput | None, list[DayInput]]:
    """原本那天的（選擇, 調整）；舊紀錄只能重建選擇，調整不重跑。"""
    if log.inputs_recorded:
        choice = next((i.choice for i in log.inputs if i.kind == "choice"), None)
        return choice, [i for i in log.inputs if i.kind == "action"]
    return _legacy_choice(log), []


def split_actions(log: DayLog) -> tuple[list[DayInput], list[DayInput]]:
    """原本那天的調整分成（選擇之前, 選擇之後）兩段（D-113：有待選擇的事件時也可以下單與調整）。

    沒有選擇或舊紀錄時全部算在選擇之後。
    """
    _, actions = recorded_inputs(log)
    kinds = [i.kind for i in log.inputs] if log.inputs_recorded else []
    if "choice" not in kinds:
        return [], actions
    cut = kinds.index("choice")
    before = [i for i in log.inputs[:cut] if i.kind == "action"]
    return before, actions[len(before):]


# ---------------------------------------------------------------- 重跑


def _event_key(source: str, eid: str) -> tuple[str, str]:
    """比對事件用的鍵。"""
    return source, eid


def _option_label(pending: PendingChoice, option_id: str) -> str:
    """選項的文字。"""
    return next((o["label"] for o in pending.options if o["id"] == option_id), option_id)


def _action_text(day_input: DayInput, ctx: DayContext) -> str:
    """跳過的調整的文字（只用代稱）。"""
    action = day_input.action
    assert action is not None
    if action.kind == "trade" and action.order is not None:
        return days._order_text(action.order, ctx)
    if action.amount:
        return f"{action.kind} {action.amount:,} 元"
    return action.kind


def _choose(state: DayState, log: DayLog, ctx: DayContext, original: DayLog | None, change: tuple[int, str] | None,
            notes: ReplayNotes) -> tuple[DayState, DayLog]:
    """依分歧規則（第 17.4.2 節）回答今天的選擇事件。"""
    pending = state.pending
    assert pending is not None
    day = log.day
    choice: ChoiceInput | None = None
    orig_choice = recorded_inputs(original)[0] if original is not None else None
    same_event = (original is not None and original.event is not None
                  and _event_key(original.event.source, original.event.id) == _event_key(pending.source, pending.id))
    if change is not None and day == change[0]:
        choice = ChoiceInput(option_id=change[1], pay_from=orig_choice.pay_from if orig_choice else None)
    elif same_event and orig_choice is not None:
        choice = orig_choice
    if not same_event and change is not None and day > change[0]:
        notes.diverged_days.append(day)
    if choice is not None:
        try:
            return days.resolve_choice(state, log, choice, ctx)
        except DayError as exc:
            notes.skipped.append(SkippedInput(day=day, kind="choice", text=_option_label(pending, choice.option_id),
                                              reason=str(exc)))
    option_id = default_option(ctx, pending)
    notes.defaults_used.append(DefaultUsed(day=day, event_id=pending.id, title=pending.title, option_id=option_id,
                                           option_label=_option_label(pending, option_id)))
    return days.resolve_choice(state, log, ChoiceInput(option_id=option_id), ctx)


def _meet(state: DayState, log: DayLog, ctx: DayContext, original: MeetingInput | None,
          notes: ReplayNotes) -> tuple[DayState, DayLog]:
    """照原本的輸入完成今天的季度會議；調整不可行（例如結餘變少）時改為維持，並記在 skipped。"""
    if original is not None:
        try:
            return meetings.resolve_meeting(state, log, original, ctx)
        except DayError as exc:
            notes.skipped.append(SkippedInput(day=log.day, kind="meeting", text="季度會議的調整", reason=str(exc)))
    keep = MeetingInput(decision="keep", reason=original.reason if original is not None else "（沒有紀錄）")
    return meetings.resolve_meeting(state, log, keep, ctx)


def _failed_orders(log: DayLog) -> list[str]:
    """當天沒有成交的預約單（order_failed 的文字）。"""
    return [a.text for a in log.actions if a.kind == "order_failed"]


def _apply_inputs(state: DayState, log: DayLog, ctx: DayContext, inputs: list[DayInput],
                  notes: ReplayNotes) -> tuple[DayState, DayLog]:
    """依序重做原本的調整；不合法的跳過並記在 notes。"""
    for day_input in inputs:
        assert day_input.action is not None
        try:
            state, log = days.apply_action(state, log, day_input.action, ctx)
        except DayError as exc:
            notes.skipped.append(SkippedInput(day=log.day, kind=day_input.action.kind,
                                              text=_action_text(day_input, ctx), reason=str(exc)))
    return state, log


def _steps(original: DayLog | None) -> list[DayInput]:
    """那一天重跑的順序：照原本的輸入；原本沒有選擇時先選擇（D-113），原本沒有會議時最後開會。"""
    choose, meet = DayInput(kind="choice"), DayInput(kind="meeting")
    if original is None:
        return [choose, meet]
    before, after = split_actions(original)
    recorded = [i for i in original.inputs if i.kind == "meeting"]
    if not recorded:
        return [*before, choose, *after, meet]
    steps = list(original.inputs)
    return steps if any(i.kind == "choice" for i in steps) else [choose, *steps]


def replay(ctx: DayContext, day0: DayState, logs: list[DayLog], change: tuple[int, str] | None = None) -> Route:
    """從第 0 天重跑全部的天數（第 17.4.1 節）。

    logs 是原本的第 1..n 天（依天數排序）。change 為（第 N 天, 新選項 id），None 時照原本的輸入重跑。
    最後一天之後照 daily_service.finish 做最後一次月結，最後一天的狀態是月結後的狀態。
    """
    originals = {log.day: log for log in logs}
    notes = ReplayNotes(legacy_days=sum(1 for log in logs if is_legacy(log)))
    state = day0
    states: list[DayState] = []
    out_logs: list[DayLog] = []
    months: list[MonthLog] = []
    for _ in range(ctx.days):
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if result.month_log is not None:
            months.append(result.month_log)
        original = originals.get(log.day)
        for day_input in _steps(original):
            if day_input.kind == "action":
                state, log = _apply_inputs(state, log, ctx, [day_input], notes)
            elif day_input.kind == "meeting":
                if state.meeting is not None:
                    state, log = _meet(state, log, ctx, day_input.meeting, notes)
            elif state.pending is not None:
                state, log = _choose(state, log, ctx, original, change, notes)
            elif original is not None and original.event is not None and change is not None and log.day > change[0]:
                notes.diverged_days.append(log.day)
        before = _failed_orders(original) if original is not None else []
        for text in _failed_orders(log):
            if text in before:
                before.remove(text)
            else:
                notes.skipped.append(SkippedInput(day=log.day, kind="order", text=text, reason="預約單沒有成交"))
        states.append(state)
        out_logs.append(log)
    closed, last_month, _ = days.close_month(state, ctx)
    months.append(last_month)
    states[-1] = closed
    return Route(states=states, logs=out_logs, months=months, notes=notes)


# ---------------------------------------------------------------- 比較


def _net_worth(state: DayState, ctx: DayContext) -> tuple[int, int]:
    """（持股市值, 淨值），以當天（休市時為最近交易日）的收盤計算。"""
    life = state.life
    value = sum(calc.money(h.shares * ctx.market.close(h.code, state.day)) for h in life.holdings)
    return value, life.cash + life.goal + life.other_assets + value - life.debt_total


def score_route(ctx: DayContext, start: LifeState, state: DayState, logs: list[DayLog], months: list[MonthLog],
                reason_grade: dict | None = None) -> Score:
    """依規則版本評分：規則檔有 scoring 時為四個面向（scoring.py），否則為五項燈號。months 至少一筆。"""
    rules = ctx.engine.rules
    if rules.scoring is not None:
        return scoring.score(scoring.score_input(ctx, start, state, logs, months, reason_grade), rules.scoring)
    items = review.indicators(months, start, state.life, rules)
    return Score(indicators=items, reference_grade=review.reference_grade(items, rules))


def route_end(route: Route, start: LifeState, ctx: DayContext, reason_grade: dict | None = None) -> RouteEnd:
    """一條路線的年終結果：沿用年終盤點的評分與參考等第。"""
    end = route.states[-1]
    result = score_route(ctx, start, end, route.logs, route.months, reason_grade)
    value, net = _net_worth(end, ctx)
    scored = ctx.engine.rules.scoring is not None and ctx.profile is not None
    return RouteEnd(**result.model_dump(), cash=end.life.cash, goal=end.life.goal, market_value=value,
                    debt_total=end.life.debt_total, net_worth=net,
                    emergency_months=route.months[-1].emergency_months,
                    savings_rate=scoring.average_savings(route.months),
                    deviated_months=sum(1 for m in route.months if m.deviated),
                    high_interest_left=end.life.high_interest_left,
                    requirements=life_checks(ctx.client, ctx.profile, route.months) if scored else [],
                    curve=[_net_worth(s, ctx)[1] for s in route.states])


def _sub(a: float | int | None, b: float | int | None, digits: int) -> float | None:
    """a − b（四捨五入）；任一邊沒有數字時為 None。"""
    return None if a is None or b is None else round(a - b, digits)


def diff(original: RouteEnd, alternative: RouteEnd) -> dict:
    """差額：一律是「如果當初 − 原本」（第 17.4.3 節）。

    規則版本 2 另有 points：四個面向與合計（total）的分數差。
    """
    pairs = list(zip(original.indicators, alternative.indicators, strict=True))
    lights = [{"key": o.key, "label": o.label, "original": o.light, "alternative": a.light}
              for o, a in pairs if o.light != a.light]
    data = {
        "emergency_months": _sub(alternative.emergency_months, original.emergency_months, 1),
        "savings_rate": _sub(alternative.savings_rate, original.savings_rate, 4),
        "execution_months": alternative.deviated_months - original.deviated_months,
        "high_interest_left": alternative.high_interest_left - original.high_interest_left,
        "net_worth": alternative.net_worth - original.net_worth,
        "net_worth_ratio": calc.ratio(alternative.net_worth / original.net_worth - 1) if original.net_worth > 0 else None,
        "lights_changed": lights,
        "grade_changed": original.reference_grade != alternative.reference_grade,
    }
    if original.total_points is not None:
        data["points"] = {o.key: _sub(a.value, o.value, 1) for o, a in pairs} | {
            "total": _sub(alternative.total_points, original.total_points, 1)}
    return data


def _same_end(route: Route, stored_end: DayState) -> bool:
    """照原本輸入重跑的年底狀態是否和存檔一致（帳面、統計與季度會議）。"""
    end = route.states[-1]
    return end.life == stored_end.life and end.stats == stored_end.stats and end.meetings == stored_end.meetings


def counterfactual(ctx: DayContext, day0: DayState, logs: list[DayLog], stored_end: DayState, day: int,
                   option_id: str, reason_grade: dict | None = None) -> Counterfactual:
    """「如果第 day 天改選 option_id」的一年（第 17.4 節）；參數不合法時丟出 ReplayError。

    reason_grade 為第 5 步的理由評分（規則版本 2 的評分用；兩條路線相同）。"""
    if not 1 <= day <= len(logs):
        raise ReplayError(f"沒有第 {day} 天的紀錄")
    original_log = logs[day - 1]
    if original_log.day != day or original_log.event is None:
        raise ReplayError(f"第 {day} 天沒有選擇事件")
    event = original_log.event
    if option_id == FREE_OPTION:
        raise ReplayError("平行人生不能改成「其他（自己寫）」")
    if option_id == event.option_id:
        raise ReplayError("請選一個和原本不同的選項")
    original = replay(ctx, day0, logs)
    pending = _pending_on(ctx, day0, original, day)
    if pending is None or option_id not in {o["id"] for o in pending.options}:
        raise ReplayError("這個事件沒有這個選項")
    alternative = replay(ctx, day0, logs, (day, option_id))
    start = day0.life
    orig_end, alt_end = (route_end(r, start, ctx, reason_grade) for r in (original, alternative))
    notes = alternative.notes
    replayed = original.notes
    exact = (notes.legacy_days == 0 and not replayed.defaults_used and not replayed.skipped
             and _same_end(original, stored_end))
    return Counterfactual(
        day=day, date=original_log.date_label, event_id=event.id, event_title=event.title,
        original_option={"id": event.option_id, "label": event.option_label},
        new_option={"id": option_id, "label": _option_label(pending, option_id)},
        original=orig_end, alternative=alt_end, diff=diff(orig_end, alt_end),
        diverged_days=sorted(set(notes.diverged_days)), defaults_used=notes.defaults_used,
        skipped=notes.skipped, legacy_days=notes.legacy_days, exact=exact,
    )


def _pending_on(ctx: DayContext, day0: DayState, route: Route, day: int) -> PendingChoice | None:
    """第 day 天開始時出現的選擇事件（重新開那一天，不套用選擇）。"""
    before = day0 if day == 1 else route.states[day - 2]
    return days.open_day(before, ctx).state.pending
