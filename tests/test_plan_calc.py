"""shared/plan/calc.py 的單元測試（docs/spec/architecture_plan.md 第 5 節；不連網、不呼叫 LLM、不碰資料庫）。"""

import time

import pytest

from shared.plan import calc
from shared.plan.models import (
    Allocation,
    AssetItem,
    DebtItem,
    ExpenseItem,
    GoalItem,
    IncomeItem,
    Insurance,
    PlanProfile,
    Withdrawal,
)
from tests.plan_helpers import rules, xiaochen, xiaochen_full


def test_summary_matches_hand_calculation() -> None:
    """第 5.5 節的驗證值。"""
    data = calc.summarize(xiaochen(), rules()).data
    assert data["surplus"] == 8000
    assert data["savings_rate"] == 0.2222
    assert data["outflow"] == 28000
    assert data["emergency_months"] == 1.7857
    assert data["emergency_gap_min"] == 34000
    assert data["debt_service_ratio"] == 0.125
    assert data["high_interest_monthly_interest"] == 500
    assert data["net_worth"] == 50000 - 340000
    assert data["lights"] == {"savings_rate": "green", "emergency_months": "red", "debt_service": "green",
                              "high_interest_debt": "red", "debt_to_asset": "red", "protection": "yellow"}


def test_summary_formulas_show_substituted_values() -> None:
    """公式代入的值與結果一致，給畫面上的 ⓘ 使用。"""
    formulas = {f.name: f for f in calc.summarize(xiaochen(), rules()).formulas}
    assert formulas["每月結餘"].substituted == "36,000 − 23,500 − 4,500"
    assert formulas["每月結餘"].value == 8000
    assert formulas["預備金月數"].substituted == "50,000 ÷ 28,000"
    assert formulas["高利負債月息"].substituted == "40,000 × 0.15 ÷ 12"


def test_calc_id_is_stable_and_input_dependent() -> None:
    """同樣的輸入得到同樣的 calc_id，可以當快取鍵；profile_id 與 version 不影響。"""
    a = calc.summarize(xiaochen("a"), rules())
    b = calc.summarize(xiaochen("b").model_copy(update={"version": 9}), rules())
    assert a.calc_id == b.calc_id
    changed = xiaochen().model_copy(update={"goal_invest_monthly": 5000})
    assert calc.summarize(changed, rules()).calc_id != a.calc_id
    assert a.rule_version == "plan-rules-2026.2"


def test_money_rounds_half_up() -> None:
    """金額四捨五入不使用銀行家捨入。"""
    assert calc.money(437.5) == 438
    assert calc.money(2.5) == 3
    assert calc.money(-2.5) == -3
    assert calc.ratio(0.123456) == 0.1235


def test_zero_income_and_zero_outflow_do_not_divide_by_zero() -> None:
    """沒有收入或支出時不會除以零。"""
    p = PlanProfile(profile_id="z", assets=[AssetItem(name="現金", value=1000)])
    data = calc.summarize(p, rules()).data
    assert data["savings_rate"] == 0.0
    assert data["emergency_months"] is None
    assert data["lights"]["savings_rate"] == "red"


def test_priority_order_for_xiaochen() -> None:
    """小陳：高利負債、預備金、保險、目標儲蓄、投資；想投資的金額超過結餘。"""
    data = calc.priority_check(xiaochen(), rules()).data
    assert data["recommended"] == ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"]
    assert data["items"]["high_interest_debt"]["status"] == "urgent"
    assert data["items"]["investing"]["status"] == "later"
    assert data["goal_exceeds_surplus"] is True
    assert "500" in data["items"]["high_interest_debt"]["reason"]


