"""System 2 的 Coordinator：手寫狀態機（架構書 v3 第 5.5 節）。

INPUT_GUARD → (OFF_TOPIC_REPLY | PREPARE) → DRAFT ⇄ AUDIT → (FALLBACK) → OUTPUT_GUARD → FINALIZE

- 每一步都寫一筆 AuditEventRecord（暫存在 TurnOutcome.events，turns 寫入後在同一個交易寫入）。
- LLM 呼叫預算：max_llm_calls；草稿重寫 max_retries 次；
  Agent 工具輪數 max_tool_rounds。A9 每則回答最多 1 次，只判斷第一版通過 A1–A8 的草稿。
- run_turn() 不丟例外：LLM 錯誤（例如 QuotaExceededError）或其他例外記在 TurnOutcome.error，
  text 為固定的系統錯誤訊息，已產生的步驟紀錄保留。
"""

import re
import time
from typing import Callable, Literal

from pydantic import BaseModel

from servers.plan_common import CLIENT_PROFILE_REFUSED
from shared.config import PROJECT_ROOT
from shared.db import AuditEventRecord
from shared.llm_client import LLMError, LLMFn, LLMUsage, QuotaExceededError
from shared.schemas import AuditSummary, Citation, ToolCallRecord, Turn
from shared.plan import capability, flow
from shared.sim.models import Order
from system2 import calc_intent, fallback as fb, guardrails, plan_prepare
from system2.agents import judge, tutor
from system2.audit import AuditInput, AuditParams, AuditReport, fallback_reason, run_audit
from system2.citations import citable_refs, codes_and_names, failed_market_refs, finalize_detailed, record_kind
from system2.context import ContextBudgetError, ContextParams, build_messages
from system2.guardrails import GuardFlags, GuardParams, config_section
from system2.mcp_client import ToolCaller, call_record

Mode = Literal["qa", "coach", "plan"]
Trigger = Literal["chat", "pre_trade", "round_review", "step_opening", "step_feedback", "counterfactual"]

SYSTEM_ERROR_TEXT = "系統暫時無法回答，請稍後再試。"
BUDGET_REASON = "資料量超過上限"
EMPTY_REASON = "沒有產生回答"
DEFAULT_MESSAGES = {"pre_trade": "（試算）", "round_review": "（回合回顧）"}
TRIGGER_NOTES = {
    "pre_trade": "觸發方式：pre_trade。學生剛按下「試算」，下單內容與試算結果見 preview_trade 的工具結果；"
                 "請先請學生說出他對這筆交易成本的估計，不要直接說出手續費與證交稅的金額。",
    "round_review": "觸發方式：round_review。本回合剛結束，請依工具結果帶學生回顧。",
}

# qa 的 PREPARE：代號（4–6 位數字，可帶一個英文字母；排除年份與金額）與央行利率關鍵字
_CODE = re.compile(r"(?<![0-9A-Za-z,.])\d{4,6}[A-Z]?(?![0-9A-Za-z,.])(?!\s*(?:年|元|塊|萬|億|月|%|％|個))")
RATE_KEYWORDS = ("重貼現", "擔保放款", "短期融通", "央行利率", "政策利率", "央行")

# 知識問答與投資練習讀取規劃的財務摘要（docs/spec/architecture_profile.md 第 3.4 節）
NO_SUMMARY_NOTE = ("財務摘要：本輪沒有使用者的財務摘要（尚未在「理財規劃練習」完成「蒐集資料」，或未開啟連接）。"
                   "如果問題與投資或下單有關，請照規則中「沒有財務摘要時」的做法處理。")
SUMMARY_NOTE = ("財務摘要：get_plan_summary 的工具結果是這位使用者在「理財規劃練習」整理的財務狀況，只有衍生數值與比例。"
                "invest_check 是「這筆錢」（來源見 amount_source）相對於他的資產與預備金的比較。"
                "invest_check.high_interest_first 為 true 時，回答必須提到使用者有高利負債。"
                "回答只陳述事實、不下指令：不要用指令式的建議（例如「建議先…再…」），也不要給「高風險配置」這類評斷；"
                "回答中不得出現「建議先」「應該先」「最好先」「高風險」這些字。"
                "改成依序寫四句：①照財務摘要說出事實並標 [n]（「這筆錢占流動資產的 X% [n]，投入後預備金剩 X 個月 [n]」）；"
                "②high_interest_first 為 true 時一定要寫「你有 N 筆高利負債 [n]」，N 照抄 high_interest_count；"
                "③引用知識庫中緊急預備金的常見參考範圍並標 [n]（「知識庫的常見參考範圍是 X 至 Y 個月的生活費 [n]」）；"
                "④最後用一個問題請使用者自己判斷（例如「對照這個範圍，你覺得這筆錢現在投入適合你嗎？」）。")
