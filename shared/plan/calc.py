"""理財規劃的純計算（docs/spec/architecture_plan.md 第 5.4 節）。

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

from shared.plan.client import client_for, plan_checks, reserve_amount
from shared.plan.models import (
    ALLOCATION_LABELS,
    PRIORITY_LABELS,
    PRIORITY_SLOTS,
    Allocation,
    CalcResult,
    DebtItem,
    FormulaStep,
    Light,
    PlanProfile,
    Withdrawal,
)
from shared.plan.rules import PlanRules

Strategy = Literal["avalanche", "snowball"]
# 檔案完整度的檢查項目（順序固定；docs/spec/architecture_flow.md 第 5.3 節）
MISSING_LABELS: dict[str, str] = {
    "income": "至少一筆收入", "expenses": "至少一筆生活支出", "assets": "至少一筆資產（例如活存）",
    "debts": "負債清單，或勾選「我沒有負債」", "insurance": "醫療、意外、壽險三題都要回答",
    "goals": "至少一個目標（金額與期限）", "worries": "你最擔心的事",
}
CLIENT_MISSING_LABELS: dict[str, str] = {"worries": "你判斷的最大風險"}      # 客戶模式只缺規劃師的判斷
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


RATIO_FORMULAS = {"儲蓄率", "每月還款負擔", "負債比"}   # 結果是比率的計算式
MONTH_FORMULAS = {"預備金月數"}                       # 結果是月數的計算式


def formula_result(step: FormulaStep) -> str:
    """計算式的結果文字（第 16.1 節）：比率為百分比、預備金月數為「x.x 個月」，其他為「n,nnn 元」。"""
    if step.name in MONTH_FORMULAS:
        return "無法計算" if step.substituted.rstrip().endswith("÷ 0") else f"{step.value:.1f} 個月"
    if step.name in RATIO_FORMULAS:
        return "無法計算" if step.substituted.rstrip().endswith("÷ 0") else pct(step.value)
    return f"{fmt(step.value)} 元"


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
                                       "goal_invest_monthly", "goals"})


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
    """緊急預備金月數，以及距離最低與建議月數的差額（outflow 為每月支出（生活支出＋最低還款））。"""
    months = ratio(liquid / outflow) if outflow > 0 else None
    gap_min = max(0, money(outflow * rules.emergency_months_min - liquid))
    gap_target = max(0, money(outflow * rules.emergency_months_target - liquid))
    formulas = [
        FormulaStep(name="預備金月數", formula="流動資產 ÷ 每月支出（生活支出＋最低還款）",
                    substituted=f"{fmt(liquid)} ÷ {fmt(outflow)}", value=months if months is not None else 0.0),
        FormulaStep(name=f"距 {rules.emergency_months_min:g} 個月的差額",
                    formula=f"每月支出 × {rules.emergency_months_min:g} − 流動資產",
                    substituted=f"{fmt(outflow)} × {rules.emergency_months_min:g} − {fmt(liquid)}", value=gap_min),
        FormulaStep(name=f"距 {rules.emergency_months_target:g} 個月的差額",
                    formula=f"每月支出 × {rules.emergency_months_target:g} − 流動資產",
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


def protection_gap(profile: PlanProfile) -> list[str]:
    """缺少的基本保障：醫療險、意外險沒有投保時列入；有扶養人口且沒有壽險時列入壽險。"""
    ins = profile.insurance
    gap = [label for key, label in (("medical", "醫療險"), ("accident", "意外險")) if getattr(ins, key) is not True]
    if profile.dependents > 0 and ins.life is not True:
        gap.append("壽險")
    return gap


def protection_light(profile: PlanProfile) -> Light:
    """保障缺口的燈號：有扶養人口且沒有壽險紅燈；醫療或意外險沒有黃燈；否則綠燈。"""
    ins = profile.insurance
    if profile.dependents > 0 and ins.life is not True:
        return "red"
    if ins.medical is not True or ins.accident is not True:
        return "yellow"
    return "green"


def _debt_asset_light(value: float | None, debt_total: int, rules: PlanRules) -> Light:
    """負債比的燈號（門檻為示意值）；資產為 0 時，有負債紅燈、沒有負債綠燈。"""
    if value is None:
        return "red" if debt_total > 0 else "green"
    return _light_high_bad(value, rules.debt_asset_warn, rules.debt_asset_danger)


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
    debt_to_asset = ratio(debt_total / asset_total) if asset_total > 0 else None
    gap = protection_gap(profile)
    goal_need = sum(math.ceil(g.amount / g.months) for g in profile.goals)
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
        FormulaStep(name="負債比", formula="負債合計 ÷ 資產合計",
                    substituted=f"{fmt(debt_total)} ÷ {fmt(asset_total)}",
                    value=debt_to_asset if debt_to_asset is not None else 0.0),
        FormulaStep(name="目標每月所需", formula="Σ 向上取整（目標金額 ÷ 月數）",
                    substituted=" + ".join(f"{fmt(g.amount)} ÷ {g.months}" for g in profile.goals) or "0",
                    value=goal_need),
    ]
    lights: dict[str, Light] = {
        "savings_rate": _light_low_bad(savings_rate, rules.savings_rate_warn, rules.savings_rate_good)
        if income > 0 else "red",
        "emergency_months": _light_low_bad(months, rules.emergency_months_min, rules.emergency_months_target),
        "debt_service": _light_high_bad(debt_service, rules.debt_service_warn, rules.debt_service_danger),
        "high_interest_debt": "red" if high else "green",
        "debt_to_asset": _debt_asset_light(debt_to_asset, debt_total, rules),
        "protection": protection_light(profile),
    }
    data = {
        "income_total": income, "living_expenses": living, "min_payments": min_payments, "outflow": outflow,
        "surplus": surplus, "savings_rate": savings_rate, "liquid_assets": liquid, "emergency_months": months,
        "emergency_gap_min": ef.data["gap_min"], "emergency_gap_target": ef.data["gap_target"],
        "asset_total": asset_total, "debt_total": debt_total, "debt_service_ratio": debt_service,
        "high_interest_debt": high_balance, "high_interest_count": len(high),
        "high_interest_monthly_interest": high_interest, "net_worth": net_worth,
        "goal_invest_monthly": profile.goal_invest_monthly, "lights": lights,
        "debt_to_asset_ratio": debt_to_asset, "protection_gap": gap, "goal_monthly_need": goal_need,
        "goal_need_ratio": ratio(goal_need / surplus) if surplus > 0 else None,
    }
    return _result("summary", _profile_payload(profile), rules, data, formulas)


def investment_check(profile: PlanProfile, amount: int, rules: PlanRules) -> CalcResult:
    """一筆要投入的錢相對於流動資產、總資產、每月結餘與預備金的比較（docs/spec/architecture_profile.md 第 4 節）。

    amount 是使用者自己提供的金額（訊息或下單），必須大於 0。回傳的 data 不重複放 amount。
    """
    if amount <= 0:
        raise ValueError("amount 必須大於 0")
    s = summarize(profile, rules).data
    liquid, assets, surplus, outflow = s["liquid_assets"], s["asset_total"], s["surplus"], s["outflow"]
    after = ratio(max(0, liquid - amount) / outflow) if outflow > 0 else None
    share_liquid = ratio(amount / liquid) if liquid > 0 else None
    share_assets = ratio(amount / assets) if assets > 0 else None
    surplus_months = round(amount / surplus, 1) if surplus > 0 else None
    data = {
        "share_of_liquid": share_liquid,
        "share_of_assets": share_assets,
        "surplus_months": surplus_months,
        "exceeds_liquid": amount > liquid,
        "emergency_months_after": after,
        "emergency_light_after": _light_low_bad(after, rules.emergency_months_min, rules.emergency_months_target),
        "below_min_after": after is not None and after < rules.emergency_months_min,
        "high_interest_first": s["high_interest_count"] > 0,
    }
    formulas = [
        FormulaStep(name="投入占流動資產", formula="投入金額 ÷ 流動資產",
                    substituted=f"{fmt(amount)} ÷ {fmt(liquid)}", value=share_liquid or 0.0),
        FormulaStep(name="投入占總資產", formula="投入金額 ÷ 資產合計",
                    substituted=f"{fmt(amount)} ÷ {fmt(assets)}", value=share_assets or 0.0),
        FormulaStep(name="相當於幾個月結餘", formula="投入金額 ÷ 每月結餘",
                    substituted=f"{fmt(amount)} ÷ {fmt(surplus)}", value=surplus_months or 0.0),
        FormulaStep(name="投入後預備金月數", formula="（流動資產 − 投入金額）÷ 每月支出（生活支出＋最低還款）",
                    substituted=f"({fmt(liquid)} − {fmt(amount)}) ÷ {fmt(outflow)}", value=after or 0.0),
    ]
    return _result("investment_check", {"profile": _profile_payload(profile), "amount": amount}, rules, data, formulas)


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

    def coverage(self) -> float | None:
        """預備金覆蓋月數 = 現金 ÷ 每月必要流出；流出為 0 時為 None。"""
        outflow = self.outflow()
        return ratio(self.cash / outflow) if outflow > 0 else None

    def withdraw(self, withdrawal: "Withdrawal | None") -> None:
        """第 1 個月月初從流動存款一次動用（決策 D-56）：還債依年利率由高到低直接扣餘額（不計當月利息），
        目標儲蓄與投資加進各自的池子。金額的上限由 withdrawal_errors 檢查。"""
        if withdrawal is None or withdrawal.amount <= 0:
            return
        amount = withdrawal.amount
        self.cash -= amount
        if withdrawal.use == "goal":
            self.goal += amount
        elif withdrawal.use == "invest":
            self.invest += amount
        else:
            left = amount
            for i in _order(self.debts, "avalanche"):
                pay = min(left, max(self.balances[i], 0))
                self.balances[i] -= pay
                left -= pay
            self.cash += left          # 超過負債合計的部分（驗證會擋下）留在現金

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


def reserved_amount(profile: PlanProfile) -> int:
    """客戶要求每月保留、實際會花掉的錢（例如和朋友聚會）；self 模式與沒有這種要求的客戶為 0。"""
    return reserve_amount(client_for(profile))


def reserved_spent(surplus: int, allocation: Allocation, reserved: int) -> int:
    """未分配的結餘中，每月實際花在保留用途的金額：min(reserved, 未分配)；結餘已分完時為 0。"""
    return max(0, min(reserved, surplus - allocation.total()))


def simulate(profile: PlanProfile, allocation: Allocation, months: int, rules: PlanRules,
             strategy: Strategy = "avalanche", withdrawal: Withdrawal | None = None, reserved: int = 0) -> CalcResult:
    """方案試算：第 1 個月月初先動用存款（withdrawal），再依每月分配模擬 months 個月。

    reserved 為客戶要求每月保留、實際會花掉的錢（reserved_amount）：不會留在現金。
    分配合計超過每月結餘，或動用超過硬限制（withdrawal_errors）時丟出 ValueError。
    """
    if not 1 <= months <= 120:
        raise ValueError("months 必須介於 1 與 120")
    base = summarize(profile, rules).data
    surplus = base["surplus"]
    if allocation.total() > max(surplus, 0):
        raise ValueError(f"分配合計 {allocation.total():,} 元超過每月結餘 {surplus:,} 元")
    errors = withdrawal_errors(profile, withdrawal)
    if errors:
        raise ValueError(errors[0])
    state = MonthState(profile)
    state.withdraw(withdrawal)
    coverage_after = state.coverage()
    spent = reserved_spent(surplus, allocation, reserved)
    free_cash = surplus - allocation.total() - spent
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
        "withdrawal": (withdrawal or Withdrawal()).model_dump(), "coverage_after": coverage_after,
        "interest_paid_total": state.cum_interest, "net_worth_start": base["net_worth"],
        "net_worth_end": last["net_worth"], "cash_end": last["cash"], "invest_end": last["invest"],
        "goal_end": last["goal"], "debt_total_end": last["debt_total"],
        "emergency_months_end": last["emergency_months"], "high_interest_free_month": high_free,
        "debt_free_month": debt_free, "unallocated": free_cash, "reserved": spent,
    }
    formulas = [
        FormulaStep(name=f"{months} 個月後淨資產", formula="現金 + 非流動資產 + 投資本金 + 目標儲蓄 − 負債",
                    substituted=f"{fmt(last['cash'])} + {fmt(state.other_assets)} + {fmt(last['invest'])} + "
                                f"{fmt(last['goal'])} − {fmt(last['debt_total'])}", value=last["net_worth"]),
        FormulaStep(name=f"{months} 個月累計利息", formula="逐月利息加總", substituted=f"{months} 個月",
                    value=state.cum_interest),
    ]
    payload = [_profile_payload(profile), allocation.model_dump(), months, strategy,
               (withdrawal or Withdrawal()).model_dump(), *([reserved] if reserved else [])]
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
                      f"每月利息約 {fmt(s['high_interest_monthly_interest'])} 元",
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

    完整度 = 七個檢查項目中已滿足的比例：收入、支出、資產、負債（或勾選沒有負債）、三種保險都已回答，
    以及規劃流程修訂新增的目標、擔心的事（docs/spec/architecture_flow.md 第 5.3 節）。
    優先順序可以只排一部分或不排，不算進完整度（試玩回饋，決策 D-137）。
    missing 的順序固定，第 2 步的追問也依這個順序。
    """
    checks = {
        "income": bool(profile.incomes),
        "expenses": bool(profile.expenses),
        "assets": bool(profile.assets),
        "debts": bool(profile.debts) or profile.no_debt_confirmed,
        "insurance": None not in (profile.insurance.medical, profile.insurance.accident, profile.insurance.life),
        "goals": bool(profile.goals),
        "worries": len(profile.worries.strip()) >= 2,
    }
    labels = {**MISSING_LABELS, **(CLIENT_MISSING_LABELS if profile.is_client else {})}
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
    data = {"completeness": completeness, "checks": checks, "missing": missing, "anomalies": anomalies,
            "missing_keys": [k for k, ok in checks.items() if not ok]}
    payload = _profile_payload(profile) | {"no_debt": profile.no_debt_confirmed,
                                           "ranking": profile.priority_ranking, "worries": profile.worries}
    return _result("validate", payload, rules, data, [])