def test_priority_puts_not_applicable_items_last() -> None:
    """沒有高利負債、有扶養人口沒有壽險：不適用的項目排最後。"""
    p = PlanProfile(
        profile_id="z", dependents=1, incomes=[IncomeItem(name="薪資", monthly=90000)],
        expenses=[ExpenseItem(name="生活", monthly=48000)], assets=[AssetItem(name="存款", value=150000)],
        debts=[DebtItem(name="房貸", balance=6000000, annual_rate=0.022, min_payment=22000, kind="mortgage")],
        insurance=Insurance(medical=False, accident=False, life=False),
    )
    data = calc.priority_check(p, rules()).data
    assert data["items"]["insurance"]["status"] == "urgent"
    assert data["items"]["high_interest_debt"]["status"] == "na"
    assert data["recommended"] == ["emergency_fund", "insurance", "goal_saving", "investing", "high_interest_debt"]


def test_priority_investing_needed_when_basics_done() -> None:
    """前面三項都完成時，投資才是 needed。"""
    p = PlanProfile(
        profile_id="z", incomes=[IncomeItem(name="薪資", monthly=50000)],
        expenses=[ExpenseItem(name="生活", monthly=30000)], assets=[AssetItem(name="存款", value=200000)],
        no_debt_confirmed=True, insurance=Insurance(medical=True, accident=True, life=False),
    )
    data = calc.priority_check(p, rules()).data
    assert data["items"]["emergency_fund"]["status"] == "ok"
    assert data["items"]["investing"]["status"] == "needed"
    assert data["recommended"][:2] == ["goal_saving", "investing"]


def test_simulate_first_month_by_hand() -> None:
    """第 1 個月：卡債計息 500、學貸 438（437.5 四捨五入），額外 6,000 還卡債，預備金加 2,000。"""
    data = calc.simulate(xiaochen(), Allocation(debt_extra=6000, emergency=2000), 12, rules()).data
    first = data["rows"][0]
    assert first["interest"] == 938
    assert first["debt_total"] == 32500 + 297938
    assert first["cash"] == 52000
    assert data["high_interest_free_month"] == 6
    assert data["interest_paid_total"] == 6386


def test_paying_debt_beats_investing_without_return_assumption() -> None:
    """投資以本金計：先還卡債的淨資產較高，差額等於省下的利息。"""
    pay = calc.simulate(xiaochen(), Allocation(debt_extra=6000, emergency=2000), 12, rules()).data
    inv = calc.simulate(xiaochen(), Allocation(invest=8000), 12, rules()).data
    assert inv["high_interest_free_month"] is None
    assert pay["net_worth_end"] - inv["net_worth_end"] == inv["interest_paid_total"] - pay["interest_paid_total"]
    result = calc.compare(xiaochen(), Allocation(invest=8000), Allocation(debt_extra=6000, emergency=2000), 12,
                          rules()).data
    assert result["diff"]["net_worth_end"] == pay["net_worth_end"] - inv["net_worth_end"]


def test_simulate_rejects_allocation_over_surplus() -> None:
    """想每月投資 1 萬，但結餘只有 8,000：拒絕。"""
    with pytest.raises(ValueError, match="超過每月結餘"):
        calc.simulate(xiaochen(), Allocation(invest=10000), 12, rules())


def test_unallocated_surplus_goes_to_cash() -> None:
    """沒有分配的結餘留在現金。"""
    data = calc.simulate(xiaochen(), Allocation(), 1, rules()).data
    assert data["unallocated"] == 8000
    assert data["rows"][0]["cash"] == 58000


def test_debt_schedule_strategies() -> None:
    """avalanche 先還卡債；兩種策略都還得完；釋出的最低還款會滾入下一筆。"""
    debts = xiaochen().debts
    av = calc.debt_schedule(debts, 6000, "avalanche", rules()).data
    assert av["months_to_payoff"]["卡債"] == 6
    small_first = [DebtItem(name="小額高利", balance=5000, annual_rate=0.12, min_payment=500),
                   DebtItem(name="大額更高利", balance=50000, annual_rate=0.15, min_payment=1000)]
    sn = calc.debt_schedule(small_first, 1000, "snowball", rules()).data
    av2 = calc.debt_schedule(small_first, 1000, "avalanche", rules()).data
    assert sn["months_to_payoff"]["小額高利"] < av2["months_to_payoff"]["小額高利"]
    assert av2["total_interest"] <= sn["total_interest"]


