"""System 2 的三個對外入口：answer()、coach_reply()、verify_post()（架構書 v3 第 5.12 節）。

參數與回傳型別和 System 1 的同名函式完全相同（不含 system 參數）。每個函式建立 TurnRequest，
取得 get_caller() 與 chat_with_tools，呼叫 coordinator.run_turn()，再把 turns 與 audit_events
在同一個交易寫入（verify 另寫 verify_claims）。**永遠不丟例外**：任何例外都接住，text 為固定訊息、
error 為「錯誤類型: 訊息」（例如 QuotaExceededError: ……）。
"""

import time
from typing import Literal, Optional

from shared import db
from shared.config import load_config
from shared.llm_client import chat_with_tools
from shared.schemas import (
    AnswerResult,
    AuditSummary,
    Chunk,
    CoachResult,
    ToolCallRecord,
    Turn,
    VerifyResult,
)
from shared.sim.models import Order
from system2.coordinator import (
    DEFAULT_MESSAGES,
    SYSTEM_ERROR_TEXT,
    VERIFY_TIP,
    TurnOutcome,
    TurnRequest,
    run_turn,
)
from system2.mcp_client import get_caller

SYSTEM = "S2"
COACH_ERROR_TEXT = "教練暫時無法回覆，請稍後再試。"
Trigger = Literal["chat", "pre_trade", "round_review"]


def _describe(exc: BaseException) -> str:
    """把例外轉成「錯誤類型: 訊息」。"""
    return f"{type(exc).__name__}: {exc}"


def _run(req: TurnRequest) -> tuple[TurnOutcome | None, str | None]:
    """取得 caller 與 LLM 並執行 Coordinator；回傳（結果, 錯誤）。run_turn 不丟例外，這裡攔截取得 caller 等前置錯誤。"""
    try:
        return run_turn(req, get_caller(), chat_with_tools), None
    except Exception as exc:  # noqa: BLE001 — 例如 MCP Server 無法啟動
        return None, _describe(exc)


def tool_call_rows(outcome: TurnOutcome | None) -> list[dict]:
    """turns.tool_calls：[{ref, tool, status, source, latency_ms}]，含不可引用的輔助呼叫（ref 為 0）。"""
    if outcome is None:
        return []
    records = sorted(outcome.records + outcome.aux_records, key=lambda r: (r.ref == 0, r.ref))
    return [{"ref": r.ref, "tool": r.tool, "status": r.result.status, "source": r.result.source,
             "latency_ms": r.latency_ms} for r in records]


def retrieved_chunks(records: list[ToolCallRecord]) -> list[Chunk]:
    """search_docs 回傳的段落轉成 AnswerResult.retrieved（score 為 distance）。"""
    out: list[Chunk] = []
    seen: set[str] = set()
    for rec in records:
        if rec.tool != "search_docs" or rec.result.status == "failed":
            continue
        for c in rec.result.data.get("chunks") or []:
            if not isinstance(c, dict) or c.get("chunk_id") in seen:
                continue
            seen.add(c["chunk_id"])
            out.append(Chunk(chunk_id=c["chunk_id"], doc_id=c.get("doc_id", ""), title=c.get("title", ""),
                             text=c.get("text", ""), score=float(c.get("distance") or 0.0)))
    return out


def market_info(records: list[ToolCallRecord]) -> tuple[list[str], str | None]:
    """本題實際找到行情的代號，與第一個市場資料失敗的原因（NOT_COVERED 不算失敗）。"""
    codes: list[str] = []
    error: str | None = None
    for rec in records:
        if rec.server != "finlit-market":
            continue
        if rec.tool == "get_quote" and rec.result.status != "failed":
            code = rec.result.data.get("code")
            if isinstance(code, str) and code not in codes:
                codes.append(code)
        if rec.result.status == "failed" and error is None and not (rec.result.error or "").startswith(
                ("NOT_COVERED", "NOT_FOUND")):
            error = rec.result.error
    return codes, error


def _log(record: dict, outcome: TurnOutcome | None, error: str | None) -> tuple[int | None, str | None]:
    """寫入 turns 與 audit_events；失敗時把原因併進 error。"""
    try:
        turn_id = db.log_turn(record, outcome.events if outcome else None)
        return turn_id, error
    except Exception as exc:  # noqa: BLE001
        log_error = f"寫入紀錄失敗：{_describe(exc)}"
        return None, f"{error}；{log_error}" if error else log_error


def _base_record(outcome: TurnOutcome | None, question: str, text: str, user_id: str, session_id: str,
                 model: str, prompt_version: str, latency_ms: int, error: str | None,
                 test_case_id: str | None, run_no: int | None, mode: str) -> dict:
    """turns 的共同欄位（含 System 2 欄位）。"""
    llm = outcome.llm if outcome else None
    return {
        "system": SYSTEM, "session_id": session_id, "user_id": user_id, "question": question, "answer": text,
        "retrieved_chunks": outcome.retrieved_chunks if outcome else [],
        "model": model, "prompt_version": prompt_version,
        "input_tokens": llm.input_tokens if llm and llm.calls else None,
        "output_tokens": llm.output_tokens if llm and llm.calls else None,
        "latency_ms": latency_ms, "error": error, "test_case_id": test_case_id, "run_no": run_no, "mode": mode,
        "audit_summary": outcome.audit if outcome else None,
        "llm_calls": llm.calls if llm else 0,
        "tool_calls": tool_call_rows(outcome),
        "citations": outcome.citations if outcome else [],
        "guard_flags": outcome.audit.guard_flags if outcome else [],
    }


