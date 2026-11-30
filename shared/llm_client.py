"""Cloudflare Workers AI 連線：錯誤分類、重試，以及移除思考內容。"""

import json
import re
import time
from collections.abc import Callable, Iterator
from functools import lru_cache
from typing import Literal, TypeVar

import openai
from openai import OpenAI
from pydantic import BaseModel

from shared.config import load_config
from shared.schemas import LLMResult

T = TypeVar("T")

# 錯誤訊息出現這些字樣時視為額度用完（Cloudflare 免費額度以 Neurons 計算）
_QUOTA_KEYWORDS = ("quota", "neuron", "free allocation", "額度")
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)

# 測試時替換成假的 sleep，避免真的等待
_sleep: Callable[[float], None] = time.sleep


class LLMError(Exception):
    """LLM 呼叫失敗（額度用完以外的錯誤）。"""


class QuotaExceededError(LLMError):
    """Cloudflare 免費額度用完；不重試，台灣時間早上 8 點後再試。"""


@lru_cache(maxsize=1)
def get_client() -> OpenAI:
    """建立並快取指向 Cloudflare OpenAI 相容端點的 client；重試由本模組自行處理。"""
    cfg = load_config()
    return OpenAI(
        base_url=cfg.llm.base_url,
        api_key=cfg.cf_api_token.get_secret_value(),
        timeout=cfg.llm.timeout_s,
        max_retries=0,
    )


def strip_think(text: str) -> str:
    """移除 Qwen3 的 <think>…</think> 思考內容（含多行），並去掉前後空白。"""
    text = _THINK_BLOCK.sub("", text)
    # 只剩結尾標籤：開頭標籤被對話模板吃掉，結尾標籤之前都是思考內容
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    # 只剩開頭標籤：思考到一半被 max_tokens 截斷
    if "<think>" in text:
        text = text.split("<think>", 1)[0]
    return text.strip()


def _is_quota_error(status_code: int | None, message: str) -> bool:
    """判斷是否為額度用完：HTTP 429，或錯誤訊息含額度字樣。"""
    if status_code == 429:
        return True
    lowered = message.lower()
    return any(keyword in lowered for keyword in _QUOTA_KEYWORDS)


def call_with_retry(request: Callable[[], T]) -> T:
    """執行一次 API 請求；網路錯誤與 5xx 依 max_retries 重試（間隔 2、4 秒），額度用完不重試。"""
    max_retries = load_config().llm.max_retries
    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            return request()
        except openai.APIStatusError as exc:
            if _is_quota_error(exc.status_code, str(exc)):
                raise QuotaExceededError(f"Cloudflare 免費額度已用完：{exc}") from exc
            if exc.status_code < 500:
                raise LLMError(f"HTTP {exc.status_code}：{exc}") from exc
            last_error = exc
        except openai.APIConnectionError as exc:
            last_error = exc
        except openai.OpenAIError as exc:
            if _is_quota_error(None, str(exc)):
                raise QuotaExceededError(f"Cloudflare 免費額度已用完：{exc}") from exc
            raise LLMError(str(exc)) from exc

        if attempt < max_retries:
            _sleep(2 ** (attempt + 1))

    raise LLMError(f"重試 {max_retries} 次後仍失敗：{last_error}") from last_error


def chat(messages: list[dict]) -> LLMResult:
    """呼叫 chat completions，回傳已移除思考內容的結果；latency_ms 含重試等待時間。"""
    cfg = load_config()
    client = get_client()

    start = time.perf_counter()
    response = call_with_retry(
        lambda: client.chat.completions.create(
            model=cfg.llm.model,
            messages=messages,
            temperature=cfg.llm.temperature,
            max_tokens=cfg.llm.max_tokens,
            extra_body=cfg.llm.extra_body or None,
        )
    )
    latency_ms = int((time.perf_counter() - start) * 1000)

    if not response.choices:
        raise LLMError("LLM 回應沒有任何 choices")
    usage = response.usage
    return LLMResult(
        text=strip_think(response.choices[0].message.content or ""),
        model=response.model or cfg.llm.model,
        input_tokens=usage.prompt_tokens if usage else None,
        output_tokens=usage.completion_tokens if usage else None,
        latency_ms=latency_ms,
    )


class ToolCall(BaseModel):
    """模型要求的一次工具呼叫。"""

    id: str
    name: str
    arguments: dict            # JSON 解析失敗時為 {}，原文保留在 raw_arguments
    raw_arguments: str


class LLMToolResult(LLMResult):
    """chat_with_tools() 的結果：文字加上模型要求的工具呼叫。"""

    tool_calls: list[ToolCall] = []


# 模型不支援原生 tool_calls 時，改用文字輸出 <tool_call>{"name": ..., "arguments": {...}}</tool_call>
_TEXT_TOOL_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)


def _parse_arguments(raw: str) -> dict:
    """解析工具參數的 JSON；不是物件或解析失敗時回傳空 dict。"""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def parse_text_tool_calls(text: str) -> tuple[str, list[ToolCall]]:
    """從文字中取出 <tool_call>…</tool_call> 區塊，回傳（移除區塊後的文字, 工具呼叫）。

    Cloudflare 端點若沒有回傳原生 tool_calls，Qwen3 常會把工具請求寫在文字中；這是退回用的解析。
    """
    calls: list[ToolCall] = []
    for index, match in enumerate(_TEXT_TOOL_CALL.finditer(text)):
        payload = _parse_arguments(match.group(1))
        name = str(payload.get("name", ""))
        arguments = payload.get("arguments", {})
        if not name:
            continue
        calls.append(
            ToolCall(
                id=f"text-{index}",
                name=name,
                arguments=arguments if isinstance(arguments, dict) else {},
                raw_arguments=json.dumps(arguments, ensure_ascii=False),
            )
        )
    return _TEXT_TOOL_CALL.sub("", text).strip(), calls


