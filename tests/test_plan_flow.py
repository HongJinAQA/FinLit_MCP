"""理財規劃的步驟狀態機、評分與月份推進（docs/spec/architecture_plan.md 第 7.1、7.2 節；不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.plan import flow, learning, service
from shared.plan.models import Allocation
from tests.fakes import use_temp_config

RECOMMENDED = ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"]


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


def _through_step(pid: str, last: int) -> None:
    """把流程走到 last 步完成為止（用小陳的正確答案）。"""
    if last >= 1:
        flow.complete_scope(pid, True)
    if last >= 2:
        flow.complete_data(pid)
    if last >= 3:
        flow.submit_problem(pid, "卡債的利息太高")
    if last >= 4:
        flow.submit_ranking(pid, RECOMMENDED)
    if last >= 5:
        sc = flow.save_scenario(pid, "A", Allocation(debt_extra=6000, emergency=2000))
        flow.choose_scenario(pid, sc["id"])
    if last >= 6:
        flow.submit_reason(pid, "先還卡債，因為利率 15% 比任何投資都確定；之後再把預備金補到 3 個月，避免突發支出又刷卡。")


def test_walk_steps_one_to_six_without_llm() -> None:
    """不呼叫 LLM 就能從步驟 1 走到規劃書。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 6)
    _, state = flow.load_state(pid)
    assert state.completed == [1, 2, 3, 4, 5, 6]
    assert state.step == 7
    assert state.reason_grade["by"] == "rule"
    assert state.reason_grade["priority"] == 2 and state.reason_grade["numbers"] == 2
    doc = flow.plan_document(pid)
    assert doc["milestones"]["high_interest_free_month"] == 6
    text = flow.plan_markdown(doc, state.reason)
    assert "小陳的理財規劃書" in text and "教育用途，非投資建議" in text and "第 6 個月" in text


def test_cannot_skip_steps() -> None:
    """還沒完成前一步不能操作後面的步驟。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    with pytest.raises(flow.StepError, match="第 1 步"):
        flow.complete_data(pid)
    with pytest.raises(flow.StepError):
        flow.go_to(pid, 3)
    with pytest.raises(flow.StepError, match="揭露"):
        flow.complete_scope(pid, False)
    assert service.consents(pid)[service.CONSENT_TERMS] is False


def test_incomplete_profile_blocks_step_two() -> None:
    """自己的數字模式從空白開始，資料不完整不能進入第 3 步。"""
    pid = service.create_profile("self").profile_id
    flow.complete_scope(pid, True)
    with pytest.raises(flow.StepError, match="資料還不完整"):
        flow.complete_data(pid)


def test_problem_grading() -> None:
    """第 3 步：提到卡債為正確；提到其他需要處理的項目為部分正確；阿美提到花太多也算正確。"""
    xiaochen = service.create_profile("persona", "plan_xiaochen")
    assert flow.grade_problem("信用卡循環利息", xiaochen)[0] == "correct"
    assert flow.grade_problem("我的存款太少，沒有預備金", xiaochen)[0] == "partial"
    assert flow.grade_problem("我想多賺一點", xiaochen)[0] == "wrong"
    amei = service.create_profile("persona", "plan_amei")
    assert flow.grade_problem("每個月都月光，花太多", amei)[0] == "correct"


def test_ranking_needs_two_attempts_when_wrong() -> None:
    """第 4 步：排錯時要修正一次（送出 2 次）才完成；全部答對一次就完成。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 3)
    wrong = ["investing", "emergency_fund", "insurance", "goal_saving", "high_interest_debt"]
    state, result = flow.submit_ranking(pid, wrong)
    assert 4 not in state.completed
    assert result["correct"] == [False, True, True, True, False]
    assert result["feedback"][0]["expected_rank"] == 5
    assert 0 < result["pair_score"] < 1
    state, _ = flow.submit_ranking(pid, wrong)
    assert 4 in state.completed
    with pytest.raises(flow.StepError, match="不能重複"):
        flow.submit_ranking(pid, ["investing"] * 5)


