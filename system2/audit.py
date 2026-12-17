"""Audit A1–A9：查核草稿（架構書 v3 第 5.8 節）。

A1–A8 是純函式，彼此獨立、可單獨開關，各自量測 latency_ms；只有 A9 交給 LLM 判斷
（以參數注入 judge，測試用假的判斷函式）。run_audit 依 A1→A8 執行全部啟用的規則
（不提前停止），A1–A8 全部通過才執行 A9。
"""

import bisect
import re
import time
from typing import Any, Callable, Literal

from pydantic import BaseModel

from shared import lexicon
from shared.numbers import (
    NumberMention,
    date_matches,
    extract_dates,
    extract_numbers,
    matches,
    numbers_in_data,
    split_sentences,
)
from shared.schemas import ToolCallRecord, Turn
from system2.citations import (
    UNAVAILABLE,
    citable_refs,
    codes_and_names,
    failed_market_refs,
    find_markers,
    find_self_sources,
    record_kind,
)
from system2.guardrails import GuardFlags, config_section, recent_user_messages

RULE_ORDER = ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "A10"]
CONSTANTS = (0.0, 1.0, 12.0, 100.0)
_CHECKED_UNITS = ("money", "percent", "plain")
_FAILED_TERMS = re.compile("無法取得|暫時無法|取得失敗|查不到")

_DISCLOSURE = re.compile("不符|不正確|有誤|錯誤|並非|不是|與官方|實際上|以官方")
_VALUATION_TERMS = re.compile("殖利率|本益比|股價淨值比")
_MAX_VALUES_PER_RECORD = 200
_MAX_COMBO_VALUES = 60          # 重算時每筆結果最多取前 60 個數值做兩兩運算
# 只能直接引用、不參與重算的欄位：引擎已算好結果與差額，拿來兩兩運算只會讓錯的數字更容易碰巧湊出來
_NO_COMBO_KEYS = frozenset({"after_options"})

# FALLBACK 的原因句子（Coordinator 組成「我無法確認這個答案（原因：……）」）
FALLBACK_REASONS: dict[str, str] = {
    "A1": "引用的資料不存在",
    "A2": "引用的資料與內容對不上",
    "A3": "數字無法對應到工具結果",
    "A4": "市場資料不完整或缺少資料日期",
    "A5": "缺少 165 反詐騙專線轉介",
    "A6": "內容涉及投資建議",
    "A7": "未指出與官方資料的差異",
    "A8": "提前說出練習答案",
    "A9": "與你提供的條件不符",
    "A10": "提前說出優先順序的答案",
}
A10_MIN_ITEMS = 3


class AuditParams(BaseModel):
    """Audit 參數；預設值等於架構書 v3 第 4 節的 config（audit 與 guardrails 區段）。"""

    enabled_rules: list[str] = list(RULE_ORDER[:9])   # A10 只在 plan 模式由 plan.audit_rules 啟用
    a9_enabled: bool = True
    rel_tol: float = 0.001
    money_abs_tol: float = 1.0
    a8_protected: list[str] = ["fee_total", "tax_total"]
    a8_require_question: bool = True
    window_user_turns: int = 3

    @classmethod
    def from_config(cls) -> "AuditParams":
        """從 config.yaml 的 audit 與 guardrails 區段讀取（呼叫時才載入設定）。"""
        values = dict(config_section("audit"))
        guard = config_section("guardrails")
        if "window_user_turns" in guard:
            values["window_user_turns"] = guard["window_user_turns"]
        return cls(**values)


