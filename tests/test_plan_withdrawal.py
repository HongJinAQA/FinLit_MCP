"""方案試算修訂：存款動用與預備金參考線（docs/spec/architecture_flow.md 第 18 節；暫存資料庫，不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.life import engine, market
from shared.life import rules as life_rules
from shared.life import service as life
from shared.life.models import CardEffect, LifePlan, MonthDecisions
from shared.plan import flow, service
from shared.plan.models import Allocation, Withdrawal
from shared.plan.personas import load_persona
from shared.plan.rules import load_rules as load_plan_rules
from shared.sim.models import CostParams
from tests.fakes import use_temp_config
from tests.plan_helpers import REASON, xiaochen_at

COSTS = CostParams(fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
                   annualize_min_months=12)
NO_RISK = {**REASON, "tradeoff": "出國要延後半年，接受比較晚才去旅行"}


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


def _save_pair(pid: str, withdrawal: Withdrawal | None) -> int:
    """存兩個每月分配相同、只差在動用存款的方案，回傳方案 1（有動用）的 id。"""
    first = flow.save_scenario(pid, 1, Allocation(debt_extra=4000, emergency=4000), "先還卡債", withdrawal)
    flow.save_scenario(pid, 2, Allocation(debt_extra=4000, emergency=4000), "不動存款")
    return first["id"]


# ---------------------------------------------------------------- 目標月數


def test_emergency_target_is_validated_and_optional() -> None:
    """目標月數 0–24、間距 0.5；None 恢復參考下界；第 4 步之前不能設定。"""
    early = xiaochen_at(3)
    with pytest.raises(flow.StepError, match="請先完成"):
        flow.set_emergency_target(early, 2)
    pid = xiaochen_at(4)
    state = flow.load_state(pid)[1]
    assert flow.target_months(state) == 3 and not flow.target_is_custom(state)
    state = flow.set_emergency_target(pid, 2)
    assert flow.target_months(state) == 2 and flow.target_is_custom(state)
    for bad in (0.3, 25, -1):
        with pytest.raises(flow.StepError, match="0 到 24 個月"):
            flow.set_emergency_target(pid, bad)
    assert flow.target_months(flow.set_emergency_target(pid, None)) == 3


# ---------------------------------------------------------------- 方案


def test_save_scenario_with_withdrawal_and_neutral_hints() -> None:
    """存方案時一併存動用；比較指標與中性提示以目前的目標月數計算；動用不同的方案不算「幾乎相同」。"""
    pid = xiaochen_at(4)
    _save_pair(pid, Withdrawal(amount=30000, use="debt_extra"))
    first, second = flow.scenarios(pid)
    assert first["withdrawal"] == Withdrawal(amount=30000) and second["withdrawal"].amount == 0
    assert first["metrics"]["coverage_after"] == 0.7143 and first["metrics"]["recovered"] is True
    assert first["hints"] == ["動用後小陳的預備金可撐 0.7 個月，低於一般常見的 3 個月。"]
    assert second["hints"] == ["目前小陳的預備金可撐 1.8 個月，低於一般常見的 3 個月。"]
    assert flow.scenario_warnings(pid) == []
    flow.set_emergency_target(pid, 1.5)
    first, second = flow.scenarios(pid)
    low_target = "你設定的目標 1.5 個月低於一般常見的 3 到 6 個月；合理的月數會因收入穩定度、家人支援與保險而不同。"
    assert first["metrics"]["target_months"] == 1.5 and second["hints"] == [low_target]
    assert first["hints"] == ["動用後小陳的預備金可撐 0.7 個月，低於你設定的 1.5 個月。", low_target]


def test_hard_limits_block_saving() -> None:
    """超過流動存款或負債合計的動用不能存；低於目標不擋。"""
    pid = xiaochen_at(4)
    with pytest.raises(flow.StepError, match="最多只能動用 50,000 元"):
        flow.save_scenario(pid, 1, Allocation(debt_extra=8000), withdrawal=Withdrawal(amount=60000, use="goal"))
    flow.save_scenario(pid, 1, Allocation(debt_extra=8000), withdrawal=Withdrawal(amount=50000, use="goal"))
    assert flow.scenarios(pid)[0]["withdrawal"].amount == 50000


def test_legacy_scenarios_without_withdrawal() -> None:
    """舊資料（withdrawal_json 為 NULL）視為沒有動用。"""
    pid = xiaochen_at(4)
    db.add_plan_scenario(pid, "1", Allocation(debt_extra=8000).model_dump(), {})
    item = flow.scenarios(pid)[0]
    assert item["withdrawal"] == Withdrawal() and item["metrics"]["recovered"] is None


def test_choose_records_withdrawal_in_research() -> None:
    """選定方案時，研究紀錄寫入動用與目標月數。"""
    pid = xiaochen_at(4)
    chosen = _save_pair(pid, Withdrawal(amount=20000, use="goal"))
    state = flow.choose_scenario(pid, chosen)
    research = state.research["scenarios"]
    assert research["withdrawal"] == {"amount": 20000, "use": "goal"}
    assert research["target_months"] == 3 and research["target_custom"] is False
    assert flow.chosen_withdrawal(pid) == Withdrawal(amount=20000, use="goal")


def test_export_import_keeps_name_and_withdrawal() -> None:
    """匯出再匯入規劃檔：方案名稱與動用存款都保留。"""
    pid = xiaochen_at(4)
    flow.choose_scenario(pid, _save_pair(pid, Withdrawal(amount=20000, use="goal")))
    copy = service.import_data(service.export_data(pid))
    chosen = flow.chosen_scenario(copy)
    assert chosen["name"] == "先還卡債" and chosen["withdrawal"] == Withdrawal(amount=20000, use="goal")


# ---------------------------------------------------------------- 規劃書與取捨


def test_plan_markdown_shows_withdrawal_and_target() -> None:
    """規劃書：覆蓋月數附目標與參考範圍；有動用時列出金額、用途、動用後月數與回補月份。客戶的規劃書不寫「你的」。"""
    pid = xiaochen_at(4, own=True)
    flow.set_emergency_target(pid, 2)
    flow.choose_scenario(pid, _save_pair(pid, Withdrawal(amount=30000)))
    text = flow.plan_markdown(flow.plan_document(pid))
    assert "預備金覆蓋月數：約 1.8 個月（你的目標 2 個月；一般常見 3 到 6 個月）" in text
    assert "## 現有存款的動用" in text and "動用 30,000 元，用於額外還債" in text
    assert "動用後預備金可撐：約 0.7 個月" in text and "回補到動用前：第 7 個月" in text
    assert "預備金達你的目標 2 個月" in text and "## 你的優先順序" in text
    client = xiaochen_at(4)
    flow.choose_scenario(client, _save_pair(client, Withdrawal(amount=30000)))
    written = flow.plan_markdown(flow.plan_document(client), {"goal": "出國旅遊"})
    assert "## 小陳的目標" in written and "## 規劃師排的優先順序" in written and "## 規劃理由" in written
    assert "你的" not in written and "我的" not in written


def test_risk_note_caps_tradeoff_without_risk_words() -> None:
    """動用存款時，取捨沒有說明怎麼承擔風險：取捨最多 1 分（規則評分與評分員都一樣），不阻擋送出。"""
    pid = xiaochen_at(4)
    flow.choose_scenario(pid, _save_pair(pid, Withdrawal(amount=30000)))
    reasons = flow.risk_note_required(pid)
    assert len(reasons) == 1 and "動用了存款 30,000 元（動用後預備金可撐 0.7 個月）" in reasons[0]
    state = flow.submit_reason(pid, NO_RISK)
    assert 5 in state.completed and state.reason_struct["risk_note_required"] is True
    assert state.reason_grade["tradeoff"] == 1 and state.reason_grade["feedback"] == flow.RISK_FEEDBACK
    llm = {"goal": 2, "numbers": 2, "tradeoff": 2, "feedback": "很好", "by": "llm"}
    assert flow.submit_reason(pid, NO_RISK, llm).reason_grade["tradeoff"] == 1
    assert flow.submit_reason(pid, REASON, llm).reason_grade == llm          # 有「萬一」「突發」「預備金」


def test_risk_note_for_low_custom_target_only() -> None:
    """沒有動用存款時，只有自訂目標低於參考下界才需要說明；不動存款、目標照參考值則不需要。"""
    pid = xiaochen_at(4)
    first = flow.save_scenario(pid, 1, Allocation(debt_extra=4000, emergency=4000))
    flow.save_scenario(pid, 2, Allocation(emergency=8000))
    flow.choose_scenario(pid, first["id"])
    assert flow.risk_note_required(pid) == []
    assert flow.submit_reason(pid, NO_RISK).reason_grade["tradeoff"] == 2       # 「延後」是取捨詞
    flow.set_emergency_target(pid, 2)
    assert flow.risk_note_required(pid) == ["小陳的預備金目標 2 個月低於一般常見的 3 到 6 個月"]


def test_apply_risk_cap_keeps_lower_item_feedback() -> None:
    """數字或目標的分數更低時，保留原本的 feedback。"""
    grade = {"goal": 2, "numbers": 0, "tradeoff": 2, "feedback": "數字沒有找到"}
    capped = flow.apply_risk_cap(grade, "接受比較晚出國", True)
    assert capped["tradeoff"] == 1 and capped["feedback"] == "數字沒有找到"
    assert flow.apply_risk_cap(grade, "萬一有突發支出就先停投資", True) == grade


# ---------------------------------------------------------------- 第 6 步銜接


@pytest.fixture(scope="module")
def ctx_profile():
    """小陳的檔案與 2022 年行情（引擎測試用）。"""
    profile = load_persona("plan_xiaochen").to_profile("t-withdraw")
    ctx = engine.context_for(profile, market.load_market("exercises/life/market.yaml", "data/history"),
                             life_rules.load_rules("rules/life_rules_2026.yaml"),
                             load_plan_rules("rules/plan_rules_2026.yaml"), COSTS)
    return ctx, profile


def test_life_start_state_applies_debt_and_goal_withdrawal(ctx_profile) -> None:
    """起始帳面：還債先扣年利率最高的負債；目標儲蓄加進目標池；投資不在起始帳面處理。"""
    ctx, profile = ctx_profile
    debt = engine.start_state(profile, ctx.plan_rules, Withdrawal(amount=30000))
    assert debt.cash == 20000 and [d.balance for d in debt.debts] == [10000, 300000]
    goal = engine.start_state(profile, ctx.plan_rules, Withdrawal(amount=10000, use="goal"))
    assert goal.cash == 40000 and goal.goal == 10000
    invest = engine.start_state(profile, ctx.plan_rules, Withdrawal(amount=10000, use="invest"))
    assert invest.cash == 50000


def test_life_invest_withdrawal_buys_in_month_one(ctx_profile) -> None:
    """投資：第 1 個月和定期定額一起買進（預算 2,000 + 10,000），第 2 個月只買定期定額。"""
    ctx, profile = ctx_profile
    plan = LifePlan(allocation=Allocation(debt_extra=6000, invest=2000), dca_code="0050",
                    withdrawal=Withdrawal(amount=10000, use="invest"))
    state = engine.start_state(profile, ctx.plan_rules, plan.withdrawal)
    m1 = engine.step(state, plan, MonthDecisions(), CardEffect(), ctx)
    m2 = engine.step(m1.state, plan, MonthDecisions(), CardEffect(), ctx)
    first, second = m1.log.trades[0], m2.log.trades[0]
    assert first.source == "dca" and 10000 < first.amount + first.fee <= 12000
    assert second.amount + second.fee <= 2000


def test_life_service_start_carries_withdrawal() -> None:
    """開始模擬：選定方案的動用放進計畫 v1，起始帳面已扣除。"""
    pid = xiaochen_at(4)
    chosen = _save_pair(pid, Withdrawal(amount=30000))
    flow.choose_scenario(pid, chosen)
    flow.submit_reason(pid, REASON)
    plan = life.start(pid)
    assert plan.withdrawal == Withdrawal(amount=30000)
    start = life.current_state(pid)
    assert start.cash == 20000 and start.debts[0].balance == 10000


# ---------------------------------------------------------------- 第 6 步的預備金目標（決策 D-68）


def _unprepared_months(ctx, profile, target: float | None) -> list[int]:
    """動用 30,000 元還卡債、每月定期定額 2,000 元，跑 12 個月，回傳記錄 invest_unprepared 的月份。"""
    plan = LifePlan(allocation=Allocation(debt_extra=3000, emergency=3000, invest=2000), dca_code="0050",
                    withdrawal=Withdrawal(amount=30000), emergency_target_months=target)
    state = engine.start_state(profile, ctx.plan_rules, plan.withdrawal)
    months = []
    for _ in range(12):
        result = engine.step(state, plan, MonthDecisions(), CardEffect(), ctx)
        state = result.state
        months += [b.month for b in result.log.behaviors if b.id == "invest_unprepared"]
    return months


def test_life_unprepared_uses_custom_target(ctx_profile) -> None:
    """目標 1.5 個月：第 1–2 個月有卡債、第 3–5 個月低於目標才記錄；沒有鎖定目標（舊資料）時沿用 3 個月。"""
    ctx, profile = ctx_profile
    assert _unprepared_months(ctx, profile, 1.5) == [1, 2, 3, 4, 5]
    assert _unprepared_months(ctx, profile, None) == list(range(1, 13))
    assert _unprepared_months(ctx, profile, 3) == list(range(1, 13))


def test_life_start_locks_target_and_fact_sheet_shows_it() -> None:
    """開始模擬時把第 4 步的目標月數鎖進計畫 v1；事實表帶出目標；舊計畫沒有目標時為 3 個月。"""
    pid = xiaochen_at(4)
    flow.set_emergency_target(pid, 2)
    flow.choose_scenario(pid, _save_pair(pid, Withdrawal(amount=30000)))
    flow.submit_reason(pid, REASON)
    plan = life.start(pid)
    assert plan.emergency_target_months == 2 and life.target_of(plan) == 2
    assert life.fact_sheet(pid, raw=False)["emergency_target_months"] == 2
    assert life.target_of(LifePlan(allocation=Allocation())) == 3
