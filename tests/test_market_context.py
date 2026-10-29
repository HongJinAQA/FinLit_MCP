"""system1/market_context.py 的測試；單元測試以假的 httpx.get 取代連線，只有標記 live 的測試會連網。"""

from collections.abc import Callable, Iterator

import httpx
import pytest

import system1.market_context as market_context
from shared.config import load_config
from system1.market_context import SIMULATED, build_market_context

DAILY = [
    {"Date": "1151022", "Code": "0050", "Name": "元大台灣50", "TradeVolume": "132441805",
     "TradeValue": "14246779496", "OpeningPrice": "108.95", "HighestPrice": "109.15",
     "LowestPrice": "106.75", "ClosingPrice": "106.90", "Change": "-1.2500", "Transaction": "251808"},
    {"Date": "1151022", "Code": "2330", "Name": "台積電", "TradeVolume": "29796590",
     "TradeValue": "71536783195", "OpeningPrice": "2435.00", "HighestPrice": "2435.00",
     "LowestPrice": "2385.00", "ClosingPrice": "2385.00", "Change": "-35.0000", "Transaction": "291228"},
    {"Date": "1151022", "Code": "00878", "Name": "國泰永續高股息", "TradeVolume": "20903445",
     "TradeValue": "740205256", "OpeningPrice": "35.55", "HighestPrice": "35.57",
     "LowestPrice": "35.24", "ClosingPrice": "35.27", "Change": "-0.1200", "Transaction": "19826"},
    {"Date": "1151022", "Code": "006208", "Name": "富邦台50", "TradeVolume": "2513643",
     "TradeValue": "619987621", "OpeningPrice": "248.95", "HighestPrice": "249.90",
     "LowestPrice": "244.70", "ClosingPrice": "244.85", "Change": "-2.7500", "Transaction": "16305"},
]
VALUATION = [
    {"Date": "1151022", "Code": "2330", "Name": "台積電", "PEratio": "27.65", "DividendYield": "0.92",
     "PBratio": "9.61"},
]
RATES = [
    {"調整日期": "2023/3/24", "重貼現率": "1.875", "擔保放款融通利率": "2.25", "短期融通利率": "4.125"},
    {"調整日期": "2024/3/22", "重貼現率": "2", "擔保放款融通利率": "2.375", "短期融通利率": "4.25"},
]


class FakeGet:
    """假的 httpx.get：依網址結尾回傳假資料，並記下每次請求的網址。"""

    def __init__(self, error: Exception | None = None) -> None:
        """error 有值時，每次呼叫都丟出該例外。"""
        self.urls: list[str] = []
        self.error = error

    def __call__(self, url: str, timeout: float) -> httpx.Response:
        """模擬一次 GET 請求。"""
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        if url.endswith("STOCK_DAY_ALL"):
            data = DAILY
        elif url.endswith("BWIBBU_ALL"):
            data = VALUATION
        else:
            data = RATES
        return httpx.Response(200, json=data, request=httpx.Request("GET", url))


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰並清空設定與回應快取。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    market_context.clear_cache()
    yield
    load_config.cache_clear()
    market_context.clear_cache()


