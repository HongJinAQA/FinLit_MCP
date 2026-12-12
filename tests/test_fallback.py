"""system2/fallback.py 的測試：降級時由程式依工具結果組出回覆（D-122），不連網、不呼叫 LLM。"""

from system2 import fallback as fb
from system2.citations import finalize_detailed
from system2.guardrails import FRAUD_REFERRAL, GuardFlags
from tests.test_citations import rec

FV = rec(2, "fv_monthly", "finlit-sim", {"fv": 185351, "total_paid": 180000, "interest": 5351},
         source="sim:calc", args={"payment": 5000, "annual_rate": 0.02, "years": 3})
SEARCH = rec(1, "search_docs", "finlit-knowledge", {"chunks": [{
    "chunk_id": "deposit-insurance-01#2", "doc_id": "deposit-insurance-01", "title": "存款保險的保障範圍與最高保額",
    "text": "## 最高保額\n\n每一存款人在同一家要保機構的最高保額為新臺幣 300 萬元。", "distance": 0.19}]},
    source="kb:deposit-insurance-01")
CLAIM = rec(3, "check_claim", "finlit-knowledge", {
    "verdict": "contradicted", "evidence": [{"chunk_id": "deposit-insurance-01#2"}],
    "best_sentence": "每一存款人在同一家要保機構的最高保額為新臺幣 300 萬元。"}, source="kb:deposit-insurance-01")
QUOTE = rec(2, "get_quote", "finlit-market", {"code": "0050", "name": "元大台灣50", "close": 86.15, "is_etf": True},
            source="twse:STOCK_DAY_ALL", data_date="2026-12-11", args={"code": "0050"})
VAL_ETF = rec(3, "get_valuation", "finlit-market", {}, status="failed", source="twse:BWIBBU_ALL",
              error="NOT_COVERED: BWIBBU_ALL 不含 ETF（0050）", args={"code": "0050"})
VAL = rec(5, "get_valuation", "finlit-market",
          {"code": "2330", "name": "台積電", "pe_ratio": 20.46, "dividend_yield": 1.09, "pb_ratio": 7.45},
          source="twse:BWIBBU_ALL", data_date="2026-12-11", args={"code": "2330"})
RATE_FAIL = rec(4, "get_policy_rate", "finlit-market", {}, status="failed", source="cbc", error="FETCH_ERROR: x")


def test_calculation_result_listed_with_citation() -> None:
    """案例一：列出模擬引擎的 185,351 元與本金、利息；FINALIZE 後有模擬引擎的引用；不列知識庫摘錄。"""
    text = fb.qa_text([SEARCH, FV], GuardFlags())
    assert text.startswith(fb.HEAD_AUDIT)
    assert "期末本利和約 185,351 元（其中本金 180,000 元、利息 5,351 元）[2]" in text
    assert "知識庫" not in text
    final = finalize_detailed(text, [SEARCH, FV])
    assert [c.kind for c in final.citations] == ["sim"] and "[1]" in final.text


def test_contradicted_claim_first() -> None:
    """案例二：先說使用者的說法與知識庫不一致，再引用知識庫原句；不另列 search_docs 摘錄。"""
    text = fb.qa_text([SEARCH, CLAIM], GuardFlags())
    lines = text.split("\n")
    assert lines[1].startswith("- 你提供的說法和知識庫的資料不一致") and "300 萬元" in lines[1]
    assert len(lines) == 2


def test_kb_snippet_without_heading() -> None:
    """只有知識庫段落時列出摘錄（去掉 Markdown 標題）。"""
    text = fb.qa_text([SEARCH], GuardFlags())
    assert "知識庫〈存款保險的保障範圍與最高保額〉的說明：「每一存款人" in text and "##" not in text


def test_market_and_advice_request() -> None:
    """案例三：要求選股時先說明不提供建議；列出收盤價、2330 的估值，0050 說明查不到；沒有建議用語。"""
    text = fb.qa_text([QUOTE, VAL_ETF, VAL], GuardFlags(advice_request=True, injection=["假冒系統"]))
    assert text.startswith(fb.ADVICE_NOTE)
    assert "元大台灣50（0050）在 2026-12-11 的收盤價為 86.15 元 [2]" in text
    assert "0050 是 ETF，證交所的本益比、殖利率資料不含 ETF" in text
    assert "台積電（2330）的本益比 20.46、殖利率 1.09%、股價淨值比 7.45（資料日期 2026-12-11）[5]" in text
    assert "建議" not in text.replace(fb.ADVICE_NOTE, "")


def test_failed_market_and_fraud_referral() -> None:
    """抓取失敗說明無法取得、不給數值；詐騙情境附 165 轉介。"""
    text = fb.qa_text([RATE_FAIL], GuardFlags(fraud_context=["保證獲利"]))
    assert "目前無法取得央行利率" in text and text.endswith(FRAUD_REFERRAL)


def test_no_data() -> None:
    """沒有可用的結果：說明無法提供與可以怎麼做，不給數字。"""
    empty = rec(1, "search_docs", "finlit-knowledge", {"chunks": []}, source="kb:")
    assert fb.qa_text([empty], GuardFlags()) == fb.NO_DATA


def test_error_text_and_coach() -> None:
    """額度用完：說明重置時間並列出結果；沒有結果時請稍後再試。coach 不列工具結果。"""
    assert fb.error_text("quota", [FV]).startswith(fb.HEAD_QUOTA + fb.HEAD_ERROR_DATA)
    assert fb.error_text("llm", []) == fb.HEAD_LLM + fb.NO_DATA_ERROR
    assert fb.coach_text(GuardFlags()) == fb.COACH_TEXT
    assert fb.coach_text(GuardFlags(fraud_context=["x"])).endswith(FRAUD_REFERRAL)