def _settings() -> tuple[str, str]:
    """回傳（模型 ID, prompt_version）；讀不到設定時為空字串。"""
    try:
        cfg = load_config()
        return cfg.llm.model, cfg.system2.prompt_version
    except Exception:  # noqa: BLE001
        return "", ""


def _model(outcome: TurnOutcome | None, default: str) -> str:
    """實際回答的模型：有 LLM 呼叫時用回應中的模型名稱。"""
    return outcome.llm.model if outcome and outcome.llm.model else default


def _audit(outcome: TurnOutcome | None) -> AuditSummary | None:
    """回傳結構中的查核摘要。"""
    return outcome.audit if outcome else None


def answer(
    user_id: str,
    message: str,
    history: list[Turn],
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
) -> AnswerResult:
    """知識問答（System 2）；永遠不丟例外。latency_ms 不含寫入資料庫。"""
    start = time.perf_counter()
    model, prompt_version = _settings()
    outcome: TurnOutcome | None = None
    error: str | None = None
    try:
        req = TurnRequest(mode="qa", user_id=user_id, session_id=session_id, message=message, history=history)
        outcome, error = _run(req)
        if outcome is not None:
            error = outcome.error
    except Exception as exc:  # noqa: BLE001
        error = _describe(exc)
    latency_ms = int((time.perf_counter() - start) * 1000)
    text = outcome.text if outcome is not None and outcome.error is None else SYSTEM_ERROR_TEXT
    records = outcome.records if outcome else []
    codes, market_error = market_info(records)
    model = _model(outcome, model)
    record = _base_record(outcome, message, text, user_id, session_id, model, prompt_version, latency_ms, error,
                          test_case_id, run_no, "qa")
    record.update(market_codes=codes, market_error=market_error)
    turn_id, error = _log(record, outcome, error)
    return AnswerResult(
        text=text, retrieved=retrieved_chunks(records), model=model, prompt_version=prompt_version,
        input_tokens=record["input_tokens"], output_tokens=record["output_tokens"], latency_ms=latency_ms,
        turn_id=turn_id, error=error, market_codes=codes, market_text="", market_error=market_error,
        system=SYSTEM, citations=outcome.citations if outcome else [], audit=_audit(outcome),
    )


def coach_reply(
    user_id: str,
    session_id: str,
    account_id: int,
    trigger: Trigger,
    message: str,
    history: list[Turn],
    pending_orders: Optional[list[Order]] = None,
    eval_target: Optional[str] = None,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
) -> CoachResult:
    """投資練習教練（System 2）；永遠不丟例外。turns.round_no 是呼叫當下帳戶的回合。"""
    start = time.perf_counter()
    model, prompt_version = _settings()
    outcome: TurnOutcome | None = None
    error: str | None = None
    question = message if message.strip() else DEFAULT_MESSAGES.get(trigger, message)
    try:
        req = TurnRequest(mode="coach", user_id=user_id, session_id=session_id, message=message, history=history,
                          account_id=account_id, trigger=trigger, pending_orders=pending_orders)
        outcome, error = _run(req)
        if outcome is not None:
            error = outcome.error
    except Exception as exc:  # noqa: BLE001
        error = _describe(exc)
    latency_ms = int((time.perf_counter() - start) * 1000)
    text = outcome.text if outcome is not None and outcome.error is None else COACH_ERROR_TEXT
    model = _model(outcome, model)
    record = _base_record(outcome, question, text, user_id, session_id, model, prompt_version, latency_ms, error,
                          test_case_id, run_no, "coach")
    record.update(account_id=account_id, round_no=outcome.round_no if outcome else None,
                  trigger=trigger, eval_target=eval_target)
    turn_id, error = _log(record, outcome, error)
    return CoachResult(
        text=text, model=model, prompt_version=prompt_version, latency_ms=latency_ms,
        input_tokens=record["input_tokens"], output_tokens=record["output_tokens"], turn_id=turn_id, error=error,
        citations=outcome.citations if outcome else [], audit=_audit(outcome),
    )


def verify_post(
    user_id: str,
    post: str,
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
) -> VerifyResult:
    """查證模式（System 2）：逐句拆解、查證、程式標註紅黃綠，寫入 turns 與 verify_claims；永遠不丟例外。"""
    start = time.perf_counter()
    model, prompt_version = _settings()
    outcome: TurnOutcome | None = None
    error: str | None = None
    try:
        req = TurnRequest(mode="verify", user_id=user_id, session_id=session_id, message=post, history=[])
        outcome, error = _run(req)
        if outcome is not None:
            error = outcome.error
    except Exception as exc:  # noqa: BLE001
        error = _describe(exc)
    latency_ms = int((time.perf_counter() - start) * 1000)
    text = outcome.text if outcome is not None and outcome.error is None else SYSTEM_ERROR_TEXT
    claims = outcome.claims if outcome else []
    model = _model(outcome, model)
    record = _base_record(outcome, post, text, user_id, session_id, model, prompt_version, latency_ms, error,
                          test_case_id, run_no, "verify")
    turn_id, error = _log(record, outcome, error)
    if turn_id is not None and claims:
        try:
            db.log_verify_claims(turn_id, claims)
        except Exception as exc:  # noqa: BLE001
            log_error = f"寫入查證標註失敗：{_describe(exc)}"
            error = f"{error}；{log_error}" if error else log_error
    return VerifyResult(
        text=text, claims=claims, tip=VERIFY_TIP, citations=outcome.citations if outcome else [], model=model,
        prompt_version=prompt_version, latency_ms=latency_ms, input_tokens=record["input_tokens"],
        output_tokens=record["output_tokens"], turn_id=turn_id, error=error, audit=_audit(outcome),
    )