def test_debt_payoff_no_payoff() -> None:
    """月付金小於利息時無法還清。"""
    with pytest.raises(calc.NoPayoffError):
        calc.debt_payoff(100000, 0.15, 1000, rules())
    data = calc.debt_payoff(40000, 0.15, 2000, rules()).data
    assert data["months"] == 24
    assert data["first_month_interest"] == 500


def test_cashflow_and_emergency_fund_tools() -> None:
    """finlit-plan 的單項計算。"""
    assert calc.cashflow(36000, 23500, 4500, rules()).data["surplus"] == 8000
    ef = calc.emergency_fund(50000, 28000, rules()).data
    assert ef["gap_target"] == 118000
    assert calc.months_to_target(34000, 2000) == 17
    assert calc.months_to_target(0, 0) == 0
    assert calc.months_to_target(10, 0) is None


def test_variance() -> None:
    """差異 = 實際 − 計畫；計畫為 0 時沒有差異率。"""
    items = calc.variance({"生活": 23500, "額外": 0}, {"生活": 26000, "額外": 300}, rules()).data["items"]
    assert items["生活"]["diff"] == 2500
    assert items["生活"]["diff_rate"] == 0.1064
    assert items["額外"]["diff_rate"] is None


def test_calc_is_fast() -> None:
    """方案試算 p95 小於 50 ms（第 8.5 節）。"""
    durations = []
    for _ in range(40):
        t0 = time.perf_counter()
        calc.compare(xiaochen(), Allocation(invest=8000), Allocation(debt_extra=6000, emergency=2000), 12, rules())
        durations.append(time.perf_counter() - t0)
    durations.sort()
    assert durations[int(len(durations) * 0.95) - 1] < 0.05


# ---------------------------------------------------------------- 規劃流程修訂（docs/spec/architecture_flow.md 第 6 節）


def test_flow_revision_verification_values() -> None:
    """第 6.4 節的驗證值：負債比、保障缺口、目標每月所需、滑桿起點、衝擊金額。"""
    profile = xiaochen_full()
    data = calc.summarize(profile, rules()).data
    assert data["debt_to_asset_ratio"] == 6.8 and data["lights"]["debt_to_asset"] == "red"
    assert data["protection_gap"] == ["醫療險", "意外險"] and data["lights"]["protection"] == "yellow"
    assert data["goal_monthly_need"] == 5000 and data["goal_need_ratio"] == 0.625
    # 第 4 步只有三個用途（D-139）：排序中排到的預備金、目標儲蓄、投資依 50%／30%／20%
    assert calc.default_allocation(profile, rules()) == Allocation(emergency=4000, goal=2400, invest=1600)
    shock = calc.assess_shock(profile, calc.default_allocation(profile, rules()), rules()).data
    assert shock["amount"] == 28000 and shock["month"] == 6


def test_report_metrics_has_seven_items_in_fixed_order() -> None:
    """報告的七項指標：順序固定；目標所需沒有燈號；參考範圍由規則檔產生。"""
    metrics = calc.report_metrics(xiaochen_full(), rules())
    assert [m["key"] for m in metrics] == list(calc.REPORT_KEYS)
    by = {m["key"]: m for m in metrics}
    assert by["emergency_months"]["display"] == "1.8 個月" and by["emergency_months"]["reference"] == "一般常見 3 到 6 個月"
    assert by["goals"]["light"] is None and "62.5%" in by["goals"]["display"]
    assert "（示意）" in by["debt_to_asset"]["reference"]


