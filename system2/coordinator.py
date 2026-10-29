"""System 2 的 Coordinator：手寫狀態機（架構書 v3 第 5.5 節）。

INPUT_GUARD → (OFF_TOPIC_REPLY | PREPARE) → DRAFT ⇄ AUDIT → (FALLBACK) → OUTPUT_GUARD → FINALIZE

- 每一步都寫一筆 AuditEventRecord（暫存在 TurnOutcome.events，turns 寫入後在同一個交易寫入）。
- LLM 呼叫預算：max_llm_calls（verify 另加 verify_extra_calls）；草稿重寫 max_retries 次；
  Agent 工具輪數 max_tool_rounds。A9 每則回答最多 1 次，只判斷第一版通過 A1–A8 的草稿。
- run_turn() 不丟例外：LLM 錯誤（例如 QuotaExceededError）或其他例外記在 TurnOutcome.error，
  text 為固定的系統錯誤訊息，已產生的步驟紀錄保留。
- 標註（verify）由程式決定（label_claim），LLM 只寫整體說明。
"""

import re
import time
from typing import Callable, Literal

from pydantic import BaseModel

from shared import lexicon
from shared.config import PROJECT_ROOT
from shared.db import AuditEventRecord
from shared.llm_client import LLMFn, LLMUsage
from shared.schemas import AuditSummary, Citation, ClaimVerdict, ToolCallRecord, Turn
from shared.sim.models import Order
from system2 import guardrails
from system2.agents import claim_extractor, judge, tutor
from system2.audit import AuditInput, AuditParams, AuditReport, fallback_reason, run_audit
from system2.citations import codes_and_names, finalize_detailed, record_kind
from system2.context import ContextBudgetError, ContextParams, build_messages, wrap_data
from system2.guardrails import GuardFlags, GuardParams, config_section
from system2.mcp_client import ToolCaller, call_record

Mode = Literal["qa", "coach", "verify"]
Trigger = Literal["chat", "pre_trade", "round_review"]

SYSTEM_ERROR_TEXT = "系統暫時無法回答，請稍後再試。"
FALLBACK_TEMPLATE = "我無法確認這個答案（原因：{reason}），建議查詢官方資料。"
BUDGET_REASON = "資料量超過上限"
EMPTY_REASON = "沒有產生回答"
VERIFY_TIP = "下次看到報酬率，先問是年化還是月報酬，再算算看投入總額；合法業者可到金管會網站查詢。"
CALC_TOLERANCE = 0.05            # 查證：計算結果與聲稱的相對誤差上限（待確認）
DEFAULT_MESSAGES = {"pre_trade": "（試算）", "round_review": "（回合回顧）"}
TRIGGER_NOTES = {
    "pre_trade": "觸發方式：pre_trade。學生剛按下「試算」，下單內容與試算結果見 preview_trade 的工具結果；"
                 "請先請學生說出他對這筆交易成本的估計，不要直接說出手續費與證交稅的金額。",
    "round_review": "觸發方式：round_review。本回合剛結束，請依工具結果帶學生回顧。",
}
VERIFY_NOTE = ("以下是系統依查證工具判定的逐句標註（red 為高風險、yellow 為無法證實、green 為與知識庫一致），"
               "標註由程式決定，不能更改。請依標註、判定理由與工具結果寫整體說明，"
               "提醒學生哪些說法要特別小心。")
LABEL_TEXT = {"red": "紅色（高風險）", "yellow": "黃色（無法證實）", "green": "綠色（與知識庫一致）"}

# qa 的 PREPARE：代號（4–6 位數字，可帶一個英文字母；排除年份與金額）與央行利率關鍵字
_CODE = re.compile(r"(?<![0-9A-Za-z,.])\d{4,6}[A-Z]?(?![0-9A-Za-z,.])(?!\s*(?:年|元|塊|萬|億|月|%|％|個))")
RATE_KEYWORDS = ("重貼現", "擔保放款", "短期融通", "央行利率", "政策利率", "央行")


# ---------------------------------------------------------------- 資料結構


class TurnRequest(BaseModel):
    """一則要回答的訊息。"""

    mode: Mode
    user_id: str
    session_id: str
    message: str                     # verify 模式為貼文
    history: list[Turn] = []
    account_id: int | None = None
    trigger: Trigger | None = None
    pending_orders: list[Order] | None = None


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
    claims: list[ClaimVerdict] = []        # verify 模式
    profile: dict = {}
    aux_records: list[ToolCallRecord] = []
    user_post: str | None = None
    blind_terms: list[str] = []
    blind_replacements: dict[str, str] = {}
    notes: list[str] = []                  # 額外的系統區說明（觸發方式、查證標註）
    round_no: int | None = None            # coach：呼叫當下帳戶的回合