# finlit-profile 拒絕讀取範例客戶的檔案時（docs/design/role_separation_plan.md 第 3.8 節）：取代 NO_SUMMARY_NOTE
CLIENT_PROFILE_NOTE = ("財務摘要：連接的是範例客戶（小陳、阿美、小雅或志明）的規劃檔案，get_plan_summary 拒絕讀取："
                       "知識問答與投資練習只對照使用者自己的財務狀況，客戶的數字不是使用者的錢。本輪沒有財務摘要。"
                       "如果問題與投資或下單有關，請說明目前連接的是範例客戶的檔案，"
                       "並請使用者先到「理財規劃練習」選「用自己的數字」完成「蒐集資料」，之後回答才能對照他的預備金與負債。")
EMERGENCY_QUERY = "緊急預備金的建議金額 幾個月生活費"   # 財務摘要已連接時固定查一次，讓回答能引用參考範圍
ASK_AMOUNT_NOTE = ("財務摘要沒有 invest_check：訊息中沒有、或有不只一個打算投入的金額。"
                   "如果問題與投資或下單有關，請只對照預備金月數與高利負債，並請使用者說明打算投入多少錢。")
INVEST_AMOUNT_MAX = 100_000_000


# ---------------------------------------------------------------- 資料結構


class TurnRequest(BaseModel):
    """一則要回答的訊息。"""

    mode: Mode
    user_id: str
    session_id: str
    message: str
    history: list[Turn] = []
    account_id: int | None = None
    trigger: Trigger | None = None
    pending_orders: list[Order] | None = None
    plan_step: int | None = None           # plan 模式：使用者目前在第幾步（user_id 即 profile_id）
    counterfactual: dict | None = None     # trigger 為 counterfactual 時的 {"day", "option_id"}（平行人生，D-104）
    plan_pid: str | None = None            # qa、coach：連接的規劃檔案（docs/spec/architecture_profile.md 第 2 節）


class AnswerSheet(BaseModel):
    """Coordinator 在生成前備好的答案卷。

    與架構書的差異：另外保存 profile（get_profile 的結果，不可引用、不放進 records）、
    aux_records（不放進資料區的輔助呼叫，例如 get_profile、沒有結果的 resolve_name）、
    user_post（coach 的 fraud_message 事件文字）與盲測替換表。
    """

    records: list[ToolCallRecord] = []
    protected: dict[str, float] = {}       # A8 保護的數值，例如 {"fee_total": 71}
    user_claims: list[str] = []            # 使用者提供、需要比對的說法（A7）
    claim_checks: list[ToolCallRecord] = []
    profile: dict = {}
    aux_records: list[ToolCallRecord] = []
    user_post: str | None = None
    blind_terms: list[str] = []
    blind_replacements: dict[str, str] = {}
    notes: list[str] = []                  # 額外的系統區說明（觸發方式）
    round_no: int | None = None            # coach：呼叫當下帳戶的回合
    allowed_tools: list[str] | None = None  # plan：依步驟開放給 LLM 的工具（None 為依 mode 的預設）
    hidden_order: list[list[str]] = []     # plan：A10 的建議順序關鍵字
    allow_restated: bool = False           # plan：重述規劃師的建議不算越權（客戶模式的模擬財務人生）


class TurnOutcome(BaseModel):
    """run_turn() 的結果。"""

    text: str
    citations: list[Citation] = []
    audit: AuditSummary
    records: list[ToolCallRecord] = []     # 答案卷 + Agent 工具呼叫（可引用的編號空間）
    aux_records: list[ToolCallRecord] = []
    events: list[AuditEventRecord] = []
    llm: LLMUsage = LLMUsage()
    error: str | None = None               # 「錯誤類型: 訊息」；None 代表成功
    retrieved_chunks: list[str] = []       # 本輪所有 search_docs 回傳的 chunk_id
    round_no: int | None = None
    masked_message: str | None = None      # plan：遮蔽個資後的使用者訊息（寫入 turns 時用它取代原文）


