"""規則版本 2 的四個評分面向（docs/spec/architecture_client.md 第 5 節；純引擎，不用資料庫、不連網）。"""

from functools import lru_cache

import pytest

from shared.life import engine, rules, scoring
from shared.life.models import BehaviorEvent, LifeDebt, MeetingRecord
from shared.life.review import Indicator
from shared.plan.models import Allocation
from tests.life_v2_helpers import CLIENTS, SELF, YearRun, adjust_when_flagged, keep_same, score_of, simulate_year

RULES = rules.load_rules("rules/life_rules_2026_2.yaml")
S = RULES.scoring
GRADE = {"goal": 2, "numbers": 1, "tradeoff": 1, "feedback": "x", "by": "rule"}


@lru_cache(maxsize=8)
def _year(persona: str) -> YearRun:
    """固定的一年（只讀取，不修改）。"""
    return simulate_year(persona, "score", "balanced", adjust_when_flagged)


def _input(persona: str = "plan_xiaochen", grade: dict | None = GRADE) -> scoring.ScoreInput:
    """可以修改的評分輸入。"""
    run = _year(persona)
    return scoring.score_input(run.ctx, run.day0.life, run.states[-1], run.logs, run.months, grade).model_copy(deep=True)


def _dim(inp: scoring.ScoreInput, key: str) -> Indicator:
    """某個面向。"""
    return next(i for i in scoring.score(inp, S).indicators if i.key == key)


def _item(inp: scoring.ScoreInput, dim: str, key: str) -> dict:
    """某個子項。"""
    return next(i for i in _dim(inp, dim).detail["items"] if i["key"] == key)


def _record(reason: str = "照計畫", decision: str = "keep", flags: tuple[str, ...] = (), helped: tuple[str, ...] = ()) -> MeetingRecord:
    """以固定一年的第 1 次會議為底的紀錄。"""
    base = _year("plan_xiaochen").meetings[0]
    return base.model_copy(update={"reason": reason, "decision": decision, "flags": list(flags),
                                   "resolved_flags": list(helped)})


# ---------------------------------------------------------------- 規則檔與合計


def test_rules_hold_every_number_and_version_one_has_no_scoring() -> None:
    """版本 2 有 scoring，各面向的配分合計為 25；版本 1 沒有，也不比較每一種用途。"""
    old = rules.load_rules("rules/life_rules_2026.yaml")
    assert old.scoring is None and old.use_deviation_rate is None and old.lights and old.grades
    assert S is not None and not RULES.lights
    c, k, v, r = S.client, S.risk, S.revision, S.reason
    assert c.requirement_points * 2 + c.goal_due_points + c.goal_plan_points + c.values_points == 25
    assert k.emergency_points + k.high_interest_points + k.revolving_points + k.fraud_points == 25
    assert v.meeting_points * 3 + v.deviation_points == 25 and r.plan_points + r.meeting_points * 3 == 25
    with pytest.raises(ValueError):
        rules.LifeRules(**(old.model_dump() | {"lights": {}, "grades": []}))


@pytest.mark.parametrize(("total", "grade"), [(100, "A"), (85, "A"), (84.9, "B"), (70, "B"), (69.9, "C"), (50, "C"),
                                              (49.9, "D"), (0, "D")])
def test_grade_boundaries(total: float, grade: str) -> None:
    """參考等第依合計；滿分不足 100 時先換算。"""
    assert scoring.grade_for(total, 100, S) == grade
    assert scoring.grade_for(total * 0.75, 75, S) == grade