# ---------------------------------------------------------------- 初步分析報告的指標（docs/spec/architecture_flow.md 第 6.2 節）

REPORT_KEYS = ("savings_rate", "emergency_months", "debt_service", "debt_to_asset", "high_interest_debt",
               "protection_gap", "goals")
REPORT_LABELS: dict[str, str] = {
    "savings_rate": "結餘率", "emergency_months": "預備金可撐月數", "debt_service": "每月還款負擔",
    "debt_to_asset": "負債比", "high_interest_debt": "高利負債", "protection_gap": "保障缺口", "goals": "目標所需",
}
_REPORT_LIGHTS = {"savings_rate": "savings_rate", "emergency_months": "emergency_months", "debt_service": "debt_service",
                  "debt_to_asset": "debt_to_asset", "high_interest_debt": "high_interest_debt",
                  "protection_gap": "protection"}
_REPORT_FORMULAS = {"savings_rate": "儲蓄率", "emergency_months": "預備金月數", "debt_service": "每月還款負擔",
                    "debt_to_asset": "負債比", "high_interest_debt": "高利負債月息", "goals": "目標每月所需"}


def _p(value: float) -> str:
    """門檻的百分比文字，例如 0.1 → 10%。"""
    return f"{value * 100:g}%"


def report_metrics(profile: PlanProfile, rules: PlanRules) -> list[dict]:
    """報告的七項指標（順序固定）：key、label、value、display、light（goals 為 None）、reference、formula。"""
    s = summarize(profile, rules).data
    lights = s["lights"]
    months = s["emergency_months"]
    gap = s["protection_gap"]
    goal_ratio = s["goal_need_ratio"]
    if not profile.goals:
        goal_text = "沒有目標"
    else:
        goal_text = f"每月需要 {fmt(s['goal_monthly_need'])} 元"
        goal_text += f"，佔結餘 {pct(goal_ratio)}" if goal_ratio is not None else "，每月結餘不是正數"
    values: dict[str, tuple] = {
        "savings_rate": (s["savings_rate"], pct(s["savings_rate"]),
                         f"低於 {_p(rules.savings_rate_warn)} 為紅燈，{_p(rules.savings_rate_good)} 以上為綠燈"),
        "emergency_months": (months, "—" if months is None else f"{months:.1f} 個月",
                             f"一般常見 {rules.emergency_months_min:g} 到 {rules.emergency_months_target:g} 個月"),
        "debt_service": (s["debt_service_ratio"], pct(s["debt_service_ratio"]),
                         f"{_p(rules.debt_service_warn)} 以上為黃燈，{_p(rules.debt_service_danger)} 以上為紅燈"),
        "debt_to_asset": (s["debt_to_asset_ratio"],
                          "—（沒有資產）" if s["debt_to_asset_ratio"] is None else pct(s["debt_to_asset_ratio"]),
                          f"{_p(rules.debt_asset_warn)} 以上為黃燈，{_p(rules.debt_asset_danger)} 以上為紅燈（示意）"),
        "high_interest_debt": (s["high_interest_monthly_interest"],
                               f"每月利息約 {fmt(s['high_interest_monthly_interest'])} 元" if s["high_interest_count"]
                               else "沒有", f"年利率 {_p(rules.high_interest_rate)} 以上視為高利"),
        "protection_gap": (len(gap), "缺：" + "、".join(gap) if gap else "沒有缺口", "醫療險、意外險；有扶養人口時含壽險"),
        "goals": (goal_ratio, goal_text, "目標每月所需佔每月結餘的比例"),
    }
    metrics = []
    for key in REPORT_KEYS:
        value, display, reference = values[key]
        metrics.append({"key": key, "label": REPORT_LABELS[key], "value": value, "display": display,
                        "light": lights.get(_REPORT_LIGHTS[key]) if key in _REPORT_LIGHTS else None,
                        "reference": reference, "formula": _REPORT_FORMULAS.get(key)})
    return metrics


