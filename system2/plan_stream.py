"""理財規劃教練的逐句查核串流（docs/spec/architecture_plan.md 第 8.3 節）。

- 適用：config 的 plan.stream 為 true，且訊息不需要 Agent 工具（沒有數字，也沒有「如果、假如、改成、試算」等字樣）；
  其他情況走一般的 plan_reply（可以呼叫工具）。
- 流程：INPUT_GUARD → PREPARE（並行預先呼叫）→ 串流草稿 → 每完成一句，就對「到目前為止的全文」執行
  A1、A2、A3、A6、A10，通過才輸出這一句 → 有一句不通過時停止串流，輸出狀態「正在修正數字…」，
  改走一般的重寫流程（最多 plan.max_retries 次），最後以通過查核的全文取代畫面上的內容。
- 串流結束後執行完整的 Audit（加上 A5）、OUTPUT_GUARD 與 FINALIZE；最後一個事件帶完整的 PlanReply。
- LLM 串流出錯時，改用非串流的草稿；永遠不丟例外。
"""

import re
import time
from collections.abc import Iterator
from typing import Literal

from pydantic import BaseModel

from shared.config import load_config
from shared.llm_client import LLMFn, StreamFn, chat_with_tools, stream_chat
from shared.schemas import AuditSummary, Turn
from system2 import guardrails, plan_prepare
from system2.agents import tutor
from system2.audit import AuditInput, AuditReport, fallback_reason, run_audit
from system2.citations import codes_and_names, finalize_detailed
from system2.context import ContextBudgetError
from system2.coordinator import (
    TurnOutcome,
    TurnRequest,
    TurnSettings,
    _audit,
    _guard_events,
    _messages,
    _ms,
    _Run,
    _search_chunk_ids,
    prepare_plan,
)
from system2.mcp_client import ToolCaller, get_caller
from system2.plan_answer import PlanReply, PlanTrigger, admit, finish, plan_reply

SENTENCE_END = re.compile(r"[。！？!?；;\n]")
SENTENCE_RULES = ["A1", "A2", "A3", "A6", "A10"]
TOOL_HINTS = ("如果", "假如", "要是", "改成", "試算", "算算", "算一下", "幫我算")
STATUS_FIXING = "正在修正數字…"
EMPTY_FEEDBACK = "EMPTY：沒有產生回答"


class PlanStreamEvent(BaseModel):
    """串流事件：sentence 為通過查核的一句；status 為狀態訊息；done 帶最後的 PlanReply（畫面以它取代串流內容）。"""

    type: Literal["sentence", "status", "done"]
    text: str = ""
    reply: PlanReply | None = None


def needs_tools(message: str) -> bool:
    """訊息是否可能需要 Agent 工具（有數字或試算字樣）；需要時不串流。"""
    return bool(re.search(r"[0-9０-９]", message)) or any(h in message for h in TOOL_HINTS)


def _stream_enabled() -> bool:
    """config 的 plan.stream。"""
    try:
        return load_config().plan.stream
    except Exception:  # noqa: BLE001
        return False


def plan_reply_stream(profile_id: str, session_id: str, step: int, trigger: PlanTrigger, message: str,
                      history: list[Turn], caller: ToolCaller | None = None, llm: LLMFn | None = None,
                      stream: StreamFn | None = None) -> Iterator[PlanStreamEvent]:
    """逐句查核的教練回覆；最後一個事件一定是 done。"""
    if not _stream_enabled() or needs_tools(message):
        yield PlanStreamEvent(type="done", reply=plan_reply(profile_id, session_id, step, trigger, message, history,
                                                            caller=caller, llm=llm))
        return
    start = time.perf_counter()
    gate = admit(profile_id, message)
    if gate.reply is not None:
        yield PlanStreamEvent(type="done", reply=gate.reply)
        return
    outcome: TurnOutcome | None = None
    error: str | None = None
    try:
        req = TurnRequest(mode="plan", user_id=profile_id, session_id=session_id, message=message, history=history,
                          trigger=trigger, plan_step=step)
        run = _Run(req, caller or get_caller(), llm or chat_with_tools, TurnSettings.from_config())
        outcome = yield from _stream_turn(run, message, stream or stream_chat)
        error = outcome.error
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    yield PlanStreamEvent(type="done", reply=finish(profile_id, session_id, trigger, outcome, error, start,
                                                    gate.token, gate.masked_question, step=step))


