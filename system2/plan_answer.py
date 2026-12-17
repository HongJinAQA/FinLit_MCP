"""理財規劃練習室的對外入口：plan_reply()、plan_grade_reason()（docs/spec/architecture_plan.md 第 7.6、8.4 節）。

- 每則訊息先經速率限制（每個 profile）與斷路器（LLM 連續失敗時直接回覆模板，不呼叫 LLM）。
- TurnGate：同一個 profile 同時有兩輪時，較舊的一輪結果標成 superseded，畫面不顯示。
- turns 存遮蔽個資後的訊息；永遠不丟例外。
- 6 個輔助 Agent 的資料一律經 MCP 讀取（system2/helper_prepare.py）；讀不到時用範本或規則，不呼叫 LLM。
  這裡直接讀 shared/ 的只有程式自己的判斷、範本與寫入（docs/spec/architecture_client.md 第 2.1 節）。
"""

import threading
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel

from shared import db
from shared.config import load_config
from shared.llm_client import LLMFn, LLMUsage, chat_with_tools
from shared.numbers import extract_numbers
from shared.plan import service
from shared.plan.resilience import CircuitBreaker, RateLimiter, TTLCache, TurnGate
from shared.schemas import AuditSummary, Citation, HelperName, ToolCallRecord, Turn
from system2 import guardrails, helper_prepare, plan_prepare
from system2.answer import _base_record, _describe, _log
from system2.coordinator import TurnOutcome, TurnRequest, run_turn
from system2.mcp_client import ToolCaller, get_caller

PlanTrigger = Literal["chat", "step_opening", "step_feedback", "counterfactual"]
ERROR_TEXT = "教練暫時無法回覆，請稍後再試。"
RATE_LIMIT_TEXT = "訊息有點多，先休息一下，一分鐘後再問我。"
QUOTA_TEXT = "今日免費額度已用完，請於台灣時間早上 8 點後再試。"
_LLM_ERRORS = ("LLMError", "QuotaExceededError", "APIConnectionError", "Timeout")


class FormulaView(BaseModel):
    """「數字已查核」展開時顯示的一個計算式。"""

    name: str
    formula: str
    substituted: str | None = None
    value: float | None = None


class ToolUse(BaseModel):
    """這則回答用到的一個 MCP 工具（「查看依據」顯示用，不含參數與結果）。"""

    tool: str
    server: str
    status: Literal["ok", "failed", "snapshot"]


class PlanReply(BaseModel):
    """plan_reply() 的結果。"""

    text: str
    citations: list[Citation] = []
    audit: AuditSummary | None = None
    checked: int = 0                  # 查核通過的數字數
    numbers: int = 0                  # 回答中需要查核的數字數
    formulas: list[FormulaView] = []
    fallback: bool = False
    error: str | None = None
    latency_ms: int = 0
    turn_id: int | None = None
    superseded: bool = False          # 已有較新的一輪，畫面不必顯示
    pending_changes: list[dict] = []  # 本輪 AI 提出、等待使用者確認的變更
    tools: list[ToolUse] = []         # 用到的 MCP 工具（依呼叫順序，重複的只列一次）


class _Guards:
    """行程內共用的速率限制、斷路器與 TurnGate（依 config 建立）。"""

    def __init__(self) -> None:
        """讀取設定建立。"""
        try:
            plan = load_config().plan
            limit, threshold, cooldown = plan.rate_limit_per_min, plan.breaker_threshold, plan.breaker_cooldown_s
        except Exception:  # noqa: BLE001
            limit, threshold, cooldown = 10, 3, 30
        self.rate = RateLimiter(limit, 60)
        self.breaker = CircuitBreaker(threshold, cooldown)
        self.gate = TurnGate()


_guards: _Guards | None = None
_guards_lock = threading.Lock()


def guards() -> _Guards:
    """取得（必要時建立）共用的保護元件。"""
    global _guards
    with _guards_lock:
        if _guards is None:
            _guards = _Guards()
        return _guards


def reset_guards() -> None:
    """重設保護元件（測試或設定變更時使用）。"""
    global _guards
    with _guards_lock:
        _guards = None


