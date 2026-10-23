"""Cloudflare Workers AI 連線：錯誤分類、重試，以及移除思考內容。"""

import re
import time
from collections.abc import Callable
from functools import lru_cache
from typing import TypeVar

import openai
from openai import OpenAI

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
