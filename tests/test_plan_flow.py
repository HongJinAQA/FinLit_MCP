"""理財規劃的步驟狀態機與規則評分（docs/spec/architecture_flow.md 第 5、8–10 節；不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.plan import flow, learning, service
from shared.plan.models import Allocation
from tests.fakes import use_temp_config
from tests.plan_helpers import REASON, finish_data, self_xiaochen, two_scenarios, xiaochen_at


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


def _through_step(pid: str, last: int) -> None:
    """把流程走到 last 步完成為止（小陳）。"""
    if last >= 1:
        flow.complete_scope(pid, True)
    if last >= 2:
        finish_data(pid)
    if last >= 3:
        flow.ensure_report(pid)
        flow.confirm_report(pid, True)
    if last >= 4:
        flow.choose_scenario(pid, two_scenarios(pid))
    if last >= 5:
        flow.submit_reason(pid, REASON)


def test_walk_steps_one_to_five_without_llm() -> None:
    """不呼叫 LLM 就能從第 1 步走到規劃書，接著進入模擬財務人生。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 5)
    _, state = flow.load_state(pid)
    assert state.completed == [1, 2, 3, 4, 5]
    assert state.step == flow.LIFE_STEP == 6
    assert state.reason_grade["by"] == "rule"
    assert state.reason_grade == {**state.reason_grade, "goal": 2, "numbers": 2, "tradeoff": 2}
    assert state.reason_struct["number_verified"] is True and state.reason_struct["scenario"] == "方案 1"
    doc = flow.plan_document(pid)
    assert doc["priorities"][0] == "還清高利負債"
    text = flow.plan_markdown(doc, state.reason_struct)
    assert "小陳的理財規劃書" in text and "教育用途，非投資建議" in text
    assert "出國旅遊" in text and "已在報告中找到" in text and "**接受的取捨**" in text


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


def test_step_two_needs_worries_not_ranking() -> None:
    """完整度 7 項：數字與目標都有、還缺擔心的事時不能完成（排序可以不排，D-137）；自己的數字從空白開始。"""
    pid = self_xiaochen()
    flow.complete_scope(pid, True)
    result = service.validate(service.require_profile(pid)).data
    assert result["missing_keys"] == ["worries"]
    assert result["completeness"] == 0.8571
    with pytest.raises(flow.StepError, match="擔心"):
        flow.complete_data(pid)
    finish_data(pid)
    assert 2 in flow.load_state(pid)[1].completed
    own = service.create_profile("self").profile_id
    assert service.validate(service.require_profile(own)).data["missing_keys"][0] == "income"


