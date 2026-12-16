"""季度會議（docs/spec/architecture_client.md 第 4.5 節）：當季數據、落差旗標與會議的決定。

純函式：不呼叫 LLM、不連網、不讀寫資料庫。旗標由程式判斷，只描述落差，不說應該維持或調整。
"""

from collections import Counter

from shared.life import days, engine
from shared.life.days import ActionRecord, DayContext, DayError, DayInput, DayLine, DayLog, DayState
from shared.life.models import (
    FlagKey,
    HighInterest,
    LifeState,
    MeetingInput,
    MeetingRecord,
    MonthMark,
    QuarterData,
)
from shared.plan import calc
from shared.plan.client import life_checks
from shared.plan.models import Allocation, PlanProfile

REASON_MIN, REASON_MAX = 4, 200
EMERGENCY_DROP = 0.3             # 預備金月數比上次會議少這麼多時算落差
GOAL_BEHIND = 0.9                # 目標儲蓄低於應有進度的比例時算落差
TOP_AUTO = 2
FLAG_LABELS: dict[str, str] = {
    "requirement_unmet": "有月份沒有符合客戶的要求",
    "emergency_down": "預備金月數減少",
    "goal_behind": "目標儲蓄落後進度",
    "revolving": "這一季動用了信用卡循環",
    "high_interest_left": "高利負債沒有減少",
}
DECISION_LABELS = {"keep": "維持原計畫", "adjust": "調整計畫"}


def meeting_name(client: bool) -> str:
    """季度會議的名稱：客戶模式「季度會議」，self 模式「季度自我檢視」（architecture_client.md 第 13.8 節）。"""
    return "季度會議" if client else "季度自我檢視"


def _start_point(state: DayState, ctx: DayContext) -> tuple[float | None, int]:
    """比較的起點：上次會議（第一次為開始時）的（預備金月數, 高利負債餘額）。"""
    if state.meetings:
        last = state.meetings[-1].data
        return last.emergency_months_now, last.high_interest_left
    assert ctx.profile is not None
    life: LifeState = engine.start_state(ctx.profile, ctx.engine.plan_rules, ctx.plan.withdrawal)
    outflow = engine.outflow(life, ctx.engine.living, ctx.plan.allocation.insurance)
    return engine.emergency_months(life.cash, outflow), life.high_interest_left