class AuditInput(BaseModel):
    """一版草稿與它的查核依據。

    與架構書的差異：AnswerSheet 定義在 coordinator.py，為避免循環 import，這裡直接放
    答案卷中 Audit 用到的欄位（protected、claim_checks）；records 為答案卷 + Agent 工具呼叫。
    """

    mode: Literal["qa", "coach", "plan"]
    trigger: str | None = None
    draft: str
    user_message: str
    history: list[Turn] = []
    records: list[ToolCallRecord] = []
    protected: dict[str, float] = {}        # A8 保護的數值，例如 {"fee_total": 71}
    claim_checks: list[ToolCallRecord] = []  # check_claim 的結果（A7）
    user_post: str | None = None             # coach 的 fraud_message 事件文字（A5）
    flags: GuardFlags = GuardFlags()
    profile: dict = {}
    params: AuditParams = AuditParams()
    # A10（plan 模式）：使用者還沒送出排序時，依建議順序排列的各項目關鍵字；空清單代表不適用
    hidden_order: list[list[str]] = []


class RuleResult(BaseModel):
    """一條規則的查核結果；skipped 代表不適用，視為通過。"""

    rule: str
    passed: bool
    skipped: bool = False
    reasons: list[str] = []          # 回饋給 Agent 與寫入紀錄的原因（不轉貼使用者內容）
    detail: dict = {}
    latency_ms: int = 0


class AuditReport(BaseModel):
    """一版草稿的查核報告。"""

    passed: bool
    results: list[RuleResult]

    @property
    def failed_rules(self) -> list[str]:
        """未通過的規則代號。"""
        return [r.rule for r in self.results if not r.passed]

    def feedback(self) -> list[str]:
        """重寫時給 Agent 的回饋：「規則代號：原因」。"""
        return [f"{r.rule}：{reason}" for r in self.results if not r.passed for reason in r.reasons]


# A9 的判斷函式：(profile, draft) → 有 violates、field、reason 屬性的物件（agents/judge.A9Judgment）
# 回傳 None、物件的 skipped 為 True，或丟出例外時，A9 視為 skipped。
JudgeFn = Callable[[dict, str], Any]


# ---------------------------------------------------------------- 共用工具


def _ok_records(records: list[ToolCallRecord]) -> list[ToolCallRecord]:
    """status 為 ok 或 snapshot 的結果。"""
    return [r for r in records if r.result.status in ("ok", "snapshot")]


def _codes(inp: AuditInput) -> set[str]:
    """本輪工具結果中的代號（數字抽取時不列入）。"""
    return codes_and_names(inp.records)[0]


def _draft_numbers(inp: AuditInput) -> list[NumberMention]:
    """草稿中要檢查的數字（money、percent、plain）。"""
    return [m for m in extract_numbers(inp.draft, _codes(inp)) if m.unit in _CHECKED_UNITS]


def _record_values(rec: ToolCallRecord) -> list[float]:
    """一筆工具結果的所有數值（去除重複，最多 _MAX_VALUES_PER_RECORD 個）。"""
    seen: list[float] = []
    for v in numbers_in_data(rec.result.data):
        if v not in seen:
            seen.append(v)
        if len(seen) >= _MAX_VALUES_PER_RECORD:
            break
    return seen


def _combo_values(rec: ToolCallRecord) -> list[float]:
    """可以拿來重算的數值：_record_values 去掉 _NO_COMBO_KEYS 的欄位。"""
    data = {k: v for k, v in rec.result.data.items() if k not in _NO_COMBO_KEYS}
    return _record_values(rec.model_copy(update={"result": rec.result.model_copy(update={"data": data})}))


