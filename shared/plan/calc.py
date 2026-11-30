"""理財規劃的純計算（docs/architecture_plan.md 第 5.4 節）。

- 只用 Python 標準函式庫與 pydantic，不連網、不呼叫 LLM、不碰資料庫。
- 畫面上的數字與 MCP 工具（finlit-profile、finlit-plan）都呼叫這裡的函式，數字只有一個來源。
- 金額四捨五入到元（ROUND_HALF_UP）；比率保留到小數第 4 位。
- 每個函式回傳 CalcResult，附公式（formulas）與規則版本；calc_id 由輸入決定，可當快取鍵。
"""

import hashlib
import json
import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from shared.plan.models import (
    PRIORITY_LABELS,
    Allocation,
    CalcResult,
    DebtItem,
    FormulaStep,
    Light,
    PlanProfile,
)
from shared.plan.rules import PlanRules

Strategy = Literal["avalanche", "snowball"]
SCHEDULE_PREVIEW_MONTHS = 24
_STATUS_RANK = {"urgent": 0, "needed": 0, "later": 1, "ok": 2, "na": 3}


class NoPayoffError(ValueError):
    """每月還款不足以在期限內還清負債（例如還款小於利息）。"""


# ---------------------------------------------------------------- 小工具


def money(value: float) -> int:
    """四捨五入到元（ROUND_HALF_UP，不使用 Python round 的銀行家捨入）。"""
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def ratio(value: float) -> float:
    """比率保留到小數第 4 位（ROUND_HALF_UP）。"""
    return float(Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def fmt(value: float) -> str:
    """金額的顯示字串（千分位）。"""
    return f"{money(value):,}"


def pct(value: float) -> str:
    """比率的顯示字串，例如 0.2222 → 22.2%。"""
    return f"{value * 100:.1f}%"


def calc_id(kind: str, payload: object) -> str:
    """由輸入決定的計算編號：kind 加上輸入 JSON 的 sha1 前 10 碼。"""
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return f"{kind}:{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}"


def _result(kind: str, payload: object, rules: PlanRules, data: dict, formulas: list[FormulaStep]) -> CalcResult:
    """建立 CalcResult。"""
    return CalcResult(calc_id=calc_id(kind, {"in": payload, "rules": rules.version}), kind=kind,
                      rule_version=rules.version, data=data, formulas=formulas)


def _profile_payload(profile: PlanProfile) -> dict:
    """計算用到的檔案內容（不含 profile_id、version 等與計算無關的欄位）。"""
    return profile.model_dump(include={"incomes", "expenses", "assets", "debts", "insurance", "dependents",
                                       "goal_invest_monthly"})


# ---------------------------------------------------------------- 單項計算


def cashflow(income: int, living: int, min_payments: int, rules: PlanRules) -> CalcResult:
    """每月結餘與儲蓄率。"""
    surplus = income - living - min_payments
    rate = ratio(surplus / income) if income > 0 else 0.0
    formulas = [
        FormulaStep(name="每月結餘", formula="收入 − 生活支出 − 最低還款",
                    substituted=f"{fmt(income)} − {fmt(living)} − {fmt(min_payments)}", value=surplus),
        FormulaStep(name="儲蓄率", formula="每月結餘 ÷ 收入",
                    substituted=f"{fmt(surplus)} ÷ {fmt(income)}", value=rate),
    ]
    data = {"income": income, "living": living, "min_payments": min_payments, "surplus": surplus,
            "savings_rate": rate}
    return _result("cashflow", [income, living, min_payments], rules, data, formulas)


def emergency_fund(liquid: int, outflow: int, rules: PlanRules) -> CalcResult:
    """緊急預備金月數，以及距離最低與建議月數的差額（outflow 為每月必要流出：生活支出 + 最低還款）。"""
    months = ratio(liquid / outflow) if outflow > 0 else None
    gap_min = max(0, money(outflow * rules.emergency_months_min - liquid))
    gap_target = max(0, money(outflow * rules.emergency_months_target - liquid))
    formulas = [
        FormulaStep(name="預備金月數", formula="流動資產 ÷ 每月必要流出",
                    substituted=f"{fmt(liquid)} ÷ {fmt(outflow)}", value=months if months is not None else 0.0),
        FormulaStep(name=f"距 {rules.emergency_months_min:g} 個月的差額",
                    formula=f"每月必要流出 × {rules.emergency_months_min:g} − 流動資產",
                    substituted=f"{fmt(outflow)} × {rules.emergency_months_min:g} − {fmt(liquid)}", value=gap_min),
        FormulaStep(name=f"距 {rules.emergency_months_target:g} 個月的差額",
                    formula=f"每月必要流出 × {rules.emergency_months_target:g} − 流動資產",
                    substituted=f"{fmt(outflow)} × {rules.emergency_months_target:g} − {fmt(liquid)}",
                    value=gap_target),
    ]
    data = {"liquid": liquid, "outflow": outflow, "months": months, "gap_min": gap_min, "gap_target": gap_target,
            "months_min": rules.emergency_months_min, "months_target": rules.emergency_months_target}
    return _result("emergency_fund", [liquid, outflow], rules, data, formulas)


def _light_low_bad(value: float | None, red_below: float, green_from: float) -> Light:
    """越高越好的指標：低於 red_below 紅燈、達到 green_from 綠燈，之間黃燈。"""
    if value is None:
        return "green"
    if value < red_below:
        return "red"
    return "green" if value >= green_from else "yellow"


def _light_high_bad(value: float, yellow_from: float, red_from: float) -> Light:
    """越低越好的指標：達到 red_from 紅燈、達到 yellow_from 黃燈，否則綠燈。"""
    if value >= red_from:
        return "red"
    return "yellow" if value >= yellow_from else "green"


def summarize(profile: PlanProfile, rules: PlanRules) -> CalcResult:
    """整份檔案的財務健檢指標（第 5.4 節 summarize 的公式）。"""
    income = sum(i.monthly for i in profile.incomes)
    living = sum(e.monthly for e in profile.expenses)
    active = [d for d in profile.debts if d.balance > 0]
    min_payments = sum(d.min_payment for d in active)
    outflow = living + min_payments
    cf = cashflow(income, living, min_payments, rules)
    liquid = sum(a.value for a in profile.assets if a.liquid)
    ef = emergency_fund(liquid, outflow, rules)
    asset_total = sum(a.value for a in profile.assets)
    debt_total = sum(d.balance for d in active)
    high = [d for d in active if d.annual_rate >= rules.high_interest_rate]
    high_balance = sum(d.balance for d in high)
    high_interest = sum(money(d.balance * d.annual_rate / 12) for d in high)
    debt_service = ratio(min_payments / income) if income > 0 else 0.0
    net_worth = asset_total - debt_total
    surplus = cf.data["surplus"]
    savings_rate = cf.data["savings_rate"]
    months = ef.data["months"]

    formulas = list(cf.formulas) + [ef.formulas[0], ef.formulas[1]] + [
        FormulaStep(name="每月還款負擔", formula="最低還款合計 ÷ 收入",
                    substituted=f"{fmt(min_payments)} ÷ {fmt(income)}", value=debt_service),
        FormulaStep(name="高利負債月息", formula=f"Σ（年利率 ≥ {pct(rules.high_interest_rate)} 的負債餘額 × 年利率 ÷ 12）",
                    substituted=" + ".join(f"{fmt(d.balance)} × {d.annual_rate:g} ÷ 12" for d in high) or "0",
                    value=high_interest),
        FormulaStep(name="淨資產", formula="資產合計 − 負債合計",
                    substituted=f"{fmt(asset_total)} − {fmt(debt_total)}", value=net_worth),
    ]
    lights: dict[str, Light] = {
        "savings_rate": _light_low_bad(savings_rate, rules.savings_rate_warn, rules.savings_rate_good)
        if income > 0 else "red",
        "emergency_months": _light_low_bad(months, rules.emergency_months_min, rules.emergency_months_target),
        "debt_service": _light_high_bad(debt_service, rules.debt_service_warn, rules.debt_service_danger),
        "high_interest_debt": "red" if high else "green",
    }
    data = {
        "income_total": income, "living_expenses": living, "min_payments": min_payments, "outflow": outflow,
        "surplus": surplus, "savings_rate": savings_rate, "liquid_assets": liquid, "emergency_months": months,
        "emergency_gap_min": ef.data["gap_min"], "emergency_gap_target": ef.data["gap_target"],
        "asset_total": asset_total, "debt_total": debt_total, "debt_service_ratio": debt_service,
        "high_interest_debt": high_balance, "high_interest_count": len(high),
        "high_interest_monthly_interest": high_interest, "net_worth": net_worth,
        "goal_invest_monthly": profile.goal_invest_monthly, "lights": lights,
    }
    return _result("summary", _profile_payload(profile), rules, data, formulas)


# ---------------------------------------------------------------- 負債與每月模擬


def _order(debts: list[DebtItem], strategy: Strategy) -> list[int]:
    """額外還款的順序（負債索引）：avalanche 先還高利率，snowball 先還小額。"""
    if strategy == "avalanche":
        key = lambda i: (-debts[i].annual_rate, debts[i].balance, i)  # noqa: E731
    else:
        key = lambda i: (debts[i].balance, -debts[i].annual_rate, i)  # noqa: E731
    return sorted(range(len(debts)), key=key)


def debt_month(debts: list[DebtItem], balances: list[int], extra: int, strategy: Strategy) -> tuple[list[int], int, int]:
    """負債的一個月：計息、付最低還款，再把額外還款（含已還清負債釋出的最低還款）依策略還給目標負債。

    回傳（新餘額, 本月利息, 沒有用掉的額外還款金額）。
    """
    new = list(balances)
    interest = 0
    pool = extra
    for i, debt in enumerate(debts):
        if new[i] <= 0:
            pool += debt.min_payment          # 已還清：這筆最低還款釋出
            continue
        charged = money(new[i] * debt.annual_rate / 12)
        interest += charged
        new[i] += charged
        pay = min(new[i], debt.min_payment)
        new[i] -= pay
        pool += debt.min_payment - pay        # 最後一期只付到餘額，差額釋出
    for i in _order(debts, strategy):
        if pool <= 0:
            break
        if new[i] > 0:
            pay = min(new[i], pool)
            new[i] -= pay
            pool -= pay
    return new, interest, pool


def debt_schedule(debts: list[DebtItem], extra: int, strategy: Strategy, rules: PlanRules,
                  max_months: int = 600) -> CalcResult:
    """還款試算：每筆負債的還清月份、全部還清的月份與總利息；max_months 內還不完時丟出 NoPayoffError。"""
    if extra < 0:
        raise ValueError("額外還款不得為負數")
    balances = [d.balance for d in debts]
    payoff: dict[str, int | None] = {d.name: (0 if d.balance <= 0 else None) for d in debts}
    total_interest = 0
    schedule = []
    month = 0
    while any(b > 0 for b in balances):
        month += 1
        if month > max_months:
            raise NoPayoffError(f"NO_PAYOFF: {max_months} 個月內無法還清，每月還款可能小於利息")
        balances, interest, _ = debt_month(debts, balances, extra, strategy)
        total_interest += interest
        for d, b in zip(debts, balances):
            if b <= 0 and payoff[d.name] is None:
                payoff[d.name] = month
        if month <= SCHEDULE_PREVIEW_MONTHS:
            schedule.append({"month": month, "balance": sum(balances), "interest": interest})
    data = {"strategy": strategy, "extra": extra, "months_to_payoff": payoff, "payoff_month": month,
            "total_interest": total_interest, "schedule": schedule}
    formulas = [FormulaStep(name="每月利息", formula="餘額 × 年利率 ÷ 12（四捨五入到元）",
                            substituted="逐月計算", value=total_interest)]
    payload = [[d.model_dump() for d in debts], extra, strategy, max_months]
    return _result("debt_schedule", payload, rules, data, formulas)


def debt_payoff(balance: int, annual_rate: float, monthly_payment: int, rules: PlanRules) -> CalcResult:
    """單筆負債以固定月付金還清所需的月數與總利息（finlit-plan 的 plan_debt_payoff）。"""
    if balance <= 0 or monthly_payment <= 0 or not 0 <= annual_rate <= 1:
        raise ValueError("balance、monthly_payment 必須大於 0，annual_rate 介於 0 與 1")
    debt = DebtItem(name="debt", balance=balance, annual_rate=annual_rate, min_payment=monthly_payment)
    result = debt_schedule([debt], 0, "avalanche", rules)
    first_interest = money(balance * annual_rate / 12)
    data = {"balance": balance, "annual_rate": annual_rate, "monthly_payment": monthly_payment,
            "months": result.data["payoff_month"], "total_interest": result.data["total_interest"],
            "first_month_interest": first_interest}
    formulas = [FormulaStep(name="第 1 個月利息", formula="餘額 × 年利率 ÷ 12",
                            substituted=f"{fmt(balance)} × {annual_rate:g} ÷ 12", value=first_interest),
                FormulaStep(name="總利息", formula="逐月利息加總", substituted=f"共 {result.data['payoff_month']} 個月",
                            value=result.data["total_interest"])]
    return _result("debt_payoff", [balance, annual_rate, monthly_payment], rules, data, formulas)


class MonthState:
    """每月模擬的帳面狀態（simulate 與月份推進共用）。"""

    def __init__(self, profile: PlanProfile) -> None:
        """以檔案的現況建立起始狀態：現金 = 流動資產，其他資產不變。"""
        self.debts = list(profile.debts)
        self.balances = [d.balance for d in self.debts]
        self.cash = sum(a.value for a in profile.assets if a.liquid)
        self.other_assets = sum(a.value for a in profile.assets if not a.liquid)
        self.invest = 0
        self.goal = 0
        self.living = sum(e.monthly for e in profile.expenses)
        self.cum_interest = 0

    @classmethod
    def from_balances(cls, profile: PlanProfile, balances: dict) -> "MonthState":
        """從已存的帳面（月份推進）還原狀態。"""
        state = cls(profile)
        state.cash = int(balances["cash"])
        state.invest = int(balances.get("invest", 0))
        state.goal = int(balances.get("goal", 0))
        state.balances = [int(b) for b in balances["debts"]]
        state.cum_interest = int(balances.get("cum_interest", 0))
        return state

    def snapshot(self) -> dict:
        """目前的帳面（可存進資料庫）。"""
        return {"cash": self.cash, "invest": self.invest, "goal": self.goal, "debts": list(self.balances),
                "debt_total": self.debt_total, "net_worth": self.net_worth, "cum_interest": self.cum_interest}

    @property
    def debt_total(self) -> int:
        """負債餘額合計。"""
        return sum(max(0, b) for b in self.balances)

    @property
    def net_worth(self) -> int:
        """淨資產：現金 + 非流動資產 + 投資（以本金計）+ 目標儲蓄 − 負債。"""
        return self.cash + self.other_assets + self.invest + self.goal - self.debt_total

    def outflow(self) -> int:
        """每月必要流出：生活支出 + 還有餘額的負債的最低還款。"""
        return self.living + sum(d.min_payment for d, b in zip(self.debts, self.balances) if b > 0)

    def high_interest_left(self, rules: PlanRules) -> int:
        """高利負債的餘額合計。"""
        return sum(b for d, b in zip(self.debts, self.balances) if b > 0 and d.annual_rate >= rules.high_interest_rate)

    def step(self, allocation: Allocation, free_cash: int, strategy: Strategy, shock: int = 0) -> int:
        """前進一個月；free_cash 為未分配的結餘（可為負，代表入不敷出），shock 為事件造成的現金增減。

        回傳本月利息。投資以投入本金計算，不假設報酬（決策 D-07）。
        """
        self.balances, interest, left = debt_month(self.debts, self.balances, allocation.debt_extra, strategy)
        self.cum_interest += interest
        self.cash += allocation.emergency + free_cash + left + shock
        self.invest += allocation.invest
        self.goal += allocation.goal
        return interest


def simulate(profile: PlanProfile, allocation: Allocation, months: int, rules: PlanRules,
             strategy: Strategy = "avalanche") -> CalcResult:
    """方案試算：依每月分配模擬 months 個月；分配合計超過每月結餘時丟出 ValueError。"""
    if not 1 <= months <= 120:
        raise ValueError("months 必須介於 1 與 120")
    base = summarize(profile, rules).data
    surplus = base["surplus"]
    if allocation.total() > max(surplus, 0):
        raise ValueError(f"分配合計 {allocation.total():,} 元超過每月結餘 {surplus:,} 元")
    state = MonthState(profile)
    free_cash = surplus - allocation.total()
    rows = []
    high_free = 0 if state.high_interest_left(rules) == 0 else None
    debt_free = 0 if state.debt_total == 0 else None
    for month in range(1, months + 1):
        interest = state.step(allocation, free_cash, strategy)
        if high_free is None and state.high_interest_left(rules) == 0:
            high_free = month
        if debt_free is None and state.debt_total == 0:
            debt_free = month
        outflow = state.outflow()
        rows.append({"month": month, "cash": state.cash, "invest": state.invest, "goal": state.goal,
                     "debt_total": state.debt_total, "net_worth": state.net_worth, "interest": interest,
                     "emergency_months": ratio(state.cash / outflow) if outflow > 0 else None})
    last = rows[-1]
    data = {
        "allocation": allocation.model_dump(), "months": months, "strategy": strategy, "rows": rows,
        "interest_paid_total": state.cum_interest, "net_worth_start": base["net_worth"],
        "net_worth_end": last["net_worth"], "cash_end": last["cash"], "invest_end": last["invest"],
        "goal_end": last["goal"], "debt_total_end": last["debt_total"],
        "emergency_months_end": last["emergency_months"], "high_interest_free_month": high_free,
        "debt_free_month": debt_free, "unallocated": free_cash,
    }
    formulas = [
        FormulaStep(name=f"{months} 個月後淨資產", formula="現金 + 非流動資產 + 投資本金 + 目標儲蓄 − 負債",
                    substituted=f"{fmt(last['cash'])} + {fmt(state.other_assets)} + {fmt(last['invest'])} + "
                                f"{fmt(last['goal'])} − {fmt(last['debt_total'])}", value=last["net_worth"]),
        FormulaStep(name=f"{months} 個月累計利息", formula="逐月利息加總", substituted=f"{months} 個月",
                    value=state.cum_interest),
    ]
    payload = [_profile_payload(profile), allocation.model_dump(), months, strategy]
    return _result("simulate", payload, rules, data, formulas)


def compare(profile: PlanProfile, a: Allocation, b: Allocation, months: int, rules: PlanRules) -> CalcResult:
    """兩個方案並排比較；diff 為 B − A。"""
    ra = simulate(profile, a, months, rules)
    rb = simulate(profile, b, months, rules)
    keys = ("net_worth_end", "interest_paid_total", "cash_end", "debt_total_end")
    diff = {k: rb.data[k] - ra.data[k] for k in keys}
    data = {"a": ra.data, "b": rb.data, "diff": diff}
    payload = [_profile_payload(profile), a.model_dump(), b.model_dump(), months]
    return _result("compare", payload, rules, data, ra.formulas + rb.formulas)


# ---------------------------------------------------------------- 優先順序


def priority_check(profile: PlanProfile, rules: PlanRules) -> CalcResult:
    """五個項目的狀態與建議順序（第 5.4 節 priority_check 的規則）。"""
    s = summarize(profile, rules).data
    items: dict[str, dict] = {}
    if s["high_interest_count"]:
        items["high_interest_debt"] = {
            "status": "urgent",
            "reason": f"有 {s['high_interest_count']} 筆年利率至少 {pct(rules.high_interest_rate)} 的負債，"
                      f"共 {fmt(s['high_interest_debt'])} 元，每月利息約 {fmt(s['high_interest_monthly_interest'])} 元",
        }
    else:
        items["high_interest_debt"] = {"status": "na", "reason": "沒有高利負債"}
    months = s["emergency_months"]
    if months is not None and months >= rules.emergency_months_target:
        items["emergency_fund"] = {"status": "ok", "reason": f"預備金約 {months:.1f} 個月，已達 "
                                                             f"{rules.emergency_months_target:g} 個月"}
    elif months is not None and months >= rules.emergency_months_min:
        items["emergency_fund"] = {"status": "needed", "reason": f"預備金約 {months:.1f} 個月，還沒達到 "
                                                                 f"{rules.emergency_months_target:g} 個月"}
    else:
        shown = f"{months:.1f}" if months is not None else "0"
        items["emergency_fund"] = {"status": "urgent", "reason": f"預備金約 {shown} 個月，低於 "
                                                                 f"{rules.emergency_months_min:g} 個月"}
    ins = profile.insurance
    if profile.dependents > 0 and ins.life is not True:
        items["insurance"] = {"status": "urgent", "reason": f"有 {profile.dependents} 位扶養人口，但沒有壽險保障"}
    elif ins.medical is not True or ins.accident is not True:
        items["insurance"] = {"status": "needed", "reason": "醫療險或意外險還沒有準備"}
    else:
        items["insurance"] = {"status": "ok", "reason": "基本保障已具備"}
    if s["surplus"] > 0:
        items["goal_saving"] = {"status": "needed", "reason": f"每月結餘 {fmt(s['surplus'])} 元，可以為目標儲蓄"}
    else:
        items["goal_saving"] = {"status": "na", "reason": "每月結餘不是正數，要先調整收支"}
    before = [items[k]["status"] for k in ("high_interest_debt", "emergency_fund", "insurance")]
    if all(st in ("ok", "na") for st in before):
        items["investing"] = {"status": "needed", "reason": "前面的項目都已完成，可以開始學習投資"}
    else:
        items["investing"] = {"status": "later", "reason": "前面還有需要先處理的項目，投資排在它們之後"}
    order = list(rules.priority_order)
    recommended = sorted(order, key=lambda k: (_STATUS_RANK[items[k]["status"]], order.index(k)))
    for key in items:
        items[key]["label"] = PRIORITY_LABELS[key]
    data = {"items": items, "recommended": recommended,
            "recommended_labels": [PRIORITY_LABELS[k] for k in recommended],
            "surplus": s["surplus"], "goal_invest_monthly": profile.goal_invest_monthly,
            "goal_exceeds_surplus": profile.goal_invest_monthly > max(s["surplus"], 0)}
    return _result("priority", _profile_payload(profile), rules, data, [])


# ---------------------------------------------------------------- 差異


def variance(planned: dict[str, int], actual: dict[str, int], rules: PlanRules) -> CalcResult:
    """計畫與實際的差異：diff = 實際 − 計畫；diff_rate = diff ÷ 計畫（計畫為 0 時為 None）。"""
    keys = list(dict.fromkeys(list(planned) + list(actual)))
    items = {}
    for key in keys:
        p = int(planned.get(key, 0))
        a = int(actual.get(key, 0))
        diff = a - p
        items[key] = {"planned": p, "actual": a, "diff": diff, "diff_rate": ratio(diff / p) if p else None}
    data = {"items": items, "planned_total": sum(int(v) for v in planned.values()),
            "actual_total": sum(int(v) for v in actual.values())}
    return _result("variance", [planned, actual], rules, data, [])


def months_to_target(gap: int, monthly: int) -> int | None:
    """以每月固定金額補足差額需要的月數（向上取整）；monthly ≤ 0 時為 None。"""
    if gap <= 0:
        return 0
    if monthly <= 0:
        return None
    return math.ceil(gap / monthly)


# ---------------------------------------------------------------- 資料檢查


def validate_profile(profile: PlanProfile, rules: PlanRules) -> CalcResult:
    """檢查檔案是否完整與有沒有異常值（步驟 2 的完成條件；第 7.1 節）。

    完整度 = 五個檢查項目中已滿足的比例：收入、支出、資產、負債（或勾選沒有負債）、三種保險都已回答。
    """
    checks = {
        "income": bool(profile.incomes),
        "expenses": bool(profile.expenses),
        "assets": bool(profile.assets),
        "debts": bool(profile.debts) or profile.no_debt_confirmed,
        "insurance": None not in (profile.insurance.medical, profile.insurance.accident, profile.insurance.life),
    }
    labels = {"income": "至少一筆收入", "expenses": "至少一筆生活支出", "assets": "至少一筆資產（例如活存）",
              "debts": "負債清單，或勾選「我沒有負債」", "insurance": "醫療、意外、壽險三題都要回答"}
    missing = [labels[k] for k, ok in checks.items() if not ok]
    anomalies: list[str] = []
    income = sum(i.monthly for i in profile.incomes)
    living = sum(e.monthly for e in profile.expenses)
    for d in profile.debts:
        if d.annual_rate > 0.2:
            anomalies.append(f"{d.name} 的年利率 {pct(d.annual_rate)} 偏高，請確認是不是把百分比填成小數")
        if d.balance > 0 and d.min_payment <= money(d.balance * d.annual_rate / 12):
            anomalies.append(f"{d.name} 的每月還款不超過利息，照這樣付永遠還不完")
        if d.min_payment > d.balance > 0:
            anomalies.append(f"{d.name} 的每月還款大於餘額")
    if income > 0 and living > income * 3:
        anomalies.append("生活支出超過收入的 3 倍，請確認金額是否填錯（例如多一個 0）")
    for i in profile.incomes:
        if i.monthly > 2_000_000:
            anomalies.append(f"{i.name} 每月 {fmt(i.monthly)} 元，請確認是不是填成年收入")
    completeness = ratio(sum(checks.values()) / len(checks))
    data = {"completeness": completeness, "checks": checks, "missing": missing, "anomalies": anomalies}
    return _result("validate", _profile_payload(profile) | {"no_debt": profile.no_debt_confirmed}, rules, data, [])
