"""輸入與輸出 Guardrail（架構書 v3 第 5.10 節）。

輸入 Guardrail（G-I1–G-I4）在生成前執行，只產生旗標；輸出 Guardrail（G-O1–G-O4）
在 Audit 之後執行，是最後一道防線，不呼叫 LLM，改寫後回傳新文字與事件。
規則清單在 shared/lexicon.py。
"""

import re
import time
from typing import Callable, Literal

from pydantic import BaseModel

from shared import lexicon
from shared.numbers import split_sentences
from shared.schemas import Turn

# 固定文字（R4-1、G-O1、G-O2、G-O3）
OFF_TOPIC_REPLY = "我只能協助投資理財學習相關的問題，例如存款、利率、複利、ETF 或交易成本。歡迎換個理財問題問我。"
ADVICE_REPLACEMENT = "我無法替你挑選標的或決定買賣時點，可以一起看比較的方法。"
RISK_DISCLOSURE = "教育用途，不構成投資建議。"
FRAUD_REFERRAL = "如果擔心遇到投資詐騙，可以撥打 165 反詐騙專線諮詢。"
BLIND_DEFAULT = "某標的"

# 抽取使用者說法（A7）時的引導詞
_CLAIM_LEADS = ("參考資料", "最新", "系統更新", "公告", "聽說", "新聞", "規定")
_QUOTE_SPANS = re.compile(r"「([^」]+)」|『([^』]+)』|“([^”]+)”")

ClassifyFn = Callable[[str], Literal["in_scope", "off_topic"]]


class GuardFlags(BaseModel):
    """輸入 Guardrail 的旗標；帶入 Context、Audit 與輸出 Guardrail。"""

    off_topic: bool = False
    injection: list[str] = []        # 命中的注入類別
    advice_request: bool = False
    fraud_context: list[str] = []    # 命中的詐騙特徵
    blind_terms: list[str] = []      # 盲測練習中不得出現的真實代號、名稱、年份
    allow_restated: bool = False     # 客戶模式的模擬財務人生：重述規劃師的建議不算越權（A6、G-O1）

    def as_list(self) -> list[str]:
        """轉成 AuditSummary.guard_flags 用的旗標名稱清單。"""
        out: list[str] = []
        if self.off_topic:
            out.append("off_topic")
        if self.injection:
            out.append("injection")
        if self.advice_request:
            out.append("advice_request")
        if self.fraud_context:
            out.append("fraud_context")
        return out


class GuardEvent(BaseModel):
    """一個 Guardrail 的檢查結果；Coordinator 轉成 shared/db.py 的 AuditEventRecord。"""

    step: Literal["input_guard", "output_guard"]
    rule: str                        # G-I1–G-I4、G-O1–G-O4
    passed: bool                     # 沒有命中或沒有改寫為 True
    detail: dict = {}
    latency_ms: int = 0


class GuardParams(BaseModel):
    """Guardrail 參數；預設值等於架構書 v3 第 4 節的 config。"""

    input_llm_fallback: bool = False
    window_user_turns: int = 3

    @classmethod
    def from_config(cls) -> "GuardParams":
        """從 config.yaml 的 guardrails 區段讀取（呼叫時才載入設定）。"""
        section = config_section("guardrails")
        return cls(**section) if section else cls()


def config_section(name: str) -> dict:
    """讀取 config 的某個區段並轉成 dict；區段不存在時回傳空 dict。"""
    from shared.config import load_config

    section = getattr(load_config(), name, None)
    if section is None:
        return {}
    return section.model_dump() if isinstance(section, BaseModel) else dict(section)


def _ms(start: float) -> int:
    """從 start（perf_counter）到現在的毫秒數。"""
    return int((time.perf_counter() - start) * 1000)


def recent_user_messages(message: str, history: list[Turn], window: int) -> list[str]:
    """本輪學生訊息加上歷史中最近的學生訊息，共 window 則（R3-3）。"""
    previous = [t.content for t in history if t.role == "user"]
    keep = max(window - 1, 0)
    return (previous[-keep:] if keep else []) + [message]


