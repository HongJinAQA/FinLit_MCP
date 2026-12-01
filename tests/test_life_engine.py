"""模擬財務人生的每月引擎與行為偵測（docs/spec/architecture_life.md 第 6、7 節；不連網、不用資料庫）。"""

import pytest

from shared.life import engine, market, rules
from shared.life.models import CardEffect, LifePlan, MonthDecisions, NewDebt, OrderInput, Repayment
from shared.plan.models import Allocation, PlanProfile
from shared.plan.personas import load_persona
from shared.plan.rules import load_rules as load_plan_rules
from shared.sim.models import CostParams

COSTS = CostParams(fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
                   annualize_min_months=12)
PLAN = LifePlan(allocation=Allocation(debt_extra=6000, emergency=2000))


@pytest.fixture(scope="module")
def ctx_profile() -> tuple[engine.EngineContext, PlanProfile]:
    """小陳的檔案與 2022 年行情。"""
    profile = load_persona("plan_xiaochen").to_profile("t-engine")
    life_market = market.load_market("exercises/life/market.yaml", "data/history")
    life_rules = rules.load_rules("rules/life_rules_2026.yaml")
    plan_rules = load_plan_rules("rules/plan_rules_2026.yaml")
    return engine.context_for(profile, life_market, life_rules, plan_rules, COSTS), profile


def _run(ctx: engine.EngineContext, profile: PlanProfile, months: int, plan: LifePlan = PLAN,
         decisions: dict[int, MonthDecisions] | None = None, effects: dict[int, CardEffect] | None = None):
    """照計畫跑 months 個月；回傳（各月結果, 起始帳面）。"""
    state = engine.start_state(profile, ctx.plan_rules)
    start = state
    results = []
    for n in range(1, months + 1):
        res = engine.step(state, plan, (decisions or {}).get(n, MonthDecisions()), (effects or {}).get(n, CardEffect()), ctx)
        results.append(res)
        state = res.state
    return results, start


def test_month_one_and_two_match_hand_calculation(ctx_profile) -> None:
    """腳本玩家照計畫 v1：第 1、2 個月的現金、利息、還款與負債與手算一致。"""
    ctx, profile = ctx_profile
    results, start = _run(ctx, profile, 2)
    assert start.cash == 50000
    m1, m2 = results[0].log, results[1].log
    # 第 1 個月：卡債 40,000 × 15% ÷ 12 = 500；學貸 300,000 × 1.75% ÷ 12 = 437.5 → 438
    assert m1.interest == 938
    # 最低還款 2,000 + 2,500，再加額外還款 6,000（avalanche 先還卡債）
    assert m1.debt_paid == 10500
    assert [d.balance for d in results[0].state.debts] == [32500, 297938]
    # 現金 50,000 + 36,000 − 23,500 − 10,500 = 52,000；預備金分配留在現金
    assert m1.cash_end == 52000
    # 預備金月數 = 52,000 ÷（23,500 + 2,000 + 2,500）
    assert m1.emergency_months == pytest.approx(52000 / 28000, abs=1e-4)
    # 儲蓄率 =（36,000 − 23,500 − 938）÷ 36,000
    assert m1.savings_rate == pytest.approx((36000 - 23500 - 938) / 36000, abs=1e-4)
    # 第 2 個月：卡債 32,500 × 15% ÷ 12 = 406.25 → 406；學貸 297,938 × 1.75% ÷ 12 = 434.49 → 434
    assert m2.interest == 840
    assert [d.balance for d in results[1].state.debts] == [24906, 295872]
    assert m2.cash_end == 54000
    assert m2.net_worth == 54000 - 24906 - 295872
    assert m1.market_month == "2022-01" and m2.market_month == "2022-02"


