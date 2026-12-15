"""客戶模式的第 4、5 步：客戶要求、可分配金額、AI 的方案、規劃書與教練的提議（docs/spec/architecture_client.md 第 2.3、2.4、3 節）。

暫存資料庫、腳本化 FakeLLM；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_profile
from servers.plan_common import HIDDEN_AMOUNT
from shared.life import daily_service as daily
from shared.plan import calc, capability, flow, service
from shared.plan.models import Allocation
from shared.plan.personas import list_personas
from shared.schemas import ToolResult
from system2 import plan_answer
from tests.fakes import FakeLLM
from tests.plan_helpers import REASON, client_at_step4, rules, two_scenarios, xiaochen_at
from tests.s2_helpers import setup_s2, teardown_s2


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、假知識庫與簽章金鑰；每個測試重設速率限制與斷路器。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def met(checks: list[dict]) -> dict[str, bool]:
    """{要求 id: 是否符合}。"""
    return {c["id"]: c["met"] for c in checks}


def _proposal(shares: dict, note: str = "預備金多放一些，目標儲蓄少放一些。") -> str:
    """方案設計員的 JSON 輸出。"""
    full = {k: 0 for k in Allocation.model_fields} | shares
    return json.dumps({"name": "另一種分法", "shares": full, "note": note}, ensure_ascii=False)


# ---------------------------------------------------------------- 客戶要求與可分配金額


def test_scenarios_carry_requirements_without_blocking() -> None:
    """方案附上每項要求是否符合；阿美可以分掉聚會的錢、也可以選定，只是標示不符合。"""
    pid = client_at_step4("plan_amei")
    flow.save_scenario(pid, 1, Allocation(emergency=1000, goal=1000, invest=1000), "全部分掉")
    flow.save_scenario(pid, 2, Allocation(emergency=500, goal=500), "留給聚會")
    first, second = flow.scenarios(pid)
    assert met(first["requirements"]) == {"friends_budget": False, "invest_cap": False}
    assert met(second["requirements"]) == {"friends_budget": True, "invest_cap": True}
    assert second["metrics"]["shock"]["cash_shortfall"] > 0
    assert 4 in flow.choose_scenario(pid, first["id"]).completed
    with pytest.raises(flow.StepError, match="可分配的 1,000 元"):
        flow.save_scenario(pid, 1, Allocation(emergency=900))
    with pytest.raises(flow.StepError, match="每月結餘 3,000 元多"):
        flow.save_scenario(pid, 1, Allocation(emergency=3100))


def test_shares_use_the_allocatable_amount() -> None:
    """阿美的百分比以可分配的 1,000 元為底：工具、方案設計員與評分員都一樣。"""
    pid = client_at_step4("plan_amei")
    flow.save_scenario(pid, 1, Allocation(emergency=500, goal=300, invest=200), "我的方案")
    assert flow.alt_input(pid)["user_scenario"]["shares"] == {"debt_extra": 0, "emergency": 50, "insurance": 0,
                                                              "goal": 30, "invest": 20}
    flow.save_alt_scenario(pid, None)
    flow.choose_scenario(pid, flow.user_scenario(pid)["id"])
    assert flow.grader_input(pid)["shares"]["emergency"] == 0.5
    cap = capability.issue(pid, ["D"], 4)
    shown = finlit_profile.get_plan_scenarios(cap=cap).data["scenarios"][0]
    assert shown["shares"]["emergency"] == 0.5 and shown["shares"]["invest"] == 0.2


def test_tools_return_requirements_and_hide_amounts() -> None:
    """try_allocation 與 get_plan_scenarios 有 requirements；沒有 R 時文字不含金額；自己的數字是空清單。"""
    pid = client_at_step4("plan_amei")
    flow.save_scenario(pid, 1, Allocation(emergency=500, goal=500), "我的方案")
    d, r = capability.issue(pid, ["D"], 4), capability.issue(pid, ["D", "R"], 4)
    tried = finlit_profile.try_allocation(emergency=2400, invest=600, cap=d).data
    assert met(tried["requirements"]) == {"friends_budget": False, "invest_cap": False}
    assert HIDDEN_AMOUNT in tried["requirements"][0]["text"] and "reserved" not in tried
    raw = finlit_profile.try_allocation(emergency=500, invest=500, cap=r).data
    assert met(raw["requirements"]) == {"friends_budget": True, "invest_cap": True}
    assert "2,000 元" in raw["requirements"][0]["text"] and (raw["reserved"], raw["unallocated"]) == (2000, 0)
    assert raw["rows"][-1]["cash"] == 20000 + 500 * 12
    listed = finlit_profile.get_plan_scenarios(cap=d).data["scenarios"][0]["requirements"]
    assert met(listed) == {"friends_budget": True, "invest_cap": True} and "2,000" not in json.dumps(listed)
    own = xiaochen_at(4, own=True)
    flow.save_scenario(own, 1, flow.default_allocation(service.require_profile(own)))
    token = capability.issue(own, ["D", "R"], 4)
    assert finlit_profile.try_allocation(emergency=8000, cap=token).data["requirements"] == []
    assert finlit_profile.get_plan_scenarios(cap=token).data["scenarios"][0]["requirements"] == []


# ---------------------------------------------------------------- AI 的方案


def test_alt_input_has_requirement_limits() -> None:
    """方案設計員的輸入有要求與百分比上下限（往符合要求的方向取整數）；自己的數字沒有這個欄位。"""
    amei, chen = client_at_step4("plan_amei"), client_at_step4("plan_xiaochen")
    for pid in (amei, chen):
        flow.save_scenario(pid, 1, flow.default_allocation(service.require_profile(pid)), "我的方案")
    limits = flow.alt_input(amei)["requirements"]
    assert limits[1]["slot"] == "invest" and limits[1]["max_pct"] == 50 and set(limits[0]) == {"text"}
    assert flow.alt_input(chen)["requirements"][0]["min_pct"] == 13          # 1,000 ÷ 8,000 = 12.5%
    view = finlit_profile.get_plan_scenarios(cap=capability.issue(chen, ["D", "R"], 4), view="alt").data
    assert "1,000" not in json.dumps(view, ensure_ascii=False) and view["requirements"][0]["min_pct"] == 13
    own = xiaochen_at(4, own=True)
    flow.save_scenario(own, 1, flow.default_allocation(service.require_profile(own)))
    assert "requirements" not in flow.alt_input(own)


def test_alt_breaking_slot_limits_falls_back_to_rule() -> None:
    """AI 的方案違反用途的上下限時改用程式的方案；符合時採用，說明可以寫出上下限的百分比。"""
    pid = client_at_step4("plan_amei")
    flow.save_scenario(pid, 1, Allocation(emergency=334, goal=333, invest=333), "我的方案")
    alt = plan_answer.plan_alt_scenario(pid, llm=FakeLLM([_proposal({"emergency": 40, "invest": 60})]))
    assert alt["by"] == "rule" and alt["failed"] == ["不符合客戶要求的上下限"]
    assert all(c["met"] for c in flow.scenarios(pid)[1]["requirements"])
    good = plan_answer.plan_alt_scenario(pid, llm=FakeLLM([
        _proposal({"emergency": 60, "goal": 20, "invest": 20}, "預備金多放 27%，投資維持在 50% 以內。")]))
    assert good["by"] == "llm" and good["failed"] == []
    chen = client_at_step4("plan_xiaochen")
    flow.save_scenario(chen, 1, flow.default_allocation(service.require_profile(chen)), "我的方案")
    none = plan_answer.plan_alt_scenario(chen, llm=FakeLLM([_proposal({"emergency": 80, "goal": 20})]))
    assert none["by"] == "rule" and flow.scenarios(chen)[1]["allocation"].invest >= 1000


@pytest.mark.parametrize("persona", [p.id for p in list_personas()])
def test_rule_alt_prefers_candidates_meeting_requirements(persona: str) -> None:
    """程式方案：從排序的起點出發，四位客戶的第二個方案都符合客戶對用途的要求；阿美的保留不會被分掉。"""
    profile = service.create_profile("persona", persona)
    for user in (flow.default_allocation(profile), Allocation(emergency=calc.allocatable(profile, rules()))):
        picked = calc.alt_allocation(profile, rules(), user)
        assert picked is not None and picked[1].total() == calc.allocatable(profile, rules())
        assert all(c["met"] for c in calc.requirement_checks(profile, picked[1], rules())
                   if c["id"] != "trip_deadline"), picked


# ---------------------------------------------------------------- 教練提議調整方案（第 2.4 節）


def _propose(pid: str, field: str, value: float, levels: list[str] | None = None) -> ToolResult:
    """以第 4 步的憑證提出一筆變更。"""
    cap = capability.issue(pid, levels or ["D", "R", "W"], 4)
    return finlit_profile.propose_plan_update(field, value, "想多留一點給投資", cap=cap)


def test_client_proposals_merge_and_apply_after_confirmation() -> None:
    """客戶模式只提議方案 1 的分配：單獨增加不可行時說明原因，補上減少的一筆後合併成一次變更，確認才套用。"""
    pid = client_at_step4("plan_xiaochen")
    assert "存好" in _propose(pid, "allocation:invest", 2600).error            # 還沒有自己的方案
    flow.save_scenario(pid, 1, flow.default_allocation(service.require_profile(pid)), "我的方案")   # 4,000／2,400／1,600
    first = _propose(pid, "allocation:invest", 2600)
    assert first.status == "ok" and first.data["feasible"] is False and "多 1,000 元" in first.data["problem"]
    with pytest.raises(flow.StepError, match="多 1,000 元"):
        flow.decide_allocation(pid, True)
    assert len(service.pending_changes(pid)) == 1 and flow.user_scenario(pid)["allocation"].invest == 1600
    hidden = _propose(pid, "allocation:emergency", 3500, ["D", "W"]).data      # 沒有 R 時原因不含金額
    assert hidden["feasible"] is False and "500" not in hidden["problem"] and HIDDEN_AMOUNT in hidden["problem"]
    second = _propose(pid, "allocation:emergency", 3000)                       # 同一個用途只留最新的
    assert second.data["feasible"] is True and second.data["problem"] is None and len(service.pending_changes(pid)) == 2
    assert flow.user_scenario(pid)["allocation"].emergency == 4000
    flow.decide_allocation(pid, True)
    user = flow.user_scenario(pid)
    assert user["allocation"] == Allocation(emergency=3000, goal=2400, invest=2600) and user["name"] == "我的方案"
    assert service.pending_changes(pid) == [] and flow.allocation_proposal(pid) is None


def test_proposals_are_limited_to_the_plan_and_unlocked_state() -> None:
    """客戶的收支、其他用途與負數一律拒絕；自己的數字不接受 allocation:；模擬開始後不能提議也不能確認。"""
    pid = client_at_step4("plan_xiaochen")
    flow.choose_scenario(pid, two_scenarios(pid))
    for field, value in (("expense:餐飲", 6000), ("allocation:debt_extra", 1000), ("allocation:invest:x", 1),
                         ("allocation:invest", -1), ("allocation:emergency", 4000)):
        assert _propose(pid, field, value).error.startswith("BAD_ARGS"), field
    assert service.CLIENT_READ_ONLY in _propose(pid, "income:薪資", 1).error and not service.pending_changes(pid)
    assert finlit_profile.propose_plan_update("allocation:goal", 1, "測試", cap=capability.issue(pid, ["D"], 4)
                                              ).error.startswith("FORBIDDEN")
    assert _propose(pid, "allocation:goal", 1400).status == "ok" and _propose(pid, "allocation:invest", 2600).data["feasible"]
    flow.submit_reason(pid, REASON)
    daily.start_daily(pid)
    assert "已經開始" in _propose(pid, "allocation:goal", 1000).error
    with pytest.raises(flow.StepError, match="已經開始"):
        flow.decide_allocation(pid, True)
    flow.decide_allocation(pid, False)
    assert not service.pending_changes(pid)
    own = xiaochen_at(4, own=True)
    flow.save_scenario(own, 1, flow.default_allocation(service.require_profile(own)))
    assert _propose(own, "allocation:invest", 2600).error.startswith("BAD_ARGS") and not service.pending_changes(own)


def test_confirming_after_choosing_returns_to_step_four() -> None:
    """第 5 步確認調整：選定的方案內容變了，要回第 4 步重新比較並選定。"""
    pid = client_at_step4("plan_xiaochen")
    flow.choose_scenario(pid, two_scenarios(pid))
    _propose(pid, "allocation:goal", 1400)
    _propose(pid, "allocation:invest", 2600)
    flow.decide_allocation(pid, True)
    state = flow.load_state(pid)[1]
    assert state.step == 4 and 4 not in state.completed and flow.chosen_scenario(pid) is None


def test_plan_document_lists_reserve_and_requirements() -> None:
    """規劃書寫出留給聚會的錢與每項要求是否符合；自己的數字沒有這兩段。"""
    pid = client_at_step4("plan_amei")
    flow.save_scenario(pid, 1, Allocation(emergency=1000, invest=600), "我的方案")
    flow.save_alt_scenario(pid, None)
    flow.choose_scenario(pid, flow.user_scenario(pid)["id"])
    doc = flow.plan_document(pid)
    text = flow.plan_markdown(doc)
    assert "- 留給和朋友聚會：1,400 元（每月會花掉，不算進預備金）" in text
    assert "## 阿美的要求\n- 不符合：每月保留 2,000 元和朋友聚會\n- 不符合：第一次投資，每月最多投入 500 元" in text
    assert doc["milestones"]["net_worth_end"] == 20000 + 1600 * 12          # 聚會花掉的錢不留在淨資產
    own = flow.plan_markdown(flow.plan_document(xiaochen_at(5, own=True)))
    assert "要求" not in own and "留給" not in own
