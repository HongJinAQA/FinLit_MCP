"""規則版本 2 的年終評分（docs/spec/architecture_client.md 第 5 節）：四個面向各 25 分，合計 100。

純函式：不呼叫 LLM、不連網、不讀寫資料庫。配分與門檻全部來自規則檔的 scoring 區塊。
不計花費多寡，也不看投資損益：這裡不讀市值、股利、已實現損益與淨值。
不適用的子項（例如 self 模式沒有客戶要求、舊規劃沒有理由評分）不計，同一面向的其他子項等比例放大。
"""

from collections.abc import Iterable

from pydantic import BaseModel

from shared import numbers
from shared.life import days, engine
from shared.life.days import DayContext, DayLog, DayState
from shared.life.models import FlagKey, LifeState, MeetingRecord, MonthLog
from shared.life.review import Indicator, Light, Score
from shared.life.rules import ScoringRules
from shared.plan import calc
from shared.plan.client import ClientInfo, life_checks
from shared.plan.models import PlanProfile

DIMENSIONS: dict[str, str] = {
    "client": "客戶目標與要求", "risk": "風險控管", "revision": "計畫修正", "reason": "理由品質",
}
# self 模式的面向名稱（第 14.3 節，D-205）：key 不變，規則檔、工具與提示詞都用 key
SELF_DIMENSIONS: dict[str, str] = {
    "client": "我的目標與在意的事", "risk": "風險控管", "revision": "計畫修正", "reason": "理由品質",
}
GRADE_PARTS = ("goal", "numbers", "tradeoff")     # 第 5 步理由評分的三項，各 0–2 分
# 會議理由有沒有說明某個落差（維持原計畫時）
FLAG_WORDS: dict[FlagKey, tuple[str, ...]] = {
    "requirement_unmet": ("要求", "聚會", "戶頭", "答應"),
    "emergency_down": ("預備金", "現金", "戶頭", "存款"),
    "goal_behind": ("目標", "進度", "落後"),
    "revolving": ("循環", "信用卡", "刷卡"),
    "high_interest_left": ("高利", "卡債", "負債", "還款", "還債"),
}
# 會議理由有沒有提到指標或要求
METRIC_WORDS = ("預備金", "儲蓄率", "負債", "卡債", "高利", "循環", "現金", "戶頭", "存款", "結餘", "目標", "要求", "進度",
                "分配", "聚會")


class Part(BaseModel):
    """一個子項：points 為 None 代表不適用（不計分，其他子項放大）。note 只說明次數與比例，不含金額。"""

    key: str
    label: str
    points: float | None
    max: float
    note: str = ""


class ScoreInput(BaseModel):
    """評分需要的資料；年度進行中時只有已經過完的月份與會議。"""

    profile: PlanProfile
    client: ClientInfo | None
    start: LifeState                        # 第 0 天的帳面（含一次性動用）
    end: LifeState
    months: list[MonthLog]
    logs: list[DayLog]
    meetings: list[MeetingRecord]
    planned_goal: int                       # 照自己的計畫（會議調整後用新計畫）到這個月底應有的目標儲蓄
    emergency_start: float | None
    emergency_target: float
    reason_grade: dict | None = None        # 第 5 步理由評分（flow.StepState.reason_grade）


def score_input(ctx: DayContext, start: LifeState, state: DayState, logs: list[DayLog], months: list[MonthLog],
                reason_grade: dict | None = None) -> ScoreInput:
    """由每日引擎的資料組出評分的輸入；start 為第 0 天的帳面，months 至少一筆。"""
    assert ctx.profile is not None
    outflow = engine.outflow(start, ctx.engine.living, ctx.plan.allocation.insurance)
    planned = start.goal
    for log in months:
        plan = ctx.plan.allocation
        for record in state.meetings:       # 季末會議的調整從下一個月起生效
            if record.data.month < log.month:
                plan = record.after
        planned += plan.goal
    return ScoreInput(profile=ctx.profile, client=ctx.client, start=start, end=state.life, months=months, logs=logs,
                      meetings=state.meetings, planned_goal=planned,
                      emergency_start=engine.emergency_months(start.cash, outflow),
                      emergency_target=days.target_months(ctx), reason_grade=reason_grade)


# ---------------------------------------------------------------- 客戶目標與要求