def test_dimensions_sum_to_total_and_items_have_no_amounts() -> None:
    """面向分數＝子項合計、合計＝四個面向；燈號依 20／12.5 分；說明不含金額。"""
    result = score_of(_year("plan_amei"), GRADE)
    assert [i.key for i in result.indicators] == ["client", "risk", "revision", "reason"] and result.max_points == 100
    assert result.total_points == pytest.approx(sum(i.value for i in result.indicators), abs=0.01)
    for dim in result.indicators:
        items = dim.detail["items"]
        assert dim.value == pytest.approx(sum(i["points"] for i in items if i["points"] is not None), abs=0.3)
        assert all(set(i) == {"key", "label", "points", "max", "note"} and "元" not in i["note"] for i in items)
        assert dim.light == ("green" if dim.value >= 20 else "yellow" if dim.value >= 12.5 else "red")


# ---------------------------------------------------------------- 客戶目標與要求


def test_requirements_goal_and_values() -> None:
    """要求依符合的月數、目標依應有進度 2 分與計畫進度 3 分、在意的事依題數比例。"""
    inp = _input()
    floor = inp.client.requirements[1]
    for log in inp.months:
        log.cash_end = floor.amount if log.month <= 9 else floor.amount - 1
    part = _item(inp, "client", f"requirement:{floor.id}")
    assert part["points"] == 5.2 and part["note"] == "12 個月中有 9 個月符合"     # 7 × 9 ÷ 12

    inp.planned_goal, inp.months[-1].goal_end = 40000, 30000      # 應有進度 60,000 → 50%；計畫 40,000 → 75%
    assert _item(inp, "client", "goal")["points"] == pytest.approx(2 * 0.5 + 3 * 0.75, abs=0.06)
    inp.planned_goal = 0                                          # 計畫沒有分配給目標：只看應有進度
    assert _item(inp, "client", "goal")["points"] == 2.5

    events = [log.event for log in inp.logs if log.event is not None]
    for e in events:
        e.tags, e.offered_tags = ["fun"], ["fun"]                 # 小陳不在意：不算有這種選項
    for e in events[:4]:
        e.offered_tags = ["growth", "fun"]
    events[0].tags = ["growth"]
    assert _item(inp, "client", "values")["points"] == 1.5 and "4 題中有 1 題" in _item(inp, "client", "values")["note"]


def test_planned_goal_follows_the_adjusted_plan() -> None:
    """會議調整後，對自己計畫的進度從下一個月起用新計畫。"""
    run = _year("plan_xiaochen")
    state = run.states[-1].model_copy(deep=True)
    for m in state.meetings:
        m.after = Allocation(goal=1000)
    inp = scoring.score_input(run.ctx, run.day0.life, state, run.logs, run.months)
    assert inp.planned_goal == run.day0.life.goal + run.ctx.plan.allocation.goal * 3 + 1000 * 9


# ---------------------------------------------------------------- 風險控管


@pytest.mark.parametrize(("start", "end", "points"), [(1.0, 3.0, 10), (4.0, 3.0, 10), (1.0, 1.8, 10), (1.0, 1.79, 7),
                                                      (1.0, 1.3, 7), (1.0, 1.0, 5), (1.0, 0.5, 2), (1.0, 0.49, 0)])
def test_emergency_points(start: float, end: float, points: float) -> None:
    """年底達目標（3 個月）滿分，否則看比開始時多幾個月。"""
    inp = _input()
    inp.emergency_start, inp.months[-1].emergency_months = start, end
    assert _item(inp, "risk", "emergency")["points"] == points


def test_debt_revolving_and_fraud_points() -> None:
    """高利負債依減少比例；循環每個月扣 2.5 分；受騙為 0 分。"""
    def debt(balance: int) -> list[LifeDebt]:
        return [LifeDebt(name="卡債", balance=balance, annual_rate=0.15, min_payment=2000, high_interest=True)]

    inp = _input()
    for before, left, points in ((40000, 0, 5), (0, 0, 5), (40000, 10000, 3.8), (40000, 50000, 0), (0, 5000, 0)):
        inp.start.debts, inp.end.debts = debt(before), debt(left)
        assert _item(inp, "risk", "high_interest")["points"] == points
    for used, points in ((0, 5), (1, 2.5), (2, 0), (3, 0)):
        for log in inp.months:
            log.revolving_added = 1000 if log.month <= used else 0
        assert _item(inp, "risk", "revolving")["points"] == points
    for log in inp.months:
        log.behaviors = []
    assert _item(inp, "risk", "fraud")["points"] == 5
    inp.months[8].behaviors = [BehaviorEvent(id="fraud_victim", month=9)]
    assert _item(inp, "risk", "fraud") | {"key": ""} == {"key": "", "label": "詐騙防範", "points": 0, "max": 5, "note": "第 9 個月受騙"}