def test_client_needs_risk_picks_and_judgment_is_saved() -> None:
    """客戶模式的第 2 步：要選出至少一個有問題的項目才能完成（複選，決策 D-168）；一次存排序與項目，
    項目依指標順序保存，擔心的事設為各指標名稱（第 1.4 節）。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    with pytest.raises(flow.StepError, match="第 1 步"):
        flow.save_judgment(pid, [], ["goals"])
    with pytest.raises(flow.StepError, match="第 1 步"):
        flow.go_to(pid, 3)
    flow.complete_scope(pid, True)
    with pytest.raises(flow.StepError, match="第 2 步「了解客戶」"):
        flow.go_to(pid, 4)
    profile = service.require_profile(pid)
    service.save_profile(profile.model_copy(update={"worries": "改版前寫的擔心"}))
    with pytest.raises(flow.StepError, match="有問題的項目"):
        flow.complete_data(pid)
    flow.save_judgment(pid, ["goal_saving"], None)            # 先排序、還沒選項目
    assert flow.load_state(pid)[1].risk_picks == []
    assert service.require_profile(pid).worries == "改版前寫的擔心"
    for ranking, risks in ((["investing", "investing"], ["goals"]), ([], ["卡債"]), ([], ["goals", "卡債"])):
        with pytest.raises(flow.StepError):
            flow.save_judgment(pid, ranking, risks)
    state = flow.save_judgment(pid, ["goal_saving", "investing"], ["goals", "protection_gap", "emergency_months"])
    saved = service.require_profile(pid)
    assert state.risk_picks == ["emergency_months", "protection_gap", "goals"]
    assert saved.worries == "預備金可撐月數、保障缺口、目標所需"
    assert saved.priority_ranking == ["goal_saving", "investing"]
    flow.save_judgment(pid, ["goal_saving", "investing"], ["protection_gap", "goals", "emergency_months"])
    assert service.require_profile(pid).version == saved.version      # 沒有改變：不寫入，報告不會過期
    flow.save_judgment(pid, ["goal_saving", "investing"], [])
    with pytest.raises(flow.StepError, match="有問題的項目"):
        flow.complete_data(pid)
    flow.save_judgment(pid, ["goal_saving", "investing"], ["protection_gap", "goals", "emergency_months"])
    flow.complete_data(pid)
    flow.ensure_report(pid)
    worry = flow.confirm_report(pid, True).research["worry"]
    assert worry["worry_items"] == ["emergency_months", "protection_gap", "goals"]
    assert worry["overlap"] == ["emergency_months", "protection_gap"]
    with pytest.raises(flow.StepError, match="資料確認表"):
        flow.save_judgment(xiaochen_at(2, own=True), [], ["goals"])


def test_legacy_single_risk_pick_is_converted() -> None:
    """D-168 以前存的單選 risk_pick 讀取時轉成一項的 risk_picks；沒有選過的轉成空清單。"""
    assert flow.StepState(**{"risk_pick": "goals"}).risk_picks == ["goals"]
    assert flow.StepState(**{"risk_pick": None}).risk_picks == []
    assert flow.StepState(**{"risk_picks": ["savings_rate"], "risk_pick": "goals"}).risk_picks == ["savings_rate"]
    assert "risk_pick" not in flow.StepState(**{"risk_pick": "goals"}).model_dump()


def test_report_template_and_confirm_records_research() -> None:
    """第 3 步：範本報告涵蓋七項、只描述現況；確認時可以調整排序，並寫入擔心對照。"""
    pid = self_xiaochen()
    _through_step(pid, 2)
    rep = flow.ensure_report(pid)
    assert rep["source"] == "template" and len(rep["items"]) == 7
    text = " ".join(i["text"] for i in rep["items"])
    assert "1.8 個月" in text and "應該" not in text and "建議" not in text
    assert flow.ensure_report(pid) == rep            # 沒有過期時不重新產生
    with pytest.raises(flow.StepError, match="確認"):
        flow.confirm_report(pid, False)
    new_rank = ["emergency_fund", "high_interest_debt", "goal_saving", "insurance", "investing"]
    state = flow.confirm_report(pid, True, new_rank)
    assert 3 in state.completed and state.report_confirmed
    assert service.require_profile(pid).priority_ranking == new_rank
    assert state.research["ranking_changes"] == 1
    worry = state.research["worry"]
    assert "high_interest_debt" in worry["worry_items"] and "emergency_months" in worry["worry_items"]
    assert "high_interest_debt" in worry["overlap"]
    assert flow.current_report(pid) is not None      # 只改排序：報告沿用，不必重新產生


def test_report_expires_when_profile_changes() -> None:
    """自己的數字：檔案版本改變後，報告過期並重新產生。客戶模式用固定報告（決策 D-169），改判斷不會過期。"""
    pid = xiaochen_at(3, own=True)                # 第 1、2 步已完成
    flow.ensure_report(pid)
    profile = service.require_profile(pid)
    service.save_profile(profile.model_copy(update={"worries": "我怕失業"}))
    assert flow.current_report(pid) is None
    assert "我怕失業" in flow.ensure_report(pid)["ranking_note"]
    client = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(client, 2)
    before = flow.current_report(client)
    flow.save_judgment(client, ["investing"], ["savings_rate"])
    after = flow.current_report(client)
    assert before["source"] == after["source"] == "fixed" and before["items"] == after["items"]
    assert "結餘率" in after["ranking_note"]


def test_scenarios_need_two_distinct_and_sum_to_surplus() -> None:
    """第 4 步：合計要剛好等於結餘；至少 2 個方案、兩兩有差異才能選定；最多 3 個槽。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 3)
    with pytest.raises(flow.StepError, match="少 1,000 元"):
        flow.save_scenario(pid, 1, Allocation(debt_extra=7000))
    with pytest.raises(flow.StepError, match="方案槽"):
        flow.save_scenario(pid, 4, Allocation(debt_extra=8000))
    first = flow.save_scenario(pid, 1, Allocation(debt_extra=4000, emergency=4000), "先還債")
    assert first["name"] == "先還債" and first["metrics"]["shock"]["amount"] == 28000
    with pytest.raises(flow.StepError, match="至少要存 2 個方案"):
        flow.choose_scenario(pid, first["id"])
    flow.save_scenario(pid, 2, Allocation(debt_extra=4500, emergency=3500))
    assert flow.scenario_warnings(pid) and "幾乎相同" in flow.scenario_warnings(pid)[0]
    with pytest.raises(flow.StepError, match="幾乎相同"):
        flow.choose_scenario(pid, first["id"])
    flow.save_scenario(pid, 2, Allocation(emergency=8000), "全部存預備金")
    flow.rename_scenario(pid, 2, "  全存預備金  ")
    state = flow.choose_scenario(pid, first["id"])
    assert 4 in state.completed
    names = [s["name"] for s in flow.scenarios(pid)]
    assert names == ["先還債", "全存預備金"]
    research = state.research["scenarios"]
    assert research["saved"] == 2 and research["saves"] == 3 and research["pairwise"]["1-2"] == 0.5
    flow.delete_scenario(pid, 1)
    _, state = flow.load_state(pid)
    assert state.chosen_scenario_id is None and 4 not in state.completed


