"""system1/prompt_builder.py 的測試；不連線 Cloudflare。"""

from collections.abc import Iterator

import pytest

from shared.config import PROJECT_ROOT, load_config
from shared.schemas import Chunk, Turn
from system1.prompt_builder import NO_CHUNKS, NO_MARKET_DATA, build_messages

MARKET_TEXT = "0050 元大台灣50：日期 1151022、收盤價 106.90\n央行貼放利率：調整日期 2024/3/22、重貼現率 2"


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰，讓單元測試不需要 .env。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def _rounds(count: int) -> list[Turn]:
    """產生 count 輪對話（每輪一問一答），內容標上輪次方便檢查。"""
    history: list[Turn] = []
    for number in range(1, count + 1):
        history.append(Turn(role="user", content=f"第 {number} 輪問題"))
        history.append(Turn(role="assistant", content=f"第 {number} 輪回答"))
    return history


def _chunk(title: str, text: str) -> Chunk:
    """建立一個測試用的檢索段落。"""
    return Chunk(chunk_id=f"{title}#1", doc_id=title, title=title, text=text, score=0.1)


def test_only_one_system_message_and_it_is_first(fake_env: None) -> None:
    """只有一個 system 訊息，而且在第一則；最後一則是本輪問題。"""
    messages = build_messages("什麼是複利？", _rounds(3), [_chunk("複利", "利滾利。")], "")

    roles = [message["role"] for message in messages]
    assert roles.count("system") == 1
    assert roles[0] == "system"
    assert messages[-1] == {"role": "user", "content": "什麼是複利？"}


def test_keeps_only_last_10_rounds_of_12(fake_env: None) -> None:
    """給 12 輪歷史只保留最後 10 輪（20 則），從第 3 輪開始。"""
    messages = build_messages("本輪問題", _rounds(12), [], "")
    history = messages[1:-1]

    assert len(history) == 20
    assert history[0] == {"role": "user", "content": "第 3 輪問題"}
    assert history[-1] == {"role": "assistant", "content": "第 12 輪回答"}


def _template() -> str:
    """讀取 config.yaml 指定的提示詞檔原文。"""
    return (PROJECT_ROOT / load_config().system1.prompt_file).read_text(encoding="utf-8")


def _expected(chunks_text: str, market_text: str) -> str:
    """依提示詞原文替換兩個佔位符，得到預期的 system 訊息。"""
    return (
        _template()
        .replace("{retrieved_chunks}", chunks_text)
        .replace("{market_data}", market_text)
        .rstrip()
    )


def test_no_chunks_inserts_placeholder(fake_env: None) -> None:
    """沒有檢索結果時，{retrieved_chunks} 被替換成「（無）」，其餘提示詞原樣保留。"""
    system_prompt = build_messages("你好", [], [], "")[0]["content"]

    assert NO_CHUNKS == "（無）"
    assert "{retrieved_chunks}" in _template()
    assert system_prompt == _expected("（無）", "（無）")


def test_chunks_are_concatenated_without_markers(fake_env: None) -> None:
    """檢索段落以「【標題】內文」逐段串接、只用換行隔開，其餘提示詞原樣保留（含 /no_think）。"""
    chunks = [_chunk("勞退自提", "最高 6%。"), _chunk("存款保險", "最高 300 萬。")]
    system_prompt = build_messages("問題", [], chunks, "")[0]["content"]

    joined = "【勞退自提】最高 6%。\n【存款保險】最高 300 萬。"
    assert system_prompt == _expected(joined, "（無）")
    assert system_prompt.endswith("/no_think")


def test_market_text_is_inserted_into_the_only_system_message(fake_env: None) -> None:
    """market_text 有值時原樣放進 {market_data}，不加分隔標記，仍只有一個 system 訊息。"""
    messages = build_messages("0050 的殖利率是多少？", _rounds(2), [], MARKET_TEXT)

    assert "{market_data}" in _template()
    assert [message["role"] for message in messages].count("system") == 1
    assert messages[0]["content"] == _expected("（無）", MARKET_TEXT)
    assert MARKET_TEXT in messages[0]["content"]


def test_empty_market_text_inserts_placeholder(fake_env: None) -> None:
    """market_text 為空字串時，市場資料區塊顯示「（無）」。"""
    system_prompt = build_messages("你好", [], [], "")[0]["content"]

    assert NO_MARKET_DATA == "（無）"
    assert "## 市場資料\n（無）" in system_prompt