class TurnSettings(BaseModel):
    """Coordinator 的參數；預設值等於 config.yaml（from_config 讀取）。"""

    max_tool_rounds: int = 1
    max_retries: int = 2
    max_llm_calls: int = 5
    top_k: int = 3
    max_codes: int = 3
    tutor_prompt_file: str = "system2/prompts/tutor_v3.md"
    coach_prompt_file: str = "system2/prompts/coach_v3.md"
    judge_prompt_file: str = "system2/prompts/judge_a9_v1.md"
    plan_prompt_file: str = "system2/prompts/plan_coach_v2.md"
    plan_client_prompt_file: str = "system2/prompts/plan_coach_v3.md"   # plan 模式第 1–5 步，替客戶規劃時
    life_prompt_file: str = "system2/prompts/life_coach_v2.md"   # plan 模式的模擬財務人生（flow.LIFE_STEP）
    life_client_prompt_file: str = "system2/prompts/life_coach_v4.md"   # 同上，客戶的模擬（life_prepare.coach_prompt）
    life_self_prompt_file: str = "system2/prompts/life_coach_self_v1.md"   # 版本 2 的 self 模式（D-214）
    plan_audit_rules: list[str] = ["A1", "A2", "A3", "A5", "A6", "A10"]
    plan_max_llm_calls: int = 4
    plan_max_retries: int = 2
    plan_tool_timeout_s: float = 2.0
    plan_search_timeout_s: float = 3.0
    plan_cap_ttl_s: int = 60
    audit: AuditParams = AuditParams()
    guard: GuardParams = GuardParams()
    context: ContextParams = ContextParams()

    @classmethod
    def from_config(cls) -> "TurnSettings":
        """從 config.yaml 讀取 system2、retrieval、market、audit、guardrails、context 區段。"""
        s2 = config_section("system2")
        values = {k: s2[k] for k in ("max_tool_rounds", "max_retries", "max_llm_calls", "tutor_prompt_file",
                                     "coach_prompt_file", "judge_prompt_file") if k in s2}
        retrieval = config_section("retrieval")
        market = config_section("market")
        if "top_k" in retrieval:
            values["top_k"] = retrieval["top_k"]
        if "max_codes" in market:
            values["max_codes"] = market["max_codes"]
        plan = config_section("plan")
        for key, field in (("coach_prompt_file", "plan_prompt_file"), ("audit_rules", "plan_audit_rules"),
                           ("max_llm_calls", "plan_max_llm_calls"), ("max_retries", "plan_max_retries"),
                           ("tool_timeout_s", "plan_tool_timeout_s"), ("search_timeout_s", "plan_search_timeout_s"),
                           ("cap_ttl_s", "plan_cap_ttl_s")):
            if key in plan:
                values[field] = plan[key]
        if "coach" in (plan.get("client_prompts") or {}):
            values["plan_client_prompt_file"] = plan["client_prompts"]["coach"]
        life = config_section("life")
        if "coach_prompt_file" in life:
            values["life_prompt_file"] = life["coach_prompt_file"]
        if "client_coach_prompt_file" in life:
            values["life_client_prompt_file"] = life["client_coach_prompt_file"]
        if "self_coach_prompt_file" in life:
            values["life_self_prompt_file"] = life["self_coach_prompt_file"]
        return cls(**values, audit=AuditParams.from_config(), guard=GuardParams.from_config(),
                   context=ContextParams.from_config())


def load_prompt(path: str) -> str:
    """讀取提示詞檔（相對於專案根目錄）。"""
    return (PROJECT_ROOT / path).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 執行期狀態


class _Run:
    """一則回答的執行期狀態：步驟紀錄、LLM 預算、工具編號。"""

    def __init__(self, req: TurnRequest, caller: ToolCaller, llm: LLMFn, settings: TurnSettings) -> None:
        """記下請求與參數。"""
        self.req = req
        self.caller = caller
        self.settings = settings
        self.usage = LLMUsage()
        self.events: list[AuditEventRecord] = []
        self.limit = settings.plan_max_llm_calls if req.mode == "plan" else settings.max_llm_calls
        self._llm = llm
        self.cap: str | None = None            # plan：本輪的能力憑證（不寫入任何紀錄）
        self.next_ref = 1
        self.a9_used = False
        # 發生例外時仍要回傳的部分結果
        self.flags_list: list[str] = []
        self.records_snapshot: list[ToolCallRecord] = []
        self.aux_snapshot: list[ToolCallRecord] = []
        self.round_no: int | None = None
        self.masked_message: str | None = None  # plan：遮蔽個資後的訊息（寫入 turns 用）

    @property
    def calls_left(self) -> int:
        """剩餘可用的 LLM 呼叫次數。"""
        return self.limit - self.usage.calls

    def llm(self, messages: list[dict], tools: list[dict] | None, tool_choice: str):
        """計數的 LLM 呼叫（給 judge 用；tutor 的用量由 DraftState.usage 合併）。"""
        if self.calls_left <= 0:
            raise BudgetExceeded("LLM 呼叫次數已達上限")
        result = self._llm(messages, tools, tool_choice)
        self.usage.add(result)
        return result

    def event(self, step: str, *, attempt: int | None = None, rule: str | None = None,
              passed: bool | None = None, detail: dict | None = None, latency_ms: int | None = None) -> None:
        """新增一筆步驟紀錄。"""
        self.events.append(AuditEventRecord(step_no=len(self.events) + 1, step=step, attempt=attempt, rule=rule,
                                            passed=passed, detail=detail or {}, latency_ms=latency_ms))

    def tool(self, tool: str, args: dict, numbered: bool = True, log: bool = True) -> ToolCallRecord:
        """Coordinator 呼叫一個工具並記錄；numbered 為 False 時 ref 為 0（不放進可引用的編號空間）。"""
        bound = {"user_id": self.req.user_id, "caller": "coordinator"}
        if self.req.account_id is not None:
            bound["account_id"] = self.req.account_id
        if self.cap is not None:
            bound["cap"] = self.cap
        ref = self.next_ref if numbered else 0
        rec = call_record(self.caller, ref, tool, args, bound, "coordinator")
        if numbered:
            self.next_ref += 1
        if log:
            self.tool_event(rec)
        return rec

    def tool_event(self, rec: ToolCallRecord, attempt: int | None = None) -> None:
        """一筆工具呼叫的步驟紀錄。"""
        self.event("tool_call", attempt=attempt, rule=rec.tool, passed=rec.result.status != "failed",
                   detail=rec.model_dump(mode="json"), latency_ms=rec.latency_ms)


class BudgetExceeded(Exception):
    """LLM 呼叫次數已達上限（Coordinator 內部使用）。"""


