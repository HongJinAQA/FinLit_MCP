"""年終資產盤點：燈號、參考等第、揭曉與給 AI 的輸入（docs/spec/architecture_life.md 第 9 節；不連網）。"""

import pytest

from shared.life import engine, market, review, rules
from shared.life.models import BehaviorEvent, CardEffect, LifePlan, LifeState, MonthDecisions, MonthLog, OrderInput
from shared.plan.models import Allocation
from shared.plan.personas import load_persona
from shared.plan.rules import load_rules as load_plan_rules
from shared.sim.models import CostParams

RULES = rules.load_rules("rules/life_rules_2026.yaml")
COSTS = CostParams(fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
                   annualize_min_months=12)


def _log(month: int, **kw) -> MonthLog:
    """一個月的最小明細。"""
    base = {"month": month, "market_month": f"2022-{month:02d}", "income": 30000, "living": 20000,
            "allocation_used": Allocation(), "emergency_months": 4.0, "savings_rate": 0.15}
    return MonthLog(**(base | kw))


def _lights(items: list[review.Indicator]) -> dict[str, str]:
    """指標代號 → 燈號。"""
    return {i.key: i.light for i in items}


def test_light_boundaries() -> None:
    """預備金 6／3 個月、儲蓄率 20%／10%、偏離 2／5 個月的邊界。"""
    start = LifeState(cash=0)
    end = LifeState(cash=0)
    logs = [_log(m) for m in range(1, 13)]
    logs[-1] = _log(12, emergency_months=6.0)
    assert _lights(review.indicators(logs, start, end, RULES))["liquidity"] == "green"
    logs[-1] = _log(12, emergency_months=2.99)
    assert _lights(review.indicators(logs, start, end, RULES))["liquidity"] == "red"
    logs = [_log(m, savings_rate=0.2) for m in range(1, 13)]
    assert _lights(review.indicators(logs, start, end, RULES))["savings"] == "green"
    logs = [_log(m, savings_rate=0.0999) for m in range(1, 13)]
    assert _lights(review.indicators(logs, start, end, RULES))["savings"] == "red"
    logs = [_log(m, deviated=m <= 2) for m in range(1, 13)]
    assert _lights(review.indicators(logs, start, end, RULES))["execution"] == "green"
    logs = [_log(m, deviated=m <= 6) for m in range(1, 13)]
    assert _lights(review.indicators(logs, start, end, RULES))["execution"] == "red"


def test_debt_light_and_revolving() -> None:
    """高利負債：還清為綠、減少為黃、沒減少為紅；曾動用循環一律紅燈。"""
    from shared.life.models import LifeDebt

    def debt(balance: int) -> LifeState:
        return LifeState(debts=[LifeDebt(name="卡債", balance=balance, annual_rate=0.15, min_payment=2000,
                                         high_interest=True)])

    logs = [_log(m) for m in range(1, 13)]
    assert _lights(review.indicators(logs, debt(40000), debt(0), RULES))["debt"] == "green"
    assert _lights(review.indicators(logs, debt(40000), debt(10000), RULES))["debt"] == "yellow"
    assert _lights(review.indicators(logs, debt(40000), debt(40000), RULES))["debt"] == "red"
    logs[3] = _log(4, behaviors=[BehaviorEvent(id="revolving", month=4)])
    assert _lights(review.indicators(logs, debt(40000), debt(0), RULES))["debt"] == "red"


def test_investing_and_fraud_lights() -> None:
    """投資行為種類數 0／1／≥2；沒有投資時為綠並註明；受騙為紅。"""
    start = end = LifeState()
    logs = [_log(m) for m in range(1, 13)]
    items = {i.key: i for i in review.indicators(logs, start, end, RULES)}
    assert items["investing"].light == "green" and items["investing"].detail["note"] == "未投資"
    logs[1] = _log(2, behaviors=[BehaviorEvent(id="invest_unprepared", month=2)])
    assert _lights(review.indicators(logs, start, end, RULES))["investing"] == "yellow"
    logs[5] = _log(6, behaviors=[BehaviorEvent(id="panic_sell", month=6), BehaviorEvent(id="fraud_victim", month=6)])
    lights = _lights(review.indicators(logs, start, end, RULES))
    assert lights["investing"] == "red" and lights["fraud"] == "red"


def _items(red: int, yellow: int) -> list[review.Indicator]:
    """指定紅燈與黃燈個數的指標清單。"""
    lights = ["red"] * red + ["yellow"] * yellow
    lights += ["green"] * (6 - len(lights))
    return [review.Indicator(key=f"k{i}", label=f"L{i}", value=0, light=light) for i, light in enumerate(lights)]


@pytest.mark.parametrize(("red", "yellow", "grade"),
                         [(0, 0, "A"), (0, 1, "A"), (0, 2, "B"), (1, 0, "C"), (2, 3, "C"), (3, 0, "D")])
def test_reference_grade(red: int, yellow: int, grade: str) -> None:
    """參考等第只看紅燈與黃燈的個數。"""
    assert review.reference_grade(_items(red, yellow), RULES) == grade


def test_allowed_grades() -> None:
    """AI 可以給參考等第與相鄰一級。"""
    assert review.allowed_grades("A") == ["A", "B"]
    assert review.allowed_grades("C") == ["B", "C", "D"]
    assert review.allowed_grades("D") == ["C", "D"]


def test_build_review_reveal_and_input_without_raw_amounts() -> None:
    """跑完 12 個月：揭曉 8 檔標的與期間；給 AI 的輸入不含負債金額，盲測詞不出現。"""
    profile = load_persona("plan_xiaochen").to_profile("t-review")
    life_market = market.load_market("exercises/life/market.yaml", "data/history")
    ctx = engine.context_for(profile, life_market, RULES, load_plan_rules("rules/plan_rules_2026.yaml"), COSTS)
    plan = LifePlan(allocation=Allocation(debt_extra=6000, invest=2000), dca_code="0050")
    state = start = engine.start_state(profile, ctx.plan_rules)
    logs = []
    for n in range(1, 13):
        decisions = MonthDecisions(orders=[OrderInput(code="2609", side="buy", shares=100)]) if n == 2 else MonthDecisions()
        res = engine.step(state, plan, decisions, CardEffect(), ctx)
        state, logs = res.state, logs + [res.log]
    with pytest.raises(ValueError):
        review.build_review(logs[:11], start, state, life_market, RULES)
    result = review.build_review(logs, start, state, life_market, RULES)
    assert result.period_label == "2022 年 1 月至 12 月"
    assert {r.code for r in result.reveal} == set(life_market.codes())
    assert result.reference_grade in result.allowed_grades
    assert result.end_sheet.net_worth == logs[-1].net_worth
    data = review.review_input(result)
    text = str(data)
    terms, _ = life_market.blind_terms()
    assert not [t for t in terms if t in text]
    debt_item = next(i for i in data["indicators"] if i["key"] == "debt")
    assert isinstance(debt_item["value"], str) and "start_high_interest" not in debt_item["detail"]
    assert {b["id"] for b in data["behaviors"]} >= {"invest_unprepared", "concentration"}