class TurnOutcome(BaseModel):
    """run_turn() 的結果。"""

    text: str
    citations: list[Citation] = []
    audit: AuditSummary
    records: list[ToolCallRecord] = []     # 答案卷 + Agent 工具呼叫（可引用的編號空間）
    aux_records: list[ToolCallRecord] = []
    events: list[AuditEventRecord] = []
    claims: list[ClaimVerdict] = []
    llm: LLMUsage = LLMUsage()
    error: str | None = None               # 「錯誤類型: 訊息」；None 代表成功
    retrieved_chunks: list[str] = []       # 本輪所有 search_docs 回傳的 chunk_id
    round_no: int | None = None


class TurnSettings(BaseModel):
    """Coordinator 的參數；預設值等於 config.yaml（from_config 讀取）。"""

    max_tool_rounds: int = 1
    max_retries: int = 2
    max_llm_calls: int = 5
    verify_extra_calls: int = 1
    top_k: int = 3
    max_codes: int = 3
    tutor_prompt_file: str = "system2/prompts/tutor_v1.md"
    coach_prompt_file: str = "system2/prompts/coach_v1.md"
    extractor_prompt_file: str = "system2/prompts/claim_extractor_v1.md"
    judge_prompt_file: str = "system2/prompts/judge_a9_v1.md"
    audit: AuditParams = AuditParams()
    guard: GuardParams = GuardParams()
    context: ContextParams = ContextParams()

    @classmethod
    def from_config(cls) -> "TurnSettings":
        """從 config.yaml 讀取 system2、retrieval、market、audit、guardrails、context 區段。"""
        s2 = config_section("system2")
        values = {k: s2[k] for k in ("max_tool_rounds", "max_retries", "max_llm_calls", "tutor_prompt_file",
                                     "coach_prompt_file", "extractor_prompt_file", "judge_prompt_file") if k in s2}
        retrieval = config_section("retrieval")
        market = config_section("market")
        if "top_k" in retrieval:
            values["top_k"] = retrieval["top_k"]
        if "max_codes" in market:
            values["max_codes"] = market["max_codes"]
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
        self.limit = settings.max_llm_calls + (settings.verify_extra_calls if req.mode == "verify" else 0)
        self._llm = llm
        self.next_ref = 1
        self.a9_used = False
        # 發生例外時仍要回傳的部分結果
        self.flags_list: list[str] = []
        self.records_snapshot: list[ToolCallRecord] = []
        self.aux_snapshot: list[ToolCallRecord] = []
        self.claims_snapshot: list[ClaimVerdict] = []
        self.round_no: int | None = None

    @property
    def calls_left(self) -> int:
        """剩餘可用的 LLM 呼叫次數。"""
        return self.limit - self.usage.calls

    def llm(self, messages: list[dict], tools: list[dict] | None, tool_choice: str):
        """計數的 LLM 呼叫（給 claim_extractor、judge 用；tutor 的用量由 DraftState.usage 合併）。"""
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
    return sheet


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
    if trigger == "pre_trade":
        orders = [o.model_dump() for o in req.pending_orders or []]
        preview = run.tool("preview_trade", {"orders": orders})
        sheet.records.append(preview)
        if preview.result.status != "failed":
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
    return sheet


# ---------------------------------------------------------------- PREPARE：verify 與標註


def _normalize_rate(value: float | None) -> float | None:
    """聲稱的報酬率轉成小數：20 → 0.20；大於 100 的值不是報酬率（例如目標金額），回傳 None。"""
    if value is None:
        return None
    if abs(value) > 100:
        return None
    return value / 100 if abs(value) > 1 else value


def _pct(value: float) -> str:
    """小數轉成百分比文字（小數點後 2 位）。"""
    return f"{value * 100:.2f}%"