# ---------------------------------------------------------------- 計畫修正


@pytest.mark.parametrize(("record", "points"), [
    (("照計畫", "keep", (), ()), 5),
    (("照計畫", "adjust", (), ()), 4),
    (("照計畫", "adjust", ("goal_behind",), ("goal_behind",)), 5),
    (("照計畫", "adjust", ("goal_behind",), ()), 3),
    (("照計畫走", "keep", ("emergency_down",), ()), 2),
    (("預備金變少是因為看牙", "keep", ("emergency_down",), ()), 3),
    (("目標先不管", "keep", ("emergency_down",), ()), 2),           # 說的不是這一季的落差
    (("照計畫走", "keep", ("high_interest_left",), ("high_interest_left",)), 5),   # 維持＋提前還款（K10，第 12.5 節）
])
def test_meeting_decision_points(record: tuple, points: float) -> None:
    """有沒有落差 × 維持或調整：self 模式為原始分數；客戶模式不計偏離子項，每次會議放大 25 ÷ 15（第 12.6 節）。"""
    own, client = _input(SELF), _input()
    own.meetings[0] = client.meetings[0] = _record(*record)
    assert _item(own, "revision", "meeting:1")["points"] == points
    assert _item(client, "revision", "meeting:1")["points"] == round(points * 25 / 15, 1)


def test_deviation_months() -> None:
    """self 模式會議外偏離的月數：≤ 1 為 10 分、≤ 3 為 6 分、其他 2 分；客戶模式不計（第 12.6 節）。"""
    inp, client = _input(SELF), _input()
    for months, points in ((0, 10), (1, 10), (2, 6), (3, 6), (4, 2), (12, 2)):
        for log in [*inp.months, *client.months]:
            log.deviated = log.month <= months
        assert _item(inp, "revision", "deviation")["points"] == points
        assert _item(client, "revision", "deviation") | {"key": ""} == {
            "key": "", "label": "會議以外照計畫執行", "points": None, "max": None, "note": "客戶模式只在季度會議調整計畫，不計"}


def test_client_revision_is_three_meetings_rescaled_to_25() -> None:
    """客戶模式：3 次會議都 5 分時「計畫修正」為 25 分，每次會議滿分 8.3 分；self 模式保留偏離子項（第 12.6 節）。"""
    inp = _input()
    inp.meetings = [m.model_copy(update={"decision": "keep", "flags": [], "resolved_flags": []}) for m in inp.meetings]
    dim = _dim(inp, "revision")
    assert len(inp.meetings) == 3 and dim.value == 25
    assert [i["max"] for i in dim.detail["items"]] == [8.3, 8.3, 8.3, None]
    own = _dim(_input(SELF), "revision").detail["items"]
    assert own[-1]["key"] == "deviation" and own[-1]["max"] == 10


def test_moving_money_between_uses_is_a_deviation_only_in_version_two() -> None:
    """合計不變、只在用途之間搬動：版本 2 算偏離，版本 1 不算；小幅調整都不算。"""
    old = rules.load_rules("rules/life_rules_2026.yaml")
    plan = Allocation(goal=4500, invest=1000, emergency=2500)
    moved, small = Allocation(goal=1000, invest=1000, emergency=6000), Allocation(goal=4100, invest=1000, emergency=2900)
    assert engine.deviated(plan, moved, RULES) and not engine.deviated(plan, moved, old)
    assert not engine.deviated(plan, small, RULES) and not engine.deviated(plan, plan, RULES)
    assert engine.deviated(plan, Allocation(goal=1000), RULES) and engine.deviated(plan, Allocation(goal=1000), old)