def _ms(start: float) -> int:
    """從 start（perf_counter）到現在的毫秒數。"""
    return int((time.perf_counter() - start) * 1000)


def _guard_events(run: _Run, events: list[guardrails.GuardEvent]) -> None:
    """把 Guardrail 的事件轉成步驟紀錄。"""
    for e in events:
        run.event(e.step, rule=e.rule, passed=e.passed, detail=e.detail, latency_ms=e.latency_ms)


def _describe(exc: BaseException) -> str:
    """把例外轉成「錯誤類型: 訊息」。"""
    return f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- PREPARE：qa


def find_codes(message: str) -> list[str]:
    """訊息中 4–6 位數字的代號（可帶一個英文字母），排除後面接年、元、萬、月、% 的數字。"""
    return list(dict.fromkeys(m.group(0) for m in _CODE.finditer(message)))


def wants_rates(message: str) -> bool:
    """訊息是否問到央行政策利率。"""
    return any(keyword in message for keyword in RATE_KEYWORDS)


def prepare_qa(run: _Run, message: str) -> AnswerSheet:
    """qa 的答案卷：search_docs、代號行情與估值、央行利率、使用者說法的 check_claim。"""
    sheet = AnswerSheet()
    profile = run.tool("get_profile", {}, numbered=False)
    sheet.aux_records.append(profile)
    if profile.result.status != "failed":
        sheet.profile = dict(profile.result.data.get("profile", profile.result.data))
    sheet.records.append(run.tool("search_docs", {"query": message, "k": run.settings.top_k}))
    # 計算題先由 Coordinator 用工具算好（先查證、再引導；D-119），不靠 Agent 決定要不要呼叫
    for tool, args in calc_intent.detect_calcs(message):
        sheet.records.append(run.tool(tool, args))

    codes = find_codes(message)
    # resolve_name 只有找到名稱時才放進答案卷（沒有結果或失敗時不影響 A4 的「無法取得」判斷）
    resolved = run.tool("resolve_name", {"text": message}, numbered=False, log=False)
    matches = resolved.result.data.get("matches") if resolved.result.status != "failed" else None
    if matches:
        resolved.ref = run.next_ref
        run.next_ref += 1
        sheet.records.append(resolved)
        codes += [m["code"] for m in matches if isinstance(m, dict) and m.get("code")]
    else:
        sheet.aux_records.append(resolved)
    run.tool_event(resolved)
    for code in list(dict.fromkeys(codes))[:run.settings.max_codes]:
        sheet.records.append(run.tool("get_quote", {"code": code}))
        sheet.records.append(run.tool("get_valuation", {"code": code}))
    if wants_rates(message):
        sheet.records.append(run.tool("get_policy_rate", {"kind": "all"}))

    sheet.user_claims = guardrails.extract_user_claims(message)
    for claim in sheet.user_claims:
        rec = run.tool("check_claim", {"claim": claim})
        sheet.claim_checks.append(rec)
        sheet.records.append(rec)
    amounts = calc_intent.invest_amounts(message)
    single = len(amounts) == 1 and amounts[0] <= INVEST_AMOUNT_MAX and calc_intent.is_invest_question(message, codes)
    _plan_link(run, sheet, amounts[0] if single else 0, "message" if single else "none")
    return sheet


# ---------------------------------------------------------------- PREPARE：規劃的財務摘要


def _plan_link(run: _Run, sheet: AnswerSheet, amount: int, source: str) -> None:
    """有連接的規劃檔案時，簽發只有 D 的憑證並呼叫 get_plan_summary（編號放進答案卷）；沒有時加 NO_SUMMARY_NOTE。

    檔案是範例客戶時 Server 端拒絕（role_separation_plan.md 第 3.8 節），改加 CLIENT_PROFILE_NOTE 請使用者用自己的數字。

    docs/spec/architecture_profile.md 第 3.1 節；呼叫完把憑證收回，Agent 之後的工具呼叫拿不到。
    摘要讀得到時再固定查一次緊急預備金的參考範圍（D-135），讓回答能引用知識庫而不是自己下判斷。
    """
    pid = run.req.plan_pid
    # 客戶檔案側欄已先擋下；直接呼叫 entry 時仍交給 Server 拒絕並留下紀錄（D-206）
    if not pid or flow.link_status(pid) not in ("ready", "client"):
        sheet.notes.append(NO_SUMMARY_NOTE)
        return
    run.cap = capability.issue(pid, ["D"], 0, run.settings.plan_cap_ttl_s, mode=run.req.mode)
    try:
        rec = run.tool("get_plan_summary", {"amount": amount, "amount_source": source, "brief": True})
    finally:
        run.cap = None
    sheet.records.append(rec)
    if rec.result.status == "failed":
        refused = (rec.result.error or "").startswith(CLIENT_PROFILE_REFUSED)
        sheet.notes.append(CLIENT_PROFILE_NOTE if refused else NO_SUMMARY_NOTE)
        return
    sheet.records.append(run.tool("search_docs", {"query": EMERGENCY_QUERY, "k": 1}))
    sheet.notes.append(SUMMARY_NOTE)
    if "invest_check" not in rec.result.data:
        sheet.notes.append(ASK_AMOUNT_NOTE)


