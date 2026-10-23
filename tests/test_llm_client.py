"""shared/llm_client.py 的測試；只有標記 live 的測試會連線 Cloudflare。"""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest

from shared import llm_client
from shared.config import load_config
from shared.llm_client import LLMError, QuotaExceededError, chat, strip_think

_URL = "https://api.cloudflare.com/client/v4/accounts/test/ai/v1/chat/completions"


def _status_error(status_code: int, message: str = "error") -> openai.APIStatusError:
    """建立 openai 套件在收到指定 HTTP 狀態碼時會丟出的例外。"""
    response = httpx2.Response(status_code, request=httpx2.Request("POST", _URL))
    error_class = {429: openai.RateLimitError, 500: openai.InternalServerError}.get(
        status_code, openai.APIStatusError
    )
    return error_class(message, response=response, body=None)


def _completion(content: str) -> SimpleNamespace:
    """建立一個假的 chat completions 回應。"""
    return SimpleNamespace(
        model="@cf/qwen/qwen3-30b-a3b-fp8",
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=34),
    )


class FakeClient:
    """假的 OpenAI client：依序丟出或回傳預先設定的結果，並記錄呼叫次數。"""

    def __init__(self, outcomes: list[Any]) -> None:
        """outcomes 中的例外會被丟出，其他物件會被回傳。"""
        self.outcomes = list(outcomes)
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        """模擬 chat.completions.create。"""
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    """填入假金鑰並替換 sleep，回傳記錄每次等待秒數的清單。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    sleeps: list[float] = []
    monkeypatch.setattr(llm_client, "_sleep", sleeps.append)
    yield sleeps
    load_config.cache_clear()


def _use_client(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    """讓 llm_client 使用假的 client。"""
    monkeypatch.setattr(llm_client, "get_client", lambda: client)


def test_strip_think_removes_single_line_block() -> None:
    """單行思考內容會被移除。"""
    assert strip_think("<think>想一下</think>複利是利滾利。") == "複利是利滾利。"


def test_strip_think_removes_multiline_block() -> None:
    """多行思考內容會被移除，前後空白一併去掉。"""
    text = "<think>\n第一行\n第二行\n</think>\n\n複利是利滾利。"
    assert strip_think(text) == "複利是利滾利。"


def test_strip_think_removes_orphan_tags() -> None:
    """只有結尾標籤或只有開頭標籤時，思考內容也會被移除。"""
    assert strip_think("想一下\n</think>\n複利是利滾利。") == "複利是利滾利。"
    assert strip_think("複利是利滾利。<think>想到一半被截斷") == "複利是利滾利。"


def test_strip_think_keeps_plain_text() -> None:
    """沒有思考內容時原文不變。"""
    assert strip_think("複利是利滾利。") == "複利是利滾利。"


def test_chat_success_returns_llm_result(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功時回傳已移除思考內容的 LLMResult。"""
    client = FakeClient([_completion("<think>\n嗯\n</think>複利是利滾利。")])
    _use_client(monkeypatch, client)

    result = chat([{"role": "user", "content": "什麼是複利？"}])

    assert result.text == "複利是利滾利。"
    assert result.model == "@cf/qwen/qwen3-30b-a3b-fp8"
    assert (result.input_tokens, result.output_tokens) == (12, 34)
    assert result.latency_ms >= 0
    assert client.calls == 1


def test_chat_429_raises_quota_error_without_retry(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 429 丟出 QuotaExceededError，而且只呼叫一次、不等待。"""
    client = FakeClient([_status_error(429), _completion("不該用到")])
    _use_client(monkeypatch, client)

    with pytest.raises(QuotaExceededError):
        chat([{"role": "user", "content": "hi"}])

    assert client.calls == 1
    assert fake_env == []


def test_chat_quota_message_raises_quota_error(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 429 但錯誤訊息含額度字樣時，也丟出 QuotaExceededError 且不重試。"""
    message = "you have used up your daily free allocation of 10,000 neurons"
    client = FakeClient([_status_error(400, message)])
    _use_client(monkeypatch, client)

    with pytest.raises(QuotaExceededError):
        chat([{"role": "user", "content": "hi"}])

    assert client.calls == 1


def test_chat_5xx_retries_twice_then_raises_llm_error(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """5xx 重試 2 次（間隔 2、4 秒）後丟出 LLMError，而不是 QuotaExceededError。"""
    client = FakeClient([_status_error(500)] * 3)
    _use_client(monkeypatch, client)

    with pytest.raises(LLMError) as exc_info:
        chat([{"role": "user", "content": "hi"}])

    assert not isinstance(exc_info.value, QuotaExceededError)
    assert client.calls == 3
    assert fake_env == [2, 4]


def test_chat_5xx_then_success(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """5xx 之後重試成功，就回傳結果。"""
    client = FakeClient([_status_error(500), _completion("好")])
    _use_client(monkeypatch, client)

    assert chat([{"role": "user", "content": "hi"}]).text == "好"
    assert client.calls == 2
    assert fake_env == [2]


def test_chat_connection_error_is_retried(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """網路錯誤會重試。"""
    error = openai.APIConnectionError(request=httpx2.Request("POST", _URL))
    client = FakeClient([error, _completion("好")])
    _use_client(monkeypatch, client)

    assert chat([{"role": "user", "content": "hi"}]).text == "好"
    assert client.calls == 2


def test_chat_4xx_raises_llm_error_without_retry(
    fake_env: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """其他 4xx（例如金鑰錯誤）直接丟出 LLMError，不重試。"""
    client = FakeClient([_status_error(401, "Authentication error")])
    _use_client(monkeypatch, client)

    with pytest.raises(LLMError) as exc_info:
        chat([{"role": "user", "content": "hi"}])

    assert not isinstance(exc_info.value, QuotaExceededError)
    assert client.calls == 1


@pytest.mark.live
def test_live_chat_explains_compound_interest() -> None:
    """實際連線：用一句話解釋複利，回答非空且不含 <think>。"""
    load_config.cache_clear()
    llm_client.get_client.cache_clear()
    messages = [
        {"role": "system", "content": "一律使用繁體中文與台灣常用詞彙回答。\n\n/no_think"},
        {"role": "user", "content": "用一句話解釋複利"},
    ]

    result = chat(messages)

    print(f"\n模型：{result.model}")
    print(f"回答：{result.text}")
    print(f"tokens：輸入 {result.input_tokens}、輸出 {result.output_tokens}；耗時 {result.latency_ms} ms")
    assert result.text.strip()
    assert "<think>" not in result.text
    assert "</think>" not in result.text