def _requirement_parts(inp: ScoreInput, s: ScoringRules) -> list[Part]:
    """每項要求：符合的月數 ÷ 月數。self 模式沒有要求，不列這個子項（不計分，畫面也不出現「客戶要求」）。"""
    if inp.client is None:
        return []
    top = s.client.requirement_points
    checks = life_checks(inp.client, inp.profile, inp.months)
    if not checks:
        return [Part(key="requirements", label="客戶要求", points=None, max=top * 2, note="沒有客戶要求")]
    return [Part(key=f"requirement:{c['id']}", label=f"要求「{c['text']}」", max=top,
                 points=top * c["months_met"] / c["months"], note=f"{c['months']} 個月中有 {c['months_met']} 個月符合")
            for c in checks]


def _goal_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """目標進度：對應有進度（依期限平均累積）與對自己計畫的進度；計畫沒有分配給目標時，兩者都用應有進度。"""
    top = s.client.goal_due_points + s.client.goal_plan_points
    goals = inp.profile.goals
    total = sum(g.amount for g in goals)
    if total <= 0:
        return Part(key="goal", label="目標進度", points=None, max=top, note="沒有設定目標")
    last = inp.months[-1]
    due = sum(g.amount * min(1.0, last.month / g.months) for g in goals)
    due_rate = min(1.0, max(0, last.goal_end) / due)
    planned = min(inp.planned_goal, total)
    plan_rate = min(1.0, max(0, last.goal_end) / planned) if planned > 0 else due_rate
    return Part(key="goal", label="目標進度", max=top,
                points=s.client.goal_due_points * due_rate + s.client.goal_plan_points * plan_rate,
                note=f"達到應有進度的 {due_rate * 100:.0f}%、自己計畫的 {plan_rate * 100:.0f}%")


def _values_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """在意的事：有符合選項的題目中，選了符合在意的事的比例；客戶看 client.values，self 看第 2 步勾的 profile.values。"""
    top = s.client.values_points
    wanted = set(inp.client.values) if inp.client else set(inp.profile.values)
    label = "客戶在意的事" if inp.client else "我在意的事"
    events = [log.event for log in inp.logs if log.event is not None and wanted & set(log.event.offered_tags)]
    if not events:
        return Part(key="values", label=label, points=None, max=top,
                    note="沒有相關的題目" if wanted else "第 2 步沒有勾選")
    chosen = sum(1 for e in events if wanted & set(e.tags))
    return Part(key="values", label=label, max=top, points=top * chosen / len(events),
                note=f"{len(events)} 題中有 {chosen} 題選了{label}")


# ---------------------------------------------------------------- 風險控管


def _emergency_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """緊急預備金：年底達目標月數為滿分，否則看比開始時多幾個月。"""
    r = s.risk
    now = inp.months[-1].emergency_months
    target = f"目標 {inp.emergency_target:g} 個月"
    if now is None:
        return Part(key="emergency", label="緊急預備金", points=r.emergency_points, max=r.emergency_points, note="沒有每月支出")
    if now >= inp.emergency_target:
        return Part(key="emergency", label="緊急預備金", points=r.emergency_points, max=r.emergency_points,
                    note=f"{now:.1f} 個月，達到{target}")
    change = round(now - (inp.emergency_start or 0), 2)
    points = next((step.points for step in r.emergency_steps if change >= step.min_change), 0.0)
    return Part(key="emergency", label="緊急預備金", points=points, max=r.emergency_points,
                note=f"{now:.1f} 個月，比開始時{'多' if change >= 0 else '少'} {abs(change):.1f} 個月（{target}）")


def _debt_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """高利負債：還清或沒有為滿分，否則依比開始時減少的比例。"""
    top, before, left = s.risk.high_interest_points, inp.start.high_interest_left, inp.end.high_interest_left
    if left <= 0:
        return Part(key="high_interest", label="高利負債", points=top, max=top, note="已還清" if before else "沒有高利負債")
    cut = max(0.0, 1 - left / before) if before else 0.0
    return Part(key="high_interest", label="高利負債", points=top * cut, max=top,
                note=f"比開始時減少 {cut * 100:.0f}%" if cut > 0 else "沒有減少")


def _months_text(months: list[int]) -> str:
    """「第 3、5 個月」。"""
    return f"第 {'、'.join(map(str, months))} 個月"


def _revolving_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """信用卡循環：每個動用的月份扣分。"""
    top = s.risk.revolving_points
    used = [m.month for m in inp.months if m.revolving_added > 0]
    return Part(key="revolving", label="信用卡循環", points=max(0.0, top - s.risk.revolving_penalty * len(used)), max=top,
                note=f"{_months_text(used)}動用循環" if used else "沒有動用")