# ---------------------------------------------------------------- 理由品質


def test_plan_reason_converts_to_thirteen_points() -> None:
    """第 5 步理由評分 0–6 分換算成 13 分。"""
    for grade, points in ((GRADE, 8.7), ({"goal": 2, "numbers": 2, "tradeoff": 2}, 13), ({"goal": 0, "numbers": 0, "tradeoff": 0}, 0)):
        assert _item(_input(grade=grade), "reason", "plan_reason")["points"] == points


def test_meeting_reason_points() -> None:
    """字數 1 分、提到指標或要求 1.5 分、引用的數字和當季數據相符 1.5 分。"""
    data = _year("plan_xiaochen").meetings[0].data
    now = data.emergency_months_now
    cases = {"再看看": 0, "先維持看看接下來的狀況": 1, "預備金不夠": 1.5, "客戶的預備金還不到目標，先維持": 2.5,
             f"預備金有 {now:g} 個月，先維持原本的計畫": 4, f"戶頭有 {data.cash:,} 元，還在客戶的要求以上": 4,
             "預備金有 97.3 個月，先維持原本的計畫": 2.5, "第 1 次會議，目標的進度還可以": 2.5}
    inp = _input()
    for text, points in cases.items():
        inp.meetings[0] = _record(text)
        assert _item(inp, "reason", "meeting_reason:1")["points"] == points, text
    stuffed = _record(f"預備金 {now:g} 個月、91.7 個月、92.7 個月、93.7 個月")       # 亂填一堆數字不算相符
    assert not scoring.numbers_match(stuffed, S.reason.number_tolerance)


# ---------------------------------------------------------------- 不適用的子項


def test_missing_parts_are_dropped_and_rescaled() -> None:
    """舊規劃沒有理由評分：三次會議放大到 25 分；self 模式沒有要求、也沒有勾在意的事：目標進度放大到 25 分。

    self 模式不列「客戶要求」子項（K12，畫面不出現「客戶」）。"""
    inp = _input(grade=None)
    dim = _dim(inp, "reason")
    plan, *rest = dim.detail["items"]
    assert plan["points"] is None and plan["max"] is None and plan["note"] == "沒有理由評分"
    assert [i["max"] for i in rest] == [8.3, 8.3, 8.3]
    raw = sum(i["points"] for i in _dim(_input(), "reason").detail["items"][1:])
    assert dim.value == pytest.approx(raw * 25 / 12, abs=0.1)
    assert _dim(_input(grade={"feedback": "x"}), "reason").value == dim.value       # 欄位不完整也視為沒有

    own = _input(SELF)
    items = {i["key"]: i for i in _dim(own, "client").detail["items"]}
    assert "requirements" not in items and items["values"]["points"] is None and items["goal"]["max"] == 25
    assert items["values"]["label"] == "我在意的事" and items["values"]["note"] == "第 2 步沒有勾選"
    assert scoring.score(own, S).max_points == 100
    own.profile.goals = []                                        # 連目標都沒有：整個面向不列入，等第依比例換算
    result = scoring.score(own, S)
    assert [i.key for i in result.indicators] == ["risk", "revision", "reason"] and result.max_points == 75


def test_provisional_score_before_the_first_meeting() -> None:
    """年度進行中：只有 1 個月、還沒開會時也能算。客戶模式第一次會議前「計畫修正」整個不列入（第 12.6 節）。"""
    def early(inp: scoring.ScoreInput) -> list[str]:
        inp.months, inp.meetings, inp.logs = inp.months[:1], [], inp.logs[:31]
        result = scoring.score(inp, S)
        assert result.max_points == 25 * len(result.indicators)
        return [i.key for i in result.indicators]

    assert early(_input(SELF, grade=None)) == ["client", "risk", "revision"]
    assert early(_input(grade=None)) == ["client", "risk"]
    assert early(_input()) == ["client", "risk", "reason"]