# ---------------------------------------------------------------- 方案（docs/spec/architecture_flow.md 第 6.3 節）


def applicable_slots(profile: PlanProfile) -> set[str]:
    """適用的分配用途：第 4 步只有預備金、目標儲蓄、投資三個用途（試玩回饋，決策 D-139）。

    額外還債與保費從方案試算中拿掉：負債的最低還款已先從結餘扣除，額外還款在模擬財務人生中隨時可以做。
    """
    del profile  # 保留參數：呼叫端不必改，之後若要依檔案決定用途也不必改介面
    return {"emergency", "goal", "invest"}


def allocatable(profile: PlanProfile, rules: PlanRules) -> int:
    """可以分配的每月結餘：結餘扣掉客戶要求每月保留、實際會花掉的錢（architecture_client.md 第 1.2 節）。

    分配的百分比都以它為底。結餘不夠保留時（改版前調整過數字的舊檔案），沒有東西可以扣，等於每月結餘。
    """
    surplus = summarize(profile, rules).data["surplus"]
    reserved = reserved_amount(profile)
    return surplus - reserved if surplus > reserved else surplus


def default_allocation(profile: PlanProfile, rules: PlanRules) -> Allocation:
    """滑桿起點：依使用者的排序，把每月結餘依 default_weights 分給前幾個適用的用途（決策 D-38）。

    排序可以只排一部分或不排（決策 D-137）：沒有排到任何適用的用途時，平均分給三個用途。
    結餘 ≤ 0 時全部為 0。這是起點，不是推薦。
    """
    return allocation_for_ranking(profile, rules, profile.priority_ranking)