def _fraud_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """詐騙：沒有被騙為滿分。"""
    top = s.risk.fraud_points
    hit = [b.month for m in inp.months for b in m.behaviors if b.id == "fraud_victim"]
    return Part(key="fraud", label="詐騙防範", points=0.0 if hit else top, max=top,
                note=f"{_months_text(hit)}受騙" if hit else "沒有受騙")


# ---------------------------------------------------------------- 計畫修正


def _explains(record: MeetingRecord) -> bool:
    """維持原計畫的理由有沒有說明當季的任何一項落差。"""
    return any(word in record.reason for flag in record.flags for word in FLAG_WORDS[flag])


def _meeting_name(inp: ScoreInput) -> str:
    """季度會議在評分中的稱呼：客戶模式「會議」，self 模式「自我檢視」（D-205）。"""
    return "會議" if inp.client is not None else "自我檢視"


def _meeting_part(record: MeetingRecord, s: ScoringRules, name: str = "會議") -> Part:
    """一次季度會議：依有沒有落差、維持或調整給分；只看決定和落差是否對應，不看調整之後的結果。"""
    r = s.revision
    if not record.flags:
        points, note = (r.keep_no_gap, "沒有落差，維持") if record.decision == "keep" else (r.adjust_no_gap, "沒有落差，調整")
    elif record.decision == "adjust":
        points, note = ((r.adjust_helped, "有落差，調整並增加相關用途") if record.resolved_flags
                        else (r.adjust_other, "有落差，調整沒有增加相關用途"))
    elif record.resolved_flags:         # 維持但提前還款處理了落差（客戶模式，architecture_client.md 第 12.5 節）
        points, note = r.adjust_helped, "有落差，維持並提前還款"
    else:
        points, note = ((r.keep_explained, "有落差，維持並說明原因") if _explains(record) else (r.keep_with_gap, "有落差，維持"))
    return Part(key=f"meeting:{record.quarter}", label=f"第 {record.quarter} 次{name}的決定", points=points,
                max=r.meeting_points, note=note)


def _deviation_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """會議以外偏離計畫的月數（含單筆超出計畫的選擇）；客戶模式不計（architecture_client.md 第 12.6 節）。"""
    r = s.revision
    if inp.client is not None:
        return Part(key="deviation", label="會議以外照計畫執行", points=None, max=r.deviation_points,
                    note="客戶模式只在季度會議調整計畫，不計")
    off = [m.month for m in inp.months if m.deviated]
    points = next((step.points for step in r.deviation_steps if len(off) <= step.max_months), 0.0)
    return Part(key="deviation", label="會議以外照計畫執行", points=points, max=r.deviation_points,
                note=f"{_months_text(off)}偏離計畫" if off else "每個月都照計畫")


# ---------------------------------------------------------------- 理由品質


def _plan_reason_part(inp: ScoreInput, s: ScoringRules) -> Part:
    """第 5 步的理由評分（目標、數字、取捨各 0–2 分）換算成配分；舊規劃沒有評分時不計。"""
    r, grade = s.reason, inp.reason_grade or {}
    got = [grade.get(k) for k in GRADE_PARTS]
    if any(not isinstance(v, (int, float)) for v in got):
        return Part(key="plan_reason", label="規劃書的理由", points=None, max=r.plan_points, note="沒有理由評分")
    total = min(sum(got), r.plan_grade_max)
    return Part(key="plan_reason", label="規劃書的理由", points=r.plan_points * total / r.plan_grade_max, max=r.plan_points,
                note=f"理由評分 {total:g}／{r.plan_grade_max:g} 分")


def _meeting_values(record: MeetingRecord) -> list[float]:
    """會議當天畫面上看得到的數字（不含 0）：理由引用的數字要和其中之一相符。"""
    d = record.data
    base: Iterable[float | int | None] = (
        d.emergency_months_start, d.emergency_months_now, d.emergency_target_months, d.savings_rate_avg, d.cash, d.goal,
        d.debt_total, d.high_interest_left, d.surplus, d.auto_count, record.before.total(), record.after.total(),
        *record.before.model_dump().values(), *record.after.model_dump().values(),
        *(v for g in d.goals for v in (g["progress"], g["expected"])),
        *(v for c in d.requirements for v in (c["months_met"], c["months"] - c["months_met"])),
        *(v for c in d.requirements for v in numbers.numbers_in_data(c["text"])),
    )
    return [float(v) for v in base if v]


