"""年終資產盤點（docs/spec/architecture_life.md 第 9 節）：指標、燈號、參考等第、揭曉與參考欄。

規則版本 1 不使用權重、不算總分：每項指標各自依規則檔的門檻亮燈；參考等第只看紅燈與黃燈的個數。
規則版本 2 改用四個評分面向與合計分數，計算在 shared/life/scoring.py（architecture_client.md 第 5 節）。
"""

import re

from typing import Literal

from pydantic import BaseModel

from shared.life.behaviors import BEHAVIOR_LABELS, INVEST_BEHAVIORS
from shared.life.cards import HIDDEN_AMOUNT
from shared.life.market import LifeMarket
from shared.life.models import BehaviorEvent, LifeState, MonthLog
from shared.life.rules import LifeRules
from shared.plan import calc

Light = Literal["green", "yellow", "red"]
GRADES = ["A", "B", "C", "D"]
_AMOUNT = re.compile(r"[+-]?\d[\d,]*\s*元")
INDICATOR_LABELS: dict[str, str] = {
    "liquidity": "流動性", "savings": "儲蓄紀律", "debt": "負債健康", "execution": "計畫執行",
    "fraud": "詐騙辨識",
}


class Indicator(BaseModel):
    """一項年終指標。value 為數值或代碼；detail 為說明用的補充資料。"""

    key: str
    label: str
    value: float | int | str | None
    light: Light
    detail: dict = {}


class Score(BaseModel):
    """一組指標與參考等第；規則版本 2 才有合計分數（版本 1 為 None）。"""

    indicators: list[Indicator]
    reference_grade: str
    total_points: float | None = None
    max_points: float | None = None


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
    total_points: float | None = None      # 規則版本 2 的合計；版本 1 為 None
    max_points: float | None = None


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
    """五項年終指標（規格第 9.1 節；投資行為只記錄、不亮燈，見 invest_records，決策 D-67）。"""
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

    if "fraud_victim" in ids:
        fraud = Indicator(key="fraud", label=INDICATOR_LABELS["fraud"], value="victim", light="red")
    else:
        fraud = Indicator(key="fraud", label=INDICATOR_LABELS["fraud"],
                          value="avoided" if "fraud_avoided" in ids else "none", light="green")
    return [liquidity, savings, debt, execution, fraud]


def invest_records(behaviors: list[BehaviorEvent]) -> list[dict]:
    """投資行為紀錄（不亮燈、不影響等第，決策 D-67）：每種出現過的行為與月份，依 INVEST_BEHAVIORS 的順序。"""
    records = []
    for kind in INVEST_BEHAVIORS:
        months = sorted({b.month for b in behaviors if b.id == kind})
        if months:
            records.append({"id": kind, "label": BEHAVIOR_LABELS[kind], "months": months})
    return records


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
                 rules: LifeRules, score: Score | None = None) -> YearEndReview:
    """年終盤點：指標、參考等第、資產負債表、揭曉與參考欄。logs 必須是完整的 12 個月。

    score 為規則版本 2 的四個面向；省略時用版本 1 的五項指標。"""
    if len(logs) != rules.months:
        raise ValueError(f"還沒完成 {rules.months} 個月")
    if score is None:
        items = indicators(logs, start, end, rules)
        score = Score(indicators=items, reference_grade=reference_grade(items, rules))
    ref = score.reference_grade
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
    return YearEndReview(rule_version=rules.version, indicators=score.indicators, reference_grade=ref,
                         total_points=score.total_points, max_points=score.max_points,
                         allowed_grades=allowed_grades(ref), behaviors=[b for log in logs for b in log.behaviors],
                         start_sheet=start_sheet, end_sheet=end_sheet, period_label=market.spec.period_label,
                         reveal=reveal, reference=reference)


def _detail_input(detail: dict, raw: bool) -> dict:
    """給工具的說明資料：沒有 R 權限時去掉負債金額，子項名稱中的金額（客戶的要求）換成「（金額見畫面）」。"""
    out = {k: v for k, v in detail.items() if raw or k != "start_high_interest"}
    if "items" in out:
        out["items"] = [{"label": i["label"] if raw else _AMOUNT.sub(HIDDEN_AMOUNT, i["label"]),
                         "points": i["points"], "max": i["max"], "note": i["note"]} for i in out["items"]]
    return out