def allocation_for_ranking(profile: PlanProfile, rules: PlanRules, ranking: list[str]) -> Allocation:
    """依某個排序（排序項目的 key），把每月結餘依 default_weights 分給前幾個適用的用途。

    排到的適用用途在前，沒排到的依 Allocation 欄位順序接在後面；一個適用用途都沒排到時平均分配。
    """
    surplus = allocatable(profile, rules)
    values = {k: 0 for k in Allocation.model_fields}
    if surplus <= 0:
        return Allocation(**values)
    usable = [k for k in Allocation.model_fields if k in applicable_slots(profile)]
    ranked = list(dict.fromkeys(PRIORITY_SLOTS[k] for k in ranking if PRIORITY_SLOTS[k] in usable))
    if not ranked:
        share = surplus // len(usable)
        for slot in usable:
            values[slot] = share
        values[usable[0]] += surplus - share * len(usable)
        return Allocation(**values)
    slots = ranked + [k for k in usable if k not in ranked]
    weights = rules.default_weights[:len(slots)]
    slots = slots[:len(weights)]
    total_w = sum(weights)
    amounts = [money(surplus * w / total_w) for w in weights]
    amounts[0] += surplus - sum(amounts)
    for slot, amount in zip(slots, amounts):
        values[slot] = amount
    return Allocation(**values)