def test_twelve_months_scripted_player_and_determinism(ctx_profile) -> None:
    """照計畫跑完 12 個月：高利負債還清、沒有行為紀錄；同樣的輸入得到同樣的結果。"""
    ctx, profile = ctx_profile
    first, _ = _run(ctx, profile, 12)
    second, _ = _run(ctx, profile, 12)
    assert [r.model_dump() for r in first] == [r.model_dump() for r in second]
    assert first[-1].state.high_interest_left == 0
    assert all(not r.log.behaviors for r in first)
    assert first[-1].state.month == 12
    with pytest.raises(ValueError):
        engine.step(first[-1].state, PLAN, MonthDecisions(), CardEffect(), ctx)


def test_dca_buys_with_fee_and_records_unprepared(ctx_profile) -> None:
    """定期定額：2,000 元在第 1 個月買 0050（141.55 元）13 股，金額 1,840 + 手續費 20；預備金不足時記錄行為。"""
    ctx, profile = ctx_profile
    plan = LifePlan(allocation=Allocation(debt_extra=6000, invest=2000), dca_code="0050")
    results, _ = _run(ctx, profile, 1, plan=plan)
    trade = results[0].log.trades[0]
    assert (trade.code, trade.shares, trade.amount, trade.fee, trade.source) == ("0050", 13, 1840, 20, "dca")
    assert results[0].log.cash_end == 52000 - 1860
    assert results[0].state.holdings[0].cost_total == 1860
    assert [b.id for b in results[0].log.behaviors] == ["invest_unprepared"]


def test_sell_taxes_by_type(ctx_profile) -> None:
    """證交稅：股票 0.3%、ETF 0.1%、債券 ETF 0（決策 D-26）；買進不課稅。"""
    ctx, _ = ctx_profile
    stock = engine.quote("2330", "sell", 100, 1, ctx)
    assert stock.tax == int(stock.amount * 0.003)
    etf = engine.quote("0050", "sell", 100, 1, ctx)
    assert etf.tax == int(etf.amount * 0.001)
    assert engine.quote("00679B", "sell", 100, 1, ctx).tax == 0
    assert engine.quote("2330", "buy", 100, 1, ctx).tax == 0


def test_dividend_is_paid_on_shares_held_at_month_start(ctx_profile) -> None:
    """2330 第 3 個月（2022-03）除息 2.75 元：第 2 個月買 80 股，第 3 個月入帳 220 元。"""
    ctx, profile = ctx_profile
    decisions = {2: MonthDecisions(orders=[OrderInput(code="2330", side="buy", shares=80)])}
    results, _ = _run(ctx, profile, 3, decisions=decisions)
    assert results[1].log.trades[0].ok
    assert results[1].log.dividends == 0
    assert results[2].log.dividends == 220


def test_orders_rejected_without_cash_or_shares(ctx_profile) -> None:
    """現金不足的買單與持股不足的賣單不成交，帳面不變。"""
    ctx, profile = ctx_profile
    decisions = {1: MonthDecisions(orders=[OrderInput(code="2330", side="buy", shares=1000),
                                           OrderInput(code="0050", side="sell", shares=1)])}
    results, _ = _run(ctx, profile, 1, decisions=decisions)
    reasons = sorted(t.reason for t in results[0].log.trades)
    assert reasons == ["持股不足", "現金不足"]
    assert results[0].log.cash_end == 52000 and not results[0].state.holdings


def test_panic_sell_and_concentration(ctx_profile) -> None:
    """第 2 個月買股票 B（2609），第 6 個月（大跌 33.9%）賠錢賣出：記錄集中與恐慌賣出。"""
    ctx, profile = ctx_profile
    decisions = {2: MonthDecisions(orders=[OrderInput(code="2609", side="buy", shares=100)]),
                 6: MonthDecisions(orders=[OrderInput(code="2609", side="sell", shares=100)])}
    results, _ = _run(ctx, profile, 6, decisions=decisions)
    assert "concentration" in [b.id for b in results[1].log.behaviors]
    panic = [b for b in results[5].log.behaviors if b.id == "panic_sell"]
    assert panic and panic[0].detail["alias"] == "股票 B"
    assert results[5].state.realized_pl < 0
    assert not results[5].state.holdings


