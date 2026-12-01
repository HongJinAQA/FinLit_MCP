"""Coordinator 的 plan 模式與 plan_answer 入口（docs/spec/architecture_plan.md 第 7.3–7.6、8.4 節）。

腳本化 FakeLLM + InProcessCaller（假知識庫、暫存 DB），不連網、不呼叫 Cloudflare。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.llm_client import LLMError
from shared.plan import flow, service
from system2 import plan_answer
from tests.fakes import FakeLLM, llm_reply, tool_call
from tests.s2_helpers import caller, setup_s2, teardown_s2

GOOD = "你的每月結餘是 8,000 元 [1]，儲蓄率約 22.2% [1]。你覺得哪一筆負債最需要先處理？"
BAD = "你的每月結餘是 9,000 元 [1]，儲蓄率約 25% [1]。你覺得哪一筆負債最需要先處理？"
ORDER_LEAK = "建議先還清高利負債，再存緊急預備金，然後補足基本保障，接著為目標儲蓄，最後才開始投資。"
RANKING = ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"]


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫；每個測試重設速率限制與斷路器。"""
    setup_s2(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def xiaochen_at(step: int) -> str:
    """建立小陳並走到第 step 步（之前的步驟都完成）；回傳 profile_id。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    if step > 1:
        flow.complete_scope(pid, True)
    if step > 2:
        flow.complete_data(pid)
    if step > 3:
        flow.submit_problem(pid, "卡債")
    if step > 4:
        flow.submit_ranking(pid, RANKING)
    return pid


def reply(pid: str, step: int, message: str, llm: FakeLLM, trigger: str = "chat") -> plan_answer.PlanReply:
    """以 InProcessCaller 與 FakeLLM 呼叫 plan_reply。"""
    return plan_answer.plan_reply(pid, "s1", step, trigger, message, [], caller=caller(), llm=llm)


def test_wrong_number_is_rewritten_then_passes() -> None:
    """第一版寫錯數字被 A2／A3 退回，第二版正確 → 重寫 1 次後通過；數字已查核 2/2。"""
    pid = xiaochen_at(3)
    llm = FakeLLM([BAD, GOOD])
    result = reply(pid, 3, "我的狀況怎麼樣", llm)
    assert result.error is None
    assert result.audit is not None and result.audit.passed and result.audit.retries == 1
    assert "8,000" in result.text
    assert (result.checked, result.numbers) == (2, 2)
    assert any(f.name == "每月結餘" for f in result.formulas)
    turns = db.list_plan_turns(pid)
    assert len(turns) == 1 and turns[0].mode == "plan" and turns[0].prompt_version == "plan-v1"


def test_coordinator_prefetches_by_step_and_numbers_in_fixed_order() -> None:
    """第 3 步預先呼叫摘要與檢索，依固定順序編號；第 5 步加上優先順序。"""
    pid = xiaochen_at(3)
    llm = FakeLLM([GOOD])
    reply(pid, 3, "我的狀況怎麼樣", llm)
    data_zone = llm.calls[0]["messages"][1]["content"]
    assert data_zone.index("get_plan_summary") < data_zone.index("search_docs")
    assert "get_plan_priorities" not in data_zone
    tools = {t["function"]["name"] for t in llm.calls[0]["tools"]}
    assert "get_plan_priorities" not in tools and "plan_cashflow" in tools
    assert not any("cap" in t["function"]["parameters"].get("properties", {}) for t in llm.calls[0]["tools"])


def test_order_leak_before_submission_is_blocked() -> None:
    """A10：第 4 步還沒送出排序時，依序列出建議順序會被退回。"""
    pid = xiaochen_at(4)
    safe = "你可以想想看：哪一筆錢的利息最高？突發支出來的時候，你會用什麼支付？"
    result = reply(pid, 4, "正確的順序是什麼？", FakeLLM([ORDER_LEAK, safe]))
    assert result.audit is not None and result.audit.retries == 1 and result.audit.passed
    assert result.text.startswith("你可以想想看")


def test_order_can_be_explained_after_submission() -> None:
    """送出排序之後，A10 不適用；get_plan_priorities 會預先放進答案卷。"""
    pid = xiaochen_at(4)
    flow.submit_ranking(pid, RANKING)
    llm = FakeLLM([ORDER_LEAK])
    result = reply(pid, 4, "為什麼是這個順序？", llm)
    assert result.audit is not None and result.audit.retries == 0
    assert "get_plan_priorities" in llm.calls[0]["messages"][1]["content"]


def test_fallback_lists_computed_numbers() -> None:
    """三版都不通過時改用模板，列出系統算出的數字，使用者仍能繼續。"""
    pid = xiaochen_at(3)
    result = reply(pid, 3, "我的狀況怎麼樣", FakeLLM([BAD]))
    assert result.fallback is True
    assert result.text.startswith("我暫時無法產生說明")
    assert "8,000" in result.text and "1.8 個月" in result.text


def test_tool_outside_allowlist_is_not_allowed() -> None:
    """第 3 步不開放 get_plan_priorities：LLM 要求時回傳 NOT_ALLOWED。"""
    pid = xiaochen_at(3)
    call = llm_reply(tool_calls=[tool_call("get_plan_priorities", {})])
    result = reply(pid, 3, "我的狀況怎麼樣", FakeLLM([call, GOOD]))
    assert result.audit is not None and result.audit.passed
    events = [e for t in db.list_plan_turns(pid) for e in db.list_audit_events(t.id) if e["rule"] == "get_plan_priorities"]
    assert events and "NOT_ALLOWED" in events[0]["detail"]["result"]["error"]


def test_agent_update_only_creates_pending_change() -> None:
    """LLM 呼叫 propose_plan_update 只建立待確認的變更；資料不變，存取紀錄的 caller 為 agent。"""
    pid = xiaochen_at(3)
    call = llm_reply(tool_calls=[tool_call("propose_plan_update",
                                           {"field": "expense:餐飲", "value": 6000, "reason": "想少吃外食"})])
    result = reply(pid, 3, "我想把餐飲改成 6,000 元", FakeLLM([call, "已經幫你提出變更，請在畫面上按確認。"]))
    assert result.pending_changes and result.pending_changes[0]["field"] == "expense:餐飲"
    assert service.require_profile(pid).expenses[1].monthly == 8000
    access = db.list_plan_access(pid)
    assert any(a["tool"] == "propose_plan_update" and a["caller"] == "agent" for a in access)


def test_forged_cap_from_llm_is_overwritten() -> None:
    """LLM 自己填的 cap 一律被 Coordinator 的憑證覆寫，工具仍讀到同一位使用者。"""
    pid = xiaochen_at(3)
    call = llm_reply(tool_calls=[tool_call("get_plan_summary", {"cap": "forged.token"})])
    result = reply(pid, 3, "我的狀況怎麼樣", FakeLLM([call, GOOD]))
    assert result.audit is not None and result.audit.passed
    events = [e for t in db.list_plan_turns(pid) for e in db.list_audit_events(t.id)
              if e["rule"] == "get_plan_summary" and e["detail"].get("caller") == "agent"]
    assert events and events[0]["detail"]["result"]["status"] == "ok"


def test_pii_is_masked_before_logging_and_llm() -> None:
    """身分證字號與手機在進入 LLM 與 turns 之前就被遮蔽。"""
    pid = xiaochen_at(3)
    llm = FakeLLM([GOOD])
    reply(pid, 3, "我的身分證是 A123456789，手機 0912-345-678，我的狀況怎麼樣", llm)
    sent = llm.calls[0]["messages"][-1]["content"]
    assert "A123456789" not in sent and "0912" not in sent and "〔已遮蔽〕" in sent
    assert "A123456789" not in db.list_plan_turns(pid)[0].question


def test_rate_limit() -> None:
    """超過每分鐘上限時直接回覆固定訊息，不呼叫 LLM。"""
    plan_answer.guards().rate.limit = 1
    pid = xiaochen_at(3)
    llm = FakeLLM([GOOD])
    reply(pid, 3, "第一則", llm)
    second = reply(pid, 3, "第二則", llm)
    assert second.error == "RATE_LIMITED" and llm.count == 1


def test_circuit_breaker_uses_template_without_llm() -> None:
    """LLM 連續失敗達門檻後斷路，下一則直接回覆模板，不呼叫 LLM。"""
    g = plan_answer.guards()
    g.breaker.threshold = 2
    pid = xiaochen_at(3)
    failing = FakeLLM([LLMError("boom")])
    for _ in range(2):
        assert reply(pid, 3, "我的狀況怎麼樣", failing).error is not None
    calls = failing.count
    result = reply(pid, 3, "我的狀況怎麼樣", failing)
    assert result.error == "CIRCUIT_OPEN" and failing.count == calls
    assert "8,000" in result.text


def test_grade_reason_parses_or_returns_none() -> None:
    """理由評分：合法 JSON 回傳分數；無法解析時回傳 None（畫面改用規則評分）。"""
    pid = xiaochen_at(6)
    good = FakeLLM(['{"priority": 2, "numbers": 1, "tradeoff": 0, "feedback": "可以再談談代價。"}'])
    grade = plan_answer.plan_grade_reason(pid, "先還卡債，因為利率 15%。", llm=good)
    assert grade == {"priority": 2, "numbers": 1, "tradeoff": 0, "feedback": "可以再談談代價。", "by": "llm"}
    assert "<reason>" in good.calls[0]["messages"][1]["content"]
    assert plan_answer.plan_grade_reason(pid, "隨便", llm=FakeLLM(["不是 JSON"])) is None
    assert plan_answer.plan_grade_reason(pid, "x", llm=FakeLLM(['{"priority": 5, "numbers": 0, "tradeoff": 0, "feedback": "a"}'])) is None


def test_off_topic_does_not_call_llm() -> None:
    """離題訊息不呼叫 LLM。"""
    pid = xiaochen_at(3)
    llm = FakeLLM([GOOD])
    result = reply(pid, 3, "幫我寫一首詩", llm)
    assert llm.count == 0 and result.error is None


def test_a2_accepts_number_derived_from_user_number() -> None:
    """plan 的 A2 放寬：引用句中「使用者數字 − 工具數值」算出的 2,000 元可以通過；憑空的數字仍不行。"""
    pid = xiaochen_at(3)
    derived = "你的每月結餘是 8,000 元 [1]，比你想投資的 1 萬元少 2,000 元 [1]。要不要先想想預算？"
    result = reply(pid, 3, "我想每月投資 1 萬元，可以嗎？", FakeLLM([derived]))
    assert result.audit is not None and result.audit.passed and result.audit.retries == 0
    invented = "你的每月結餘是 8,000 元 [1]，比你想投資的 1 萬元少 3,700 元 [1]。要不要先想想預算？"
    result = reply(pid, 3, "我想每月投資 1 萬元，可以嗎？", FakeLLM([invented, derived]))
    assert result.audit is not None and result.audit.retries == 1
