"""shared/llm_client.chat_with_tools() 的測試：原生 tool_calls、文字退回解析與錯誤處理（不連線）。"""

from types import SimpleNamespace
from typing import Any

import pytest

from shared.llm_client import QuotaExceededError, chat_with_tools, parse_text_tool_calls
from tests.test_llm_client import FakeClient, _status_error, _use_client, fake_env  # noqa: F401

TOOLS = [{"type": "function", "function": {"name": "fv_monthly", "parameters": {"type": "object"}}}]


def _response(content: str, tool_calls: list[Any] | None = None) -> SimpleNamespace:
    """建立一個假的 chat completions 回應，可帶原生 tool_calls。"""
    return SimpleNamespace(
        model="@cf/qwen/qwen3-30b-a3b-fp8",
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
    )


def _native(name: str, arguments: str) -> SimpleNamespace:
    """建立一個假的原生 tool_call。"""
    return SimpleNamespace(id="call-1", function=SimpleNamespace(name=name, arguments=arguments))


def test_native_tool_calls_parsed(fake_env: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """原生 tool_calls 的參數 JSON 會被解析；送出的請求帶有 tools 與 tool_choice。"""
    client = FakeClient([_response("", [_native("fv_monthly", '{"payment": 5000, "months": 36}')])])
    sent: dict = {}
    original = client._create

    def capture(**kwargs: Any) -> Any:
        """記下送出的參數。"""
        sent.update(kwargs)
        return original(**kwargs)

    client.chat.completions.create = capture
    _use_client(monkeypatch, client)
    result = chat_with_tools([{"role": "user", "content": "q"}], TOOLS)
    assert [(c.name, c.arguments) for c in result.tool_calls] == [("fv_monthly", {"payment": 5000, "months": 36})]
    assert sent["tools"] == TOOLS and sent["tool_choice"] == "auto"
    assert (result.input_tokens, result.output_tokens) == (100, 20)


def test_bad_arguments_keep_raw(fake_env: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """參數不是合法 JSON 時 arguments 為空 dict，原文保留在 raw_arguments。"""
    _use_client(monkeypatch, FakeClient([_response("", [_native("fv_monthly", "{bad")])]))
    call = chat_with_tools([{"role": "user", "content": "q"}], TOOLS).tool_calls[0]
    assert (call.arguments, call.raw_arguments) == ({}, "{bad")


def test_text_fallback(fake_env: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """沒有原生 tool_calls 時，從文字的 <tool_call> 區塊解析，並從回答文字中移除。"""
    text = '我來算一下。<tool_call>{"name": "fv_monthly", "arguments": {"payment": 5000}}</tool_call>'
    _use_client(monkeypatch, FakeClient([_response(text)]))
    result = chat_with_tools([{"role": "user", "content": "q"}], TOOLS)
    assert result.text == "我來算一下。"
    assert [(c.name, c.arguments) for c in result.tool_calls] == [("fv_monthly", {"payment": 5000})]


def test_tool_choice_none_does_not_parse(fake_env: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """tool_choice 為 none 時不解析工具請求，文字原樣回傳（移除思考內容）。"""
    text = '<think>想一下</think>答案是 185,351 元。'
    _use_client(monkeypatch, FakeClient([_response(text)]))
    result = chat_with_tools([{"role": "user", "content": "q"}], TOOLS, tool_choice="none")
    assert (result.text, result.tool_calls) == ("答案是 185,351 元。", [])


def test_quota_error_not_retried(fake_env: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """額度用完時丟出 QuotaExceededError，不重試。"""
    client = FakeClient([_status_error(429, "quota")])
    _use_client(monkeypatch, client)
    with pytest.raises(QuotaExceededError):
        chat_with_tools([{"role": "user", "content": "q"}], TOOLS)
    assert client.calls == 1


def test_parse_text_tool_calls_ignores_nameless() -> None:
    """沒有 name 的區塊不算工具呼叫，但仍從文字移除。"""
    text, calls = parse_text_tool_calls('a<tool_call>{"arguments": {}}</tool_call>b')
    assert (text, calls) == ("ab", [])


@pytest.mark.live
def test_live_qwen_tool_calls() -> None:
    """確認 Cloudflare 的 Qwen3 端點是否回傳原生 tool_calls（消耗 1 次呼叫）。"""
    tools = [{
        "type": "function",
        "function": {
            "name": "fv_monthly",
            "description": "計算每月定期投入的終值",
            "parameters": {
                "type": "object",
                "properties": {"payment": {"type": "number"}, "annual_rate": {"type": "number"},
                               "months": {"type": "integer"}},
                "required": ["payment", "annual_rate", "months"],
            },
        },
    }]
    result = chat_with_tools(
        [{"role": "user", "content": "每月月底存 5,000 元、年利率 2%、按月複利，3 年後本利和？請用工具計算。"}],
        tools,
    )
    print(result.text, result.tool_calls)
    assert result.tool_calls, "沒有取得任何工具呼叫（原生或文字）"