def _quarter_marks(state: DayState, ctx: DayContext, quarter: int) -> list[MonthMark]:
    """這一季的月份重點；本月還沒月結，以今天的帳面試算月結（不改變 state）。"""
    closed, _, _ = days.close_month(state, ctx)
    return [m for m in closed.marks if (m.month - 1) // 3 + 1 == quarter]


def goal_progress(profile: PlanProfile, saved: int, month: int) -> tuple[list[dict], bool]:
    """每個目標的進度與應有進度（依期限平均累積；目標儲蓄依目標順序累加），以及整體是否落後。"""
    rows, before, due = [], 0, 0.0
    for goal in profile.goals:
        expected = min(1.0, month / goal.months)
        progress = min(1.0, max(0, saved - before) / goal.amount) if goal.amount else 1.0
        rows.append({"name": goal.name, "progress": calc.ratio(progress), "expected": calc.ratio(expected)})
        before += goal.amount
        due += goal.amount * expected
    return rows, bool(rows) and saved < due * GOAL_BEHIND


def _high_interest(start: int, now: int) -> HighInterest:
    """高利負債和上次會議相比的狀態。"""
    if now == 0:
        return "cleared" if start > 0 else "none"
    return "reduced" if now < start else "not_reduced"


def quarter_data(state: DayState, ctx: DayContext, quarter: int) -> QuarterData:
    """第 quarter 次會議當天的數據與落差旗標；不含投資漲跌。"""
    marks = _quarter_marks(state, ctx, quarter)
    assert ctx.profile is not None and marks
    life = state.life
    month = marks[-1].month
    start_months, start_high = _start_point(state, ctx)
    now = engine.emergency_months(life.cash, days.monthly_outflow(state, ctx))
    rates = [m.savings_rate for m in marks if m.savings_rate is not None]
    checks = life_checks(ctx.client, ctx.profile, marks)
    goals, behind = goal_progress(ctx.profile, life.goal, month)
    high = _high_interest(start_high, life.high_interest_left)
    flags: list[tuple[FlagKey, bool]] = [
        ("requirement_unmet", any(not c["met"] for c in checks)),
        ("emergency_down", start_months is not None and now is not None
         and round(start_months - now, 4) >= EMERGENCY_DROP),
        ("goal_behind", behind),
        ("revolving", any(m.revolving_added > 0 for m in marks)),
        ("high_interest_left", high == "not_reduced"),
    ]
    auto: Counter[str] = Counter()
    for mark in marks:
        auto.update(mark.auto)
    titles = {e.id: e.title for e in [*ctx.env.random_events, *ctx.env.fixed_events]}
    top = sorted(auto.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_AUTO]
    return QuarterData(
        quarter=quarter, month=month, emergency_months_start=start_months, emergency_months_now=now,
        emergency_target_months=days.target_months(ctx),
        savings_rate_avg=calc.ratio(sum(rates) / len(rates)) if rates else None, high_interest=high,
        high_interest_left=life.high_interest_left, requirements=checks, goals=goals,
        flags=[key for key, on in flags if on], auto_count=sum(auto.values()), auto_top=[titles.get(k, k) for k, _ in top],
        cash=life.cash, goal=life.goal, debt_total=life.debt_total, surplus=days.current_surplus(state, ctx),
        allocation=state.allocation)


# ---------------------------------------------------------------- 會議的決定


def _requirements_helped(data: QuarterData, ctx: DayContext, before: Allocation, after: Allocation) -> bool:
    """每一項沒有符合的要求，新的分配是否都朝符合的方向調整。"""
    unmet = {c["id"] for c in data.requirements if not c["met"]}
    for r in (ctx.client.requirements if ctx.client else []):
        if r.id not in unmet:
            continue
        if r.kind == "monthly_reserve":
            helped = data.surplus - after.total() >= r.amount
        elif r.kind == "min_cash":      # 沒有分配出去的錢也會留在戶頭
            helped = after.emergency > before.emergency or after.total() < before.total()
        elif r.kind == "goal_deadline":
            helped = after.goal > before.goal
        else:
            value = getattr(after, str(r.slot))
            helped = value >= r.amount if r.kind == "slot_min" else value <= r.amount
        if not helped:
            return False
    return True


def resolved_flags(data: QuarterData, ctx: DayContext, before: Allocation, after: Allocation,
                   prepaid: int = 0) -> list[FlagKey]:
    """這次調整有增加相關用途、或提前還款（prepaid > 0）處理了的落差；維持且沒有提前還款時為空。

    提前還高利負債算處理了「高利負債沒有減少」與「動用信用卡循環」（architecture_client.md 第 12.5 節）。
    """
    if after == before and prepaid <= 0:
        return []
    more_cash = after.emergency > before.emergency or after.total() < before.total()
    helped: dict[FlagKey, bool] = {
        "requirement_unmet": after != before and _requirements_helped(data, ctx, before, after),
        "emergency_down": more_cash,
        "goal_behind": after.goal > before.goal,
        "revolving": more_cash or after.debt_extra > before.debt_extra or prepaid > 0,
        "high_interest_left": after.debt_extra > before.debt_extra or prepaid > 0,
    }
    return [key for key in data.flags if helped[key]]


def _check_prepay(state: DayState, answer: MeetingInput, ctx: DayContext) -> None:
    """會議中提前還款的檢查（第 12.5 節）：只在客戶模式、只能還高利負債、不超過現金與該筆餘額；不合法時丟出 DayError。"""
    if ctx.client is None:
        raise DayError("自我檢視時可以隨時在「存錢與還款」還款")
    debt = next((d for d in state.life.debts if d.name == answer.prepay_debt), None)
    if debt is None or not debt.high_interest:
        raise DayError("只能提前還高利負債")
    if answer.prepay > state.life.cash:
        raise DayError(f"現金只有 {state.life.cash:,} 元")
    if answer.prepay > debt.balance:
        raise DayError(f"「{debt.name}」只剩 {debt.balance:,} 元")


def resolve_meeting(state: DayState, log: DayLog, answer: MeetingInput, ctx: DayContext) -> tuple[DayState, DayLog]:
    """完成今天的季度會議；調整時每月分配與目前同意的計畫一起更新（下一個發薪日起生效）。不可行時丟出 DayError。"""
    if state.meeting is None:
        raise DayError("今天沒有季度會議")
    reason = answer.reason.strip()
    if not REASON_MIN <= len(reason) <= REASON_MAX:
        raise DayError(f"請用 {REASON_MIN}–{REASON_MAX} 個字寫下理由")
    if answer.prepay > 0:
        _check_prepay(state, answer, ctx)
    data = quarter_data(state, ctx, state.meeting)      # 落差在提前還款之前判斷（開會時看到的數字）
    before = after = state.allocation
    if answer.decision == "adjust":
        if answer.allocation is None or answer.allocation == before:
            raise DayError("請輸入和目前不同的分配，或選擇維持原計畫")
        limit = max(0, data.surplus)
        if answer.allocation.total() > limit:
            raise DayError(f"分配合計 {answer.allocation.total():,} 元超過目前每月結餘 {limit:,} 元")
        after = answer.allocation
    state, log = state.model_copy(deep=True), log.model_copy(deep=True)
    prepaid = 0
    if answer.prepay > 0:
        prepaid = -days._repay(state, answer.prepay_debt, answer.prepay).amount   # 不超過現金，不會觸發 _settle_negative
    state.meetings.append(MeetingRecord(quarter=data.quarter, decision=answer.decision, reason=reason, before=before,
                                        after=after, flags=data.flags, data=data,
                                        resolved_flags=resolved_flags(data, ctx, before, after, prepaid),
                                        prepaid=prepaid, prepay_debt=answer.prepay_debt if prepaid else None))
    if answer.decision == "adjust":
        state.allocation = state.plan_allocation = after
    state.meeting = None
    text = f"第 {data.quarter} 次{meeting_name(ctx.client is not None)}：{DECISION_LABELS[answer.decision]}"
    if prepaid:
        text += f"；{days.client_name(ctx)}照你的建議，提前還「{answer.prepay_debt}」{prepaid:,} 元"
    log.actions.append(ActionRecord(kind="meeting", text=text))
    log.lines.append(DayLine(text=text, kind="action"))
    log.inputs.append(DayInput(kind="meeting", meeting=answer.model_copy(deep=True)))
    return state, log