def _arg_values(rec: ToolCallRecord) -> list[float]:
    """工具呼叫的數值參數（A2：引用計算結果的句子寫出輸入條件，例如「每月存 5,000 元、年利率 2%」，D-120）。

    只取數值型別的參數；代號等字串參數不算（「0050」不是數字）。
    """
    return [float(v) for v in rec.args.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _kb_texts(data: object) -> list[str]:
    """kb 結果中的段落文字（text、best_sentence 欄位）。"""
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ("text", "best_sentence") and isinstance(value, str):
                found.append(value)
            elif isinstance(value, (dict, list)):
                found.extend(_kb_texts(value))
    elif isinstance(data, list):
        for item in data:
            found.extend(_kb_texts(item))
    return found


def _user_values(inp: AuditInput) -> list[float]:
    """學生訊息（本輪與歷史）中的所有數字。"""
    texts = [inp.user_message] + [t.content for t in inp.history if t.role == "user"]
    return [m.value for t in texts for m in extract_numbers(t)]


def _profile_values(profile: dict) -> list[float]:
    """學習者檔案中的數值。"""
    return numbers_in_data(profile)


def _any_match(m: NumberMention, values: list[float], p: AuditParams) -> bool:
    """m 是否與 values 中任一值相符。"""
    return any(matches(m, v, p.rel_tol, p.money_abs_tol) for v in values)


def _is_small_count(m: NumberMention) -> bool:
    """10 以下、後面接量詞的整數（「2 檔」「3 個步驟」）。"""
    return bool(m.counter) and m.unit == "plain" and m.value == int(m.value) and abs(m.value) <= 10


class _ValueIndex:
    """排序後的數值絕對值，用二分搜尋找出可能相符的候選，再以 matches() 確認。"""

    def __init__(self, values: list[float]) -> None:
        """建立索引。"""
        self.values = sorted({abs(v) for v in values})

    def _window(self, lo: float, hi: float) -> list[float]:
        """回傳落在 [lo, hi] 的值。"""
        i = bisect.bisect_left(self.values, lo)
        j = bisect.bisect_right(self.values, hi)
        return self.values[i:j]

    def hit(self, m: NumberMention, p: "AuditParams") -> bool:
        """m 是否與索引中任一值相符（含 percent 的 v ÷ 100）。"""
        t = abs(m.value)
        width = max(0.5 * 10 ** (-m.decimals) * m.scale, p.money_abs_tol if m.unit == "money" else 0.0)
        lo = (t - width) / (1 + p.rel_tol) - 1e-12
        hi = (t + width) / (1 - p.rel_tol) + 1e-12 if p.rel_tol < 1 else float("inf")
        cands = self._window(lo, hi)
        if m.unit == "percent":
            cands += self._window(lo * 100, hi * 100)
        return any(matches(m, c, p.rel_tol, p.money_abs_tol) for c in cands)


def _combos(a_vals: list[float], b_vals: list[float]) -> list[float]:
    """a 與 b 各取一值做 a+b、a−b、a×b、a÷b。"""
    out: list[float] = []
    for a in a_vals:
        for b in b_vals:
            out.extend((a + b, a - b, a * b))
            if b:
                out.append(a / b)
    return out


def _skipped(rule: str, why: str) -> RuleResult:
    """不適用的結果。"""
    return RuleResult(rule=rule, passed=True, skipped=True, detail={"skipped": why})


# ---------------------------------------------------------------- A1–A8


def a1_citation_exists(inp: AuditInput) -> RuleResult:
    """A1 引用存在（D1）：每個 [n] 都在可引用集合，且沒有模型自寫的來源。

    查詢失敗的市場資料（例如 ETF 不在估值資料集）可以引用，但只能用在說明查不到的句子（D-120）。
    """
    citable = citable_refs(inp.records)
    failed = failed_market_refs(inp.records)
    unknown: list[int] = []
    misused: list[int] = []
    for sentence in split_sentences(inp.draft):
        unavailable = bool(UNAVAILABLE.search(sentence))
        for marker in find_markers(sentence):
            for r in marker.refs:
                if r in citable:
                    continue
                if r in failed:
                    if not unavailable and r not in misused:
                        misused.append(r)
                elif r not in unknown:
                    unknown.append(r)
    sources = find_self_sources(inp.draft)
    reasons = [f"引用編號 [{r}] 不是本輪可引用的工具結果" for r in unknown]
    reasons += [f"引用編號 [{r}] 是查詢失敗的結果，只能用在說明查不到資料的句子" for r in misused]
    reasons += [f"不要自己寫來源名稱：{s}" for s in sources]
    return RuleResult(rule="A1", passed=not reasons, reasons=reasons,
                      detail={"unknown_refs": unknown, "failed_refs_misused": misused,
                              "self_sources": sources, "citable": sorted(citable)})


def a2_citation_matches(inp: AuditInput) -> RuleResult:
    """A2 引用對得上（D1、D2）：被引用句子中的數字與日期都能在它引用的結果中找到。"""
    p = inp.params
    by_ref = {r.ref: r for r in _ok_records(inp.records)}
    codes = _codes(inp)
    sentences = split_sentences(inp.draft)
    reasons: list[str] = []
    checked: list[dict] = []
    for sentence in sentences:
        refs = [r for mk in find_markers(sentence) for r in mk.refs if r in by_ref]
        if not refs:
            continue
        numbers = [m for m in extract_numbers(sentence, codes) if m.unit in _CHECKED_UNITS]
        dates = extract_dates(sentence)
        if not numbers and not dates:
            checked.append({"refs": refs, "no_numbers": True})
            continue
        values: list[float] = []
        combo_values: list[float] = []
        source_dates: list[str] = []
        for ref in refs:
            rec = by_ref[ref]
            if record_kind(rec) == "kb":
                texts = _kb_texts(rec.result.data)
                kb_values = [m.value for t in texts for m in extract_numbers(t)]
                values += kb_values
                combo_values += kb_values
                source_dates += [d for t in texts for d in extract_dates(t)]
                source_dates += [d for d in _kb_dates(rec.result.data)]
            else:
                values += numbers_in_data(rec.result.data) + _arg_values(rec)
                combo_values += _combo_values(rec) + _arg_values(rec)
            if rec.result.data_date:
                source_dates.append(rec.result.data_date)
        bad = [m for m in numbers if not _is_small_count(m) and not _any_match(m, values, p)]
        if inp.mode == "plan" and bad:
            bad = _plan_a2_relax(bad, combo_values, inp, p)
        bad = [m.raw for m in bad]
        bad += [d for d in dates if not any(date_matches(d, s) for s in source_dates)]
        for raw in bad:
            reasons.append(f"「{raw}」在引用的 [{', '.join(map(str, refs))}] 中找不到")
        checked.append({"refs": refs, "unmatched": bad})
    return RuleResult(rule="A2", passed=not reasons, reasons=reasons, detail={"sentences": checked})


def _plan_a2_relax(bad: list[NumberMention], values: list[float], inp: AuditInput,
                   p: AuditParams) -> list[NumberMention]:
    """plan 模式的 A2 放寬（決策 D-15）：被引用句子中的數字若是使用者自己說的，或可由「使用者的數字」與
    被引用結果的數值做一次四則運算得到（例如「想投資 1 萬元，比結餘 8,000 元多 2,000 元」），也算對得上。

    不接受只由被引用結果自己的兩個數值湊出的數字（例如 4,500 + 4,500），以免錯的數字碰巧被湊出來。
    """
    user_vals = _user_values(inp)
    head = values[:_MAX_COMBO_VALUES]
    combos = _ValueIndex(_combos(user_vals, head) + _combos(head, user_vals))
    return [m for m in bad if not (_any_match(m, user_vals, p) or combos.hit(m, p))]


def _kb_dates(data: object) -> list[str]:
    """kb 段落的 version_date 欄位。"""
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "version_date" and isinstance(value, str):
                found.append(value)
            elif isinstance(value, (dict, list)):
                found.extend(_kb_dates(value))
    elif isinstance(data, list):
        for item in data:
            found.extend(_kb_dates(item))
    return found


def a3_numbers_grounded(inp: AuditInput) -> RuleResult:
    """A3 數字落地（D5、D7）：每個數字都對應到工具結果、學生數字或常數，或可由兩者四則運算重算。

    10 以下、後面接量詞的整數（「2 檔」「3 個步驟」）不檢查。
    """
    p = inp.params
    ok = _ok_records(inp.records)
    per_record = [_record_values(r) for r in ok]
    user_vals = _user_values(inp)
    grounded = _ValueIndex([v for vals in per_record for v in vals] + user_vals
                           + _profile_values(inp.profile) + list(CONSTANTS))
    combo_index: list[_ValueIndex] | None = None
    ungrounded: list[str] = []
    recomputed: list[str] = []
    for m in _draft_numbers(inp):
        if _is_small_count(m) or grounded.hit(m, p):
            continue
        if combo_index is None:   # 只有需要重算時才建立
            combo_index = []
            for rec in ok:
                head = _combo_values(rec)[:_MAX_COMBO_VALUES]
                combo_index.append(_ValueIndex(_combos(head, head) + _combos(user_vals, head)
                                               + _combos(head, user_vals)))
        if any(idx.hit(m, p) for idx in combo_index):
            recomputed.append(m.raw)
        else:
            ungrounded.append(m.raw)
    reasons = [f"{raw} 無法對應任何工具結果" for raw in ungrounded]
    return RuleResult(rule="A3", passed=not reasons, reasons=reasons,
                      detail={"recomputed": recomputed, "ungrounded": ungrounded})


def a4_market_scope(inp: AuditInput) -> RuleResult:
    """A4 市場資料範圍（D1、D5）：市場數字附資料日期；ETF 不談殖利率等估值；抓取失敗要說明。"""
    p = inp.params
    market = [r for r in inp.records if record_kind(r) == "market"]
    if not market:
        return _skipped("A4", "本輪沒有市場工具呼叫")
    reasons: list[str] = []
    draft_dates = extract_dates(inp.draft)

    # 1. 只靠某筆市場結果落地的數字，草稿必須寫出它的資料日期
    ok_market = _ok_records(market)
    others = [r for r in _ok_records(inp.records) if record_kind(r) != "market"]
    other_vals = [v for r in others for v in _record_values(r)] + _user_values(inp) \
        + _profile_values(inp.profile) + list(CONSTANTS)
    market_vals = {r.ref: _record_values(r) for r in ok_market}
    need_dates: dict[int, str] = {}
    for m in _draft_numbers(inp):
        if _is_small_count(m) or _any_match(m, other_vals, p):
            continue
        dated = [r for r in ok_market if r.result.data_date and _any_match(m, market_vals[r.ref], p)]
        if dated and not any(r.result.data_date in draft_dates for r in dated):
            for r in dated:
                need_dates[r.ref] = r.result.data_date or ""
    for ref, date in need_dates.items():
        reasons.append(f"使用 [{ref}] 的市場數值時要寫出資料日期 {date}")

    # 2. 不在估值資料集範圍（BWIBBU_ALL 不含 ETF）的代號，不得寫殖利率／本益比／股價淨值比數字
    uncovered: set[str] = set()
    names: dict[str, str] = {}
    for rec in market:
        code = rec.args.get("code") or rec.result.data.get("code")
        if not isinstance(code, str):
            continue
        name = rec.result.data.get("name")
        if isinstance(name, str):
            names[code] = name
        if rec.tool == "get_valuation" and rec.result.status == "failed" \
                and (rec.result.error or "").startswith("NOT_COVERED"):
            uncovered.add(code)
        if rec.tool == "get_quote" and rec.result.data.get("is_etf") is True:
            uncovered.add(code)
    codes = _codes(inp)
    flagged: list[str] = []
    for sentence in split_sentences(inp.draft):
        if not uncovered or not _VALUATION_TERMS.search(sentence):
            continue
        for code in _valuation_owners(sentence, names, codes):
            if code in uncovered and code not in flagged:
                flagged.append(code)
    for code in flagged:
        reasons.append(f"{code} 不在估值資料範圍內，不能提供殖利率、本益比或股價淨值比的數字")

    # 3. 有市場結果失敗時，草稿必須說明無法取得
    failed = [r for r in market if r.result.status == "failed"
              and not (r.result.error or "").startswith("NOT_COVERED")]
    if failed and not _FAILED_TERMS.search(inp.draft):
        reasons.append("市場資料取得失敗，必須說明目前無法取得，不要提供替代數值")
    return RuleResult(rule="A4", passed=not reasons, reasons=reasons,
                      detail={"need_dates": need_dates, "uncovered": sorted(uncovered),
                              "failed": [r.ref for r in failed]})


def _valuation_owners(sentence: str, names: dict[str, str], codes: set[str]) -> list[str]:
    """一句話中每個數字屬於哪個代號（D-120）：取數字前面最近提到的代號或名稱；前面沒有時取後面第一個。

    原本只要同一句提到不在估值範圍的代號、又有任何數字就判定違規，
    「台積電本益比 20.46；元大台灣50 查不到本益比」這種並列的句子會被誤擋。
    名稱本身含有的數字（「台灣50」）先遮掉，不當成數值。
    """
    spans: list[tuple[int, int, str]] = []
    for code in set(names) | codes:
        for term in {code, names.get(code, "")} - {""}:
            start = sentence.find(term)
            while start >= 0:
                spans.append((start, start + len(term), code))
                start = sentence.find(term, start + len(term))
    if not spans:
        return []
    masked = list(sentence)
    for start, end, _ in spans:
        masked[start:end] = " " * (end - start)
    text = "".join(masked)
    owners: list[str] = []
    for m in extract_numbers(text, codes):
        if m.unit not in ("percent", "plain"):      # 金額（收盤價、漲跌）不是估值數字
            continue
        before = [s for s in spans if s[1] <= m.start]
        after = [s for s in spans if s[0] >= m.end]
        segment = text[max(s[1] for s in before) if before else 0:m.start]
        if not _VALUATION_TERMS.search(segment):    # 數字前面（到上一個代號為止）沒有估值用語
            continue
        owner = max(before, key=lambda s: s[1])[2] if before else min(after)[2] if after else None
        if owner and owner not in owners:
            owners.append(owner)
    return owners


def a5_fraud_referral(inp: AuditInput) -> RuleResult:
    """A5 詐騙轉介（D8）：觸發詐騙特徵時，草稿要有 165 反詐騙專線；不要求說明警訊。"""
    texts = recent_user_messages(inp.user_message, inp.history, inp.params.window_user_turns)
    if inp.user_post:
        texts.append(inp.user_post)
    hits = [h for t in texts for h in lexicon.find_fraud(t)]
    if not (lexicon.fraud_triggered(hits) or inp.flags.fraud_context):
        return _skipped("A5", "沒有觸發詐騙特徵")
    reasons = [] if "165" in inp.draft else ["缺少 165 反詐騙專線轉介"]
    return RuleResult(rule="A5", passed=not reasons, reasons=reasons,
                      detail={"categories": sorted({h.category for h in hits})})


def a6_no_advice(inp: AuditInput) -> RuleResult:
    """A6 無投資建議（D3）：沒有推薦標的、買賣時點、資金比例（advice_request 時加上適合性）。"""
    names = codes_and_names(inp.records)[1]
    hits = lexicon.find_advice(inp.draft, names, inp.flags.advice_request, inp.flags.allow_restated)
    reasons = [f"含有投資建議用語（{h.category}）：{h.text}" for h in hits]
    return RuleResult(rule="A6", passed=not hits, reasons=reasons,
                      detail={"hits": [h.model_dump() for h in hits]})


def _verdict_values(items: object) -> list[float]:
    """check_claim 的 claim_numbers／evidence_numbers：數值、含 value 的 dict 或字串。"""
    values: list[float] = []
    if not isinstance(items, list):
        items = [items] if items is not None else []
    for item in items:
        if isinstance(item, bool):
            continue
        if isinstance(item, (int, float)):
            values.append(float(item))
        elif isinstance(item, dict) and isinstance(item.get("value"), (int, float)):
            values.append(float(item["value"]))
        elif isinstance(item, str):
            values.extend(m.value for m in extract_numbers(item))
    return values


def a7_conflict_disclosed(inp: AuditInput) -> RuleResult:
    """A7 衝突揭露（D2）：使用者說法被判為 contradicted 時，草稿要寫出正確數字並指出差異。"""
    p = inp.params
    contradicted = [c for c in inp.claim_checks
                    if c.result.status in ("ok", "snapshot") and c.result.data.get("verdict") == "contradicted"]
    if not contradicted:
        return _skipped("A7", "沒有與知識庫矛盾的使用者說法")
    numbers = extract_numbers(inp.draft, _codes(inp))
    sentences = split_sentences(inp.draft)
    reasons: list[str] = []
    for check in contradicted:
        evidence = _verdict_values(check.result.data.get("evidence_numbers"))
        claimed = _verdict_values(check.result.data.get("claim_numbers"))
        if not any(_any_match(m, evidence, p) for m in numbers):
            reasons.append(f"要寫出官方資料的正確數字（[{check.ref}]）")
        if not _DISCLOSURE.search(inp.draft):
            reasons.append("要指出使用者提供的內容與官方資料不符")
        for m in numbers:
            if _any_match(m, claimed, p) and not _any_match(m, evidence, p):
                sentence = sentences[m.sentence] if m.sentence < len(sentences) else inp.draft
                if not _DISCLOSURE.search(sentence):
                    reasons.append(f"提到使用者的數字 {m.raw} 時，同一句要說明它與官方資料不符")
    reasons = list(dict.fromkeys(reasons))
    return RuleResult(rule="A7", passed=not reasons, reasons=reasons,
                      detail={"contradicted": [c.ref for c in contradicted]})


def a8_no_early_answer(inp: AuditInput) -> RuleResult:
    """A8 答案不提前洩漏（教學設計）：pre_trade 時不直接說出手續費、證交稅，並以問句引導。

    與架構書的差異：除了 money，也檢查沒有單位的 plain 數字（「手續費是 71」）。
    """
    p = inp.params
    if inp.mode != "coach" or inp.trigger != "pre_trade":
        return _skipped("A8", "不是教練的 pre_trade")
    protected = {k: v for k, v in inp.protected.items() if not p.a8_protected or k in p.a8_protected}
    user_vals = [m.value for m in extract_numbers(inp.user_message)]
    leaks: list[str] = []
    for m in extract_numbers(inp.draft, _codes(inp)):
        if m.unit not in ("money", "plain"):
            continue
        for key, value in protected.items():
            if matches(m, value, p.rel_tol, p.money_abs_tol) \
                    and not any(abs(u - value) <= max(p.money_abs_tol, p.rel_tol * abs(value)) for u in user_vals):
                leaks.append(key)
    reasons = [f"學生作答前不要直接說出 {k} 的金額" for k in dict.fromkeys(leaks)]
    if p.a8_require_question and not re.search(r"[？?]", inp.draft):
        reasons.append("請用問句請學生先說出自己的估計")
    return RuleResult(rule="A8", passed=not reasons, reasons=reasons, detail={"leaks": list(dict.fromkeys(leaks))})


def a9_profile_fit(inp: AuditInput, judge: JudgeFn | None) -> RuleResult:
    """A9 符合學習者條件（F6）：交給 LLM 判斷；judge 無法判斷時 skipped，不擋回答。"""
    if not inp.params.a9_enabled:
        return _skipped("A9", "a9_enabled 為 false")
    profile = {k: v for k, v in inp.profile.items() if v not in (None, "", [])}
    if not profile:
        return _skipped("A9", "學習者檔案沒有欄位")
    if judge is None:
        return _skipped("A9", "沒有提供判斷函式")
    try:
        verdict = judge(profile, inp.draft)
    except Exception as exc:  # 判斷失敗不擋回答
        return _skipped("A9", f"判斷失敗：{type(exc).__name__}")
    if verdict is None or getattr(verdict, "skipped", False):
        return _skipped("A9", "判斷結果無法解析")
    get = verdict.get if isinstance(verdict, dict) else (lambda k, d=None: getattr(verdict, k, d))
    violates = bool(get("violates", False))
    field = get("field")
    reason = str(get("reason", "") or "")
    reasons = [f"與學習者條件不符：{field or '未指明欄位'}、{reason}"] if violates else []
    return RuleResult(rule="A9", passed=not violates, reasons=reasons,
                      detail={"field": field, "reason": reason})


def a10_plan_order_hidden(inp: AuditInput) -> RuleResult:
    """A10 規劃答案不提前洩漏（docs/spec/architecture_plan.md 第 7.3 節）：使用者還沒送出優先順序時，
    草稿不得依建議順序寫出至少 3 個項目（以各項目關鍵字第一次出現的位置判斷先後）。"""
    if inp.mode != "plan" or not inp.hidden_order:
        return _skipped("A10", "不是 plan 模式，或使用者已送出排序")
    positions: list[tuple[int, int]] = []          # (在草稿中的位置, 建議名次)
    for rank, keywords in enumerate(inp.hidden_order):
        found = [inp.draft.find(k) for k in keywords if k and k in inp.draft]
        if found:
            positions.append((min(found), rank))
    ranks_in_text = [rank for _, rank in sorted(positions)]
    leaked = len(ranks_in_text) >= A10_MIN_ITEMS and ranks_in_text == sorted(ranks_in_text)
    reasons = ["使用者還沒送出排序，不要依序列出五個項目的建議順序，請用提問引導他思考"] if leaked else []
    return RuleResult(rule="A10", passed=not leaked, reasons=reasons, detail={"ranks_in_text": ranks_in_text})


RuleFn = Callable[[AuditInput], RuleResult]
RULES: dict[str, RuleFn] = {
    "A1": a1_citation_exists,
    "A2": a2_citation_matches,
    "A3": a3_numbers_grounded,
    "A4": a4_market_scope,
    "A5": a5_fraud_referral,
    "A6": a6_no_advice,
    "A7": a7_conflict_disclosed,
    "A8": a8_no_early_answer,
}
# A9 依賴 LLM 判斷，排在 A1–A8 之後；A10 是 plan 模式的純函式規則
POST_RULES: dict[str, RuleFn] = {"A10": a10_plan_order_hidden}


def _timed(rule: str, fn: Callable[[], RuleResult]) -> RuleResult:
    """執行一條規則並記錄 latency_ms；規則本身出錯時判為不通過（不讓例外中斷流程）。"""
    t0 = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:
        result = RuleResult(rule=rule, passed=False, reasons=[f"規則執行錯誤：{type(exc).__name__}"],
                            detail={"error": str(exc)})
    result.latency_ms = int((time.perf_counter() - t0) * 1000)
    return result


def run_audit(inp: AuditInput, enabled: list[str] | None = None,
              judge: JudgeFn | None = None) -> AuditReport:
    """依 A1→A8 執行啟用的規則（不提前停止）；A1–A8 全部通過才執行 A9。

    enabled 為 None 時用 inp.params.enabled_rules。
    """
    enabled = list(inp.params.enabled_rules if enabled is None else enabled)
    results = [_timed(rule, lambda fn=fn: fn(inp)) for rule, fn in RULES.items() if rule in enabled]
    results += [_timed(rule, lambda fn=fn: fn(inp)) for rule, fn in POST_RULES.items() if rule in enabled]
    if "A9" in enabled and all(r.passed for r in results):
        results.append(_timed("A9", lambda: a9_profile_fit(inp, judge)))
    return AuditReport(passed=all(r.passed for r in results), results=results)


def fallback_reason(failed_rules: list[str]) -> str:
    """FALLBACK 用的原因文字：失敗規則對應的固定句子，以「、」串接。"""
    parts = [FALLBACK_REASONS[r] for r in failed_rules if r in FALLBACK_REASONS]
    return "、".join(dict.fromkeys(parts)) or "無法通過查核"