def allocation_shares(allocation: Allocation, surplus: int) -> dict[str, int]:
    """各用途佔可分配金額的百分比（四捨五入到整數；surplus 為 allocatable 的值，≤ 0 時全部為 0）。

    玩家分掉客戶要保留的錢時，合計會超過 100。
    """
    if surplus <= 0:
        return {k: 0 for k in Allocation.model_fields}
    return {k: money(v * 100 / surplus) for k, v in allocation.model_dump().items()}


def allocation_from_shares(shares: dict[str, int], surplus: int) -> Allocation:
    """百分比 → 金額：結餘 × 比例，以 100 元為單位四捨五入，差額加到比例最大的用途（第 16.3 節）。"""
    top = max(Allocation.model_fields, key=lambda k: shares.get(k, 0))
    for unit in (100, 1):   # 結餘太小、以 100 元為單位會讓差額變負數時，改以元為單位
        values = {k: money(surplus * shares.get(k, 0) / 100 / unit) * unit for k in Allocation.model_fields}
        values[top] += surplus - sum(values.values())
        if values[top] >= 0:
            break
    return Allocation(**values)


def shares_note(alt: Allocation, user: Allocation, surplus: int) -> str:
    """程式寫的方案說明：和使用者的方案相比，比例差最多的多放與少放各一個用途。"""
    a, u = allocation_shares(alt, surplus), allocation_shares(user, surplus)
    diff = {k: a[k] - u[k] for k in a}
    more = max(diff, key=lambda k: diff[k])
    less = min(diff, key=lambda k: diff[k])
    parts = []
    if diff[more] > 0:
        parts.append(f"多放 {diff[more]}% 到{ALLOCATION_LABELS[more]}")
    if diff[less] < 0:
        parts.append(f"少放 {-diff[less]}% 到{ALLOCATION_LABELS[less]}")
    return "和你的方案相比，每月" + "、".join(parts) + "。" if parts else "這個方案和你的方案比例相近。"


def alt_allocation(profile: PlanProfile, rules: PlanRules, user: Allocation) -> tuple[str, Allocation] | None:
    """程式配的第二個方案（決策 D-84）：依序試「一般順序」「反過來的排序」「使用者配最少的用途優先」。

    候選要可行、和使用者方案有差異；替客戶規劃時優先挑符合最多要求的，一樣多時取順序在前的。
    回傳（名稱, 分配）；都不行時回傳 None。
    """
    share_base = allocatable(profile, rules)
    if share_base <= 0:
        return None
    usable = [s for s in Allocation.model_fields if s in applicable_slots(profile)]
    reverse = list(reversed(profile.priority_ranking)) if profile.priority_ranking else []
    candidates: list[tuple[str, Allocation]] = [
        ("一般順序", allocation_for_ranking(profile, rules, list(rules.priority_order))),
        ("反過來的排序", allocation_for_ranking(profile, rules, reverse)),
    ]
    least = min(usable, key=lambda k: (getattr(user, k), usable.index(k)))
    candidates.append((f"{ALLOCATION_LABELS[least]}優先", Allocation(**{k: (share_base if k == least else 0)
                                                                         for k in Allocation.model_fields})))
    usable_ones = [c for c in candidates if c[1].total() == share_base
                   and not validate_allocation(profile, c[1], rules)
                   and scenario_distinct(c[1], user, share_base, rules)]
    if not usable_ones:
        return None
    return max(usable_ones, key=lambda c: sum(r["met"] for r in requirement_checks(profile, c[1], rules)))