def test_validate_allocation_explains_how_to_fix() -> None:
    """可行性檢查的四種錯誤：結餘不是正數、少分、多分、沒有負債卻額外還債。"""
    profile = xiaochen_full()
    assert calc.validate_allocation(profile, Allocation(debt_extra=8000), rules()) == []
    assert "少 1,000 元" in calc.validate_allocation(profile, Allocation(debt_extra=7000), rules())[0]
    assert "多 500 元" in calc.validate_allocation(profile, Allocation(debt_extra=8500), rules())[0]
    no_debt = profile.model_copy(update={"debts": [], "no_debt_confirmed": True})
    surplus = calc.summarize(no_debt, rules()).data["surplus"]
    errors = calc.validate_allocation(no_debt, Allocation(debt_extra=1000, emergency=surplus - 1000), rules())
    assert errors == ["小陳沒有負債，額外還債請填 0。"]
    own = no_debt.model_copy(update={"mode": "self", "persona_id": None})
    assert calc.validate_allocation(own, Allocation(debt_extra=1000, emergency=surplus - 1000), rules()) == [
        "你沒有負債，額外還債請填 0。"]
    broke = profile.model_copy(update={"incomes": [IncomeItem(name="薪資", monthly=20000)]})
    assert "沒有可以分配的錢" in calc.validate_allocation(broke, Allocation(), rules())[0]


def test_scenario_distinct_uses_share_of_surplus() -> None:
    """差異門檻：至少一個用途相差達每月結餘的 10%。"""
    a = Allocation(debt_extra=4000, emergency=4000)
    assert not calc.scenario_distinct(a, Allocation(debt_extra=4700, emergency=3300), 8000, rules())
    assert calc.scenario_distinct(a, Allocation(debt_extra=4800, emergency=3200), 8000, rules())
    assert calc.allocation_diff(a, Allocation(emergency=8000), 8000) == 0.5


def test_scenario_metrics_goal_and_emergency_months() -> None:
    """目標儲蓄池依目標順序累加；預備金達成月份；一開始就達到為 0。"""
    profile = xiaochen_full().model_copy(update={"goals": [GoalItem(name="旅遊", amount=8000, months=3),
                                                           GoalItem(name="機車", amount=8000, months=12)]})
    data = calc.scenario_metrics(profile, Allocation(debt_extra=4000, goal=4000), rules(), 24).data
    assert [g["reach_month"] for g in data["goals"]] == [2, 4]
    assert [g["within_deadline"] for g in data["goals"]] == [True, True]
    assert data["high_interest_free_month"] is not None and data["interest_12"] > 0
    rich = profile.model_copy(update={"assets": [AssetItem(name="活存", value=500000)]})
    assert calc.scenario_metrics(rich, Allocation(debt_extra=8000), rules(), 12).data["target_month"] == 0
    with pytest.raises(ValueError, match="超過每月結餘"):
        calc.scenario_metrics(profile, Allocation(invest=9000), rules())


def test_assess_shock_takes_goal_savings_then_records_shortfall() -> None:
    """衝擊測試：現金不夠時先扣目標儲蓄池，再不夠記為現金缺口；目標因此延後。"""
    poor = xiaochen_full().model_copy(update={"assets": [AssetItem(name="活存", value=0)],
                                              "goals": [GoalItem(name="旅遊", amount=20000, months=12)]})
    data = calc.assess_shock(poor, Allocation(goal=8000), rules(), 24).data
    assert data["amount"] == 28000
    # 第 6 個月底：現金 0、目標儲蓄 48,000 → 扣 28,000 後剩 20,000；第 3 個月就已達成，延後 0
    assert data["cash_shortfall"] == 0 and data["emergency_months_after"] == 0.0
    late = poor.model_copy(update={"goals": [GoalItem(name="旅遊", amount=60000, months=12)]})
    delayed = calc.assess_shock(late, Allocation(goal=8000), rules(), 24).data
    # 沒有衝擊：第 8 個月 64,000 ≥ 60,000；有衝擊：第 6 個月剩 20,000，第 11 個月 60,000
    assert delayed["goals"][0]["reach_month"] == 11 and delayed["goals"][0]["delay_months"] == 3
    tiny = poor.model_copy(update={"goals": []})
    paid = calc.assess_shock(tiny, Allocation(goal=2000, emergency=6000), rules(), 12).data
    assert paid["cash_shortfall"] == 0 and paid["emergency_months_after"] == 0.2857   # 36,000 − 28,000 = 8,000
    short = calc.assess_shock(tiny, Allocation(invest=8000), rules(), 12).data
    assert short["cash_shortfall"] == 28000                  # 現金與目標儲蓄都是 0，投資不會被拿來付


