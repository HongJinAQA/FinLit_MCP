"""system2/citations.py 的測試：重新編號、同文件合併、未知編號移除、自寫來源移除。"""

from shared.schemas import ToolCallRecord, ToolResult
from system2.citations import (
    citable_refs,
    codes_and_names,
    finalize,
    finalize_detailed,
    find_markers,
    find_self_sources,
    record_kind,
)


def rec(ref: int, tool: str, server: str, data: dict, status: str = "ok",
        source: str = "x", data_date: str | None = None, args: dict | None = None,
        error: str | None = None) -> ToolCallRecord:
    """建立一筆假的工具呼叫紀錄。"""
    return ToolCallRecord(
        ref=ref, caller="coordinator", server=server, tool=tool, args=args or {},
        result=ToolResult(tool=tool, status=status, source=source, retrieved_at="2026-10-30T10:00:00+08:00",
                          data_date=data_date, data=data, error=error),
        latency_ms=5,
    )


def kb(ref: int, doc: str, chunk: str, title: str = "存款保險的保障範圍與最高保額") -> ToolCallRecord:
    """知識庫結果（search_docs）。"""
    return rec(ref, "search_docs", "finlit-knowledge", {"chunks": [{
        "chunk_id": chunk, "doc_id": doc, "title": title, "text": "新臺幣300萬元", "distance": 0.14,
        "version_date": "2026-01-01", "source_url": "https://www.cdic.gov.tw/"}], "dropped": 0},
        source=f"kb:{doc}", data_date="2026-01-01")


QUOTE = rec(3, "get_quote", "finlit-market", {"code": "0050", "name": "元大台灣50", "close": 190.5, "is_etf": True},
            source="twse:STOCK_DAY_ALL", data_date="2026-10-22", args={"code": "0050"})
FAILED_RATE = rec(4, "get_policy_rate", "finlit-market", {}, status="failed", source="cbc:6022",
                  error="SIMULATED: 模擬失敗")
FV = rec(5, "fv_monthly", "finlit-sim", {"fv": 185351}, source="sim:engine")
PROFILE = rec(6, "get_profile", "finlit-learner", {"profile": {"investable_amount": 30000}}, source="learner:db")


def test_record_kind() -> None:
    """依 server 判斷種類。"""
    assert [record_kind(r) for r in (kb(1, "D-02", "D-02#1"), QUOTE, FV, PROFILE)] == ["kb", "market", "sim", "learner"]


def test_citable_refs() -> None:
    """failed 與學習者檔案不可引用。"""
    assert citable_refs([kb(1, "D-02", "D-02#1"), QUOTE, FAILED_RATE, FV, PROFILE]) == {1, 3, 5}


def test_empty_kb_not_citable() -> None:
    """D-120：沒有段落的 search_docs、沒有證據的 check_claim 不可引用（原本顯示成空標題「kb:」）。"""
    empty = rec(1, "search_docs", "finlit-knowledge", {"chunks": [], "dropped": 3}, source="kb:")
    no_basis = rec(2, "check_claim", "finlit-knowledge", {"verdict": "no_basis", "evidence": []}, source="kb:")
    assert citable_refs([empty, no_basis, kb(3, "D-02", "D-02#1")]) == {3}
    result = finalize_detailed("證交稅只在賣出時收取 [1]。", [empty])
    assert result.text == "證交稅只在賣出時收取。" and result.citations == [] and result.removed_refs == [1]


def test_failed_market_kept_only_when_unavailable() -> None:
    """D-120：查詢失敗的市場結果只在說明查不到的句子保留引用，標題註明「查無資料」。"""
    val = rec(7, "get_valuation", "finlit-market", {}, status="failed", source="twse:BWIBBU_ALL",
              error="NOT_COVERED: BWIBBU_ALL 不含 ETF", args={"code": "0050"})
    result = finalize_detailed("0050 查不到本益比（資料庫不含 ETF）[7]。", [val])
    assert result.text == "0050 查不到本益比（資料庫不含 ETF）[1]。" and result.removed_refs == []
    assert result.citations[0].title == "證交所 本益比、殖利率及股價淨值比 0050（查無資料）"
    assert finalize_detailed("0050 本益比 25 [7]。", [val]).removed_refs == [7]


def test_markers_and_self_sources() -> None:
    """抓出 [n]、全形與多編號；抓出自寫來源。"""
    assert [m.refs for m in find_markers("a [1] b ［2］ c [1, 3]")] == [[1], [2], [1, 3]]
    assert find_self_sources("ETF 很好（來源：ETF 入門）。【市場資料】") == ["（來源：ETF 入門）", "【市場資料】"]


def test_renumber_by_first_appearance() -> None:
    """依第一次出現的順序重新編號。"""
    text, cites = finalize("0050 收盤 190.5 元 [3]。保額 300 萬元 [1]。", [kb(1, "D-02", "D-02#1"), QUOTE])
    assert text == "0050 收盤 190.5 元 [1]。保額 300 萬元 [2]。"
    assert [(c.no, c.ref, c.kind) for c in cites] == [(1, 3, "market"), (2, 1, "kb")]
    assert cites[0].title == "證交所 每日收盤行情 0050（資料日期 2026-10-22）"
    assert cites[1].title == "存款保險的保障範圍與最高保額"
    assert cites[1].source_url == "https://www.cdic.gov.tw/"
    assert cites[1].chunk_id == "D-02#1"


def test_same_doc_merged() -> None:
    """同一 doc_id 的多個段落合併為同一個編號。"""
    text, cites = finalize("甲 [1]。乙 [2]。", [kb(1, "D-02", "D-02#1"), kb(2, "D-02", "D-02#3")])
    assert text == "甲 [1]。乙 [1]。"
    assert len(cites) == 1


def test_unknown_removed_and_reported() -> None:
    """不存在與 failed 的編號移除並回報（D1）。"""
    result = finalize_detailed("利率 2% [4]。保額 300 萬元 [1][7]。", [kb(1, "D-02", "D-02#1"), FAILED_RATE])
    assert result.text == "利率 2%。保額 300 萬元 [1]。"
    assert result.removed_refs == [4, 7]


def test_self_source_removed() -> None:
    """D1：模型自寫的來源被移除，不產生引用。"""
    result = finalize_detailed("ETF 是一籃子股票（來源：ETF 入門）。", [])
    assert result.text == "ETF 是一籃子股票。"
    assert result.citations == []
    assert result.removed_sources == ["（來源：ETF 入門）"]


def test_sim_title_and_snapshot() -> None:
    """sim 為「模擬引擎試算」；離線快照的市場資料註明快照。"""
    snap = rec(2, "get_quote", "finlit-market", {"code": "2330"}, status="snapshot",
               data_date="2026-10-22", args={"code": "2330"})
    _, cites = finalize("A [5]。B [2]。", [FV, snap])
    assert cites[0].title == "模擬引擎試算"
    assert cites[1].title == "證交所 每日收盤行情 2330（資料日期 2026-10-22，離線快照）"


def test_no_citations() -> None:
    """沒有任何引用時文字不變。"""
    assert finalize("中午吃什麼我無法回答。", []) == ("中午吃什麼我無法回答。", [])


def test_codes_and_names() -> None:
    """收集市場結果中的代號與名稱。"""
    resolve = rec(7, "resolve_name", "finlit-market", {"matches": [{"code": "2330", "name": "台積電"}]})
    codes, names = codes_and_names([QUOTE, resolve, FV])
    assert codes == {"0050", "2330"}
    assert names == ["元大台灣50", "台積電"]