def test_sell_to_repay_is_recorded(ctx_profile) -> None:
    """賣出持股後額外還高利負債：記錄 sell_to_repay，卡債餘額減少。"""
    ctx, profile = ctx_profile
    decisions = {1: MonthDecisions(orders=[OrderInput(code="0050", side="buy", shares=50)]),
                 2: MonthDecisions(orders=[OrderInput(code="0050", side="sell", shares=50)],
                                   repayments=[Repayment(debt_name="卡債", amount=5000)])}
    results, _ = _run(ctx, profile, 2, decisions=decisions)
    ids = [b.id for b in results[1].log.behaviors]
    assert "sell_to_repay" in ids
    assert results[1].log.repayments[0].paid == 5000
    assert results[1].state.debts[0].balance == 24906 - 5000


def test_cash_shortfall_turns_into_revolving(ctx_profile) -> None:
    """現金不足時轉成信用卡循環（15%），最低還款為餘額 10% 進位到百元、至少 1,000 元，並記錄行為。"""
    ctx, profile = ctx_profile
    effects = {1: CardEffect(cash=-70000)}
    results, _ = _run(ctx, profile, 2, effects=effects)
    log = results[0].log
    assert log.revolving_added == 70000 - 52000
    revolving = next(d for d in results[0].state.debts if d.kind == "revolving")
    assert (revolving.balance, revolving.annual_rate, revolving.min_payment, revolving.high_interest) == (18000, 0.15, 1800, True)
    assert log.cash_end == 0
    assert "revolving" in [b.id for b in log.behaviors]
    assert results[1].log.interest > 840            # 第 2 個月起循環也計息


def test_card_effects_income_living_debt_insure(ctx_profile) -> None:
    """卡片效果：收入增減、持續性生活支出、分期（本息平均攤還，下個月起付款）、保障與超出計畫。"""
    ctx, profile = ctx_profile
    effects = {1: CardEffect(income=36000, living_delta=500, insure=True, over_plan=True,
                             debt=NewDebt(name="手機分期", principal=24000, annual_rate=0.0, months=12))}
    results, _ = _run(ctx, profile, 2, effects=effects)
    m1, m2 = results[0], results[1]
    assert m1.log.income == 72000 and m1.log.living == 24000
    assert m2.log.living == 24000                      # 持續性支出延續到之後的月份
    phone = next(d for d in m1.state.debts if d.name == "手機分期")
    assert (phone.balance, phone.min_payment, phone.kind) == (24000, 2000, "installment")
    assert m1.state.insured is True
    assert m1.log.deviated and "deviation" in [b.id for b in m1.log.behaviors]
    assert next(d for d in m2.state.debts if d.name == "手機分期").balance == 22000


def test_card_order_and_fraud(ctx_profile) -> None:
    """熱門股卡「跟著買」轉成本月買單；詐騙卡的結果記錄為行為。"""
    ctx, profile = ctx_profile
    effects = {3: CardEffect(order_code="2618", order_amount=30000), 9: CardEffect(fraud="avoided")}
    results, _ = _run(ctx, profile, 9, effects=effects)
    trade = results[2].log.trades[0]
    assert trade.source == "card" and trade.code == "2618" and trade.amount + trade.fee <= 30000
    assert "fraud_avoided" in [b.id for b in results[8].log.behaviors]


def test_installment_payment_and_deviation() -> None:
    """本息平均攤還與偏離計畫的門檻。"""
    assert engine.installment_payment(24000, 0.0, 12) == 2000
    assert engine.installment_payment(100000, 0.12, 12) == 8885
    life_rules = rules.load_rules("rules/life_rules_2026.yaml")
    plan = Allocation(debt_extra=6000, emergency=2000)
    assert not engine.deviated(plan, Allocation(debt_extra=6000, emergency=1000), life_rules)   # 差 1,000 不超過門檻
    assert engine.deviated(plan, Allocation(debt_extra=3000), life_rules)