# ---------------------------------------------------------------- PREPARE：coach


def _blind_terms(exercise_id: str) -> tuple[list[str], dict[str, str], list]:
    """盲測練習中不得出現的真實代號、名稱與年份，以及替換表；回傳 (詞, 替換表, 本練習的事件)。"""
    from shared.sim import engine
    from shared.sim.history import MarketData
    from shared.sim.models import CASH_CODE

    exercise = engine.load_exercise(exercise_id)
    events = exercise.events
    if not exercise.blind:
        return [], {}, events
    terms: list[str] = []
    replacements: dict[str, str] = {}
    try:
        market = MarketData.from_db()
    except Exception:  # noqa: BLE001 — 讀不到行情時只遮代號
        market = None
    for code in exercise.instruments:
        if code == CASH_CODE:
            continue
        alias = exercise.aliases.get(code, guardrails.BLIND_DEFAULT)
        terms.append(code)
        replacements[code] = alias
        if market is not None:
            try:
                name = market.instrument(code).name
            except KeyError:
                name = ""
            if name and len(name) >= 2:
                terms.append(name)
                replacements[name] = alias
    years: set[str] = set()
    for start in exercise.start_month_options or ([exercise.start_month] if exercise.start_month else []):
        first = int(start[:4])
        for year in range(first, first + exercise.rounds // 12 + 2):
            years.add(str(year))
    for year in sorted(years):
        for form in (f"{year} 年", f"{year}年", f"{year}-", f"{year}/"):
            terms.append(form)
            replacements[form] = "某年" + (form[len(year):].strip() if form.endswith(("-", "/")) else "")
    return terms, replacements, events


def prepare_coach(run: _Run, req: TurnRequest) -> AnswerSheet:
    """coach 的答案卷：get_account、get_snapshot；pre_trade 加 preview_trade；最後一回合的 round_review 加 compare_strategies。"""
    sheet = AnswerSheet()
    if req.account_id is None:
        raise ValueError("coach 模式需要 account_id")
    profile = run.tool("get_profile", {}, numbered=False)
    sheet.aux_records.append(profile)
    if profile.result.status != "failed":
        sheet.profile = dict(profile.result.data.get("profile", profile.result.data))

    account = run.tool("get_account", {})
    sheet.records.append(account)
    if account.result.status == "failed":
        raise RuntimeError(f"讀不到練習帳戶：{account.result.error}")
    data = account.result.data
    sheet.round_no = data.get("round_no")
    finished = data.get("status") == "finished"
    trigger = req.trigger or "chat"
    live = trigger != "round_review" and not finished
    sheet.records.append(run.tool("get_snapshot", {"live": True} if live else {}))
    order_amount = 0
    if trigger == "pre_trade":
        orders = [o.model_dump() for o in req.pending_orders or []]
        preview = run.tool("preview_trade", {"orders": orders})
        sheet.records.append(preview)
        if preview.result.status != "failed":
            order_amount = sum(int(line.get("amount") or 0) for line in preview.result.data.get("lines", [])
                               if isinstance(line, dict) and line.get("side") == "buy")
            for key in run.settings.audit.a8_protected:
                value = preview.result.data.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    sheet.protected[key] = float(value)
    if trigger == "round_review" and finished:
        sheet.records.append(run.tool("compare_strategies", {}))

    terms, replacements, events = _blind_terms(str(data.get("exercise_id", "")))
    sheet.blind_terms = terms
    sheet.blind_replacements = replacements
    round_no = sheet.round_no or 0
    fraud = [e.text.strip() for e in events if e.round == round_no and e.type == "fraud_message"]
    if fraud:
        sheet.user_post = "\n".join(fraud)
    if trigger in TRIGGER_NOTES:
        sheet.notes.append(TRIGGER_NOTES[trigger])
    valid = 0 < order_amount <= INVEST_AMOUNT_MAX
    _plan_link(run, sheet, order_amount if valid else 0, "order" if valid else "none")
    return sheet


# ---------------------------------------------------------------- PREPARE：plan


def prepare_plan(run: _Run, req: TurnRequest, message: str) -> AnswerSheet:
    """plan 的答案卷（docs/spec/architecture_plan.md 第 7.3 節）：簽發能力憑證，並行預先呼叫本步驟需要的工具。"""
    step = req.plan_step or 1
    levels = plan_prepare.levels_for(req.user_id, step)
    run.cap = capability.issue(req.user_id, levels, step, run.settings.plan_cap_ttl_s)
    ctx = plan_prepare.prepare_plan(run.caller, req.user_id, step, message, req.trigger, run.cap, levels,
                                    run.next_ref, run.settings.plan_tool_timeout_s,
                                    run.settings.plan_search_timeout_s, run.settings.top_k, req.counterfactual)
    run.next_ref += len(ctx.records)
    for rec in ctx.records + ctx.aux_records:
        run.tool_event(rec)
    for tool in ctx.skipped:
        run.event("tool_call", rule=tool, passed=False, detail={"skipped": "timeout"})
    return AnswerSheet(records=ctx.records, aux_records=ctx.aux_records, notes=ctx.notes,
                       allowed_tools=ctx.allowed_tools, hidden_order=ctx.hidden_order,
                       blind_terms=ctx.blind_terms, blind_replacements=ctx.blind_replacements,
                       allow_restated=ctx.allow_restated)


# ---------------------------------------------------------------- DRAFT 與 AUDIT


def _messages(run: _Run, sheet: AnswerSheet, flags: GuardFlags, message: str) -> list[dict]:
    """組出第一版草稿的訊息；觸發方式以額外的系統區訊息放在資料區之後。"""
    req = run.req
    plan_prompt = (run.settings.plan_client_prompt_file if req.mode == "plan" and plan_prepare.is_client(req.user_id)
                   else run.settings.plan_prompt_file)
    if req.mode == "plan" and (req.plan_step or 0) >= plan_prepare.LIFE_STEP:
        from system2.life_prepare import coach_prompt   # 延遲匯入：life_prepare 匯入了 plan_prepare

        plan_prompt = coach_prompt(req.user_id, run.settings.life_prompt_file, run.settings.life_client_prompt_file,
                                   run.settings.life_self_prompt_file)
    prompt_file = {"coach": run.settings.coach_prompt_file, "plan": plan_prompt}.get(
        req.mode, run.settings.tutor_prompt_file)
    messages = build_messages(req.mode, load_prompt(prompt_file), sheet.records, message, req.history, flags,
                              sheet.profile, run.settings.context,
                              user_post=sheet.user_post if req.mode == "coach" else None)
    for i, note in enumerate(sheet.notes):
        messages.insert(2 + i, {"role": "system", "content": note})
    return messages


def _audit(run: _Run, sheet: AnswerSheet, flags: GuardFlags, message: str, draft_text: str,
           records: list[ToolCallRecord], attempt: int) -> AuditReport:
    """查核一版草稿並記錄每條規則；A9 每則回答最多判斷 1 次。"""
    req = run.req
    judge_fn: Callable[[dict, str], object] | None = None
    if req.mode != "plan" and not run.a9_used and run.calls_left >= 1:
        def judge_fn(profile: dict, text: str) -> object:
            """A9：只判斷第一版通過 A1–A8 的草稿。"""
            run.a9_used = True
            verdict, _ = judge.judge_a9(profile, text, run.llm, load_prompt(run.settings.judge_prompt_file))
            return verdict
    inp = AuditInput(mode=req.mode, trigger=req.trigger, draft=draft_text, user_message=message,
                     history=req.history, records=records, protected=sheet.protected,
                     claim_checks=sheet.claim_checks, user_post=sheet.user_post, flags=flags,
                     profile=sheet.profile, params=run.settings.audit, hidden_order=sheet.hidden_order)
    report = run_audit(inp, enabled=run.settings.plan_audit_rules if req.mode == "plan" else None, judge=judge_fn)
    for r in report.results:
        run.event("audit", attempt=attempt, rule=r.rule, passed=r.passed,
                  detail={"skipped": r.skipped, "reasons": r.reasons, "detail": r.detail},
                  latency_ms=r.latency_ms)
    return report


CALC_HINT = ("A3：數字必須來自計算工具。請先呼叫合適的計算工具（例如 fv_monthly、recovery_gain、"
             "annualized_return、trade_cost），再照工具結果寫出數字並標上它的編號。")
COPY_HINT = "A3：請直接照抄工具結果中的數字，不要自己重算或改寫成其他數字。"


def _retry_hints(mode: Mode, report: AuditReport, records: list[ToolCallRecord]) -> tuple[list[str], bool]:
    """qa 重寫時附加的可執行指示，以及是否再開放工具（D-121）；其他模式維持原本的回饋。

    - A3 不通過且本輪沒有任何計算結果：要求先呼叫計算工具，並開放工具。
    - A3 不通過但已有計算結果：要求照抄工具結果的數字。
    - A1 不通過：列出可以引用的編號。
    """
    if mode != "qa":
        return [], False
    failed = set(report.failed_rules)
    hints: list[str] = []
    tools = False
    if "A3" in failed:
        has_calc = any(record_kind(r) == "sim" and r.result.status in ("ok", "snapshot") for r in records)
        hints.append(COPY_HINT if has_calc else CALC_HINT)
        tools = not has_calc
    if "A1" in failed:
        refs = sorted(citable_refs(records) | failed_market_refs(records))
        listed = "、".join(f"[{r}]" for r in refs) or "（沒有）"
        hints.append(f"A1：可以引用的編號只有 {listed}；沒有工具結果支持的句子不要加編號。")
    return hints, tools


def _search_chunk_ids(records: list[ToolCallRecord]) -> list[str]:
    """本輪所有 search_docs 回傳的 chunk_id（依出現順序、去重）。"""
    ids: list[str] = []
    for rec in records:
        if rec.tool != "search_docs" or rec.result.status == "failed":
            continue
        for c in rec.result.data.get("chunks") or []:
            cid = c.get("chunk_id") if isinstance(c, dict) else None
            if cid and cid not in ids:
                ids.append(cid)
    return ids


def _used_market(records: list[ToolCallRecord]) -> bool:
    """本輪是否使用了 market 工具的有效結果（G-O3）。"""
    return any(record_kind(r) == "market" and r.result.status in ("ok", "snapshot") and r.tool != "resolve_name"
               for r in records)


# ---------------------------------------------------------------- 主流程


def run_turn(req: TurnRequest, caller: ToolCaller, llm: LLMFn, settings: TurnSettings | None = None) -> TurnOutcome:
    """執行一則回答的狀態機；不丟例外（錯誤記在 TurnOutcome.error）。"""
    settings = settings or TurnSettings.from_config()
    run = _Run(req, caller, llm, settings)
    message = req.message
    if req.mode == "coach" and not message.strip():
        message = DEFAULT_MESSAGES.get(req.trigger or "", message)
    if req.mode == "plan" and not message.strip():
        message = plan_prepare.DEFAULT_MESSAGES.get(req.trigger or "", message)
    try:
        return _run_turn(run, message)
    except Exception as exc:  # noqa: BLE001 — 包含 QuotaExceededError
        run.event("fallback", rule="ERROR", passed=False, detail={"error": _describe(exc)})
        text, citations = _error_reply(req.mode, exc, run.records_snapshot)
        return TurnOutcome(
            masked_message=run.masked_message,
            text=text, citations=citations,
            audit=AuditSummary(passed=False, failed_rules=[], retries=0, fallback=True,
                               llm_calls=run.usage.calls, guard_flags=run.flags_list),
            records=run.records_snapshot, aux_records=run.aux_snapshot, events=run.events,
            llm=run.usage, error=_describe(exc),
            retrieved_chunks=_search_chunk_ids(run.records_snapshot), round_no=run.round_no,
        )


def _error_reply(mode: Mode, exc: BaseException, records: list[ToolCallRecord]) -> tuple[str, list[Citation]]:
    """例外時的回覆（D-122）：qa 遇到 LLM 無法使用時，仍列出已取得的工具結果；其他情況為系統錯誤訊息。"""
    if mode != "qa" or not isinstance(exc, LLMError):
        return SYSTEM_ERROR_TEXT, []
    text = fb.error_text("quota" if isinstance(exc, QuotaExceededError) else "llm", records)
    final = finalize_detailed(text, records)
    return final.text, final.citations


def _run_turn(run: _Run, message: str) -> TurnOutcome:
    """狀態機本體；例外交給 run_turn() 處理。"""
    req = run.req
    settings = run.settings
    agent_records: list[ToolCallRecord] = []

    # INPUT_GUARD（plan 模式先遮個資 G-I5，遮蔽後的文字才進入 Context 與紀錄）
    if req.mode == "plan":
        t0 = time.perf_counter()
        message, pii = guardrails.mask_pii(message)
        run.masked_message = message
        run.event("input_guard", rule="G-I5", passed=not pii, detail={"kinds": pii}, latency_ms=_ms(t0))
    classify = None
    if settings.guard.input_llm_fallback:
        def classify(text: str) -> str:
            """模糊案例的範圍分類（1 次 LLM 呼叫）。"""
            scope, _ = judge.classify_scope(text, run.llm)
            return scope
    flags, guard_events = guardrails.check_input(message, req.history, classify, settings.guard)
    _guard_events(run, guard_events)
    run.flags_list = flags.as_list()

    # OFF_TOPIC_REPLY → FINALIZE
    if flags.off_topic:
        run.event("off_topic", passed=True, detail={"text": guardrails.OFF_TOPIC_REPLY})
        run.event("finalize", passed=True, detail={"citations": [], "removed_refs": [], "removed_sources": []})
        return TurnOutcome(
            masked_message=run.masked_message,
            text=guardrails.OFF_TOPIC_REPLY,
            audit=AuditSummary(passed=True, failed_rules=[], retries=0, fallback=False, llm_calls=run.usage.calls,
                               guard_flags=flags.as_list()),
            events=run.events, llm=run.usage,
        )

    # PREPARE
    t0 = time.perf_counter()
    if req.mode == "qa":
        sheet = prepare_qa(run, message)
    elif req.mode == "plan":
        sheet = prepare_plan(run, req, message)
        flags.blind_terms = sheet.blind_terms       # 模擬財務人生（盲測）才有
        flags.allow_restated = sheet.allow_restated
    else:
        sheet = prepare_coach(run, req)
        run.round_no = sheet.round_no
        flags.blind_terms = sheet.blind_terms
        if sheet.user_post:   # fraud_message 事件：放進 <user_post> 並觸發 G-I4
            extra_flags, extra_events = guardrails.check_input(message, req.history, None, settings.guard,
                                                               [sheet.user_post])
            for e in extra_events:
                if e.rule in ("G-I2", "G-I4"):
                    run.event("input_guard", rule=e.rule, passed=e.passed,
                              detail={**e.detail, "source": "fraud_message"}, latency_ms=e.latency_ms)
            flags.injection = list(dict.fromkeys(flags.injection + extra_flags.injection))
            flags.fraud_context = list(dict.fromkeys(flags.fraud_context + extra_flags.fraud_context))
    run.records_snapshot = list(sheet.records)
    run.aux_snapshot = list(sheet.aux_records)
    run.flags_list = flags.as_list()
    run.event("prepare", passed=True, latency_ms=_ms(t0), detail={
        "refs": [{"ref": r.ref, "tool": r.tool, "status": r.result.status} for r in sheet.records],
        "protected": sheet.protected, "user_claims": sheet.user_claims,
        "blind": bool(sheet.blind_terms),
    })

    # DRAFT ⇄ AUDIT
    text = ""
    failed_rules: list[str] = []
    retries = 0
    fallback = False
    reason = ""
    state: tutor.DraftState | None = None
    report: AuditReport | None = None
    try:
        base = _messages(run, sheet, flags, message)
    except ContextBudgetError:
        base = None
        fallback, reason = True, BUDGET_REASON
        run.event("fallback", passed=False, detail={"reason": reason})

    if base is not None:
        agent_bound = {"user_id": req.user_id, "caller": "agent"}
        if req.account_id is not None:
            agent_bound["account_id"] = req.account_id
        if run.cap is not None:
            agent_bound["cap"] = run.cap
        attempt = 0
        hints: list[str] = []
        retry_tools = False
        while True:
            if run.calls_left <= 0:
                fallback, reason = True, fallback_reason(failed_rules) if failed_rules else "LLM 呼叫次數已達上限"
                break
            t0 = time.perf_counter()
            feedback = report.feedback() + hints if report is not None else None
            if feedback is not None and not feedback and not text.strip():
                feedback = [f"EMPTY：{EMPTY_REASON}"]
            previous = text
            state = tutor.draft(base, req.mode, run.caller, run._llm, agent_bound,
                                next_ref=run.next_ref + len(agent_records), feedback=feedback, prior=state,
                                max_tool_rounds=settings.max_tool_rounds,
                                calls_left=run.calls_left, allowed_tools=sheet.allowed_tools,
                                retry_tools=retry_tools)
            run.usage.merge(state.usage)
            for rec in state.new_records:
                run.tool_event(rec, attempt=attempt)
            agent_records = list(state.records)
            text = state.text
            unchanged = attempt > 0 and text.strip() == previous.strip()
            run.event("draft", attempt=attempt, passed=bool(text.strip()), latency_ms=_ms(t0), detail={
                "text": text, "llm_calls": state.calls, "tool_rounds": state.tool_rounds,
                "agent_refs": [r.ref for r in state.new_records], "feedback": feedback or [],
                "unchanged": unchanged,
            })
            all_records = sheet.records + agent_records
            run.records_snapshot = all_records
            if not text.strip():
                report = AuditReport(passed=False, results=[])
                failed_rules = ["EMPTY"]
                run.event("audit", attempt=attempt, rule="EMPTY", passed=False, detail={"reasons": [EMPTY_REASON]})
            else:
                report = _audit(run, sheet, flags, message, text, all_records, attempt)
                failed_rules = report.failed_rules
            if report.passed:
                break
            max_retries = settings.plan_max_retries if req.mode == "plan" else settings.max_retries
            # qa：重寫後與上一版一字不差，代表回饋沒有作用，不再浪費呼叫（D-121）
            stale = unchanged and req.mode == "qa"
            if attempt >= max_retries or run.calls_left <= 0 or stale:
                fallback = True
                reason = EMPTY_REASON if failed_rules == ["EMPTY"] else fallback_reason(failed_rules)
                break
            hints, retry_tools = _retry_hints(req.mode, report, all_records)
            attempt += 1
            retries += 1
        if fallback:
            run.event("fallback", passed=False, detail={"reason": reason, "failed_rules": failed_rules})

    records = sheet.records + agent_records
    if fallback:
        if req.mode == "plan":
            text = plan_prepare.fallback_text(records)
            if flags.fraud_context:
                text = f"{text}\n\n{guardrails.FRAUD_REFERRAL}"
        elif req.mode == "qa":
            text = fb.qa_text(records, flags)
        else:
            text = fb.coach_text(flags)

    # OUTPUT_GUARD
    names = codes_and_names(records)[1]
    text, out_events = guardrails.check_output(text, flags, req.mode, _used_market(records), names,
                                               sheet.blind_replacements)
    _guard_events(run, out_events)

    # FINALIZE
    t0 = time.perf_counter()
    final = finalize_detailed(text, records)
    run.event("finalize", passed=not final.removed_refs and not final.removed_sources, latency_ms=_ms(t0),
              detail={"citations": [c.model_dump(mode="json") for c in final.citations],
                      "removed_refs": final.removed_refs, "removed_sources": final.removed_sources})
    return TurnOutcome(
            masked_message=run.masked_message,
        text=final.text,
        citations=final.citations,
        audit=AuditSummary(passed=not fallback, failed_rules=failed_rules,
                           retries=retries, fallback=fallback, llm_calls=run.usage.calls,
                           guard_flags=flags.as_list()),
        records=records, aux_records=sheet.aux_records, events=run.events, llm=run.usage,
        retrieved_chunks=_search_chunk_ids(records), round_no=sheet.round_no,
    )