def _prompt_version(profile_id: str, step: int) -> str:
    """這一輪教練用的提示詞版本：替客戶規劃的第 1–5 步用 client_prompts，其餘（含模擬財務人生）沿用原本的版本。"""
    from shared.plan.flow import LIFE_STEP

    try:
        plan = load_config().plan
        client = 1 <= step < LIFE_STEP and plan_prepare.is_client(profile_id)
        return plan.client_prompts.version if client else plan.prompt_version
    except Exception:  # noqa: BLE001
        return "plan-v2"


PromptKind = Literal["report", "alt", "tradeoff", "grader"]


def _prompt_text(kind: PromptKind, profile_id: str) -> str | None:
    """輔助 Agent 的提示詞：替客戶規劃時用 config 的 plan.client_prompts，自己的數字用 plan.*_prompt_file。

    讀不到時回傳 None（由 agent 用預設檔）。
    """
    try:
        from shared.config import PROJECT_ROOT

        plan = load_config().plan
        path = getattr(plan.client_prompts, kind) if plan_prepare.is_client(profile_id) \
            else getattr(plan, f"{kind}_prompt_file")
        return (PROJECT_ROOT / path).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None


def _model() -> str:
    """模型 ID（讀不到設定時為空字串）。"""
    try:
        return load_config().llm.model
    except Exception:  # noqa: BLE001
        return ""


def checked_numbers(text: str, audit: AuditSummary | None, events: list) -> tuple[int, int]:
    """回答中需要查核的數字數，以及通過查核的數字數（最後一版草稿 A3 的 ungrounded 不算通過）。"""
    mentions = [m for m in extract_numbers(text) if m.unit in ("money", "percent", "plain")
                and not (m.unit == "plain" and m.value <= 10 and float(m.value).is_integer())]
    total = len(mentions)
    if audit is None:
        return 0, total
    if audit.fallback:
        return total, total            # 模板回覆的數字直接來自工具結果
    a3 = [e for e in events if getattr(e, "step", None) == "audit" and getattr(e, "rule", None) == "A3"]
    ungrounded = len(a3[-1].detail.get("detail", {}).get("ungrounded", [])) if a3 else 0
    return max(0, total - ungrounded), total


def formulas_for(records: list[ToolCallRecord], citations: list[Citation]) -> list[FormulaView]:
    """回答引用到的工具結果中的計算式（沒有引用時用全部 plan 工具結果的計算式）。"""
    cited = {c.ref for c in citations}
    chosen = [r for r in records if r.ref in cited] or records
    views: list[FormulaView] = []
    for rec in chosen:
        if rec.result.status == "failed":
            continue
        for f in rec.result.data.get("formulas") or []:
            if isinstance(f, dict) and f.get("name"):
                views.append(FormulaView(**{k: f.get(k) for k in ("name", "formula", "substituted", "value")}))
    return views


def tools_for(records: list[ToolCallRecord]) -> list[ToolUse]:
    """答案卷與教練呼叫過的工具，依順序列出；工具、Server 與狀態都相同的只列一次。"""
    seen = dict.fromkeys((r.tool, r.server, r.result.status) for r in records)
    return [ToolUse(tool=tool, server=server, status=status) for tool, server, status in seen]


def _template_reply(profile_id: str) -> str:
    """不呼叫 LLM 的模板回覆（斷路器開啟時）：直接用 service 算出的摘要。"""
    try:
        summary = service.summary(service.require_profile(profile_id))
    except Exception:  # noqa: BLE001
        return ERROR_TEXT
    fake = ToolCallRecord.model_validate({
        "ref": 1, "caller": "coordinator", "server": "finlit-profile", "tool": "get_plan_summary", "args": {},
        "latency_ms": 0, "result": {"tool": "get_plan_summary", "status": "ok", "source": "plan:profile",
                                    "retrieved_at": "", "data_date": None, "data": summary.data, "error": None},
    })
    return plan_prepare.fallback_text([fake])


class Admission(BaseModel):
    """plan_reply 與串流共用的入場檢查結果：被擋下時 reply 有值。"""

    reply: PlanReply | None = None
    token: int = 0
    masked_question: str = ""


def admit(profile_id: str, message: str) -> Admission:
    """速率限制、TurnGate 與斷路器；被擋下時直接回傳不呼叫 LLM 的回覆。"""
    start = time.perf_counter()
    g = guards()
    masked_question, _ = guardrails.mask_pii(message)
    if not g.rate.allow(profile_id):
        return Admission(reply=PlanReply(text=RATE_LIMIT_TEXT, error="RATE_LIMITED", latency_ms=_ms(start)))
    token = g.gate.begin(profile_id)
    if not g.breaker.allow():
        text = _template_reply(profile_id)
        n = checked_numbers(text, None, [])[1]
        return Admission(reply=PlanReply(text=text, fallback=True, error="CIRCUIT_OPEN", latency_ms=_ms(start),
                                         checked=n, numbers=n), token=token)
    return Admission(token=token, masked_question=masked_question)


