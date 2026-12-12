"""優雅降級：草稿通不過查核、或 LLM 無法使用時的回覆（決策 D-122）。

原本的降級只回一句「我無法確認這個答案（原因：……）」，使用者什麼資訊都拿不到。
這裡改由程式依答案卷的工具結果組出回覆：計算結果、知識庫段落、市場資料與「查不到」的說明，
並標上工具的 ref 編號，由 FINALIZE 換成系統產生的引用。數字全部直接取自工具結果，不經過 LLM，
所以不需要再查核；沒有可用的結果時，只說明無法提供與可以怎麼做，不給任何數字。

只用在 qa 模式；coach（盲測練習）不列工具結果，避免洩漏答案與真實行情。
"""

from shared.schemas import ToolCallRecord
from system2.citations import record_kind
from system2.guardrails import FRAUD_REFERRAL, GuardFlags

MAX_ITEMS = 5
SNIPPET_CHARS = 120
HEAD_AUDIT = "這題我寫出的說明沒有通過系統的數字與來源檢查。為了不給你錯的資訊，以下直接列出系統查到的資料："
HEAD_QUOTA = "今天的 AI 免費額度已經用完（台灣時間早上 8 點重置），"
HEAD_LLM = "AI 服務暫時沒有回應，"
HEAD_ERROR_DATA = "以下先列出系統查到的資料："
NO_DATA = ("這題我暫時無法給出經過查核的回答，為了不給你錯的資訊，先不提供數字。"
           "你可以換個方式問，例如寫出具體的金額、利率與期間；法規與利率也可以到主管機關或銀行的官方網站查詢。")
NO_DATA_ERROR = "請稍後再試一次。"
ADVICE_NOTE = "我不能替你決定買哪一檔，也不提供買賣建議。"
COACH_TEXT = "這次的說明沒有通過系統檢查。請先參考畫面上的帳戶數字與試算結果，或換個方式再問我一次。"
SIM_FAILED = "這個試算的條件超出工具可以計算的範圍，請確認金額、利率與期間是否合理。"
RATE_LABELS = {"rediscount": "重貼現率", "secured": "擔保放款融通利率", "short_term": "短期融通利率"}


def _money(value: float) -> str:
    """金額：千分位、取整數。"""
    return f"{value:,.0f} 元"


def _pct(value: float) -> str:
    """比例（小數）轉成百分比文字，最多兩位小數、去掉多餘的 0。"""
    text = f"{value * 100:.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _num(value: object) -> str:
    """一般數值：整數不帶小數點。"""
    if isinstance(value, (int, float)) and float(value).is_integer():
        return f"{int(value):,}"
    return f"{value}"


def _ok(rec: ToolCallRecord) -> bool:
    """結果可用（ok 或 snapshot）。"""
    return rec.result.status in ("ok", "snapshot")


def _sim_item(rec: ToolCallRecord) -> str | None:
    """模擬引擎計算結果的一行。"""
    a, d = rec.args, rec.result.data
    tag = f" [{rec.ref}]"
    if rec.tool == "fv_monthly":
        when = "月初" if a.get("timing") == "begin" else "月底"
        return (f"依模擬引擎試算：每月{when}存 {_money(a['payment'])}、年利率 {_pct(a['annual_rate'])}、"
                f"存 {_num(a['years'])} 年，期末本利和約 {_money(d['fv'])}"
                f"（其中本金 {_money(d['total_paid'])}、利息 {_money(d['interest'])}）[{rec.ref}]。")
    if rec.tool == "recovery_gain":
        return f"下跌 {_pct(-a['drawdown'])} 之後，要上漲約 {_pct(d['gain'])} 才能回到原點{tag}。"
    if rec.tool == "annualized_return":
        return (f"從 {_money(a['start_value'])} 變成 {_money(a['end_value'])}、經過 {_num(a['months'])} 個月："
                f"累積報酬率約 {_pct(d['cum_return'])}、年化報酬率約 {_pct(d['annualized'])}{tag}。")
    if rec.tool == "required_annual_rate":
        return (f"每月存 {_money(a['payment'])}、{_num(a['years'])} 年要達到 {_money(a['target_fv'])}，"
                f"需要的年報酬率約 {_pct(d['annual_rate'])}{tag}。")
    if rec.tool == "trade_cost":
        side = "買進" if a.get("side") == "buy" else "賣出"
        return (f"{side} {_num(a['shares'])} 股、成交價 {_num(a['price'])} 元：成交金額 {_money(d['amount'])}、"
                f"手續費 {_money(d['fee'])}、證交稅 {_money(d['tax'])}{tag}。")
    return None