def test_validate_profile_has_eight_checks() -> None:
    """完整度 8 項：缺漏的順序固定（收入、支出、資產、負債、保險、目標、排序、擔心）。"""
    result = calc.validate_profile(xiaochen(), rules()).data
    assert result["missing_keys"] == ["goals", "worries"] and result["completeness"] == 0.7143   # 排序不算（D-137）
    assert calc.validate_profile(xiaochen_full(), rules()).data["completeness"] == 1.0
    with pytest.raises(ValueError, match="不能重複"):
        xiaochen_full().model_copy(update={}).model_validate({**xiaochen_full().model_dump(),
                                                               "priority_ranking": ["investing"] * 5})


# ---------------------------------------------------------------- 存款動用與預備金參考線（第 18 節）


def test_withdrawal_hard_limits_only_block_impossible_cases() -> None:
    """硬限制：超過流動存款、沒有負債卻還債、還債超過負債合計；低於預備金參考範圍不是錯誤。"""
    profile = xiaochen_full()
    alloc = Allocation(debt_extra=8000)
    assert calc.validate_allocation(profile, alloc, rules(), Withdrawal(amount=50000, use="goal")) == []
    assert "最多只能動用 50,000 元" in calc.validate_allocation(profile, alloc, rules(),
                                                              Withdrawal(amount=50001, use="goal"))[0]
    no_debt = profile.model_copy(update={"debts": [], "no_debt_confirmed": True})
    surplus = calc.summarize(no_debt, rules()).data["surplus"]
    assert calc.validate_allocation(no_debt, Allocation(goal=surplus), rules(), Withdrawal(amount=1000)) == [
        "小陳沒有負債，動用存款的用途請選目標儲蓄或投資。"]
    rich = profile.model_copy(update={"assets": [AssetItem(name="活存", value=500000)]})
    assert "還債最多只需要 340,000 元" in calc.validate_allocation(rich, alloc, rules(), Withdrawal(amount=340001))[0]
    with pytest.raises(ValueError, match="最多只能動用"):
        calc.scenario_metrics(profile, alloc, rules(), 12, Withdrawal(amount=60000, use="invest"))


def test_withdrawal_to_debt_pays_highest_rate_first() -> None:
    """還債：月初直接扣年利率最高的負債；還清卡債後最低還款不再是必要流出。"""
    profile = xiaochen_full()
    part = calc.simulate(profile, Allocation(emergency=8000), 1, rules(), withdrawal=Withdrawal(amount=30000)).data
    assert part["coverage_after"] == 0.7143            # 20,000 ÷ 28,000
    full = calc.simulate(profile, Allocation(emergency=8000), 1, rules(), withdrawal=Withdrawal(amount=40000)).data
    assert full["coverage_after"] == 0.3846            # 10,000 ÷（23,500 + 學貸 2,500）
    assert full["high_interest_free_month"] == 0        # 動用當下就還清
    assert full["debt_total_end"] < 300000


def test_withdrawal_to_goal_and_invest() -> None:
    """目標儲蓄：動用的錢先放進目標池，目標提早達成；投資：加進投資本金。"""
    profile = xiaochen_full()
    alloc = Allocation(debt_extra=4000, goal=4000)
    base = calc.scenario_metrics(profile, alloc, rules(), 24).data
    sped = calc.scenario_metrics(profile, alloc, rules(), 24, Withdrawal(amount=20000, use="goal")).data
    assert base["goals"][0]["reach_month"] == 15 and sped["goals"][0]["reach_month"] == 10
    assert sped["goals"][0]["within_deadline"] is True
    inv = calc.simulate(profile, alloc, 3, rules(), withdrawal=Withdrawal(amount=10000, use="invest")).data
    assert inv["invest_end"] == 10000 and inv["cash_end"] == 40000