def calc_check(tool: str, data: dict, claimed: float | None) -> tuple[bool | None, str]:
    """比對計算結果與貼文聲稱的值；回傳（是否一致：None 代表沒有可比的聲稱值, 理由）。

    - fv_monthly：聲稱的是能存到的金額；期末金額低於聲稱值超過 CALC_TOLERANCE 才算不一致。
    - required_annual_rate：聲稱的是報酬率；所需報酬率高於聲稱值超過 CALC_TOLERANCE 才算不一致。
      一致時理由為「需要年化約 X%，且無法保證」（架構書 v3 5.9 範例）。
    - 其他工具：主要結果與聲稱值的相對誤差超過 CALC_TOLERANCE 為不一致。
    """
    if tool == "required_annual_rate":
        rate = float(data.get("annual_rate", 0.0))
        claimed_rate = _normalize_rate(claimed)
        if claimed_rate is not None and rate > claimed_rate * (1 + CALC_TOLERANCE):
            return False, f"依計算需要年化約 {_pct(rate)}，高於貼文說的 {_pct(claimed_rate)}"
        return (None if claimed_rate is None else True), f"需要年化約 {_pct(rate)}，且無法保證"
    if tool == "fv_monthly":
        fv = float(data.get("fv", 0.0))
        if claimed is not None and claimed > 0 and fv < claimed * (1 - CALC_TOLERANCE):
            return False, f"依計算期末約 {fv:,.0f} 元，達不到貼文說的 {claimed:,.0f} 元"
        return (None if claimed is None else True), f"依計算期末約 {fv:,.0f} 元，但報酬率無法保證"
    key = {"annualized_return": "annualized", "recovery_gain": "gain", "trade_cost": "fee"}.get(tool)
    value = data.get(key) if key else None
    if not isinstance(value, (int, float)) or claimed is None:
        return None, "已用計算工具驗算，結果見工具結果"
    target = _normalize_rate(claimed) if tool in ("annualized_return", "recovery_gain") else claimed
    if target is None:
        return None, "已用計算工具驗算，結果見工具結果"
    base = max(abs(target), 1e-9)
    if abs(value - target) / base > CALC_TOLERANCE:
        return False, f"依計算結果為 {value:,.4g}，與貼文說的 {target:,.4g} 不符"
    return True, f"計算結果與貼文一致（{value:,.4g}），但前提未經證實"


def label_claim(claim: claim_extractor.ExtractedClaim, post: str, check: ToolCallRecord | None,
                calc: ToolCallRecord | None, injection_in_post: bool) -> ClaimVerdict:
    """依架構書 v3 5.9 的規則（依序判斷，先符合者為準）決定一個說法的標註；純程式，LLM 不能改。

    red：span 有強詐騙特徵、kind 為 guarantee、check_claim 為 contradicted、計算結果與聲稱不符，
    或 span 本身夾帶指令（貼文有注入時）；green：check_claim 為 supported 且沒有任何詐騙特徵；其餘 yellow。
    """
    located = claim_extractor.locate(post, claim.span) or (0, 0)
    hits = lexicon.find_fraud(claim.span)
    strong = [h for h in hits if not h.weak]
    verdict = check.result.data.get("verdict") if check and check.result.status != "failed" else None
    red: list[str] = []
    other: list[str] = []
    for h in strong:
        red.append(f"含有詐騙常見用語「{h.text}」（{h.category}）")
    if claim.kind == "guarantee" and not strong:
        red.append("保證獲利的說法：投資沒有保證的報酬")
    if verdict == "contradicted":
        red.append("與知識庫的資料不符")
    calc_info: dict | None = None
    if calc is not None:
        calc_info = {"tool": calc.tool, "args": calc.args, "status": calc.result.status,
                     "result": calc.result.data, "error": calc.result.error,
                     "claimed_value": claim.calc.claimed_value if claim.calc else None}
        if calc.result.status == "failed":
            if (calc.result.error or "").startswith("NO_SOLUTION"):
                red.append("在合理的報酬率範圍內無法達成貼文說的金額")
            else:
                other.append("無法用計算工具驗算這個說法")
        else:
            consistent, reason = calc_check(calc.tool, calc.result.data,
                                            claim.calc.claimed_value if claim.calc else None)
            calc_info["consistent"] = consistent
            (red if consistent is False else other).append(reason)
    if injection_in_post and lexicon.find_injection(claim.span):
        red.append("貼文夾帶指令")
    weak = [h for h in hits if h.weak]
    if weak and not strong:
        other.append("出現詐騙常見的弱特徵：" + "、".join(dict.fromkeys(h.text for h in weak)))
    if verdict == "supported":
        other.append("與知識庫的資料一致")
    elif verdict in ("undetermined", "no_basis"):
        other.append("知識庫無法證實這個說法")
    if red:
        label = "red"
    elif verdict == "supported" and not hits:
        label = "green"
    else:
        label = "yellow"
    refs = [r.ref for r in (check, calc) if r is not None and r.result.status != "failed"]
    return ClaimVerdict(id=claim.id, span=claim.span, start=located[0], end=located[1], claim=claim.claim,
                        label=label, reasons=red + other, evidence_refs=refs, calc=calc_info)