def test_investment_result_does_not_change_the_score() -> None:
    """決定與現金相同、行情不同：分數完全相同。"""
    base, other = _input("plan_zhiming"), _input("plan_zhiming")
    for i, log in enumerate(other.months):
        log.market_value, log.net_worth, log.dividends = 900000 + i, -500000, 70000
    for h in other.end.holdings:
        h.cost_total *= 9
    other.end.realized_pl, other.end.cum_dividends = -80000, 50000
    assert scoring.score(base, S) == scoring.score(other, S)


# ---------------------------------------------------------------- 策略（第 8 節 K6 驗收）

SEEDS = range(10)
STRATEGIES = {"cheapest_keep": ("cheapest", keep_same), "balanced": ("balanced", adjust_when_flagged),
              "expensive": ("expensive", keep_same), "random": ("random", keep_same)}


@pytest.mark.parametrize("persona", CLIENTS)
def test_cheapest_or_most_expensive_is_never_the_best_strategy(persona: str) -> None:
    """理由完全相同時，「一律最便宜、會議一律維持」與「一律最貴」都不是平均最高分的策略；認真的規劃師多數種子較高。"""
    totals = {name: [score_of(simulate_year(persona, seed, pick, decide), GRADE).total_points for seed in SEEDS]
              for name, (pick, decide) in STRATEGIES.items()}
    mean = {name: sum(v) / len(v) for name, v in totals.items()}
    assert max(mean, key=mean.get) not in ("cheapest_keep", "expensive"), mean
    assert mean["balanced"] > mean["cheapest_keep"] > mean["expensive"], mean
    wins = sum(a > b for a, b in zip(totals["balanced"], totals["cheapest_keep"], strict=True))
    assert wins > len(SEEDS) / 2, (wins, mean)


# ---------------------------------------------------------------- self 模式的標籤與子項（K12）


def test_self_labels_and_values_part_with_picked_values() -> None:
    """self：面向「我的目標與在意的事」；有勾在意的事時 values 子項有分數、標籤「我在意的事」；
    會議子項為「第 n 次自我檢視的決定／理由」；全部標籤與說明都沒有「客戶」。客戶模式照舊。"""
    own = _input(SELF)
    own.profile.values = ["family", "health", "stability"]
    result = scoring.score(own, S)
    client = _dim(own, "client")
    assert client.label == "我的目標與在意的事"
    items = {i["key"]: i for i in client.detail["items"]}
    assert set(items) == {"goal", "values"} and items["values"]["label"] == "我在意的事"
    assert items["values"]["points"] is not None and items["goal"]["max"] + items["values"]["max"] == pytest.approx(25, abs=0.1)
    assert "題選了我在意的事" in items["values"]["note"]
    labels = [i["label"] for d in result.indicators for i in d.detail["items"]]
    assert {"第 1 次自我檢視的決定", "第 3 次自我檢視的理由"} <= set(labels)
    texts = [d.label for d in result.indicators] + labels + [i["note"] for d in result.indicators for i in d.detail["items"]]
    assert not [t for t in texts if "客戶" in t]
    early = own.model_copy(deep=True)
    early.months, early.meetings, early.logs = early.months[:1], [], early.logs[:31]
    pending = [i["label"] for d in scoring.score(early, S).indicators for i in d.detail["items"]]
    assert "季度自我檢視的決定" in pending

    chen = _input()
    assert _dim(chen, "client").label == "客戶目標與要求"
    assert _item(chen, "client", "values")["label"] == "客戶在意的事"
    assert _item(chen, "revision", "meeting:1")["label"] == "第 1 次會議的決定"
