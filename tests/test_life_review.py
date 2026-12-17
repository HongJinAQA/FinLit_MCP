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


def test_investing_recorded_without_light_and_fraud_light() -> None:
    """投資行為不是指標、不亮燈（決策 D-67），只列出每種行為的月份；受騙為紅。"""
    start = end = LifeState()
    logs = [_log(m) for m in range(1, 13)]
    logs[1] = _log(2, behaviors=[BehaviorEvent(id="invest_unprepared", month=2)])
    logs[2] = _log(3, behaviors=[BehaviorEvent(id="invest_unprepared", month=3)])
    logs[5] = _log(6, behaviors=[BehaviorEvent(id="panic_sell", month=6), BehaviorEvent(id="fraud_victim", month=6)])
    lights = _lights(review.indicators(logs, start, end, RULES))
    assert "investing" not in lights and len(lights) == 5 and lights["fraud"] == "red"
    events = [b for log in logs for b in log.behaviors]
    assert review.invest_records(events) == [
        {"id": "invest_unprepared", "label": "預備金低於目標或有高利負債時投資", "months": [2, 3]},
        {"id": "panic_sell", "label": "大跌時賠錢賣出", "months": [6]}]
    assert "investing" not in review.thresholds(RULES)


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


# ---------------------------------------------------------------- 年終 AI 評等（L4）

from system2.agents import life_reviewer  # noqa: E402
from tests.fakes import FakeLLM  # noqa: E402

INPUT = {
    "indicators": [
        {"key": "liquidity", "label": "流動性", "value": 1.9, "light": "red", "detail": {}},
        {"key": "savings", "label": "儲蓄紀律", "value": 0.33, "light": "green", "detail": {}},
        {"key": "debt", "label": "負債健康", "value": "已還清或沒有高利負債", "light": "green", "detail": {}},
        {"key": "execution", "label": "計畫執行", "value": 1, "light": "green", "detail": {}},
        {"key": "fraud", "label": "詐騙辨識", "value": "avoided", "light": "green", "detail": {}},
    ],
    "behaviors": [{"id": "panic_sell", "label": "大跌時賠錢賣出", "month": 6, "alias": "股票 B", "change": -0.339}],
    "reference_grade": "C", "allowed_grades": ["B", "C", "D"],
    "thresholds": {"liquidity": "預備金 ≥ 6 個月為綠燈，≥ 3 個月為黃燈"},
}
GOOD = {
    "grade": "C",
    "reason": "流動性是紅燈，年底預備金只有 1.9 個月；儲蓄紀律不錯。",
    "strengths": [{"basis": "savings", "text": "平均儲蓄率約 33%。"},
                  {"basis": "debt", "text": "高利負債已經還清。"},
                  {"basis": "fraud", "text": "遇到詐騙時先查證。"}],
    "suggestions": [{"basis": "liquidity", "text": "先把預備金補到 3 個月。"},
                    {"basis": "panic_sell", "text": "第 6 個月股票 B 大跌時賠錢賣出，下次先回頭看計畫。"},
                    {"basis": "savings", "text": "儲蓄率可以再維持。"}],
    "next_round": "下一輪把預備金放在第一位。",
}
TERMS = ["2609", "陽明", "2022"]


def _review(**changes) -> life_reviewer.AIReview:
    """以 GOOD 為基礎修改部分欄位。"""
    return life_reviewer.AIReview.model_validate(GOOD | changes)


def test_ai_review_check_accepts_grounded_review() -> None:
    """等第在範圍內、依據存在、提到紅燈、數字來自資料（含門檻）、沒有越權與盲測詞 → 通過。"""
    assert life_reviewer.check(_review(), INPUT, TERMS) == []


@pytest.mark.parametrize(("changes", "expected"), [
    ({"grade": "A"}, "grade"),
    ({"strengths": GOOD["strengths"][:2]}, "strengths 要剛好"),
    ({"suggestions": [{"basis": "nope", "text": "x"}] + GOOD["suggestions"][1:]}, "basis 不存在"),
    ({"reason": "儲蓄紀律不錯。"}, "reason 要提到：流動性"),
    ({"strengths": [{"basis": "liquidity", "text": "預備金還可以。"}] + GOOD["strengths"][1:]}, "紅燈指標為依據"),
    ({"next_round": "下一輪把儲蓄率提高到 45%。"}, "數字 45%"),
    ({"next_round": "建議買進股票 A。"}, "不得推薦"),
    ({"next_round": "2022 年的陽明跌很多。"}, "真實代號"),
])
def test_ai_review_check_rejects(changes: dict, expected: str) -> None:
    """每一項檢查都能擋下不合格的評等。"""
    problems = life_reviewer.check(_review(**changes), INPUT, TERMS)
    assert any(expected in p for p in problems), problems


def test_ai_review_rewrites_once_then_passes() -> None:
    """第一版等第超出範圍 → 回饋重寫 → 第二版通過，source 為 llm。"""
    import json

    llm = FakeLLM([json.dumps(GOOD | {"grade": "A"}, ensure_ascii=False), json.dumps(GOOD, ensure_ascii=False)])
    result, _ = life_reviewer.review(INPUT, llm, TERMS, prompt="test")
    assert result.source == "llm" and result.attempts == 2 and result.grade == "C"
    assert "沒有通過檢查" in llm.calls[1]["messages"][-1]["content"]


def test_ai_review_falls_back_to_template() -> None:
    """兩版都不合格（或不是 JSON）→ 模板：參考等第、各 3 項、依據都存在。"""
    result, _ = life_reviewer.review(INPUT, FakeLLM(["不是 JSON"]), TERMS, prompt="test")
    assert result.source == "template" and result.grade == "C"
    assert len(result.strengths) == 3 and len(result.suggestions) == 3
    assert "流動性" in result.reason and result.failed_checks
    keys = {i["key"] for i in INPUT["indicators"]} | {b["id"] for b in INPUT["behaviors"]}
    assert all(i.basis in keys for i in result.strengths + result.suggestions)
    assert not [i for i in result.strengths if i.basis == "liquidity"]          # 紅燈不能當成做得好的地方


@pytest.mark.parametrize(("light", "text"), [("red", "預備金不到 3 個月。"), ("yellow", "預備金有 3 個月以上，但不到 6 個月。")])
def test_template_liquidity_text_only_states_facts(light: str, text: str) -> None:
    """模板的流動性文字只陳述事實，紅燈與黃燈各自符合門檻（決策 D-66）。"""
    items = [{**i, "light": light} if i["key"] == "liquidity" else i for i in INPUT["indicators"]]
    result = life_reviewer.template({**INPUT, "indicators": items})
    assert [s.text for s in result.suggestions if s.basis == "liquidity"][0] == text


def test_review_prompt_config_points_to_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    """設定與 life_reviewer 使用同一份提示詞（v2，決策 D-69）。"""
    from shared.config import LifeSettings, load_config

    monkeypatch.setenv("CF_ACCOUNT_ID", "offline")     # 沒有 .env 的電腦也能跑
    monkeypatch.setenv("CF_API_TOKEN", "offline")
    load_config.cache_clear()
    prompt_file = load_config().life.review_prompt_file
    load_config.cache_clear()
    assert prompt_file == life_reviewer.PROMPT_FILE == LifeSettings().review_prompt_file