def numbers_match(record: MeetingRecord, rel_tol: float) -> bool:
    """理由有引用數字，而且至少一半和當季數據相符（「第 n 次」「第 n 個月」不算數字）。"""
    cited = numbers.extract_numbers(record.reason)
    values = _meeting_values(record)
    good = sum(1 for m in cited if any(numbers.matches(m, v, rel_tol=rel_tol, money_abs=1.0) for v in values))
    return good > 0 and good * 2 >= len(cited)


def _meeting_reason_part(record: MeetingRecord, inp: ScoreInput, s: ScoringRules) -> Part:
    """一次會議的理由：字數、提到指標或要求、引用的數字和當季數據相符。"""
    r = s.reason
    words = (*METRIC_WORDS, *(g.name for g in inp.profile.goals))
    checks = ((len(record.reason) >= r.min_length, r.length_points, "寫得夠完整"),
              (any(w in record.reason for w in words), r.mention_points, "提到指標或要求"),
              (numbers_match(record, r.number_tolerance), r.number_points, "數字和當季數據相符"))
    missing = [text for ok, _, text in checks if not ok]
    return Part(key=f"meeting_reason:{record.quarter}", label=f"第 {record.quarter} 次{_meeting_name(inp)}的理由",
                max=r.meeting_points,
                points=sum(points for ok, points, _ in checks if ok),
                note="沒有做到：" + "、".join(missing) if missing else "三項都有做到")


def _pending(label: str, key: str, top: float) -> Part:
    """還沒有開過會議時的子項（年度進行中）。"""
    return Part(key=key, label=label, points=None, max=top, note="還沒開過會議")


# ---------------------------------------------------------------- 合計


def _light(points: float, s: ScoringRules) -> Light:
    """依面向的分數亮燈。"""
    if points >= s.light_green_from:
        return "green"
    return "yellow" if points >= s.light_yellow_from else "red"


def _dimension(key: str, parts: list[Part], s: ScoringRules, names: dict[str, str] = DIMENSIONS) -> Indicator | None:
    """把適用的子項等比例放大到面向的滿分；全部不適用時為 None。"""
    top = sum(p.max for p in parts if p.points is not None)
    if top <= 0:
        return None
    scale = s.dimension_points / top
    value = round(sum(p.points for p in parts if p.points is not None) * scale, 1)
    items = [{"key": p.key, "label": p.label, "points": None if p.points is None else round(p.points * scale, 1),
              "max": None if p.points is None else round(p.max * scale, 1), "note": p.note} for p in parts]
    return Indicator(key=key, label=names[key], value=value, light=_light(value, s), detail={"items": items})


def grade_for(total: float, top: float, s: ScoringRules) -> str:
    """參考等第：合計換算成滿分 100 後，由上而下第一個符合的。"""
    percent = round(total / top * 100, 4) if top else 0.0
    return next((g.grade for g in s.grades if percent >= g.min_points), s.grades[-1].grade)


def score(inp: ScoreInput, s: ScoringRules) -> Score:
    """四個面向、合計與參考等第；整個面向都不適用時（例如第一次會議前的理由品質）不列入，滿分跟著減少。"""
    held, name = inp.meetings, _meeting_name(inp)
    names = DIMENSIONS if inp.client is not None else SELF_DIMENSIONS
    parts = {
        "client": [*_requirement_parts(inp, s), _goal_part(inp, s), _values_part(inp, s)],
        "risk": [_emergency_part(inp, s), _debt_part(inp, s), _revolving_part(inp, s), _fraud_part(inp, s)],
        "revision": [*([_meeting_part(m, s, name) for m in held]
                       or [_pending(f"季度{name}的決定", "meetings", s.revision.meeting_points)]),
                     _deviation_part(inp, s)],
        "reason": [_plan_reason_part(inp, s), *([_meeting_reason_part(m, inp, s) for m in held]
                                                or [_pending(f"季度{name}的理由", "meeting_reasons", s.reason.meeting_points)])],
    }
    items = [d for key, rows in parts.items() if (d := _dimension(key, rows, s, names)) is not None]
    total = round(sum(float(d.value or 0) for d in items), 1)
    top = s.dimension_points * len(items)
    return Score(indicators=items, total_points=total, max_points=top, reference_grade=grade_for(total, top, s))


def average_savings(months: list[MonthLog]) -> float | None:
    """平均儲蓄率（平行人生的對照用，不計分）。"""
    rates = [m.savings_rate for m in months if m.savings_rate is not None]
    return calc.ratio(sum(rates) / len(rates)) if rates else None


__all__ = ["DIMENSIONS", "SELF_DIMENSIONS", "ScoreInput", "average_savings", "grade_for", "numbers_match", "score", "score_input"]