def finish(profile_id: str, session_id: str, trigger: str, outcome: TurnOutcome | None, error: str | None,
           start: float, token: int, masked_question: str, test_case_id: str | None = None,
           run_no: int | None = None, step: int = 0) -> PlanReply:
    """記錄斷路器、寫入 turns 與 audit_events，組成 PlanReply（plan_reply 與串流共用）；step 決定記下的提示詞版本。"""
    g = guards()
    if error and any(name in error for name in _LLM_ERRORS):
        g.breaker.failure()
    elif outcome is not None and outcome.llm.calls:
        g.breaker.success()
    latency_ms = _ms(start)
    if outcome is not None and outcome.error is None:
        text = outcome.text
    elif error and error.startswith("QuotaExceededError"):
        text = QUOTA_TEXT
    else:
        text = ERROR_TEXT
    question = (outcome.masked_message if outcome and outcome.masked_message else masked_question)         or plan_prepare.DEFAULT_MESSAGES.get(trigger, "")
    version = None
    if step == plan_prepare.LIFE_STEP:
        from system2 import life_prepare

        version = life_prepare.prompt_version(profile_id)
    record = _base_record(outcome, question, text, profile_id, session_id,
                          outcome.llm.model if outcome and outcome.llm.model else _model(),
                          version or _prompt_version(profile_id, step),
                          latency_ms, error, test_case_id, run_no, "plan")
    record["trigger"] = trigger
    turn_id, error = _log(record, outcome, error)
    audit = outcome.audit if outcome else None
    ok_count, total = checked_numbers(text, audit, outcome.events if outcome else [])
    try:
        pending = service.pending_changes(profile_id)
    except Exception:  # noqa: BLE001
        pending = []
    return PlanReply(
        text=text, citations=outcome.citations if outcome else [], audit=audit, checked=ok_count, numbers=total,
        formulas=formulas_for(outcome.records, outcome.citations) if outcome else [],
        fallback=bool(audit and audit.fallback), error=error, latency_ms=latency_ms, turn_id=turn_id,
        superseded=not g.gate.is_latest(profile_id, token), pending_changes=pending,
        tools=tools_for(outcome.records) if outcome else [],
    )


def plan_reply(profile_id: str, session_id: str, step: int, trigger: PlanTrigger, message: str,
               history: list[Turn], caller: ToolCaller | None = None, llm: LLMFn | None = None,
               counterfactual: dict | None = None, test_case_id: str | None = None,
               run_no: int | None = None) -> PlanReply:
    """理財規劃教練（不串流）；永遠不丟例外。caller、llm 省略時用正式的 MCP Client 與 Cloudflare。

    counterfactual 為平行人生的 {"day", "option_id"}（trigger 為 counterfactual 時預先呼叫工具）；
    test_case_id、run_no 寫進 turns（展示腳本與 Verification Log 用，docs/spec/architecture_daily.md 第 17.9 節）。
    """
    start = time.perf_counter()
    gate = admit(profile_id, message)
    if gate.reply is not None:
        return gate.reply
    outcome: TurnOutcome | None = None
    error: str | None = None
    try:
        req = TurnRequest(mode="plan", user_id=profile_id, session_id=session_id, message=message, history=history,
                          trigger=trigger, plan_step=step, counterfactual=counterfactual)
        outcome = run_turn(req, caller or get_caller(), llm or chat_with_tools)
        error = outcome.error
    except Exception as exc:  # noqa: BLE001 — 例如 MCP Server 無法啟動
        error = _describe(exc)
    return finish(profile_id, session_id, trigger, outcome, error, start, gate.token, gate.masked_question,
                  test_case_id, run_no, step)