def test_scenario_review_flags_investing_before_debt() -> None:
    """第 5 步：還有卡債就把結餘全拿去投資，評分會指出問題；超過結餘的分配不能試算。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 4)
    bad = flow.save_scenario(pid, "B", Allocation(invest=8000))
    _, review = flow.choose_scenario(pid, bad["id"])
    assert not review["ok"]
    assert any("高利負債" in i for i in review["issues"])
    with pytest.raises(flow.StepError, match="超過每月結餘"):
        flow.save_scenario(pid, "A", Allocation(invest=10000))
    good = flow.default_allocation(service.require_profile(pid))
    assert good.debt_extra == 6000 and good.emergency == 2000


def test_reason_must_be_long_enough() -> None:
    """第 6 步：理由至少 20 字。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 5)
    with pytest.raises(flow.StepError, match="20"):
        flow.submit_reason(pid, "先還債")


def test_advance_month_is_idempotent_and_reproducible() -> None:
    """第 7 步：同一個冪等鍵重送不會重複推進；過時的畫面會被拒絕；12 個月後結束並完成第 7 步。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 6)
    preview = flow.preview_month(pid)
    assert preview["month"] == 1
    first = flow.advance_month(pid, 1, "k-1")
    again = flow.advance_month(pid, 1, "k-1")
    assert again["repeated"] is True and again["row"] == first["row"]
    with pytest.raises(db.VersionConflict):
        flow.advance_month(pid, 1, "k-other")
    with pytest.raises(db.VersionConflict):
        flow.advance_month(pid, 3, "k-3")
    for month in range(2, 13):
        result = flow.advance_month(pid, month, f"k-{month}")
    state = result["state"]
    assert state.finished and 7 in state.completed
    assert "debt_cleared" in state.badges and "streak_3" in state.badges
    with pytest.raises(flow.StepError, match="結束"):
        flow.advance_month(pid, 13, "k-13")
    events = [m["event"] for m in db.list_plan_months(pid)]
    assert any(e is not None for e in events)
    review = flow.month_review(pid, 2)
    assert review is not None and "variance" in review


def test_same_profile_gets_same_events() -> None:
    """事件卡可以重現：同一個 profile 推進同一個月份，看到的事件相同。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 6)
    assert flow.preview_month(pid)["event"] == flow.preview_month(pid)["event"]


def test_expense_shock_reduces_cash_and_shows_in_variance() -> None:
    """支出事件會減少現金，並出現在實際的生活支出。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 6)
    month = next(m for m in range(1, 13) if (flow.draw_event(flow._persona(service.require_profile(pid)), pid, m)
                                              or None) is not None)
    for m in range(1, month):
        flow.advance_month(pid, m, f"k{m}")
    event = flow.preview_month(pid)["event"]
    result = flow.advance_month(pid, month, f"k{month}")
    actual = result["row"]["actual"]
    if event["amount"] < 0:
        assert actual["living"] == 23500 - event["amount"]
    else:
        assert actual["income"] >= 36000 + event["amount"]


def test_unlock_requires_emergency_and_no_high_interest() -> None:
    """解鎖條件：預備金 3 個月且高利負債還清。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    status = flow.unlock_status(profile)
    assert status["unlocked"] is False
    assert [c["met"] for c in status["conditions"]] == [False, False]
    assert flow.unlock_status(profile, {"emergency_months": 3.2, "high_interest_left": 0})["unlocked"] is True


def test_learning_docs_for_steps() -> None:
    """學習角落：每一步都有教材；不在清單中的 id 讀不到。"""
    docs = learning.docs_for_step(3)
    assert docs and docs[0].title == "投資前的財務準備"
    assert "緊急預備金" in docs[0].body
    assert learning.read_doc("../CLAUDE") is None
    assert all(learning.docs_for_step(s) for s in range(1, 8))
