"""模擬財務人生的每月引擎（docs/spec/architecture_life.md 第 6 節）。

全部是純函式：相同輸入一定得到相同輸出；不呼叫 LLM、不連網、不讀寫資料庫。
金額一律為整數元，四捨五入用 shared/plan/calc.money（ROUND_HALF_UP）。
"""

import math

from pydantic import BaseModel, ConfigDict

from shared.life import behaviors
from shared.life.market import LifeMarket
from shared.life.models import (
    CardEffect,
    Holding,
    LifeDebt,
    LifePlan,
    LifeState,
    MonthDecisions,
    MonthLog,
    MonthResult,
    OrderInput,
    RepaymentResult,
    TradeResult,
)
from shared.life.rules import LifeRules
from shared.plan import calc
from shared.plan.models import Allocation, DebtItem, PlanProfile, Withdrawal
from shared.plan.rules import PlanRules
from shared.sim import costs
from shared.sim.models import CostParams

REVOLVING_NAME = "信用卡循環"


class EngineContext(BaseModel):
    """引擎需要的外部資料：行情、規則、手續費參數與檔案的基本收支。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    market: LifeMarket
    rules: LifeRules
    plan_rules: PlanRules
    costs: CostParams
    income: int          # 每月基本收入（檔案的收入合計）
    living: int          # 每月基本生活支出（檔案的生活支出合計）


def context_for(profile: PlanProfile, market: LifeMarket, rules: LifeRules, plan_rules: PlanRules,
                cost_params: CostParams) -> EngineContext:
    """由檔案建立 EngineContext。"""
    return EngineContext(market=market, rules=rules, plan_rules=plan_rules, costs=cost_params,
                         income=sum(i.monthly for i in profile.incomes),
                         living=sum(e.monthly for e in profile.expenses))


def start_state(profile: PlanProfile, plan_rules: PlanRules, withdrawal: Withdrawal | None = None) -> LifeState:
    """第 0 個月：現金 = 流動資產，其他資產不變，負債照檔案；有醫療險時 insured 為 True。

    withdrawal（現有存款的一次性動用）的額外還債依年利率由高到低直接扣餘額、目標儲蓄加進目標池；
    投資不在這裡處理，第 1 個月和定期定額一起買進（決策 D-63）。
    """
    debts = [LifeDebt(name=d.name, balance=d.balance, annual_rate=d.annual_rate, min_payment=d.min_payment,
                      kind=d.kind, high_interest=d.annual_rate >= plan_rules.high_interest_rate)
             for d in profile.debts]
    cash = sum(a.value for a in profile.assets if a.liquid)
    goal = 0
    if withdrawal is not None and withdrawal.amount > 0:
        if withdrawal.use == "goal":
            cash -= withdrawal.amount
            goal += withdrawal.amount
        elif withdrawal.use == "debt_extra":
            left = withdrawal.amount
            for i in sorted(range(len(debts)), key=lambda i: (-debts[i].annual_rate, debts[i].balance, i)):
                pay = min(left, debts[i].balance)
                debts[i] = debts[i].model_copy(update={"balance": debts[i].balance - pay})
                left -= pay
            cash -= withdrawal.amount - left
    return LifeState(month=0, cash=cash, goal=goal,
                     other_assets=sum(a.value for a in profile.assets if not a.liquid), debts=debts,
                     insured=profile.insurance.medical is True)


# ---------------------------------------------------------------- 負債


def installment_payment(principal: int, annual_rate: float, months: int) -> int:
    """本息平均攤還的每月付款（四捨五入到元）。"""
    if annual_rate == 0:
        return calc.money(principal / months)
    r = annual_rate / 12
    return calc.money(principal * r / (1 - (1 + r) ** -months))


def revolving_min_payment(balance: int, rules: LifeRules) -> int:
    """循環的每月最低還款：餘額 × 比例，進位到百元，至少 floor。"""
    return max(rules.revolving_min_payment_floor, math.ceil(balance * rules.revolving_min_payment_rate / 100) * 100)


def _debt_items(debts: list[LifeDebt]) -> list[DebtItem]:
    """轉成 calc.debt_month 用的 DebtItem（種類不影響計算）。"""
    return [DebtItem(name=d.name, balance=d.balance, annual_rate=d.annual_rate, min_payment=d.min_payment)
            for d in debts]


def _pay_debts(debts: list[LifeDebt], extra: int) -> tuple[list[LifeDebt], int, int]:
    """計息、付最低還款與額外還款（avalanche）；回傳（新負債, 本月利息, 實付金額）。"""
    if not debts:
        return [], 0, 0
    before = sum(d.balance for d in debts)
    balances, interest, _ = calc.debt_month(_debt_items(debts), [d.balance for d in debts], extra, "avalanche")
    new = [d.model_copy(update={"balance": max(0, b)}) for d, b in zip(debts, balances)]
    return new, interest, before + interest - sum(d.balance for d in new)


def _add_revolving(debts: list[LifeDebt], amount: int, rules: LifeRules) -> list[LifeDebt]:
    """把不足額加進信用卡循環（沒有時新增一筆）。"""
    out = list(debts)
    for i, d in enumerate(out):
        if d.kind == "revolving":
            balance = d.balance + amount
            out[i] = d.model_copy(update={"balance": balance, "min_payment": revolving_min_payment(balance, rules)})
            return out
    out.append(LifeDebt(name=REVOLVING_NAME, balance=amount, annual_rate=rules.revolving_rate,
                        min_payment=revolving_min_payment(amount, rules), kind="revolving", high_interest=True))
    return out


def outflow(state: LifeState, living: int, premium: int) -> int:
    """每月必要流出：生活支出 + 保費 + 仍有餘額負債的最低還款。"""
    return living + premium + sum(d.min_payment for d in state.debts if d.balance > 0)


def emergency_months(cash: int, monthly_outflow: int) -> float | None:
    """預備金月數 = 現金 ÷ 每月必要流出（小數兩位）；流出為 0 時為 None。"""
    return calc.ratio(cash / monthly_outflow) if monthly_outflow > 0 else None


# ---------------------------------------------------------------- 交易


def _tax(code: str, side: str, amount: int, ctx: EngineContext) -> int:
    """證交稅：賣出才課；股票與 ETF 依 CostParams，債券 ETF 用規則檔的 bond_etf_tax_rate（決策 D-26）。"""
    if side != "sell":
        return 0
    kind = ctx.market.instrument_type(code)
    if kind == "bond_etf":
        return costs.floor_int(amount * ctx.rules.bond_etf_tax_rate)
    return costs.trade_tax("sell", kind, amount, ctx.costs)


def quote(code: str, side: str, shares: int, n: int, ctx: EngineContext) -> TradeResult:
    """以第 n 個月收盤價試算一筆交易的金額、手續費、證交稅與現金變化（不檢查現金與持股）。"""
    price = ctx.market.price(code, n)
    amount = costs.trade_amount(shares, price)
    fee = costs.trade_fee(amount, ctx.costs)
    tax = _tax(code, side, amount, ctx)
    change = amount - fee - tax if side == "sell" else -(amount + fee)
    return TradeResult(code=code, side=side, shares=shares, price=price, amount=amount, fee=fee, tax=tax,
                       cash_change=change)


def shares_for_budget(code: str, budget: int, n: int, ctx: EngineContext) -> int:
    """budget 元（含手續費）在第 n 個月最多可以買幾股（零股）。"""
    return costs.shares_for_amount(ctx.market.price(code, n), budget, ctx.costs.fee_rate, ctx.costs.fee_discount,
                                   ctx.costs.fee_min)


def _apply_trade(state: LifeState, trade: TradeResult) -> LifeState:
    """把一筆已確認可成交的交易套用到帳面（現金、持股、已實現損益）。"""
    holdings = {h.code: h for h in state.holdings}
    held = holdings.get(trade.code)
    realized = state.realized_pl
    if trade.side == "buy":
        if held is None:
            held = Holding(code=trade.code, shares=0, cost_total=0)
        holdings[trade.code] = Holding(code=trade.code, shares=held.shares + trade.shares,
                                       cost_total=held.cost_total + trade.amount + trade.fee)
    else:
        assert held is not None
        removed = calc.money(held.cost_total * trade.shares / held.shares)
        realized += trade.cash_change - removed
        holdings[trade.code] = Holding(code=trade.code, shares=held.shares - trade.shares,
                                       cost_total=held.cost_total - removed)
    ordered = [holdings[c] for c in sorted(holdings, key=lambda c: c) if holdings[c].shares > 0]
    return state.model_copy(update={"cash": state.cash + trade.cash_change, "holdings": ordered,
                                    "realized_pl": realized})


def preview_orders(state: LifeState, orders: list[OrderInput], n: int, ctx: EngineContext) -> list[TradeResult]:
    """試算一組下單（先賣後買），不改變帳面；不可成交的列出原因。"""
    _, results = _execute(state, orders, n, ctx, "user")
    return results


def _execute(state: LifeState, orders: list[OrderInput], n: int, ctx: EngineContext,
             source: str) -> tuple[LifeState, list[TradeResult]]:
    """依序執行下單（先賣後買）；現金不足或持股不足的那一筆不成交。"""
    results: list[TradeResult] = []
    for order in sorted(orders, key=lambda o: 0 if o.side == "sell" else 1):
        trade = quote(order.code, order.side, order.shares, n, ctx).model_copy(update={"source": source})
        if order.code not in ctx.market.codes():
            trade = trade.model_copy(update={"ok": False, "reason": "不是可交易的標的"})
        elif order.side == "sell" and order.shares > state.shares(order.code):
            trade = trade.model_copy(update={"ok": False, "reason": "持股不足"})
        elif order.side == "buy" and state.cash + trade.cash_change < 0:
            trade = trade.model_copy(update={"ok": False, "reason": "現金不足"})
        if trade.ok:
            state = _apply_trade(state, trade)
        results.append(trade)
    return state, results


# ---------------------------------------------------------------- 一個月


def deviated(plan: Allocation, used: Allocation, rules: LifeRules) -> bool:
    """調整後的分配合計與計畫差超過 max(deviation_floor, 計畫合計 × deviation_rate) 時算偏離。

    規則檔有 use_deviation_rate 時（版本 2）每一種用途也要比較：合計不變、只在用途之間搬動也算偏離。
    """
    if abs(used.total() - plan.total()) > max(rules.deviation_floor, plan.total() * rules.deviation_rate):
        return True
    if rules.use_deviation_rate is None:
        return False
    before, after = plan.model_dump(), used.model_dump()
    return any(abs(after[use] - amount) > max(rules.use_deviation_floor, amount * rules.use_deviation_rate)
               for use, amount in before.items())


def step(state: LifeState, plan: LifePlan, decisions: MonthDecisions, effect: CardEffect,
         ctx: EngineContext) -> MonthResult:
    """前進一個月（第 n = state.month + 1 個月，價格用第 n 個月收盤價），步驟見規格第 6.2 節。"""
    n = state.month + 1
    if n > ctx.rules.months:
        raise ValueError(f"模擬只有 {ctx.rules.months} 個月")
    alloc = decisions.allocation or plan.allocation

    # 1. 收入與生活支出（持續性支出本月起生效）
    living_delta = state.living_delta + effect.living_delta
    income = ctx.income + effect.income
    living = ctx.living + living_delta
    # 3. 保費
    premium = alloc.insurance
    insured = state.insured or effect.insure or premium >= ctx.rules.insurance_min_premium
    # 4. 現金入出
    cash = state.cash + income - living - premium + effect.cash
    # 5. 負債（卡片的新分期在還款之後才加入，下個月起計息、付款）
    debts, interest, debt_paid = _pay_debts(list(state.debts), alloc.debt_extra)
    cash -= debt_paid
    if effect.debt is not None:
        d = effect.debt
        debts.append(LifeDebt(name=d.name, balance=d.principal, annual_rate=d.annual_rate,
                              min_payment=installment_payment(d.principal, d.annual_rate, d.months),
                              kind="installment", high_interest=d.annual_rate >= ctx.plan_rules.high_interest_rate))
    # 6. 目標儲蓄
    cash -= alloc.goal
    goal = state.goal + alloc.goal
    # 7. 股利（月初持股）
    dividends = sum(calc.money(h.shares * ctx.market.dividend(h.code, n)) for h in state.holdings)
    cash += dividends
    work = state.model_copy(update={"month": n, "cash": cash, "goal": goal, "debts": debts, "insured": insured,
                                    "living_delta": living_delta, "cum_interest": state.cum_interest + interest,
                                    "cum_dividends": state.cum_dividends + dividends})
    before_buy = work.model_copy()

    # 8. 定期定額、卡片的買單、9. 使用者下單（先賣後買）
    trades: list[TradeResult] = []
    # 第 1 個月：動用存款到投資的錢和定期定額一起買進（決策 D-63）
    extra = plan.withdrawal.amount if n == 1 and plan.withdrawal.use == "invest" else 0
    if plan.dca_code and alloc.invest + extra > 0:
        shares = shares_for_budget(plan.dca_code, min(alloc.invest + extra, max(work.cash, 0)), n, ctx)
        if shares > 0:
            work, done = _execute(work, [OrderInput(code=plan.dca_code, side="buy", shares=shares)], n, ctx, "dca")
            trades += done
    if effect.order_code and effect.order_amount > 0:
        shares = shares_for_budget(effect.order_code, min(effect.order_amount, max(work.cash, 0)), n, ctx)
        if shares > 0:
            work, done = _execute(work, [OrderInput(code=effect.order_code, side="buy", shares=shares)], n, ctx, "card")
            trades += done
    work, done = _execute(work, decisions.orders, n, ctx, "user")
    trades += done

    # 10. 額外還款
    repayments: list[RepaymentResult] = []
    debts = list(work.debts)
    cash = work.cash
    for r in decisions.repayments:
        idx = next((i for i, d in enumerate(debts) if d.name == r.debt_name), None)
        paid = 0 if idx is None else max(0, min(r.amount, cash, debts[idx].balance))
        if idx is not None and paid > 0:
            debts[idx] = debts[idx].model_copy(update={"balance": debts[idx].balance - paid})
            cash -= paid
        repayments.append(RepaymentResult(debt_name=r.debt_name, requested=r.amount, paid=paid))
    # 11. 現金不足轉循環
    revolving_added = 0
    if cash < 0:
        revolving_added = -cash
        debts = _add_revolving(debts, revolving_added, ctx.rules)
        cash = 0
    work = work.model_copy(update={"cash": cash, "debts": debts})

    # 12. 月結
    market_value = sum(calc.money(h.shares * ctx.market.price(h.code, n)) for h in work.holdings)
    month_outflow = outflow(work, living, premium)
    spending = effect.spending
    savings = calc.ratio((income - living - premium - spending - interest) / income) if income > 0 else None
    used = alloc
    log = MonthLog(
        month=n, market_month=ctx.market.month_of(n), income=income, living=living, card_cash=effect.cash,
        card_spending=spending, premium=premium, interest=interest, debt_paid=debt_paid, goal_in=alloc.goal,
        dividends=dividends, trades=trades, repayments=repayments, revolving_added=revolving_added,
        allocation_used=used, deviated=deviated(plan.allocation, used, ctx.rules) or effect.over_plan,
        cash_end=work.cash, emergency_months=emergency_months(work.cash, month_outflow), market_value=market_value,
        debt_total=work.debt_total, net_worth=work.cash + work.goal + work.other_assets + market_value - work.debt_total,
        high_interest_left=work.high_interest_left, savings_rate=savings,
    )
    log.behaviors = behaviors.detect(before_buy, work, log, effect, month_outflow, ctx, plan.emergency_target_months)
    return MonthResult(state=work, log=log)