def test_default_allocation_follows_ranking() -> None:
    """滑桿起點依使用者的排序（只有預備金、目標儲蓄、投資，D-139）；沒有排序時平均分配（D-137）。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 2)
    assert flow.default_allocation(service.require_profile(pid)) == Allocation(emergency=4000, goal=2400,
                                                                               invest=1600)
    amei = service.create_profile("persona", "plan_amei")
    assert flow.default_allocation(amei) == Allocation(emergency=334, goal=333, invest=333)
    ranked = amei.model_copy(update={"priority_ranking": ["high_interest_debt", "investing", "goal_saving",
                                                          "emergency_fund", "insurance"]})
    start = flow.default_allocation(ranked)
    assert start.debt_extra == 0 and start.invest == 500 and start.total() == 1000


def test_structured_reason_validation_and_rule_grade() -> None:
    """第 5 步：三欄都要填（Y5 刪掉「引用的數字」）；「為什麼」裡的數字不在報告中時 numbers 為 0。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    _through_step(pid, 4)
    with pytest.raises(flow.StepError, match="取捨"):
        flow.submit_reason(pid, {**REASON, "tradeoff": ""})
    state = flow.submit_reason(pid, {**REASON, "scenario_why": "預備金只能撐 9.9 個月，所以先補", "tradeoff": "沒有"})
    assert state.reason_struct["number_verified"] is False and "number" not in state.reason_struct
    assert state.reason_grade["numbers"] == 0 and state.reason_grade["tradeoff"] == 0
    assert "報告" in state.reason_grade["feedback"]
    state = flow.submit_reason(pid, {**REASON, "scenario_why": "負債比 680%，先還債"},
                               grade={"goal": 1, "numbers": 2, "tradeoff": 2, "feedback": "很好", "by": "llm"})
    assert state.reason_struct["number_verified"] is True and state.reason_grade["by"] == "llm"
    assert state.research["reason"]["tradeoff_from_ai"] is False


def test_legacy_state_is_migrated() -> None:
    """舊版 7 步的狀態：第 3、4 步合併為第 3 步，其他依序前移；舊答案保留在研究紀錄。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    old = {"step": 7, "completed": [1, 2, 3, 4, 5, 6, 7], "problem_answer": "卡債", "ranking_attempts": [{"a": 1}],
           "reason": "先還卡債再存錢", "chosen_scenario_id": 3, "finished": True}
    db.save_plan_session(pid, old, -1)
    version, state = flow.load_state(pid)
    assert state.flow_version == 2 and state.completed == [1, 2, 3, 4, 5, 6] and state.step == 6
    assert state.report_confirmed and state.finished and state.chosen_scenario_id == 3
    assert state.reason_struct == {"legacy": "先還卡債再存錢"}
    assert state.research["legacy"]["problem_answer"] == "卡債"
    assert flow.load_state(pid) == (version, state)     # 只轉換一次
    partial = flow.migrate_state({"step": 4, "completed": [1, 2, 3]})
    assert partial["completed"] == [1, 2] and partial["step"] == 3 and not partial["report_confirmed"]


def test_learning_docs_for_steps() -> None:
    """學習角落：每一步都有教材；不在清單中的 id 讀不到。"""
    docs = learning.docs_for_step(3)
    assert docs and docs[0].title == "投資前的財務準備"
    assert "緊急預備金" in docs[0].body
    assert learning.read_doc("../CLAUDE") is None
    assert all(learning.docs_for_step(s) for s in range(1, flow.LAST_STEP + 1))
