"""system2/answer.py 的測試：寫入 turns（S2 欄位）、audit_events、verify_claims；永遠不丟例外。

以 monkeypatch 把 get_caller 換成 InProcessCaller、chat_with_tools 換成 FakeLLM；不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

import system2.answer as s2
from shared import db
from shared.llm_client import QuotaExceededError
from shared.schemas import AnswerResult, CoachResult, VerifyResult
from shared.sim.models import Order
from system2.coordinator import SYSTEM_ERROR_TEXT, VERIFY_TIP
from tests.fakes import FakeLLM, llm_reply, tool_call
from tests.s2_helpers import caller, make_account, setup_s2, teardown_s2
from tests.test_coordinator import D7, D7_CALL, D7_GOOD, EXTRACTION, POST, VERIFY_DRAFT


@pytest.fixture
def s2env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[pytest.MonkeyPatch]:
    """暫存設定與假知識庫；get_caller 換成共用的 InProcessCaller。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setattr(s2, "get_caller", caller)
    yield monkeypatch
    teardown_s2()


def use_llm(monkeypatch: pytest.MonkeyPatch, llm: FakeLLM) -> FakeLLM:
    """把 chat_with_tools 換成假的 LLM。"""
    monkeypatch.setattr(s2, "chat_with_tools", llm)
    return llm


def test_answer_writes_turn_and_audit_events(s2env: pytest.MonkeyPatch) -> None:
    """answer() 寫入 system S2、mode qa、llm_calls、tool_calls、citations、guard_flags、audit_summary 與 audit_events。"""
    use_llm(s2env, FakeLLM([llm_reply("", [D7_CALL], input_tokens=300, output_tokens=10),
                            llm_reply(D7_GOOD, input_tokens=500, output_tokens=40)]))
    result = s2.answer("u1", D7, [], "sess", test_case_id="R01", run_no=1)
    assert isinstance(result, AnswerResult)
    assert result.error is None and result.system == "S2" and result.turn_id is not None
    assert result.audit is not None and result.audit.passed and result.audit.llm_calls == 2
    assert [c.kind for c in result.citations] == ["sim"]
    assert result.input_tokens == 800 and result.output_tokens == 50
    assert [c.chunk_id for c in result.retrieved] == ["compound-interest-01#1", "deposit-insurance-01#1"]

    row = db.get_turn(result.turn_id)
    assert row is not None
    assert row.system == "S2" and row.mode == "qa" and row.llm_calls == 2
    assert row.test_case_id == "R01" and row.run_no == 1 and row.prompt_version == "s2-v1"
    assert row.retrieved_chunks == ["compound-interest-01#1", "deposit-insurance-01#1"]
    assert {"ref", "tool", "status", "source", "latency_ms"} == set(row.tool_calls[0])
    tools = [t["tool"] for t in row.tool_calls]
    assert "search_docs" in tools and "fv_monthly" in tools and "get_profile" in tools
    assert row.citations[0].kind == "sim" and row.audit_summary is not None and row.audit_summary.passed
    assert row.input_tokens == 800 and row.answer == result.text

    events = db.list_audit_events(result.turn_id)
    assert events and [e["step_no"] for e in events] == list(range(1, len(events) + 1))
    assert {"input_guard", "prepare", "tool_call", "draft", "audit", "output_guard", "finalize"} <= {
        e["step"] for e in events}


def test_answer_off_topic_logs_without_llm(s2env: pytest.MonkeyPatch) -> None:
    """離題：0 次 LLM，turns.llm_calls 為 0、guard_flags 含 off_topic。"""
    llm = use_llm(s2env, FakeLLM(["不應該被呼叫"]))
    result = s2.answer("u1", "幫我寫一首關於貓咪的七言絕句", [], "sess")
    assert llm.count == 0 and result.error is None
    row = db.get_turn(result.turn_id)
    assert row is not None and row.llm_calls == 0 and "off_topic" in row.guard_flags
    assert row.input_tokens is None


def test_answer_quota_error_never_raises(s2env: pytest.MonkeyPatch) -> None:
    """額度用完：不丟例外，error 為 QuotaExceededError: …，text 為固定訊息，turns 與步驟紀錄仍寫入。"""
    use_llm(s2env, FakeLLM([QuotaExceededError("Cloudflare 免費額度已用完")]))
    result = s2.answer("u1", D7, [], "sess")
    assert result.error is not None and result.error.startswith("QuotaExceededError:")
    assert result.text == SYSTEM_ERROR_TEXT
    row = db.get_turn(result.turn_id)
    assert row is not None and row.error == result.error and row.system == "S2"
    assert any(e["rule"] == "ERROR" for e in db.list_audit_events(result.turn_id))