def test_scenario_metrics_coverage_low_and_recovery() -> None:
    """動用後覆蓋月數、最低點（第 0 個月）、回補到動用前的月份、達到目標的月份；沒有動用時回補為 None。"""
    profile = xiaochen_full()
    data = calc.scenario_metrics(profile, Allocation(emergency=8000), rules(), 24, Withdrawal(amount=30000)).data
    assert data["coverage_start"] == 1.7857 and data["coverage_after"] == 0.7143
    assert data["coverage_low"] == 0.7143 and data["coverage_low_month"] == 0
    # 每月存回 8,000：第 4 個月現金 52,000 ÷ 28,000 = 1.857 ≥ 1.7857
    assert data["recovery_month"] == 4 and data["recovered"] is True
    assert data["target_months"] == 3 and data["target_month"] > data["recovery_month"]
    assert data["withdrawal"] == {"amount": 30000, "use": "debt_extra"}
    none = calc.scenario_metrics(profile, Allocation(emergency=8000), rules(), 24).data
    assert none["recovery_month"] is None and none["recovered"] is None and none["coverage_after"] == 1.7857
    custom = calc.scenario_metrics(profile, Allocation(emergency=8000), rules(), 24, target_months=1.5).data
    assert custom["target_months"] == 1.5 and custom["target_month"] == 0
    never = calc.scenario_metrics(profile, Allocation(debt_extra=8000), rules(), 3, Withdrawal(amount=30000)).data
    assert never["recovered"] is False and never["recovery_month"] is None


def test_withdrawal_makes_shock_harder() -> None:
    """衝擊的月份與金額相同；動用存款的方案在衝擊後的覆蓋月數較低。"""
    profile = xiaochen_full()
    alloc = Allocation(debt_extra=4000, emergency=4000)
    base = calc.assess_shock(profile, alloc, rules(), 24).data
    hit = calc.assess_shock(profile, alloc, rules(), 24, Withdrawal(amount=40000)).data
    assert (base["amount"], base["month"]) == (hit["amount"], hit["month"])
    assert hit["emergency_months_after"] < base["emergency_months_after"]


def test_allocation_diff_counts_withdrawal() -> None:
    """方案差異也比較依用途分開的動用金額（決策 D-59）。"""
    a = Allocation(debt_extra=4000, emergency=4000)
    assert calc.allocation_diff(a, a, 8000) == 0.0
    assert calc.allocation_diff(a, a, 8000, Withdrawal(amount=10000, use="goal")) == 1.25
    assert calc.scenario_distinct(a, a, 8000, rules(), Withdrawal(amount=5000, use="goal"),
                                  Withdrawal(amount=5000, use="invest"))
    assert not calc.scenario_distinct(a, a, 8000, rules(), Withdrawal(amount=5000), Withdrawal(amount=5500))


def test_emergency_hints_are_neutral() -> None:
    """中性提示：低於目標（自訂或參考下界）、自訂目標低於參考範圍；都不是錯誤。"""
    assert calc.emergency_hints(0.7143, 3, rules(), False) == ["動用後預備金可撐 0.7 個月，低於一般常見的 3 個月。"]
    assert calc.emergency_hints(1.2, 3, rules(), True) == ["動用後預備金可撐 1.2 個月，低於你設定的 3 個月。"]
    hints = calc.emergency_hints(2.5, 2, rules(), True)
    assert len(hints) == 1 and "你設定的目標 2 個月低於一般常見的 3 到 6 個月" in hints[0]
    assert calc.emergency_hints(4.0, 3, rules(), False) == []