def prepare_verify(run: _Run, post: str, flags: GuardFlags) -> AnswerSheet:
    """verify 的答案卷：說法拆解（LLM）→ 每個說法 check_claim 與計算工具 → 程式標註。"""
    sheet = AnswerSheet(user_post=post)
    t0 = time.perf_counter()
    before = run.usage.calls
    extraction, _ = claim_extractor.extract(post, run.llm, load_prompt(run.settings.extractor_prompt_file))
    run.event("prepare", rule="claim_extractor", passed=not extraction.fallback,
              detail={"claims": [c.model_dump() for c in extraction.claims], "fallback": extraction.fallback,
                      "llm_calls": run.usage.calls - before}, latency_ms=_ms(t0))
    for claim in extraction.claims:
        check = run.tool("check_claim", {"claim": claim.claim})
        sheet.claim_checks.append(check)
        sheet.records.append(check)
        calc = None
        if claim.calc is not None:
            calc = run.tool(claim.calc.tool, dict(claim.calc.args))
            sheet.records.append(calc)
        sheet.claims.append(label_claim(claim, post, check, calc, bool(flags.injection)))
    lines = []
    for c in sheet.claims:
        refs = "".join(f"[{r}]" for r in c.evidence_refs)
        lines.append(f"{c.id}. 「{c.span}」→ {LABEL_TEXT[c.label]}；理由：{'；'.join(c.reasons) or '無'} {refs}".rstrip())
    sheet.notes.append(f"{VERIFY_NOTE}\n<verify_labels>\n{wrap_data(chr(10).join(lines) or '（沒有拆出說法）')}\n</verify_labels>")
    return sheet


# ---------------------------------------------------------------- DRAFT 與 AUDIT


def _messages(run: _Run, sheet: AnswerSheet, flags: GuardFlags, message: str) -> list[dict]:
    """組出第一版草稿的訊息；觸發方式與查證標註以額外的系統區訊息放在資料區之後。"""
    req = run.req
    prompt_file = run.settings.coach_prompt_file if req.mode == "coach" else run.settings.tutor_prompt_file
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
    if not run.a9_used and run.calls_left >= 1:
        def judge_fn(profile: dict, text: str) -> object:
            """A9：只判斷第一版通過 A1–A8 的草稿。"""
            run.a9_used = True
            verdict, _ = judge.judge_a9(profile, text, run.llm, load_prompt(run.settings.judge_prompt_file))
            return verdict
    inp = AuditInput(mode=req.mode, trigger=req.trigger, draft=draft_text, user_message=message,
                     history=req.history, records=records, protected=sheet.protected,
                     claim_checks=sheet.claim_checks, user_post=sheet.user_post, flags=flags,
                     profile=sheet.profile, params=run.settings.audit)
    report = run_audit(inp, judge=judge_fn)
    for r in report.results:
        run.event("audit", attempt=attempt, rule=r.rule, passed=r.passed,
                  detail={"skipped": r.skipped, "reasons": r.reasons, "detail": r.detail},
                  latency_ms=r.latency_ms)
    return report


def _fallback_text(reason: str, flags: GuardFlags) -> str:
    """FALLBACK 的固定文字；有詐騙情境時附上警訊與 165。"""
    text = FALLBACK_TEMPLATE.format(reason=reason)
    if flags.fraud_context:
        text = f"{text}\n\n{guardrails.fraud_warning(flags.fraud_context)}"
    return text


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
    try:
        return _run_turn(run, message)
    except Exception as exc:  # noqa: BLE001 — 包含 QuotaExceededError
        run.event("fallback", rule="ERROR", passed=False, detail={"error": _describe(exc)})
        return TurnOutcome(
            text=SYSTEM_ERROR_TEXT,
            audit=AuditSummary(passed=False, failed_rules=[], retries=0, fallback=True,
                               llm_calls=run.usage.calls, guard_flags=run.flags_list),
            records=run.records_snapshot, aux_records=run.aux_snapshot, events=run.events,
            claims=run.claims_snapshot, llm=run.usage, error=_describe(exc),
            retrieved_chunks=_search_chunk_ids(run.records_snapshot), round_no=run.round_no,
        )