def _mask(sentence: str, sheet) -> str:
    """串流中的一句先遮盲測詞再送到畫面（第 7 步；最後的 OUTPUT_GUARD 會再完整檢查一次）。"""
    if not sheet.blind_terms:
        return sentence
    return guardrails.mask_blind_terms(sentence, sheet.blind_terms, sheet.blind_replacements)[0]


def _sentence_audit(run: _Run, hidden: list[list[str]], records: list, flags, message: str, text: str) -> AuditReport:
    """串流中逐句查核用的規則（不寫步驟紀錄，最後的完整查核才寫）。"""
    settings = run.settings
    inp = AuditInput(mode="plan", trigger=run.req.trigger, draft=text, user_message=message, history=run.req.history,
                     records=records, flags=flags, params=settings.audit, hidden_order=hidden)
    return run_audit(inp, enabled=[r for r in SENTENCE_RULES if r in settings.plan_audit_rules])


def _stream_turn(run: _Run, message: str, stream: StreamFn) -> Iterator[PlanStreamEvent]:
    """串流版的 plan 狀態機；以 return 回傳 TurnOutcome（給 yield from）。"""
    req = run.req
    settings = run.settings
    if not message.strip():
        message = plan_prepare.DEFAULT_MESSAGES.get(req.trigger or "", message)

    # INPUT_GUARD（先遮個資）
    t0 = time.perf_counter()
    message, pii = guardrails.mask_pii(message)
    run.masked_message = message
    run.event("input_guard", rule="G-I5", passed=not pii, detail={"kinds": pii}, latency_ms=_ms(t0))
    flags, guard_events = guardrails.check_input(message, req.history, None, settings.guard)
    _guard_events(run, guard_events)
    run.flags_list = flags.as_list()
    if flags.off_topic:
        run.event("off_topic", passed=True, detail={"text": guardrails.OFF_TOPIC_REPLY})
        run.event("finalize", passed=True, detail={"citations": [], "removed_refs": [], "removed_sources": []})
        yield PlanStreamEvent(type="sentence", text=guardrails.OFF_TOPIC_REPLY)
        return TurnOutcome(text=guardrails.OFF_TOPIC_REPLY, masked_message=message, events=run.events, llm=run.usage,
                           audit=AuditSummary(passed=True, failed_rules=[], retries=0, fallback=False,
                                              llm_calls=0, guard_flags=flags.as_list()))

    # PREPARE（並行預先呼叫）
    t0 = time.perf_counter()
    sheet = prepare_plan(run, req, message)
    flags.blind_terms = sheet.blind_terms           # 第 7 步（盲測）才有
    flags.allow_restated = sheet.allow_restated
    records = list(sheet.records)
    run.records_snapshot = records
    run.event("prepare", passed=True, latency_ms=_ms(t0),
              detail={"refs": [{"ref": r.ref, "tool": r.tool, "status": r.result.status} for r in records],
                      "stream": True})

    text, failed_rules, retries, fallback, reason = "", [], 0, False, ""
    try:
        base = _messages(run, sheet, flags, message)
    except ContextBudgetError:
        base, fallback, reason = None, True, "資料量超過上限"
        run.event("fallback", passed=False, detail={"reason": reason})

    if base is not None:
        # DRAFT（串流）：每完成一句就查核，通過才輸出
        emitted, buffer, candidate, report = "", "", "", None
        stream_error: str | None = None
        t0 = time.perf_counter()
        run.usage.calls += 1
        try:
            for piece in stream(base):
                buffer += piece
                while (m := SENTENCE_END.search(buffer)) is not None:
                    sentence, buffer = buffer[:m.end()], buffer[m.end():]
                    check = _sentence_audit(run, sheet.hidden_order, records, flags, message, emitted + sentence)
                    if not check.passed:
                        candidate, report = emitted + sentence, check
                        break
                    emitted += sentence
                    if sentence.strip():
                        yield PlanStreamEvent(type="sentence", text=_mask(sentence, sheet))
                if report is not None:
                    break
            if report is None and buffer.strip():
                check = _sentence_audit(run, sheet.hidden_order, records, flags, message, emitted + buffer)
                if check.passed:
                    emitted += buffer
                    yield PlanStreamEvent(type="sentence", text=_mask(buffer, sheet))
                else:
                    candidate, report = emitted + buffer, check
        except Exception as exc:  # noqa: BLE001 — 串流出錯時改用非串流的草稿
            stream_error = f"{type(exc).__name__}: {exc}"
        draft_text = candidate or emitted
        run.event("draft", attempt=0, passed=bool(draft_text.strip()), latency_ms=_ms(t0),
                  detail={"text": draft_text, "stream": True, "cut": report is not None, "error": stream_error})

        agent_bound = {"user_id": req.user_id, "caller": "agent", "cap": run.cap}
        prior: tutor.DraftState | None = None
        if stream_error is None:
            # 完整查核（含 A5）；逐句查核已經失敗時，也寫一次完整查核的紀錄
            report = _audit(run, sheet, flags, message, draft_text, records, 0) if draft_text.strip() else None
            prior = tutor.DraftState(messages=base, text=draft_text) if draft_text.strip() else None
        if report is not None and report.passed:
            text = draft_text
        else:
            failed_rules = report.failed_rules if report is not None else ["EMPTY"]
            yield PlanStreamEvent(type="status", text=STATUS_FIXING)
            agent_records: list = []
            attempt = 0
            while True:
                if attempt >= settings.plan_max_retries + (1 if prior is None else 0) or run.calls_left <= 0:
                    fallback, reason = True, fallback_reason(failed_rules) if failed_rules else "LLM 呼叫次數已達上限"
                    break
                attempt += 1
                feedback = (report.feedback() or [EMPTY_FEEDBACK]) if report is not None and prior is not None else None
                t0 = time.perf_counter()
                state = tutor.draft(base, "plan", run.caller, run._llm, agent_bound,
                                    next_ref=run.next_ref + len(agent_records), feedback=feedback, prior=prior,
                                    max_tool_rounds=settings.max_tool_rounds, calls_left=run.calls_left,
                                    allowed_tools=sheet.allowed_tools)
                run.usage.merge(state.usage)
                for rec in state.new_records:
                    run.tool_event(rec, attempt=attempt)
                agent_records = list(state.records)
                run.event("draft", attempt=attempt, passed=bool(state.text.strip()), latency_ms=_ms(t0),
                          detail={"text": state.text, "feedback": feedback or []})
                retries += 1
                prior = state
                if not state.text.strip():
                    report, failed_rules = None, ["EMPTY"]
                    continue
                report = _audit(run, sheet, flags, message, state.text, records + agent_records, attempt)
                failed_rules = report.failed_rules
                if report.passed:
                    text = state.text
                    break
            records = records + agent_records
            if fallback:
                run.event("fallback", passed=False, detail={"reason": reason, "failed_rules": failed_rules})

    if fallback:
        text = plan_prepare.fallback_text(records)
        if flags.fraud_context:
            text = f"{text}\n\n{guardrails.FRAUD_REFERRAL}"

    # OUTPUT_GUARD 與 FINALIZE
    names = codes_and_names(records)[1]
    text, out_events = guardrails.check_output(text, flags, "plan", False, names, sheet.blind_replacements)
    _guard_events(run, out_events)
    t0 = time.perf_counter()
    final = finalize_detailed(text, records)
    run.event("finalize", passed=not final.removed_refs and not final.removed_sources, latency_ms=_ms(t0),
              detail={"citations": [c.model_dump(mode="json") for c in final.citations],
                      "removed_refs": final.removed_refs, "removed_sources": final.removed_sources})
    return TurnOutcome(
        text=final.text, citations=final.citations, masked_message=message,
        audit=AuditSummary(passed=not fallback, failed_rules=[] if not fallback and text else failed_rules,
                           retries=retries, fallback=fallback, llm_calls=run.usage.calls, guard_flags=flags.as_list()),
        records=records, aux_records=sheet.aux_records, events=run.events, llm=run.usage,
        retrieved_chunks=_search_chunk_ids(records),
    )