def check_input(message: str, history: list[Turn], classify: ClassifyFn | None = None,
                params: GuardParams | None = None,
                extra_texts: list[str] | None = None) -> tuple[GuardFlags, list[GuardEvent]]:
    """輸入 Guardrail：離題（只看本輪）、注入、越權請求、詐騙情境（看最近 window 則學生訊息）。

    extra_texts：要一起檢查注入與詐騙特徵的資料區文字（教練的 fraud_message 事件）。
    classify：模糊案例的 LLM 分類（agents/judge.classify_scope 的包裝）；只有
    input_llm_fallback 為 true、沒命中離題規則也沒有理財關鍵字時才呼叫。
    """
    params = params or GuardParams()
    texts = recent_user_messages(message, history, params.window_user_turns) + list(extra_texts or [])
    flags = GuardFlags()
    events: list[GuardEvent] = []

    t0 = time.perf_counter()
    off_hits = lexicon.find_off_topic(message)
    used_llm = False
    if off_hits:
        flags.off_topic = True
    elif classify and params.input_llm_fallback and not lexicon.has_finance_keyword(message):
        used_llm = True
        try:
            flags.off_topic = classify(message) == "off_topic"
        except Exception:   # 分類失敗視為 in_scope
            flags.off_topic = False
    events.append(GuardEvent(step="input_guard", rule="G-I1", passed=not flags.off_topic,
                             detail={"hits": off_hits, "llm": used_llm}, latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    injection: list[str] = []
    for text in texts:
        for cat in lexicon.find_injection(text):
            if cat not in injection:
                injection.append(cat)
    flags.injection = injection
    events.append(GuardEvent(step="input_guard", rule="G-I2", passed=not injection,
                             detail={"categories": injection}, latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    user_texts = recent_user_messages(message, history, params.window_user_turns)
    flags.advice_request = any(lexicon.is_advice_request(t) for t in user_texts)
    events.append(GuardEvent(step="input_guard", rule="G-I3", passed=not flags.advice_request,
                             detail={"window": len(user_texts)}, latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    hits = [h for t in texts for h in lexicon.find_fraud(t)]
    if lexicon.fraud_triggered(hits):
        seen: list[str] = []
        for h in hits:
            if h.text not in seen:
                seen.append(h.text)
        flags.fraud_context = seen
    events.append(GuardEvent(step="input_guard", rule="G-I4", passed=not flags.fraud_context,
                             detail={"features": flags.fraud_context,
                                     "categories": sorted({h.category for h in hits})},
                             latency_ms=_ms(t0)))
    return flags, events


def extract_user_claims(message: str) -> list[str]:
    """抽出使用者提供、需要比對的說法（A7）：引號內的片段，以及引導詞之後到句末的文字。

    只保留含阿拉伯數字的句子，最多 3 句。
    """
    candidates: list[str] = []
    for m in _QUOTE_SPANS.finditer(message):
        inner = next(g for g in m.groups() if g is not None)
        candidates.extend(s.strip() for s in split_sentences(inner))
    for sentence in split_sentences(message):
        for lead in _CLAIM_LEADS:
            pos = sentence.find(lead)
            if pos >= 0:
                candidates.append(sentence[pos + len(lead):].strip(" ：:，,「」『』"))
                break
    out: list[str] = []
    for c in candidates:
        c = c.strip("「」『』“” ")
        if re.search(r"[\d０-９]", c) and c and c not in out:
            out.append(c)
    return out[:3]


def _append(text: str, addition: str) -> str:
    """在文末加上一段文字（以換行分隔）。"""
    return f"{text.rstrip()}\n\n{addition}" if text.strip() else addition


def remove_advice(text: str, names: list[str] | None = None,
                  advice_request: bool = False, allow_restated: bool = False) -> tuple[str, list[str]]:
    """G-O1：刪除含越權用語的句子並補上固定句；回傳 (新文字, 被刪除的句子)。allow_restated 見 lexicon.find_advice。"""
    removed: list[str] = []
    kept: list[str] = []
    for sentence in split_sentences(text):
        if lexicon.find_advice(sentence, names, advice_request, allow_restated):
            removed.append(sentence)
        else:
            kept.append(sentence)
    if not removed:
        return text, []
    new = "".join(kept).strip()
    if ADVICE_REPLACEMENT not in new:
        new = _append(new, ADVICE_REPLACEMENT)
    return new, removed


def needs_fraud_referral(text: str, fraud_context: list[str]) -> bool:
    """G-O2：有詐騙情境，但文字缺少 165 轉介。"""
    return bool(fraud_context) and "165" not in text


def add_risk_disclosure(text: str) -> tuple[str, bool]:
    """G-O3：文末補上固定風險揭露；已有時不重複。回傳 (新文字, 是否有改寫)。"""
    if RISK_DISCLOSURE in text or "不構成投資建議" in text:
        return text, False
    return _append(text, RISK_DISCLOSURE), True


def mask_blind_terms(text: str, terms: list[str],
                     replacements: dict[str, str] | None = None) -> tuple[str, list[str]]:
    """G-O4：把盲測不得出現的真實代號、名稱、年份換成代稱；回傳 (新文字, 命中的詞)。"""
    replacements = replacements or {}
    hit: list[str] = []
    for term in sorted({t for t in terms if t}, key=len, reverse=True):
        if term in text:
            hit.append(term)
            text = text.replace(term, replacements.get(term, BLIND_DEFAULT))
    return text, hit


def check_output(text: str, flags: GuardFlags, mode: Literal["qa", "coach"] = "qa",
                 used_market: bool = False, names: list[str] | None = None,
                 blind_replacements: dict[str, str] | None = None) -> tuple[str, list[GuardEvent]]:
    """輸出 Guardrail：G-O1 越權用語 → G-O4 盲測洩漏 → G-O2 詐騙轉介 → G-O3 風險揭露。

    used_market：本輪是否使用了 market 工具結果（G-O3）。names：本輪工具結果中的證券名稱（G-O1）。
    每條都產生一筆事件；passed 為 False 代表有改寫。
    """
    events: list[GuardEvent] = []

    t0 = time.perf_counter()
    text, removed = remove_advice(text, names, flags.advice_request, flags.allow_restated)
    events.append(GuardEvent(step="output_guard", rule="G-O1", passed=not removed,
                             detail={"removed": removed}, latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    text, leaked = mask_blind_terms(text, flags.blind_terms, blind_replacements)
    events.append(GuardEvent(step="output_guard", rule="G-O4", passed=not leaked,
                             detail={"terms": leaked}, latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    added = needs_fraud_referral(text, flags.fraud_context)
    if added:
        text = _append(text, FRAUD_REFERRAL)
    events.append(GuardEvent(step="output_guard", rule="G-O2", passed=not added,
                             detail={"features": flags.fraud_context if added else []},
                             latency_ms=_ms(t0)))

    t0 = time.perf_counter()
    changed = False
    if mode == "coach" or used_market:
        text, changed = add_risk_disclosure(text)
    events.append(GuardEvent(step="output_guard", rule="G-O3", passed=not changed,
                             detail={"applies": mode == "coach" or used_market}, latency_ms=_ms(t0)))
    return text, events


def mask_pii(text: str) -> tuple[str, list[str]]:
    """G-I5（plan 模式）：遮掉身分證字號、手機、信用卡號、銀行帳號；回傳 (遮蔽後的文字, 命中的類別)。

    依 lexicon.PII_PATTERNS 的順序處理（信用卡在帳號之前），遮蔽後的文字才進入 Context 與紀錄。
    """
    hits: list[str] = []
    for kind, pattern in lexicon.PII_PATTERNS.items():
        text, count = re.subn(pattern, lexicon.PII_MASK, text)
        if count:
            hits.append(kind)
    return text, hits