def _snippet(text: str) -> str:
    """知識庫段落的摘錄：去掉標題行，取前 SNIPPET_CHARS 字並停在句號。"""
    body = " ".join(line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    if len(body) <= SNIPPET_CHARS:
        return body
    cut = body[:SNIPPET_CHARS]
    end = cut.rfind("。")
    return cut[:end + 1] if end > 0 else cut + "……"


def _kb_item(rec: ToolCallRecord) -> str | None:
    """search_docs 最相關段落的摘錄。"""
    chunks = [c for c in rec.result.data.get("chunks") or [] if isinstance(c, dict) and c.get("text")]
    if not chunks:
        return None
    top = min(chunks, key=lambda c: c.get("distance", 0) if isinstance(c.get("distance"), (int, float)) else 0)
    return f"知識庫〈{top.get('title', '')}〉的說明：「{_snippet(str(top['text']))}」[{rec.ref}]。"


def _claim_item(rec: ToolCallRecord) -> str | None:
    """check_claim 判定矛盾時的說明。"""
    data = rec.result.data
    if data.get("verdict") != "contradicted":
        return None
    sentence = data.get("best_sentence")
    evidence = f"知識庫的說明是：「{sentence}」[{rec.ref}]。" if sentence else ""
    return f"你提供的說法和知識庫的資料不一致，請以官方資料為準。{evidence}"


def _market_item(rec: ToolCallRecord) -> str | None:
    """市場資料的一行；查詢失敗時說明查不到。"""
    d, a = rec.result.data, rec.args
    code = a.get("code") or d.get("code") or ""
    label = f"{d['name']}（{code}）" if d.get("name") else code
    if not _ok(rec):
        error = rec.result.error or ""
        if rec.tool == "get_valuation" and error.startswith("NOT_COVERED"):
            return f"{code} 是 ETF，證交所的本益比、殖利率資料不含 ETF，所以查不到這些數字。"
        what = "央行利率" if rec.tool == "get_policy_rate" else f"{code} 的市場資料"
        return f"目前無法取得{what}，請稍後再試，或到證交所、中央銀行網站查詢。"
    date = rec.result.data_date or ""
    if rec.tool == "get_quote":
        return f"{label}在 {date} 的收盤價為 {_num(d['close'])} 元 [{rec.ref}]。"
    if rec.tool == "get_valuation":
        parts = [f"本益比 {_num(d['pe_ratio'])}" if d.get("pe_ratio") is not None else "",
                 f"殖利率 {_num(d['dividend_yield'])}%" if d.get("dividend_yield") is not None else "",
                 f"股價淨值比 {_num(d['pb_ratio'])}" if d.get("pb_ratio") is not None else ""]
        parts = [p for p in parts if p]
        return f"{label}的{'、'.join(parts)}（資料日期 {date}）[{rec.ref}]。" if parts else None
    if rec.tool == "get_policy_rate":
        rates = [f"{RATE_LABELS.get(k, k)} {_num(v)}%" for k, v in (d.get("rates") or {}).items() if v is not None]
        return f"中央銀行 {date} 調整後的利率：{'、'.join(rates)} [{rec.ref}]。" if rates else None
    return None


def data_items(records: list[ToolCallRecord]) -> list[str]:
    """依答案卷的順序列出可以直接告訴使用者的資料（最多 MAX_ITEMS 行）。

    有計算結果時不列知識庫摘錄（避免把不相關的段落混進來）；有矛盾判定時不另列 search_docs。
    """
    items: list[str] = []
    claims = [i for r in records if r.tool == "check_claim" and _ok(r) for i in [_claim_item(r)] if i]
    has_sim = any(record_kind(r) == "sim" and _ok(r) for r in records)
    sim_failed = False
    for rec in records:
        kind = record_kind(rec)
        item: str | None = None
        if kind == "sim":
            if _ok(rec):
                item = _sim_item(rec)
            elif not sim_failed:
                item, sim_failed = SIM_FAILED, True
        elif kind == "market" and rec.tool != "resolve_name":
            item = _market_item(rec)
        elif kind == "kb" and rec.tool == "search_docs" and _ok(rec) and not has_sim and not claims:
            item = _kb_item(rec)
        if item and item not in items:
            items.append(item)
    items = claims[:1] + items
    return items[:MAX_ITEMS]


def _compose(head: str, items: list[str], empty: str, flags: GuardFlags | None) -> str:
    """組出回覆：建議請求的說明、開頭、資料清單，詐騙情境附 165 轉介。"""
    parts: list[str] = []
    if flags is not None and flags.advice_request:
        parts.append(ADVICE_NOTE)
    if items:
        parts.append(head + "\n" + "\n".join(f"- {item}" for item in items))
    else:
        parts.append(empty)
    text = "\n\n".join(parts)
    if flags is not None and flags.fraud_context:
        text = f"{text}\n\n{FRAUD_REFERRAL}"
    return text


def qa_text(records: list[ToolCallRecord], flags: GuardFlags | None) -> str:
    """qa 模式草稿通不過查核時的回覆。"""
    return _compose(HEAD_AUDIT, data_items(records), NO_DATA, flags)


def coach_text(flags: GuardFlags | None) -> str:
    """coach 模式的降級回覆：不列工具結果（盲測）。"""
    return _compose("", [], COACH_TEXT, flags)


def error_text(kind: str, records: list[ToolCallRecord]) -> str:
    """LLM 無法使用時的回覆：kind 為 quota（額度用完）或 llm（沒有回應）；有工具結果時照樣列出。"""
    head = HEAD_QUOTA if kind == "quota" else HEAD_LLM
    items = data_items(records)
    if not items:
        return head + NO_DATA_ERROR
    return head + HEAD_ERROR_DATA + "\n" + "\n".join(f"- {i}" for i in items)
