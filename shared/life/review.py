"""年終資產盤點（docs/spec/architecture_life.md 第 9 節）：指標、燈號、參考等第、揭曉與參考欄。

不使用權重、不算總分：每項指標各自依規則檔的門檻亮燈；參考等第只看紅燈與黃燈的個數。
"""

from typing import Literal

from pydantic import BaseModel

from shared.life.behaviors import BEHAVIOR_LABELS, INVEST_BEHAVIORS
from shared.life.market import LifeMarket
from shared.life.models import BehaviorEvent, LifeState, MonthLog
from shared.life.rules import LifeRules
from shared.plan import calc

Light = Literal["green", "yellow", "red"]
GRADES = ["A", "B", "C", "D"]
INDICATOR_LABELS: dict[str, str] = {
    "liquidity": "流動性", "savings": "儲蓄紀律", "debt": "負債健康", "execution": "計畫執行",
    "investing": "投資行為", "fraud": "詐騙辨識",
}


class Indicator(BaseModel):
    """一項年終指標。value 為數值或代碼；detail 為說明用的補充資料。"""

    key: str
    label: str
    value: float | int | str | None
    light: Light
    detail: dict = {}


class BalanceSheet(BaseModel):
    """資產負債表。"""

    cash: int
    goal: int
    other_assets: int
    market_value: int
    debts: list[dict]
    debt_total: int
    net_worth: int


class RevealRow(BaseModel):
    """揭曉：代稱對應的真實標的與期間漲跌。"""

    alias: str
    code: str
    name: str
    kind_label: str
    period_change: float


class YearEndReview(BaseModel):
    """年終盤點的全部結果（不含 AI 評等）。"""

    rule_version: str
    indicators: list[Indicator]
    reference_grade: str
    allowed_grades: list[str]
    behaviors: list[BehaviorEvent]
    start_sheet: BalanceSheet
    end_sheet: BalanceSheet
    period_label: str
    reveal: list[RevealRow]
    reference: dict


def _higher_better(value: float | None, green_from: float, yellow_from: float) -> Light:
    """越高越好的指標；None（例如沒有必要支出）視為綠燈。"""
    if value is None or value >= green_from:
        return "green"
    return "yellow" if value >= yellow_from else "red"


def _fewer_better(value: float, green_max: float, yellow_max: float) -> Light:
    """越少越好的指標。"""
    if value <= green_max:
        return "green"
    return "yellow" if value <= yellow_max else "red"


def indicators(logs: list[MonthLog], start: LifeState, end: LifeState, rules: LifeRules) -> list[Indicator]:
    """六項年終指標（規格第 9.1 節）。"""
    lights = rules.lights
    events = [b for log in logs for b in log.behaviors]
    ids = {b.id for b in events}
    last = logs[-1]

    liquidity = Indicator(key="liquidity", label=INDICATOR_LABELS["liquidity"], value=last.emergency_months,
                          light=_higher_better(last.emergency_months, lights["liquidity"].green_from,
                                               lights["liquidity"].yellow_from))

    rates = [log.savings_rate for log in logs if log.savings_rate is not None]
    avg = calc.ratio(sum(rates) / len(rates)) if rates else None
    savings = Indicator(key="savings", label=INDICATOR_LABELS["savings"], value=avg,
                        light=_higher_better(avg, lights["savings"].green_from, lights["savings"].yellow_from))

    start_high, end_high = start.high_interest_left, end.high_interest_left
    revolving = "revolving" in ids
    if revolving:
        debt_light: Light = "red"
    elif end_high == 0:
        debt_light = "green"
    else:
        debt_light = "yellow" if end_high < start_high else "red"
    debt = Indicator(key="debt", label=INDICATOR_LABELS["debt"], value=end_high, light=debt_light,
                     detail={"start_high_interest": start_high, "revolving": revolving,
                             "reduced_rate": calc.ratio(1 - end_high / start_high) if start_high > 0 else None})

    deviated = sum(1 for log in logs if log.deviated)
    execution = Indicator(key="execution", label=INDICATOR_LABELS["execution"], value=deviated,
                          light=_fewer_better(deviated, lights["execution"].green_max, lights["execution"].yellow_max),
                          detail={"months": [log.month for log in logs if log.deviated]})

    invested = any(t.ok and t.side == "buy" for log in logs for t in log.trades)
    kinds = sorted(i for i in ids if i in INVEST_BEHAVIORS)
    investing = Indicator(key="investing", label=INDICATOR_LABELS["investing"], value=len(kinds),
                          light=_fewer_better(len(kinds), lights["investing"].green_max, lights["investing"].yellow_max),
                          detail={"kinds": kinds, "invested": invested, "note": "" if invested else "未投資"})

    if "fraud_victim" in ids:
        fraud = Indicator(key="fraud", label=INDICATOR_LABELS["fraud"], value="victim", light="red")
    else:
        fraud = Indicator(key="fraud", label=INDICATOR_LABELS["fraud"],
                          value="avoided" if "fraud_avoided" in ids else "none", light="green")
    return [liquidity, savings, debt, execution, investing, fraud]