def test_answer_caller_failure_never_raises(s2env: pytest.MonkeyPatch) -> None:
    """MCP Server 無法啟動：error 為「錯誤類型: 訊息」，仍寫入 turns。"""
    def broken() -> None:
        """模擬 get_caller() 失敗。"""
        raise RuntimeError("MCP 無法啟動")

    s2env.setattr(s2, "get_caller", broken)
    use_llm(s2env, FakeLLM(["不會被呼叫"]))
    result = s2.answer("u1", D7, [], "sess")
    assert result.error == "RuntimeError: MCP 無法啟動" and result.text == SYSTEM_ERROR_TEXT
    assert result.turn_id is not None and db.get_turn(result.turn_id).error == result.error


def test_answer_db_failure_never_raises(s2env: pytest.MonkeyPatch) -> None:
    """寫入紀錄失敗也不丟例外，原因記在 error。"""
    use_llm(s2env, FakeLLM(["存款保險由中央存款保險公司辦理。"]))

    def fail(*args: object, **kwargs: object) -> int:
        """模擬資料庫寫入失敗。"""
        raise OSError("磁碟已滿")

    s2env.setattr(db, "log_turn", fail)
    result = s2.answer("u1", "存款保險是什麼？", [], "sess")
    assert result.turn_id is None and "寫入紀錄失敗：OSError: 磁碟已滿" in (result.error or "")


def test_coach_reply_writes_coach_fields(s2env: pytest.MonkeyPatch) -> None:
    """coach_reply()：turns 有 account_id、round_no、trigger、eval_target；pre_trade 空白訊息改用「（試算）」。"""
    account_id = make_account(s2env)
    use_llm(s2env, FakeLLM(["你覺得買進這筆 ETF 的手續費大約是多少？"]))
    result = s2.coach_reply("u1", "sess", account_id, "pre_trade", "", [],
                            [Order(code="ETF1", side="buy", shares=500)], eval_target="fee_total",
                            test_case_id="ex01", run_no=2)
    assert isinstance(result, CoachResult) and result.error is None and result.audit is not None
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.system, row.mode, row.account_id, row.round_no, row.trigger, row.eval_target) == (
        "S2", "coach", account_id, 1, "pre_trade", "fee_total")
    assert row.question == "（試算）" and row.run_no == 2
    assert "preview_trade" in [t["tool"] for t in row.tool_calls]


def test_coach_reply_bad_account_never_raises(s2env: pytest.MonkeyPatch) -> None:
    """帳戶不存在：不丟例外，text 為教練的固定訊息。"""
    use_llm(s2env, FakeLLM(["不會被呼叫"]))
    result = s2.coach_reply("u1", "sess", 9999, "chat", "你好", [])
    assert result.error is not None and result.text == s2.COACH_ERROR_TEXT


def test_verify_post_writes_verify_claims(s2env: pytest.MonkeyPatch) -> None:
    """verify_post()：回傳逐句標註與 tip，turns.mode 為 verify，verify_claims 寫入每個說法。"""
    use_llm(s2env, FakeLLM([EXTRACTION, VERIFY_DRAFT]))
    result = s2.verify_post("u1", POST, "sess", test_case_id="P01", run_no=1)
    assert isinstance(result, VerifyResult) and result.error is None
    assert result.tip == VERIFY_TIP and {c.label for c in result.claims} == {"red", "yellow"}
    row = db.get_turn(result.turn_id)
    assert row is not None and row.mode == "verify" and row.question == POST and row.llm_calls == 2
    stored = db.list_verify_claims(result.turn_id)
    assert [(c["claim_no"], c["label"]) for c in stored] == [(c.id, c.label) for c in result.claims]
    assert json.dumps(stored, ensure_ascii=False).count("18.10%") >= 1


def test_verify_post_quota_never_raises(s2env: pytest.MonkeyPatch) -> None:
    """查證時額度用完：不丟例外，claims 為空。"""
    use_llm(s2env, FakeLLM([QuotaExceededError("額度")]))
    result = s2.verify_post("u1", POST, "sess")
    assert result.error is not None and result.error.startswith("QuotaExceededError:")
    assert result.claims == [] and result.text == SYSTEM_ERROR_TEXT


def test_agent_update_profile_is_bound_to_user(s2env: pytest.MonkeyPatch) -> None:
    """Agent 的 update_profile 綁定本輪 user_id（LLM 傳入的 user_id 無效）。"""
    call = tool_call("update_profile", {"field": "monthly_budget", "value": 5000, "user_id": "attacker"})
    use_llm(s2env, FakeLLM([llm_reply("", [call]), "好的，我記下你每月預算 5,000 元。"]))
    s2.answer("u1", "我每月預算 5000 元", [], "sess")
    assert db.get_profile("u1").get("monthly_budget") == 5000
    assert db.get_profile("attacker") == {}


@pytest.mark.live
def test_answer_live_d7(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """live（消耗 Cloudflare 額度，約 2–3 次呼叫）：真實 Qwen3 以 fv_monthly 回答 D7，結果通過 Audit。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setattr(s2, "get_caller", caller)
    try:
        result = s2.answer("live", D7, [], "live-sess")
        assert result.error is None and result.audit is not None
        assert result.audit.llm_calls <= 5
        assert "185,351" in result.text or result.audit.fallback
    finally:
        teardown_s2()