def requirement_checks(profile: PlanProfile, allocation: Allocation, rules: PlanRules,
                       withdrawal: Withdrawal | None = None, goals: list[dict] | None = None,
                       horizon: int = 60) -> list[dict]:
    """這個方案是否符合客戶的每一項要求（{"id", "text", "met"}）；self 模式為空清單，不排名、不加總。

    goals 為 scenario_metrics 的目標清單；沒有給時重新試算 horizon 個月。分配超過每月結餘時丟出 ValueError。
    """
    client = client_for(profile)
    if client is None:
        return []
    if goals is None:
        goals = scenario_metrics(profile, allocation, rules, horizon, withdrawal,
                                 reserved=reserved_amount(profile)).data["goals"]
    surplus = summarize(profile, rules).data["surplus"]
    return plan_checks(client, profile, surplus, allocation, withdrawal, goals)


def liquid_total(profile: PlanProfile) -> int:
    """流動存款（含預備金）= 流動資產合計（預備金與存款是同一個池子，決策 D-54）。"""
    return sum(a.value for a in profile.assets if a.liquid)


def withdrawal_errors(profile: PlanProfile, withdrawal: Withdrawal | None) -> list[str]:
    """動用存款的硬限制（docs/spec/architecture_flow.md 第 18.4 節）：只擋真正不可能的事。"""
    if withdrawal is None or withdrawal.amount <= 0:
        return []
    errors = []
    liquid = liquid_total(profile)
    if withdrawal.amount > liquid:
        errors.append(f"動用 {fmt(withdrawal.amount)} 元超過{profile.owner}的流動存款 {fmt(liquid)} 元；"
                      f"最多只能動用 {fmt(liquid)} 元。")
    if withdrawal.use == "debt_extra":
        debt_total = sum(d.balance for d in profile.debts if d.balance > 0)
        if debt_total == 0:
            errors.append(f"{profile.owner}沒有負債，動用存款的用途請選目標儲蓄或投資。")
        elif withdrawal.amount > debt_total:
            errors.append(f"動用 {fmt(withdrawal.amount)} 元超過負債合計 {fmt(debt_total)} 元；"
                          f"還債最多只需要 {fmt(debt_total)} 元。")
    return errors


def validate_allocation(profile: PlanProfile, allocation: Allocation, rules: PlanRules,
                        withdrawal: Withdrawal | None = None) -> list[str]:
    """方案的可行性檢查（設計原則 2、第 18.4 節）；回傳說明修正方式的錯誤訊息，空清單代表可行。

    負債的最低還款在計算結餘時已先扣除，是必付項目，不在分配內（決策 D-37）。
    預備金低於目標或參考範圍不是錯誤，只有中性提示（emergency_hints）。
    """
    surplus = summarize(profile, rules).data["surplus"]
    if surplus <= 0:
        hint = "" if profile.is_client else "；請回第 2 步確認收支"      # 客戶的收支不能改
        return [f"每月結餘是 {fmt(surplus)} 元，沒有可以分配的錢{hint}。"]
    errors = []
    total = allocation.total()
    floor = allocatable(profile, rules)      # 客戶要求每月保留的錢可以不分配；分配掉時只會標示不符合要求
    if total < floor:
        base = "每月結餘" if floor == surplus else "扣掉客戶要保留的錢之後，可分配的"
        errors.append(f"分配合計 {fmt(total)} 元，比{base} {fmt(floor)} 元少 {fmt(floor - total)} 元；"
                      f"請把 {fmt(floor - total)} 元分到任一個用途（例如預備金）。")
    elif total > surplus:
        errors.append(f"分配合計 {fmt(total)} 元，比每月結餘 {fmt(surplus)} 元多 {fmt(total - surplus)} 元；"
                      f"請從任一個用途減少 {fmt(total - surplus)} 元。")
    if allocation.debt_extra > 0 and not any(d.balance > 0 for d in profile.debts):
        errors.append(f"{profile.owner}沒有負債，額外還債請填 0。")
    return errors + withdrawal_errors(profile, withdrawal)


def allocation_diff(a: Allocation, b: Allocation, surplus: int, wa: Withdrawal | None = None,
                    wb: Withdrawal | None = None) -> float:
    """兩個方案差距的最大值 ÷ 每月結餘（比率）：比較 5 個用途的每月金額，以及依用途分開的動用金額（決策 D-59）。

    結餘 ≤ 0 時為 0。
    """
    if surplus <= 0:
        return 0.0
    da = a.model_dump() | {f"w_{k}": v for k, v in (wa or Withdrawal()).by_use().items()}
    dbb = b.model_dump() | {f"w_{k}": v for k, v in (wb or Withdrawal()).by_use().items()}
    return ratio(max(abs(da[k] - dbb[k]) for k in da) / surplus)