def plan_grade_reason(profile_id: str, fields: dict, llm: LLMFn | None = None,
                      caller: ToolCaller | None = None) -> dict | None:
    """第 5 步的結構化理由評分（三欄，決策 D-87；替客戶規劃用評分員 v4）；LLM 無法使用、讀不到資料或輸出無法解析時回傳 None（畫面改用規則評分）。

    輸入只有衍生數值（不含金額）、遮蔽個資後的理由與程式的數字比對結果；numbers 由程式強制（決策 D-39）。
    """
    from shared.plan import flow
    from system2.agents import plan_grader

    g = guards()
    if not g.breaker.allow():
        return None
    try:
        profile = service.require_profile(profile_id)
        verified = flow.verify_number(str(fields.get("scenario_why") or ""), profile)
        fetched = helper_prepare.fetch(caller, "plan_grader", profile_id, 5)
        if fetched is None:
            return None
        summary = helper_prepare.grader_summary(fetched)
        masked = {k: guardrails.mask_pii(str(v))[0] for k, v in fields.items() if k in plan_grader.REASON_LABELS}
        if summary["chosen_scenario"]:
            masked["scenario"] = summary["chosen_scenario"]["name"]
        grade, _usage = plan_grader.grade_reason(summary, masked, verified, llm or chat_with_tools,
                                                 _prompt_text("grader", profile_id))
    except Exception as exc:  # noqa: BLE001
        if any(name in type(exc).__name__ for name in _LLM_ERRORS):
            g.breaker.failure()
        return None
    g.breaker.success()
    if grade is None:
        return None
    data = grade.model_dump()
    if plan_grader.feedback_has_advice(grade):
        data["feedback"] = flow.rule_grade_reason(fields, verified)["feedback"]
    return data


def life_review(profile_id: str, rerun: bool = False, llm: LLMFn | None = None,
                caller: ToolCaller | None = None) -> dict | None:
    """年終 AI 評等（內容見 _life_review）；永遠不丟例外，連模板都無法產生時回傳 None。"""
    try:
        return _life_review(profile_id, rerun, llm, caller)
    except Exception:  # noqa: BLE001 — 例如資料庫錯誤
        return None


def _life_review(profile_id: str, rerun: bool, llm: LLMFn | None, caller: ToolCaller | None) -> dict | None:
    """年終 AI 評等（docs/spec/architecture_life.md 第 14 節）：已有結果且不是重跑時直接回傳；
    重跑每輪最多 life.review_max_reruns 次。斷路器打開、讀不到資料或 LLM 出錯時用模板（source 為 template）。

    給 AI 的輸入經 MCP 讀取，只有燈號、行為與參考等第，不含原始金額；模板由程式直接依年終盤點產生。
    """
    from shared.life import review as life_review_mod
    from shared.life import service as life
    from shared.plan.flow import LIFE_STEP
    from system2.agents import life_reviewer

    if not life.finished(profile_id):
        return None
    existing = life.ai_review(profile_id)
    max_reruns = load_config().life.review_max_reruns
    if existing and not rerun:
        return existing
    runs = int(existing.get("runs", 1)) if existing else 0
    if existing and runs > max_reruns:
        return existing
    year_end = life.year_end(profile_id)
    terms, _ = life.load_market().blind_terms()
    prompt = None
    try:
        from shared.config import PROJECT_ROOT

        settings = load_config().life
        # 版本 2 的年終盤點是四個評分面向：客戶模式用 life_review_v3、self 用 life_review_self_v1；舊存檔用 v2
        if year_end.total_points is None:
            prompt_file = settings.review_prompt_file
        elif life.profile_of(profile_id).mode == "persona":
            prompt_file = settings.v2.review_prompt_file
        else:
            prompt_file = settings.v2.review_self_prompt_file
        prompt = (PROJECT_ROOT / prompt_file).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 — 讀不到設定時用預設提示詞
        prompt = None
    g = guards()
    result = None
    if not g.breaker.allow():
        failed = ["斷路器打開"]
    elif (fetched := helper_prepare.fetch(caller, "life_reviewer", profile_id, LIFE_STEP)) is None:
        failed = [helper_prepare.DATA_UNAVAILABLE]
    else:
        try:
            result, _usage = life_reviewer.review(fetched.of("get_life_review"), llm or chat_with_tools, terms, prompt)
            g.breaker.success()
        except Exception as exc:  # noqa: BLE001 — LLM 出錯時改用模板
            if any(name in type(exc).__name__ for name in _LLM_ERRORS):
                g.breaker.failure()
            failed = [type(exc).__name__]
    if result is None:
        inp = life_review_mod.review_input(year_end)
        profile = life.profile_of(profile_id)
        if year_end.total_points is not None and profile.mode == "persona":
            inp["client"] = profile.display_name      # 範本依有沒有 client 選客戶或 self 的句庫（D-205）
        result = life_reviewer.template(inp)
        result.failed_checks = failed
    data = result.model_dump() | {"runs": runs + 1, "reference_grade": year_end.reference_grade}
    life.save_ai_review(profile_id, data)
    return data