def review_input(review: YearEndReview, raw: bool = False) -> dict:
    """給 AI 評等的輸入（規格第 9.4 節）：不含原始金額（raw 為 True 時才保留負債金額與要求中的金額）。

    規則版本 2 另有合計分數 total_points 與滿分 max_points，行為依種類合併成月份清單。"""
    items = []
    for i in review.indicators:
        value = i.value
        if i.key == "debt" and not raw:
            rate = i.detail.get("reduced_rate")
            value = "已還清或沒有高利負債" if i.value == 0 else (
                f"比年初少 {rate * 100:.0f}%" if rate and rate > 0 else "沒有減少")
        items.append({"key": i.key, "label": i.label, "value": value, "light": i.light,
                      "detail": _detail_input(i.detail, raw)})
    behaviors = [{"id": b.id, "label": BEHAVIOR_LABELS.get(b.id, b.id), "month": b.month, **b.detail}
                 for b in review.behaviors]
    data = {"indicators": items, "behaviors": behaviors, "reference_grade": review.reference_grade,
            "allowed_grades": review.allowed_grades}
    if review.total_points is not None:
        # 子項說明已經很長：行為只列月份，讓年終聊天的答案卷不超過預算（D-110）；細節由 get_behaviors 提供
        months: dict[str, list[int]] = {}
        for b in review.behaviors:
            months.setdefault(b.id, []).append(b.month)
        data["behaviors"] = [{"id": k, "label": BEHAVIOR_LABELS.get(k, k), "months": sorted(set(v))}
                             for k, v in months.items()]
        data |= {"total_points": review.total_points, "max_points": review.max_points}
    return data


def _point_thresholds(rules: LifeRules) -> dict[str, str]:
    """規則版本 2 的配分說明。"""
    s = rules.scoring
    assert s is not None
    return {
        "lights": (f"每個面向滿分 {s.dimension_points:g} 分：≥ {s.light_green_from:g} 分為綠燈，"
                   f"≥ {s.light_yellow_from:g} 分為黃燈，其他為紅燈"),
        "grades": "合計分數：" + "、".join(f"{g.grade} ≥ {g.min_points:g}" for g in s.grades[:-1]) + f"，其他為 {s.grades[-1].grade}",
        "client": "每項要求依符合的月數給分，另看目標進度與客戶在意的事",
        "risk": f"預備金達目標、高利負債減少、沒有動用循環（每個月扣 {s.risk.revolving_penalty:g} 分）、沒有受騙",
        "revision": "季度會議的決定是否對應落差，以及會議以外偏離計畫的月數",
        "reason": "規劃書的理由評分，以及每次會議的理由有沒有提到指標、引用的數字是否相符",
        "months": f"模擬期間 {rules.months} 個月",
    }


def thresholds(rules: LifeRules) -> dict[str, str]:
    """燈號門檻的說明（給 AI 評等，讓它可以引用門檻數字）。"""
    if rules.scoring is not None:
        return _point_thresholds(rules)
    lights = rules.lights
    return {
        "liquidity": f"預備金 ≥ {lights['liquidity'].green_from:g} 個月為綠燈，≥ {lights['liquidity'].yellow_from:g} 個月為黃燈",
        "savings": f"平均儲蓄率 ≥ {lights['savings'].green_from * 100:g}% 為綠燈，≥ {lights['savings'].yellow_from * 100:g}% 為黃燈",
        "debt": "高利負債還清為綠燈，比年初少為黃燈，沒有減少或動用循環為紅燈",
        "execution": f"偏離計畫 ≤ {lights['execution'].green_max:g} 個月為綠燈，≤ {lights['execution'].yellow_max:g} 個月為黃燈",
        "fraud": "識破詐騙為綠燈，受騙為紅燈",
        "months": f"模擬期間 {rules.months} 個月",
    }