def scenario_distinct(a: Allocation, b: Allocation, surplus: int, rules: PlanRules, wa: Withdrawal | None = None,
                      wb: Withdrawal | None = None) -> bool:
    """兩個方案是否有真正的取捨：至少一個用途（或一種動用）相差達每月結餘的 scenario_diff_min（決策 D-35、D-59）。"""
    return allocation_diff(a, b, surplus, wa, wb) >= rules.scenario_diff_min


def _goal_targets(profile: PlanProfile) -> list[int]:
    """目標儲蓄池依目標順序累加的門檻：第 i 個目標在累計金額 ≥ 前 i 個目標金額總和時達成。"""
    targets, running = [], 0
    for g in profile.goals:
        running += g.amount
        targets.append(running)
    return targets


def _run_plan(profile: PlanProfile, allocation: Allocation, rules: PlanRules, horizon: int,
              shock: tuple[int, int] | None = None, withdrawal: Withdrawal | None = None, reserved: int = 0) -> dict:
    """依方案逐月試算 horizon 個月（與 simulate 同一套每月步驟），可加上一次突發支出 (月份, 金額)。

    突發支出在該月月底發生：先從現金支付，不夠的部分從目標儲蓄池扣除，再不夠記為現金缺口（現金不為負）。
    第 1 個月月初先動用存款（withdrawal）；reserved 為客戶每月保留、實際會花掉的錢。
    回傳動用後（第 0 個月）與逐月的預備金覆蓋月數、目標達成月份、前 12 個月利息、還清月份與衝擊後的狀態。
    """
    surplus = summarize(profile, rules).data["surplus"]
    state = MonthState(profile)
    state.withdraw(withdrawal)
    coverage_after = state.coverage()
    free_cash = surplus - allocation.total() - reserved_spent(surplus, allocation, reserved)
    targets = _goal_targets(profile)
    reach: list[int | None] = [None for _ in targets]
    for i, target in enumerate(targets):
        if state.goal >= target:
            reach[i] = 0
    em_rows: list[float | None] = []
    after: dict = {"emergency_months_after": None, "cash_shortfall": 0}
    interest_12 = 0
    high_free = 0 if state.high_interest_left(rules) == 0 else None
    debt_free = 0 if state.debt_total == 0 else None
    for month in range(1, horizon + 1):
        interest = state.step(allocation, free_cash, "avalanche")
        if month <= 12:
            interest_12 += interest
        if shock is not None and month == shock[0]:
            pay = shock[1]
            from_cash = min(max(state.cash, 0), pay)
            state.cash -= from_cash
            rest = pay - from_cash
            from_goal = min(state.goal, rest)
            state.goal -= from_goal
            outflow = state.outflow()
            after = {"emergency_months_after": ratio(state.cash / outflow) if outflow > 0 else None,
                     "cash_shortfall": rest - from_goal}
        for i, target in enumerate(targets):
            if reach[i] is None and state.goal >= target:
                reach[i] = month
        if high_free is None and state.high_interest_left(rules) == 0:
            high_free = month
        if debt_free is None and state.debt_total == 0:
            debt_free = month
        outflow = state.outflow()
        em_rows.append(ratio(state.cash / outflow) if outflow > 0 else None)
    return {"coverage_after": coverage_after, "emergency_months": em_rows, "goal_reach": reach,
            "interest_12": interest_12,
            "high_interest_free_month": high_free, "debt_free_month": debt_free, **after}


def _first_month(start: float | None, rows: list[float | None], threshold: float) -> int | None:
    """預備金月數第一次達到門檻的月份；一開始就達到為 0，期間內未達到為 None。"""
    if start is None or start >= threshold:
        return 0
    return next((i + 1 for i, v in enumerate(rows) if v is None or v >= threshold), None)


def assess_shock(profile: PlanProfile, allocation: Allocation, rules: PlanRules, horizon: int = 60,
                 withdrawal: Withdrawal | None = None, reserved: int = 0) -> CalcResult:
    """衝擊測試（決策 D-48）：第 shock_month 個月月底發生「每月支出（生活支出＋最低還款） × shock_outflow_months」的突發支出。

    回傳 amount、month、emergency_months_after、cash_shortfall，以及每個目標的 delay_months
    （有衝擊與沒有衝擊的達成月份差；任一個為 None 時為 None）。衝擊的月份與金額不因動用存款而改變（決策 D-60）。
    """
    horizon = max(1, min(120, horizon))
    s = summarize(profile, rules).data
    amount = money(s["outflow"] * rules.shock_outflow_months)
    month = min(rules.shock_month, horizon)
    base = _run_plan(profile, allocation, rules, horizon, withdrawal=withdrawal, reserved=reserved)
    hit = _run_plan(profile, allocation, rules, horizon, (month, amount), withdrawal, reserved)
    goals = []
    for g, before, after in zip(profile.goals, base["goal_reach"], hit["goal_reach"]):
        goals.append({"name": g.name, "reach_month": after,
                      "delay_months": None if before is None or after is None else after - before})
    data = {"amount": amount, "month": month, "emergency_months_after": hit["emergency_months_after"],
            "cash_shortfall": hit["cash_shortfall"], "goals": goals}
    formulas = [FormulaStep(name="突發支出（示意）", formula=f"每月支出（生活支出＋最低還款） × {rules.shock_outflow_months:g}",
                            substituted=f"{fmt(s['outflow'])} × {rules.shock_outflow_months:g}", value=amount)]
    payload = [_profile_payload(profile), allocation.model_dump(), horizon, (withdrawal or Withdrawal()).model_dump(),
               *([reserved] if reserved else [])]
    return _result("shock", payload, rules, data, formulas)