# ---------------------------------------------------------------- 季度會議摘要（docs/spec/architecture_client.md 第 13 節）


def plan_reason(profile_id: str) -> dict:
    """給會議摘要員的規劃書理由：reason_struct 的 goal、scenario_why、tradeoff 三欄，遮蔽個資與金額（D-74、D-156、D-183）。

    由 Coordinator 直接交給摘要員，不經 MCP 工具；沒有理由（舊規劃略過第 5 步）時為空物件。
    """
    from servers.plan_common import hide_amounts
    from shared.plan import flow

    stored = flow.load_state(profile_id)[1].reason_struct or {}
    fields = {k: str(stored.get(k) or "").strip() for k in ("goal", "scenario_why", "tradeoff")}
    if not any(fields.values()):
        return {}
    return {k: hide_amounts(guardrails.mask_pii(v)[0]) for k, v in fields.items()}


def meeting_brief(profile_id: str, quarter: int | None = None, llm: LLMFn | None = None,
                  caller: ToolCaller | None = None) -> dict | None:
    """季度會議摘要（內容見 _meeting_brief）；永遠不丟例外，失敗時回傳 None。"""
    try:
        return _meeting_brief(profile_id, quarter, llm, caller)
    except Exception:  # noqa: BLE001 — 例如資料庫錯誤
        return None


def _meeting_brief(profile_id: str, quarter: int | None, llm: LLMFn | None, caller: ToolCaller | None) -> dict | None:
    """第 13.2 節：只有版本 2 的每日模擬、而且有到期的會議時才有。quarter 省略時為待完成的會議；
    已存的摘要直接回傳，不重新產生（D-195）；已完成的會議只讀已存的摘要。

    斷路器打開、經 MCP 讀不到資料（工具失敗、逾時、憑證過期）或 LLM 出錯時用範本；範本也存，同一季不再呼叫 LLM。
    """
    from pathlib import PurePath

    from shared.config import PROJECT_ROOT
    from shared.life import daily_service as daily
    from shared.life import service as life
    from shared.plan.flow import LIFE_STEP
    from system2.agents import meeting_brief as agent

    if not daily.is_daily(profile_id) or life.engine_version(profile_id) < 2 or not daily.meeting_due(profile_id):
        return None
    pending = daily.today(profile_id).state.meeting
    n = quarter if quarter is not None else pending
    if n is None:
        return None
    stored = life.meeting_brief(profile_id, n)
    if stored is not None or n != pending:
        return stored
    start = time.perf_counter()
    client = life.profile_of(profile_id).is_client
    reason = plan_reason(profile_id)
    terms, _ = life.load_market().blind_terms()
    settings = load_config().life
    prompt_file = settings.meeting_brief_prompt_file if client else settings.meeting_brief_self_prompt_file
    usage, result, status = LLMUsage(), None, "failed"
    g = guards()
    if not g.breaker.allow():
        failed = ["斷路器打開"]
    elif (fetched := helper_prepare.fetch(caller, "meeting_brief", profile_id, LIFE_STEP)) is None \
            or fetched.of("get_quarter_review").get("quarter") != n:
        failed = [helper_prepare.DATA_UNAVAILABLE]
    else:
        status = "ok"
        try:
            prompt = (PROJECT_ROOT / prompt_file).read_text(encoding="utf-8")
            result, usage = agent.brief(fetched.of("get_quarter_review"), reason, llm or chat_with_tools, terms, prompt,
                                        client)
            g.breaker.success()
        except Exception as exc:  # noqa: BLE001 — LLM 出錯時改用範本
            if any(name in type(exc).__name__ for name in _LLM_ERRORS):
                g.breaker.failure()
            failed = [type(exc).__name__]
    if result is None:
        # 範本是程式自己的判斷，直接讀 shared/（不給 LLM），沒有 R 時的同一份數據
        result = agent.template(daily.quarter_view(profile_id, n, raw=False), reason, client)
        result.failed_checks = failed
    data = result.model_dump() | {
        "quarter": n, "elapsed_ms": _ms(start),
        "usage": {"prompt_tokens": usage.input_tokens, "completion_tokens": usage.output_tokens},
        "prompt_version": PurePath(prompt_file).stem.replace("_", "-"), "created_at": _now_iso(),
        "numbers": agent.count_numbers(result), "tool_status": status}
    life.save_meeting_brief(profile_id, n, data)
    return life.meeting_brief(profile_id, n) or data