def chat_with_tools(
    messages: list[dict],
    tools: list[dict] | None = None,
    tool_choice: Literal["auto", "none"] = "auto",
) -> LLMToolResult:
    """呼叫 chat completions 並開放工具（OpenAI function calling 格式）；錯誤處理與重試同 chat()。

    tools 為 None 或空清單時不送出工具定義。回應沒有原生 tool_calls 時，改從文字解析
    <tool_call> 區塊（見 parse_text_tool_calls）。tool_choice 為 "none" 時不解析工具請求。
    """
    cfg = load_config()
    client = get_client()
    extra: dict = {}
    if tools:
        extra = {"tools": tools, "tool_choice": tool_choice}

    start = time.perf_counter()
    response = call_with_retry(
        lambda: client.chat.completions.create(
            model=cfg.llm.model,
            messages=messages,
            temperature=cfg.llm.temperature,
            max_tokens=cfg.llm.max_tokens,
            extra_body=cfg.llm.extra_body or None,
            **extra,
        )
    )
    latency_ms = int((time.perf_counter() - start) * 1000)

    if not response.choices:
        raise LLMError("LLM 回應沒有任何 choices")
    message = response.choices[0].message
    text = strip_think(message.content or "")
    calls = [
        ToolCall(
            id=call.id or f"call-{index}",
            name=call.function.name,
            arguments=_parse_arguments(call.function.arguments),
            raw_arguments=call.function.arguments or "",
        )
        for index, call in enumerate(getattr(message, "tool_calls", None) or [])
    ]
    if not calls and tools and tool_choice != "none":
        text, calls = parse_text_tool_calls(text)
    usage = response.usage
    return LLMToolResult(
        text=text,
        model=response.model or cfg.llm.model,
        input_tokens=usage.prompt_tokens if usage else None,
        output_tokens=usage.completion_tokens if usage else None,
        latency_ms=latency_ms,
        tool_calls=calls,
    )


class LLMUsage(BaseModel):
    """一則回答中所有 LLM 呼叫的用量合計。"""

    model: str = ""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, result: LLMResult) -> None:
        """把一次呼叫的結果計入合計。"""
        self.model = result.model or self.model
        self.calls += 1
        self.input_tokens += result.input_tokens or 0
        self.output_tokens += result.output_tokens or 0

    def merge(self, other: "LLMUsage") -> None:
        """把另一份合計併入。"""
        self.model = other.model or self.model
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


# Agent 與 Coordinator 依賴的 LLM 呼叫型別；測試以假的函式替換
LLMFn = Callable[[list[dict], list[dict] | None, str], LLMToolResult]


# ---------------------------------------------------------------- 串流（理財規劃的逐句查核，docs/spec/architecture_plan.md 第 8.3 節）

# 串流用的 LLM 型別：messages → 文字片段的迭代器；測試以假的函式替換
StreamFn = Callable[[list[dict]], "Iterator[str]"]


class ThinkFilter:
    """串流時移除 <think>…</think>：開頭是思考區塊時，丟掉到 </think> 為止的內容。"""

    def __init__(self) -> None:
        """一開始還不知道有沒有思考區塊。"""
        self._buffer = ""
        self._state = "start"        # start → (thinking →) text

    def feed(self, piece: str) -> str:
        """送入一段文字，回傳可以輸出的部分。"""
        if self._state == "text":
            return piece
        self._buffer += piece
        if self._state == "start":
            stripped = self._buffer.lstrip()
            if not stripped:
                return ""
            if "<think>".startswith(stripped[:7]) and len(stripped) < 7:
                return ""             # 還不確定是不是 <think>
            if not stripped.startswith("<think>"):
                self._state = "text"
                out, self._buffer = self._buffer, ""
                return out
            self._state = "thinking"
        if self._state == "thinking":
            end = self._buffer.find("</think>")
            if end < 0:
                return ""
            out = self._buffer[end + len("</think>"):].lstrip()
            self._buffer = ""
            self._state = "text"
            return out
        return ""

    def flush(self) -> str:
        """串流結束時剩下的文字（還在思考區塊內則丟棄）。"""
        if self._state == "thinking":
            return ""
        out, self._buffer = self._buffer, ""
        return out


def stream_chat(messages: list[dict]) -> "Iterator[str]":
    """以串流呼叫 chat completions，逐段回傳文字（已移除思考內容）。

    建立連線時的錯誤處理與重試同 chat()；串流中途斷線時丟出 LLMError，由呼叫端改走非串流的流程。
    """
    cfg = load_config()
    client = get_client()
    stream = call_with_retry(
        lambda: client.chat.completions.create(
            model=cfg.llm.model,
            messages=messages,
            temperature=cfg.llm.temperature,
            max_tokens=cfg.llm.max_tokens,
            extra_body=cfg.llm.extra_body or None,
            stream=True,
        )
    )
    think = ThinkFilter()
    try:
        for chunk in stream:
            if not chunk.choices:
                continue
            piece = chunk.choices[0].delta.content or ""
            out = think.feed(piece)
            if out:
                yield out
    except openai.OpenAIError as exc:
        raise LLMError(f"串流中斷：{exc}") from exc
    rest = think.flush()
    if rest:
        yield rest