def reference_grade(items: list[Indicator], rules: LifeRules) -> str:
    """依紅燈與黃燈的個數決定參考等第（規則檔 grades，由上而下第一個符合的）。"""
    red = sum(1 for i in items if i.light == "red")
    yellow = sum(1 for i in items if i.light == "yellow")
    for rule in rules.grades:
        if red <= rule.max_red and yellow <= rule.max_yellow:
            return rule.grade
    return GRADES[-1]


def allowed_grades(reference: str) -> list[str]:
    """AI 可以給的等第：參考等第與相鄰一級。"""
    i = GRADES.index(reference)
    return GRADES[max(0, i - 1): i + 2]


def balance_sheet(state: LifeState, market_value: int) -> BalanceSheet:
    """某個月的資產負債表。"""
    return BalanceSheet(cash=state.cash, goal=state.goal, other_assets=state.other_assets, market_value=market_value,
                        debts=[{"name": d.name, "balance": d.balance} for d in state.debts],
                        debt_total=state.debt_total,
                        net_worth=state.cash + state.goal + state.other_assets + market_value - state.debt_total)


def build_review(logs: list[MonthLog], start: LifeState, end: LifeState, market: LifeMarket,
                 rules: LifeRules) -> YearEndReview:
    """年終盤點：指標、參考等第、資產負債表、揭曉與參考欄。logs 必須是完整的 12 個月。"""
    if len(logs) != rules.months:
        raise ValueError(f"還沒完成 {rules.months} 個月")
    items = indicators(logs, start, end, rules)
    ref = reference_grade(items, rules)
    last = logs[-1]
    end_sheet = balance_sheet(end, last.market_value)
    start_sheet = balance_sheet(start, 0)
    bought = sum(t.amount + t.fee for log in logs for t in log.trades if t.ok and t.side == "buy")
    sold = sum(t.cash_change for log in logs for t in log.trades if t.ok and t.side == "sell")
    dividends = sum(log.dividends for log in logs)
    reveal = [RevealRow(alias=market.alias(c), code=c, name=market.name(c), kind_label=market.kind_label(c),
                        period_change=calc.ratio(market.price(c, rules.months) / market.price(c, 0) - 1))
              for c in market.codes()]
    reference = {"net_worth_change": end_sheet.net_worth - start_sheet.net_worth,
                 "invest_profit": last.market_value + sold + dividends - bought,
                 "bought": bought, "sold": sold, "dividends": dividends,
                 "interest_paid": sum(log.interest for log in logs)}
    return YearEndReview(rule_version=rules.version, indicators=items, reference_grade=ref,
                         allowed_grades=allowed_grades(ref), behaviors=[b for log in logs for b in log.behaviors],
                         start_sheet=start_sheet, end_sheet=end_sheet, period_label=market.spec.period_label,
                         reveal=reveal, reference=reference)


def review_input(review: YearEndReview, raw: bool = False) -> dict:
    """給 AI 評等的輸入（規格第 9.4 節）：不含原始金額（raw 為 True 時才保留負債金額）。"""
    items = []
    for i in review.indicators:
        value = i.value
        if i.key == "debt" and not raw:
            rate = i.detail.get("reduced_rate")
            value = "已還清或沒有高利負債" if i.value == 0 else (
                f"比年初少 {rate * 100:.0f}%" if rate and rate > 0 else "沒有減少")
        detail = {k: v for k, v in i.detail.items() if raw or k != "start_high_interest"}
        items.append({"key": i.key, "label": i.label, "value": value, "light": i.light, "detail": detail})
    behaviors = [{"id": b.id, "label": BEHAVIOR_LABELS.get(b.id, b.id), "month": b.month, **b.detail}
                 for b in review.behaviors]
    return {"indicators": items, "behaviors": behaviors, "reference_grade": review.reference_grade,
            "allowed_grades": review.allowed_grades}


def thresholds(rules: LifeRules) -> dict[str, str]:
    """燈號門檻的說明（給 AI 評等，讓它可以引用門檻數字）。"""
    lights = rules.lights
    return {
        "liquidity": f"預備金 ≥ {lights['liquidity'].green_from:g} 個月為綠燈，≥ {lights['liquidity'].yellow_from:g} 個月為黃燈",
        "savings": f"平均儲蓄率 ≥ {lights['savings'].green_from * 100:g}% 為綠燈，≥ {lights['savings'].yellow_from * 100:g}% 為黃燈",
        "debt": "高利負債還清為綠燈，比年初少為黃燈，沒有減少或動用循環為紅燈",
        "execution": f"偏離計畫 ≤ {lights['execution'].green_max:g} 個月為綠燈，≤ {lights['execution'].yellow_max:g} 個月為黃燈",
        "investing": "沒有需要注意的投資行為為綠燈，1 種為黃燈，2 種以上為紅燈",
        "fraud": "識破詐騙為綠燈，受騙為紅燈",
        "months": f"模擬期間 {rules.months} 個月",
    }