def _now_iso() -> str:
    """現在時間（config 的時區，ISO 格式到秒）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(load_config().timezone)).isoformat(timespec="seconds")


def _ms(start: float) -> int:
    """從 start 到現在的毫秒數。"""
    return int((time.perf_counter() - start) * 1000)


# ---------------------------------------------------------------- 開場評語預先產生（第 8.1 節；plan.prefetch_opening）

_openings = TTLCache(maxsize=256, ttl_s=600)
_inflight: set[tuple] = set()
_inflight_lock = threading.Lock()


def _opening_key(profile_id: str, step: int) -> tuple | None:
    """開場評語的快取鍵：(profile_id, 檔案版本, 步驟)；檔案不存在時為 None。"""
    profile = service.load_profile(profile_id)
    return None if profile is None else (profile_id, profile.version, step)


def prefetch_opening(profile_id: str, step: int, caller: ToolCaller | None = None,
                     llm: LLMFn | None = None) -> threading.Thread | None:
    """在背景執行緒產生這一步的開場評語並放進快取；已有快取或正在產生時不重複。回傳執行緒（測試用）。"""
    key = _opening_key(profile_id, step)
    if key is None or _openings.get(key) is not None:
        return None
    with _inflight_lock:
        if key in _inflight:
            return None
        _inflight.add(key)

    def work() -> None:
        """產生並快取；失敗或回答有錯時不快取。"""
        try:
            reply = plan_reply(profile_id, f"prefetch-{step}", step, "step_opening", "", [], caller=caller, llm=llm)
            if reply.error is None:
                _openings.put(key, reply)
        finally:
            with _inflight_lock:
                _inflight.discard(key)

    thread = threading.Thread(target=work, name=f"plan-prefetch-{step}", daemon=True)
    thread.start()
    return thread


def cached_opening(profile_id: str, step: int) -> PlanReply | None:
    """取出已預先產生的開場評語（取出後移除，避免重複顯示）；沒有時為 None。"""
    key = _opening_key(profile_id, step)
    if key is None:
        return None
    reply = _openings.get(key)
    if reply is not None:
        _openings.put(key, None)
    return reply


# ---------------------------------------------------------------- 第 2 步：對話式蒐集（docs/spec/architecture_flow.md 第 7.3 節）

INTAKE_PROMPT_VERSION = "plan-intake-v1"
REJECTED_NOTE = "（有些數字我沒有在你的話裡找到，先沒有記下：{items}。可以再說一次，或直接在左邊的確認表填寫。）"


class IntakeReply(BaseModel):
    """資料蒐集員的一輪回覆；applied 為這輪整理進草稿的類別，rejected 為因數字對不上而沒記下的項目。"""

    text: str
    applied: list[str] = []
    rejected: list[str] = []
    source: Literal["llm", "template"] = "template"
    failed_checks: list[str] = []
    error: str | None = None
    latency_ms: int = 0


def _intake_prompt() -> str | None:
    """資料蒐集員的提示詞（config 的 plan.intake_prompt_file）；讀不到時用預設檔。"""
    try:
        from shared.config import PROJECT_ROOT

        return (PROJECT_ROOT / load_config().plan.intake_prompt_file).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None


def _intake_history_turns() -> int:
    """送給資料蒐集員的最近對話輪數。"""
    try:
        return load_config().plan.intake_history_turns
    except Exception:  # noqa: BLE001
        return 6


def plan_intake(profile_id: str, session_id: str, message: str, history: list[Turn],
                llm: LLMFn | None = None, caller: ToolCaller | None = None) -> IntakeReply:
    """第 2 步的資料蒐集員：抽取欄位（程式驗證數字）→ 合併進草稿 → 追問；永遠不丟例外。

    速率限制與斷路器沿用教練的；LLM 無法使用、讀不到資料或回覆沒有通過檢查時改用模板追問（決策 D-44）。
    已蒐集摘要與缺少項目經 MCP 讀取；使用者這一輪說的話直接傳給資料蒐集員。
    """
    from shared.plan import flow
    from shared.plan import intake as plan_intake_mod
    from system2.agents import intake as intake_agent

    start = time.perf_counter()
    g = guards()
    masked, _ = guardrails.mask_pii(message)
    if not g.rate.allow(profile_id):
        return IntakeReply(text=RATE_LIMIT_TEXT, error="RATE_LIMITED", latency_ms=_ms(start))
    error: str | None = None
    failed: list[str] = []
    applied: list[str] = []
    rejected: list[str] = []
    source: Literal["llm", "template"] = "template"
    reply_text = ""
    llm_calls = 0
    try:
        profile = service.require_profile(profile_id)
        _, state = flow.load_state(profile_id)
        draft = dict(state.intake_draft)
        keep = _intake_history_turns() * 2
        recent = history[-keep:] if keep > 0 else []
        user_texts = [masked] + [t.content for t in history if t.role == "user"]
        result = None
        if not g.breaker.allow():
            failed = ["斷路器打開"]
        elif (fetched := helper_prepare.fetch(caller, "intake", profile_id, 2)) is None:
            failed = [helper_prepare.DATA_UNAVAILABLE]
        else:
            known = fetched.of("validate_plan_profile")
            try:
                result, usage = intake_agent.run(
                    known["collected"], known["missing"], recent, masked, user_texts,
                    list(service.rules().priority_order), llm or chat_with_tools, _intake_prompt())
                llm_calls = usage.calls
                g.breaker.success()
            except Exception as exc:  # noqa: BLE001 — LLM 出錯時改用模板追問
                if any(name in type(exc).__name__ for name in _LLM_ERRORS):
                    g.breaker.failure()
                error = _describe(exc)
                failed = [type(exc).__name__]
        if result is not None:
            accepted, rejected = plan_intake_mod.verify_numbers(result.updates, user_texts)
            if accepted:
                draft = plan_intake_mod.merge(draft, accepted)
                flow.save_intake_draft(profile_id, draft)
                applied = list(dict.fromkeys(plan_intake_mod.SECTION_LABELS[k] for k in accepted))
            failed = result.problems
            if result.json_ok and not result.problems:
                reply_text, source = result.reply, "llm"
        if not reply_text:
            after = plan_intake_mod.effective(profile, draft)
            reply_text = plan_intake_mod.template_question(plan_intake_mod.missing_items(after), bool(draft))
        if rejected:
            reply_text += REJECTED_NOTE.format(items="、".join(rejected))
    except Exception as exc:  # noqa: BLE001 — 例如資料庫錯誤
        error = _describe(exc)
        reply_text = ERROR_TEXT
    if lexicon_fraud(masked) and "165" not in reply_text:
        reply_text = f"{reply_text}\n\n{guardrails.FRAUD_REFERRAL}"
    latency = _ms(start)
    record = _base_record(None, masked, reply_text, profile_id, session_id, _model(), INTAKE_PROMPT_VERSION, latency,
                          error, None, None, "plan")
    record.update({"trigger": "intake", "llm_calls": llm_calls})
    _, error = _log(record, None, error)
    return IntakeReply(text=reply_text, applied=applied, rejected=rejected, source=source, failed_checks=failed,
                       error=error, latency_ms=latency)


def lexicon_fraud(text: str) -> bool:
    """使用者的訊息是否有詐騙特徵（G-I4 的判斷）。"""
    from shared import lexicon

    return lexicon.fraud_triggered(lexicon.find_fraud(text))


# ---------------------------------------------------------------- 第 3 步：初步分析報告（docs/spec/architecture_flow.md 第 8.4、8.5 節）


def _report_max_reruns() -> int:
    """報告重新產生的次數上限（讀不到設定時為 3 次）。"""
    try:
        return load_config().plan.report_max_reruns
    except Exception:  # noqa: BLE001
        return 3


def plan_report(profile_id: str, rerun: bool = False, llm: LLMFn | None = None,
                caller: ToolCaller | None = None) -> dict | None:
    """第 3 步的初步分析報告：已有未過期的報告且不是重跑時直接回傳；重跑每個檔案版本最多 report_max_reruns 次。

    客戶模式不呼叫 LLM：用 exercises/plan/reports/ 的固定報告，沒有時用範本報告（決策 D-169）。

    AI 只寫白話說明，數字由程式算；不通過檢查、讀不到資料、斷路器打開或 LLM 出錯時用範本報告（source 為 template）。
    輸入經 MCP 讀取，依 raw_amounts 同意項目分層（決策 D-46）。永遠不丟例外；連範本都無法產生時回傳 None。
    """
    from shared.plan import flow
    from shared.plan import report as plan_report_mod
    from system2.agents import report_writer

    try:
        existing = flow.current_report(profile_id)
        if existing and (not rerun or int(existing.get("runs", 1)) > _report_max_reruns()):
            return existing
        profile = service.require_profile(profile_id)
        if profile.is_client:
            # 客戶模式不即時產生（決策 D-169）：用固定報告，沒有或不符合目前的指標時用範本
            return existing or flow.ensure_report(profile_id)
        rules = service.rules()
        data, failed = _guarded(caller, "report_writer", profile_id, 3, lambda fetched: report_writer.write(
            fetched.of("get_plan_summary"), llm or chat_with_tools, _prompt_text("report", profile_id)))
        if data is None:
            data = {**plan_report_mod.template_report(profile, rules), "failed_checks": failed}
        return flow.save_report(profile_id, data)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 第 4、5 步：AI 的方案與取捨草稿（docs/spec/architecture_daily.md 第 16.3、16.4 節）


def _guarded(caller: ToolCaller | None, agent: HelperName, profile_id: str, step: int,
             call: Callable[[helper_prepare.HelperData], tuple[Any, list[str], Any]]) -> tuple[Any, list[str]]:
    """經過斷路器，替輔助 Agent 讀好資料再呼叫 LLM；回傳（結果或 None, 失敗原因），不丟例外。

    讀不到資料時不呼叫 LLM（也不算 LLM 失敗）；LLM 出錯時記一次失敗。
    """
    g = guards()
    if not g.breaker.allow():
        return None, ["斷路器打開"]
    fetched = helper_prepare.fetch(caller, agent, profile_id, step)
    if fetched is None:
        return None, [helper_prepare.DATA_UNAVAILABLE]
    try:
        value, failed, _usage = call(fetched)
    except Exception as exc:  # noqa: BLE001
        if any(name in type(exc).__name__ for name in _LLM_ERRORS):
            g.breaker.failure()
        return None, [type(exc).__name__]
    g.breaker.success()
    return value, failed


def plan_alt_scenario(profile_id: str, llm: LLMFn | None = None, caller: ToolCaller | None = None) -> dict | None:
    """請方案設計員提出第二個方案並存進方案槽 2；AI 無法使用、讀不到資料或輸出不通過時用程式配的方案。

    回傳 state.alt_scenario；連程式都配不出有差異的方案時回傳 {"error": 訊息}。永遠不丟例外（其他錯誤回傳 None）。
    """
    from shared.plan import flow
    from system2.agents import alt_planner

    try:
        proposal, failed = _guarded(caller, "alt_planner", profile_id, 4, lambda fetched: alt_planner.propose(
            helper_prepare.alt_input(fetched), llm or chat_with_tools, _prompt_text("alt", profile_id)))
        return flow.save_alt_scenario(profile_id, proposal, failed)
    except flow.StepError as exc:
        return {"error": str(exc)}
    except Exception:  # noqa: BLE001
        return None


def plan_tradeoff_draft(profile_id: str, llm: LLMFn | None = None, caller: ToolCaller | None = None) -> dict | None:
    """送出理由之後，請取捨草擬員寫「AI 的對照」並存起來；AI 無法使用、讀不到資料或沒通過檢查時用程式的版本。

    還沒送出理由時不讀資料、不呼叫 LLM，直接回傳 None。永遠不丟例外。
    """
    from shared.plan import flow
    from system2.agents import tradeoff_writer

    try:
        if not flow.reason_submitted(flow.load_state(profile_id)[1]):
            return None
        text, failed = _guarded(caller, "tradeoff_writer", profile_id, 5, lambda fetched: tradeoff_writer.draft(
            fetched.of("get_plan_scenarios"), llm or chat_with_tools, _prompt_text("tradeoff", profile_id)))
        return flow.save_tradeoff_draft(profile_id, text, "llm", failed)
    except Exception:  # noqa: BLE001
        return None