def _recovery_month(start: float | None, rows: list[float | None]) -> int | None:
    """覆蓋月數回到動用前水準（start）的第一個月份；期間內沒有回到為 None。"""
    if start is None:
        return None
    return next((i + 1 for i, v in enumerate(rows) if v is None or v >= start - 0.005), None)


def scenario_metrics(profile: PlanProfile, allocation: Allocation, rules: PlanRules, horizon: int = 60,
                     withdrawal: Withdrawal | None = None, target_months: float | None = None,
                     reserved: int = 0) -> CalcResult:
    """方案比較的同一組指標（設計原則 5、第 18.5 節，全由程式計算）。

    含動用存款後的覆蓋月數、最低點、回補到動用前的月份、達到目標月數的月份、目標達成月份、前 12 個月利息、
    還清月份與衝擊測試。target_months 為 None 時用參考下界（emergency_months_min）；
    reserved 為客戶每月保留、實際會花掉的錢，不算成留在現金的結餘。
    分配合計超過每月結餘或動用超過硬限制時丟出 ValueError（同 simulate）。
    """
    horizon = max(1, min(120, horizon))
    s = summarize(profile, rules).data
    if allocation.total() > max(s["surplus"], 0):
        raise ValueError(f"分配合計 {allocation.total():,} 元超過每月結餘 {s['surplus']:,} 元")
    errors = withdrawal_errors(profile, withdrawal)
    if errors:
        raise ValueError(errors[0])
    w = withdrawal or Withdrawal()
    target = rules.emergency_months_min if target_months is None else target_months
    run = _run_plan(profile, allocation, rules, horizon, withdrawal=w, reserved=reserved)
    start = s["emergency_months"]
    after = run["coverage_after"]
    series = [after, *run["emergency_months"]]
    known = [(v, i) for i, v in enumerate(series) if v is not None]
    low, low_month = min(known, key=lambda x: (x[0], x[1])) if known else (None, None)
    withdrew = w.amount > 0
    recovery = _recovery_month(start, run["emergency_months"]) if withdrew else None
    goals = [{"name": g.name, "amount": g.amount, "deadline": g.months, "reach_month": r,
              "within_deadline": r is not None and r <= g.months}
             for g, r in zip(profile.goals, run["goal_reach"])]
    shock = assess_shock(profile, allocation, rules, horizon, w, reserved).data
    data = {
        "allocation": allocation.model_dump(), "horizon": horizon, "withdrawal": w.model_dump(),
        "target_months": target, "coverage_start": start, "coverage_after": after,
        "coverage_low": low, "coverage_low_month": low_month,
        "recovery_month": recovery, "recovered": (recovery is not None) if withdrew else None,
        "target_month": _first_month(after, run["emergency_months"], target),
        "goals": goals, "interest_12": run["interest_12"],
        "high_interest_free_month": run["high_interest_free_month"], "debt_free_month": run["debt_free_month"],
        "shock": shock,
    }
    payload = [_profile_payload(profile), allocation.model_dump(), horizon, w.model_dump(), target,
               *([reserved] if reserved else [])]
    return _result("scenario", payload, rules, data, [])


def emergency_hints(coverage_after: float | None, target_months: float, rules: PlanRules, user_set: bool,
                    withdrew: bool = True, owner: str = "") -> list[str]:
    """預備金的中性提示（第 18.5 節）：不阻擋、不給建議，只描述覆蓋月數與目標、參考範圍的關係。

    withdrew 為 False（方案沒有動用存款）時寫「目前」，不寫「動用後」。owner 為客戶的名字（空字串代表使用者自己）；目標月數是使用者設定的。
    """
    hints = []
    lo, hi = rules.emergency_months_min, rules.emergency_months_target
    if coverage_after is not None and coverage_after < target_months:
        whose = f"你設定的 {target_months:g} 個月" if user_set else f"一般常見的 {target_months:g} 個月"
        whom = f"{owner}的" if owner else ""
        hints.append(f"{'動用後' if withdrew else '目前'}{whom}預備金可撐 {coverage_after:.1f} 個月，低於{whose}。")
    if user_set and target_months < lo:
        hints.append(f"你設定的目標 {target_months:g} 個月低於一般常見的 {lo:g} 到 {hi:g} 個月；"
                     "合理的月數會因收入穩定度、家人支援與保險而不同。")
    return hints