@pytest.fixture
def use_market(fake_env: None, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """回傳一個函式，用來覆寫 market 設定（例如 max_codes、simulate_failure）。"""

    def apply(**updates: object) -> None:
        """讓 market_context 讀到覆寫後的設定。"""
        cfg = load_config()
        patched = cfg.model_copy(update={"market": cfg.market.model_copy(update=updates)})
        monkeypatch.setattr(market_context, "load_config", lambda: patched)

    return apply


@pytest.fixture
def fake_get(fake_env: None, monkeypatch: pytest.MonkeyPatch) -> FakeGet:
    """以 FakeGet 取代 httpx.get。"""
    fake = FakeGet()
    monkeypatch.setattr(market_context.httpx, "get", fake)
    return fake


def test_only_codes_present_in_data_are_returned(
    use_market: Callable[..., None], fake_get: FakeGet
) -> None:
    """問題含 0050、2330、00878、006208、00679B 時，只回傳資料中存在的代號。"""
    use_market(max_codes=5)

    result = build_market_context("0050、2330、00878、006208、00679B 哪個比較適合新手？")

    assert result.error is None
    assert result.codes == ["0050", "2330", "00878", "006208"]
    assert "00679B" not in result.text
    lines = result.text.split("\n")
    assert len(lines) == 4
    assert lines[0] == (
        "0050 元大台灣50：日期 1151022、收盤價 106.90、漲跌 -1.2500、成交量 132441805、開盤價 108.95、"
        "最高價 109.15、最低價 106.75、成交金額 14246779496、成交筆數 251808"
    )
    assert lines[1].endswith("成交筆數 291228；本益比 27.65、殖利率 0.92、股價淨值比 9.61")


def test_max_codes_limits_existing_codes(fake_get: FakeGet) -> None:
    """依 config 的 max_codes（3）只處理前 3 個存在的代號。"""
    result = build_market_context("0050 2330 00878 006208")

    assert result.codes == ["0050", "2330", "00878"]


def test_amount_not_in_data_fetches_no_stock_data(fake_get: FakeGet) -> None:
    """「每月 5000 元」且 5000 不是上市代號時，不放任何股票資料。"""
    result = build_market_context("每月 5000 元要怎麼開始定期定額？")

    assert result == market_context.MarketContext(text="", codes=[], error=None)


def test_name_only_does_not_fetch(fake_get: FakeGet) -> None:
    """只有名稱「元大台灣50」時不做名稱比對，也不發出請求。"""
    result = build_market_context("元大台灣50 的殖利率是多少？")

    assert (result.codes, result.text, result.error) == ([], "", None)
    assert fake_get.urls == []


def _use_variant(monkeypatch: pytest.MonkeyPatch, variant: str, **market_updates: object) -> None:
    """讓 market_context 讀到指定的 baseline.variant（s1 或 s1plus），可同時覆寫 market 設定。"""
    cfg = load_config()
    patched = cfg.model_copy(
        update={
            "baseline": cfg.baseline.model_copy(update={"variant": variant}),
            "market": cfg.market.model_copy(update=market_updates),
        }
    )
    monkeypatch.setattr(market_context, "load_config", lambda: patched)


def test_s1plus_matches_security_name(fake_get: FakeGet, monkeypatch: pytest.MonkeyPatch) -> None:
    """S1+：「元大台灣50 的殖利率是多少？」以名稱比對找到 0050。"""
    _use_variant(monkeypatch, "s1plus")

    result = build_market_context("元大台灣50 的殖利率是多少？")

    assert result.error is None
    assert result.codes == ["0050"]
    assert result.text.startswith("0050 元大台灣50：")


def test_s1_does_not_match_security_name(fake_get: FakeGet, monkeypatch: pytest.MonkeyPatch) -> None:
    """S1：同一個問題找不到代號，維持原行為（不發出請求）。"""
    _use_variant(monkeypatch, "s1")

    result = build_market_context("元大台灣50 的殖利率是多少？")

    assert (result.codes, result.text, result.error) == ([], "", None)
    assert fake_get.urls == []


def test_s1plus_name_rules_and_max_codes(fake_get: FakeGet, monkeypatch: pytest.MonkeyPatch) -> None:
    """S1+：代號在前、名稱依出現順序在後並去除重複；不足 3 個字的名稱不比對；合計受 max_codes 限制。"""
    _use_variant(monkeypatch, "s1plus", max_codes=2)

    both = build_market_context("2330 和 國泰永續高股息、富邦台50、台積電 比較")
    short = build_market_context("台積 的本益比？")

    assert both.codes == ["2330", "00878"]
    assert short.codes == []
    assert short.error is None


def test_find_codes_by_name_orders_by_position() -> None:
    """名稱比對依名稱在問題中的位置排序。"""
    assert market_context.find_codes_by_name("富邦台50 跟 元大台灣50", DAILY) == ["006208", "0050"]


def test_code_attached_to_chinese_is_detected(fake_get: FakeGet) -> None:
    """代號緊接中文（例如「0050的」）也能偵測。"""
    assert build_market_context("0050的殖利率是多少？").codes == ["0050"]


def test_rate_keyword_adds_latest_cbc_row(fake_get: FakeGet) -> None:
    """問題含「重貼現率」時，text 含調整日期最新一筆央行利率資料列。"""
    result = build_market_context("重貼現率是多少？")

    assert result.error is None
    assert result.codes == []
    assert result.text == "央行貼放利率：調整日期 2024/3/22、重貼現率 2、擔保放款融通利率 2.375、短期融通利率 4.25"
    assert len(fake_get.urls) == 1


def test_timeout_returns_error_without_raising(fake_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 逾時時 text 為空、error 有值，不丟出例外。"""
    monkeypatch.setattr(market_context.httpx, "get", FakeGet(httpx.ReadTimeout("timed out")))

    result = build_market_context("0050 的殖利率是多少？")

    assert (result.text, result.codes) == ("", [])
    assert result.error == "ReadTimeout: timed out"


def test_empty_response_body_is_format_error(fake_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """回應 200 但內容為空（央行 CDN 曾出現）時視為格式不符，記在 error。"""

    def empty_get(url: str, timeout: float) -> httpx.Response:
        """回傳沒有內容的 200 回應。"""
        return httpx.Response(200, content=b"", request=httpx.Request("GET", url))

    monkeypatch.setattr(market_context.httpx, "get", empty_get)

    result = build_market_context("重貼現率是多少？")

    assert result.text == ""
    assert result.error is not None and result.error.startswith("ValueError")


def test_simulate_failure_sends_no_request(use_market: Callable[..., None], fake_get: FakeGet) -> None:
    """simulate_failure 為 true 時不發出請求，error 為 SIMULATED。"""
    use_market(simulate_failure=True)

    result = build_market_context("0050 的殖利率是多少？")

    assert (result.text, result.codes, result.error) == ("", [], SIMULATED)
    assert fake_get.urls == []


def test_disabled_returns_empty(use_market: Callable[..., None], fake_get: FakeGet) -> None:
    """enabled 為 false 時直接回傳空的結果。"""
    use_market(enabled=False)

    assert build_market_context("0050 重貼現率").model_dump() == {"text": "", "codes": [], "error": None}
    assert fake_get.urls == []


def test_cache_avoids_second_request_within_ttl(
    fake_get: FakeGet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cache_ttl_s 內第二次呼叫不再發出請求，超過後才重新抓取。"""
    clock = [1000.0]
    monkeypatch.setattr(market_context, "_now", lambda: clock[0])

    build_market_context("0050 的殖利率是多少？")
    assert len(fake_get.urls) == 2

    clock[0] += 3599
    build_market_context("2330 的本益比是多少？")
    assert len(fake_get.urls) == 2

    clock[0] += 2
    build_market_context("2330 的本益比是多少？")
    assert len(fake_get.urls) == 4


@pytest.mark.live
def test_live_twse_daily_contains_0050(fake_env: None) -> None:
    """實際抓取證交所每日收盤行情，資料中能找到 0050。"""
    result = build_market_context("0050 的收盤價是多少？")

    assert result.error is None
    assert result.codes == ["0050"]
    assert "收盤價" in result.text
