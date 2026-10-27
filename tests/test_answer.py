"""system1/answer.py 的測試：用假的檢索與 llm_client，不連線 Cloudflare。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import system1.answer as answer_module
from shared import db
from shared.config import load_config
from shared.llm_client import LLMError, QuotaExceededError
from shared.schemas import Chunk, LLMResult, MarketContext, Turn
from system1.answer import FALLBACK_TEXT, answer

CHUNKS = [
    Chunk(chunk_id="labor-pension-01#1", doc_id="labor-pension-01", title="勞退", text="最高 6%。", score=0.2),
    Chunk(chunk_id="labor-pension-01#3", doc_id="labor-pension-01", title="勞退", text="一年最多兩次。", score=0.3),
]
NO_MARKET = MarketContext(text="", codes=[], error=None)


@pytest.fixture
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """填入假金鑰、把資料庫換成暫存檔，並讓檢索固定回傳 CHUNKS。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg = cfg.model_copy(
        update={"paths": cfg.paths.model_copy(update={"db": str(tmp_path / "test.db")})}
    )
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    monkeypatch.setattr(answer_module, "retrieve", lambda query, k: CHUNKS[:k])
    monkeypatch.setattr(answer_module, "build_market_context", lambda question: NO_MARKET)
    yield
    load_config.cache_clear()


def _fake_chat(text: str = "自提上限是 6%。") -> LLMResult:
    """回傳固定內容的 LLMResult。"""
    return LLMResult(
        text=text, model="@cf/qwen/qwen3-30b-a3b-fp8", input_tokens=100, output_tokens=20, latency_ms=5
    )


def _raise(error: Exception):
    """回傳一個被呼叫就丟出 error 的假 chat。"""

    def fake_chat(messages: list[dict]) -> LLMResult:
        """模擬 llm_client.chat 失敗。"""
        raise error

    return fake_chat


def test_success_writes_one_turn_with_null_error(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功時寫入 1 筆 turns，error 為 NULL，欄位與回傳值一致。"""
    monkeypatch.setattr(answer_module, "chat", lambda messages: _fake_chat())

    result = answer("demo-ya", "勞退自提上限？", [], "session-1")

    assert result.error is None
    assert result.text == "自提上限是 6%。"
    assert db.count_turns() == 1
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert row.error is None
    assert (row.system, row.user_id, row.session_id, row.turn_index) == ("S1", "demo-ya", "session-1", 1)
    assert row.question == "勞退自提上限？"
    assert row.answer == "自提上限是 6%。"
    assert row.retrieved_chunks == ["labor-pension-01#1", "labor-pension-01#3"]
    assert (row.model, row.prompt_version) == ("@cf/qwen/qwen3-30b-a3b-fp8", "s1-v1")
    assert (row.input_tokens, row.output_tokens) == (100, 20)
    assert row.latency_ms is not None and row.latency_ms >= 0
    assert "+08:00" in row.created_at
    assert (row.test_case_id, row.run_no) == (None, None)
    assert (row.market_codes, row.market_error) == ([], None)
    assert (result.market_codes, result.market_text, result.market_error) == ([], "", None)


def test_market_text_goes_into_prompt_and_codes_are_logged(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """市場資料文字放進 system 訊息，代號寫入 turns.market_codes。"""
    market = MarketContext(text="0050 元大台灣50：收盤價 106.90", codes=["0050"], error=None)
    monkeypatch.setattr(answer_module, "build_market_context", lambda question: market)
    sent: list[list[dict]] = []
    monkeypatch.setattr(answer_module, "chat", lambda messages: sent.append(messages) or _fake_chat())

    result = answer("demo-ya", "0050 的殖利率是多少？", [], "session-1")

    assert market.text in sent[0][0]["content"]
    assert (result.market_codes, result.market_text) == (["0050"], market.text)
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.market_codes, row.market_error) == (["0050"], None)


def test_market_error_does_not_stop_answer(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """市場資料模組回傳錯誤時 answer() 仍正常回傳，turns.market_error 有值，提示詞顯示（無）。"""
    failed = MarketContext(text="", codes=[], error="ReadTimeout: timed out")
    monkeypatch.setattr(answer_module, "build_market_context", lambda question: failed)
    sent: list[list[dict]] = []
    monkeypatch.setattr(answer_module, "chat", lambda messages: sent.append(messages) or _fake_chat())

    result = answer("demo-ya", "0050 的殖利率是多少？", [], "session-1")

    assert result.error is None
    assert result.text == "自提上限是 6%。"
    assert result.market_error == "ReadTimeout: timed out"
    assert "## 市場資料\n（無）" in sent[0][0]["content"]
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.error, row.market_error) == (None, "ReadTimeout: timed out")


def test_llm_exception_returns_fallback_without_raising(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """llm_client 丟例外時 answer() 不丟例外，回傳固定訊息，error 有值，一樣寫入 turns。"""
    monkeypatch.setattr(answer_module, "chat", _raise(LLMError("重試 2 次後仍失敗")))

    result = answer("demo-ya", "勞退自提上限？", [], "session-1")

    assert result.text == FALLBACK_TEXT == "系統暫時無法回答，請稍後再試。"
    assert result.error == "LLMError: 重試 2 次後仍失敗"
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert row.error == result.error
    assert row.answer == FALLBACK_TEXT
    assert (row.input_tokens, row.output_tokens) == (None, None)


def test_quota_error_type_is_kept_in_error(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """額度用完時 error 以 QuotaExceededError 開頭，介面與批次測試可以據此判斷。"""
    monkeypatch.setattr(answer_module, "chat", _raise(QuotaExceededError("額度已用完")))

    result = answer("demo-ya", "問題", [], "session-1")

    assert result.error is not None
    assert result.error.startswith("QuotaExceededError")


def test_turn_index_and_test_case_fields(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 session 的 turn_index 依序遞增，新 session 從 1 開始；test_case_id、run_no 正確寫入。"""
    monkeypatch.setattr(answer_module, "chat", lambda messages: _fake_chat())
    history = [Turn(role="user", content="第一題"), Turn(role="assistant", content="答一")]

    first = answer("demo-che", "第一題", [], "session-a", test_case_id="F1-01", run_no=2)
    second = answer("demo-che", "第二題", history, "session-a")
    other = answer("demo-che", "別的對話", [], "session-b")

    assert db.get_turn(first.turn_id).turn_index == 1
    assert db.get_turn(second.turn_id).turn_index == 2
    assert db.get_turn(other.turn_id).turn_index == 1
    assert db.count_runs("F1-01", 2, "S1") == 1
    assert db.count_runs("F1-01", 1, "S1") == 0
