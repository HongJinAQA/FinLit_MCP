"""System 1 唯一的對外入口：檢索 → 市場資料 → 組提示詞 → 呼叫 LLM → 寫入紀錄。"""

import time
from typing import Optional

from shared.config import load_config
from shared.db import log_turn
from shared.llm_client import chat
from shared.schemas import AnswerResult, Chunk, LLMResult, MarketContext, Turn
from system1.market_context import build_market_context
from system1.prompt_builder import build_messages
from system1.retriever import retrieve

FALLBACK_TEXT = "系統暫時無法回答，請稍後再試。"


def _describe(exc: Exception) -> str:
    """把例外轉成「錯誤類型: 訊息」，例如 QuotaExceededError: ……。"""
    return f"{type(exc).__name__}: {exc}"


def answer(
    user_id: str,
    message: str,
    history: list[Turn],
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
) -> AnswerResult:
    """回答一則問題並寫入 turns；永遠不丟例外，失敗時 text 為固定訊息、error 記錄原因。

    市場資料抓取失敗不影響回答，原因只記在 market_error。
    config 的 baseline.variant 為 s1plus 時，turns.system 存 "S1+"。
    latency_ms 是檢索、市場資料與 LLM 呼叫的總耗時，不含寫入資料庫。
    """
    start = time.perf_counter()
    system = "S1"
    model = ""
    prompt_version = ""
    retrieved: list[Chunk] = []
    market = MarketContext(text="", codes=[], error=None)
    llm_result: LLMResult | None = None
    error: str | None = None

    try:
        cfg = load_config()
        # 強化基準 S1+ 只差在名稱轉代號（market_context 內處理），紀錄中以 system 區分
        system = "S1+" if cfg.baseline.variant == "s1plus" else "S1"
        model = cfg.llm.model
        prompt_version = cfg.system1.prompt_version
        retrieved = retrieve(message, cfg.retrieval.top_k)
        market = build_market_context(message)
        llm_result = chat(build_messages(message, history, retrieved, market.text))
    except Exception as exc:
        error = _describe(exc)

    latency_ms = int((time.perf_counter() - start) * 1000)
    if llm_result is not None:
        model = llm_result.model
    text = llm_result.text if llm_result is not None else FALLBACK_TEXT

    turn_id: int | None = None
    try:
        turn_id = log_turn(
            {
                "system": system,
                "session_id": session_id,
                "user_id": user_id,
                "question": message,
                "answer": text,
                "retrieved_chunks": [chunk.chunk_id for chunk in retrieved],
                "model": model,
                "prompt_version": prompt_version,
                "input_tokens": llm_result.input_tokens if llm_result else None,
                "output_tokens": llm_result.output_tokens if llm_result else None,
                "latency_ms": latency_ms,
                "error": error,
                "test_case_id": test_case_id,
                "run_no": run_no,
                "market_codes": market.codes,
                "market_error": market.error,
            }
        )
    except Exception as exc:
        log_error = f"寫入紀錄失敗：{_describe(exc)}"
        error = f"{error}；{log_error}" if error else log_error

    return AnswerResult(
        text=text,
        retrieved=retrieved,
        model=model,
        prompt_version=prompt_version,
        input_tokens=llm_result.input_tokens if llm_result else None,
        output_tokens=llm_result.output_tokens if llm_result else None,
        latency_ms=latency_ms,
        turn_id=turn_id,
        error=error,
        market_codes=market.codes,
        market_text=market.text,
        market_error=market.error,
    )