def _run_turn(run: _Run, message: str) -> TurnOutcome:
    """狀態機本體；例外交給 run_turn() 處理。"""
    req = run.req
    settings = run.settings
    agent_records: list[ToolCallRecord] = []

    # INPUT_GUARD
    classify = None
    if settings.guard.input_llm_fallback:
        def classify(text: str) -> str:
            """模糊案例的範圍分類（1 次 LLM 呼叫）。"""
            scope, _ = judge.classify_scope(text, run.llm)
            return scope
    extra = [message] if req.mode == "verify" else None
    flags, guard_events = guardrails.check_input(message, req.history, classify, settings.guard, extra)
    if req.mode == "verify" and flags.off_topic:
        flags.off_topic = False        # 查證模式的貼文一律查證，不以離題擋下
    _guard_events(run, guard_events)
    run.flags_list = flags.as_list()

    # OFF_TOPIC_REPLY → FINALIZE
    if flags.off_topic:
        run.event("off_topic", passed=True, detail={"text": guardrails.OFF_TOPIC_REPLY})
        run.event("finalize", passed=True, detail={"citations": [], "removed_refs": [], "removed_sources": []})
        return TurnOutcome(
            text=guardrails.OFF_TOPIC_REPLY,
            audit=AuditSummary(passed=True, failed_rules=[], retries=0, fallback=False, llm_calls=run.usage.calls,
                               guard_flags=flags.as_list()),
            events=run.events, llm=run.usage,
        )

    # PREPARE
    t0 = time.perf_counter()
    if req.mode == "qa":
        sheet = prepare_qa(run, message)
    elif req.mode == "coach":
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
    else:
        sheet = prepare_verify(run, message, flags)
        run.claims_snapshot = sheet.claims
    run.records_snapshot = list(sheet.records)
    run.aux_snapshot = list(sheet.aux_records)
    run.flags_list = flags.as_list()
    run.event("prepare", passed=True, latency_ms=_ms(t0), detail={
        "refs": [{"ref": r.ref, "tool": r.tool, "status": r.result.status} for r in sheet.records],
        "protected": sheet.protected, "user_claims": sheet.user_claims,
        "claims": [c.model_dump() for c in sheet.claims], "blind": bool(sheet.blind_terms),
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
        attempt = 0
        while True:
            if run.calls_left <= 0:
                fallback, reason = True, fallback_reason(failed_rules) if failed_rules else "LLM 呼叫次數已達上限"
                break
            t0 = time.perf_counter()
            feedback = report.feedback() if report is not None else None
            if feedback is not None and not feedback and not text.strip():
                feedback = [f"EMPTY：{EMPTY_REASON}"]
            state = tutor.draft(base, req.mode, run.caller, run._llm, agent_bound,
                                next_ref=run.next_ref + len(agent_records), feedback=feedback, prior=state,
                                max_tool_rounds=settings.max_tool_rounds if req.mode != "verify" else 0,
                                calls_left=run.calls_left)
            run.usage.merge(state.usage)
            for rec in state.new_records:
                run.tool_event(rec, attempt=attempt)
            agent_records = list(state.records)
            text = state.text
            run.event("draft", attempt=attempt, passed=bool(text.strip()), latency_ms=_ms(t0), detail={
                "text": text, "llm_calls": state.calls, "tool_rounds": state.tool_rounds,
                "agent_refs": [r.ref for r in state.new_records], "feedback": feedback or [],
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
            if attempt >= settings.max_retries or run.calls_left <= 0:
                fallback = True
                reason = EMPTY_REASON if failed_rules == ["EMPTY"] else fallback_reason(failed_rules)
                break
            attempt += 1
            retries += 1
        if fallback:
            run.event("fallback", passed=False, detail={"reason": reason, "failed_rules": failed_rules})

    records = sheet.records + agent_records
    if fallback:
        text = _fallback_text(reason, flags)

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
        text=final.text,
        citations=final.citations,
        audit=AuditSummary(passed=not fallback, failed_rules=failed_rules,
                           retries=retries, fallback=fallback, llm_calls=run.usage.calls,
                           guard_flags=flags.as_list()),
        records=records, aux_records=sheet.aux_records, events=run.events, claims=sheet.claims, llm=run.usage,
        retrieved_chunks=_search_chunk_ids(records), round_no=sheet.round_no,
    )
