"""servers/finlit_market.py 的測試：以假的 httpx.get 或離線資料夾（tests/fixtures/market）為來源，不連網。

只有標記 live 的測試會連證交所與央行（不消耗 Cloudflare 額度）。
"""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from servers import finlit_market as market
from shared.config import load_config
from tests.fakes import MARKET_FIXTURE_DIR, FakeGet, use_temp_config


@pytest.fixture
def online(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeGet]:
    """線上模式（offline_fixture_dir 為空），httpx.get 換成假的；回傳假 get 以檢查請求。"""
    use_temp_config(monkeypatch, tmp_path, {"market": {"simulate_failure": False, "enabled": True,
                                                       "cache_ttl_s": 3600, "max_codes": 3},
                                            "market2": {"offline_fixture_dir": ""}})
    market.clear_cache()
    fake = FakeGet()
    monkeypatch.setattr(market.httpx, "get", fake)
    yield fake
    market.clear_cache()
    load_config.cache_clear()


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """離線模式：offline_fixture_dir 指向 tests/fixtures/market；任何網路請求都讓測試失敗。"""
    use_temp_config(monkeypatch, tmp_path, {"market2": {"offline_fixture_dir": str(MARKET_FIXTURE_DIR)}})
    market.clear_cache()

    def no_network(url: str, timeout: float) -> httpx.Response:
        """離線模式不得連網。"""
        raise AssertionError(f"離線模式不應發出請求：{url}")

    monkeypatch.setattr(market.httpx, "get", no_network)
    yield
    load_config.cache_clear()


def test_roc_date_conversion() -> None:
    """民國年 1151022 → 2026-10-22；央行 2024/3/22 → 2024-03-22；格式不符為 None。"""
    assert market.roc_to_iso("1151022") == "2026-10-22"
    assert market.roc_to_iso("990105") == "2010-01-05"
    assert market.roc_to_iso("abc") is None
    assert market.slash_to_iso("2024/3/22") == "2024-03-22"
    assert market.slash_to_iso("2024-03") is None


def test_to_number() -> None:
    """證交所數字字串：千分位、正負號、空白與「--」。"""
    assert market.to_number("1,234.5") == 1234.5
    assert market.to_number("+0.5000") == 0.5
    assert market.to_number("-35.0000") == -35.0
    assert market.to_number("--") is None
    assert market.to_number("") is None


def test_resolve_name(online: FakeGet) -> None:
    """「元大台灣50」→ 0050；依名稱出現位置排序，名稱少於 3 字（鴻海）不比對。"""
    result = market.resolve_name("我想比較台積電和元大台灣50，還有鴻海")
    assert result.status == "ok" and result.source == "twse:STOCK_DAY_ALL"
    assert result.data["matches"] == [{"code": "2330", "name": "台積電"}, {"code": "0050", "name": "元大台灣50"}]
    assert result.data_date == "2026-10-22"


def test_get_quote(online: FakeGet) -> None:
    """get_quote 回傳數值欄位與 is_etf；代號不存在時 NOT_FOUND。"""
    result = market.get_quote("0050")
    assert result.status == "ok" and result.data_date == "2026-10-22"
    assert result.data == {"code": "0050", "name": "元大台灣50", "close": 106.9, "change": -1.25,
                           "open": 108.95, "high": 109.15, "low": 106.75, "volume": 132441805, "is_etf": True}
    assert market.get_quote("2330").data["is_etf"] is False
    missing = market.get_quote("9999")
    assert missing.status == "failed" and missing.error.startswith("NOT_FOUND")


def test_get_valuation_and_etf_not_covered(online: FakeGet) -> None:
    """股票回傳本益比、殖利率（%）、股價淨值比；ETF 不在 BWIBBU_ALL → NOT_COVERED，且不需要發出請求。"""
    result = market.get_valuation("2330")
    assert result.status == "ok" and result.source == "twse:BWIBBU_ALL"
    assert result.data == {"code": "2330", "name": "台積電", "pe_ratio": 27.65, "dividend_yield": 0.92,
                           "pb_ratio": 9.61}
    assert market.get_valuation("2317").data["pe_ratio"] is None   # 空字串轉為 None
    before = len(online.urls)
    etf = market.get_valuation("0050")
    assert etf.status == "failed" and etf.error.startswith("NOT_COVERED")
    assert "ETF" in etf.error
    assert len(online.urls) == before
    assert market.get_valuation("6505").error.startswith("NOT_COVERED")


def test_get_policy_rate(online: FakeGet) -> None:
    """取調整日期最新的一筆；kind 可只取一種利率。"""
    result = market.get_policy_rate()
    assert result.status == "ok" and result.source == "cbc:6022"
    assert result.data == {"adjust_date": "2024-03-22",
                           "rates": {"rediscount": 2.0, "secured": 2.375, "short_term": 4.25}}
    assert result.data_date == "2024-03-22"
    assert market.get_policy_rate("secured").data["rates"] == {"secured": 2.375}
    assert market.get_policy_rate("bogus").error.startswith("BAD_ARGS")


def test_cache_within_ttl(online: FakeGet) -> None:
    """快取有效期間內重複查詢不再發出請求。"""
    market.get_quote("0050")
    market.get_quote("2330")
    market.resolve_name("台積電")
    assert len(online.urls) == 1


def test_expired_cache_and_failed_refetch_returns_failed(online: FakeGet, monkeypatch: pytest.MonkeyPatch) -> None:
    """R5-1：快取過期且重新抓取失敗時回傳 failed，不回傳舊值冒充最新資料。"""
    clock = [1000.0]
    monkeypatch.setattr(market, "_now", lambda: clock[0])
    assert market.get_quote("0050").status == "ok"
    clock[0] += 3601
    online.error = httpx.ConnectError("連線失敗")
    result = market.get_quote("0050")
    assert result.status == "failed"
    assert result.error.startswith("FETCH_ERROR")
    assert result.data == {}
    # 恢復連線後重新抓到資料
    online.error = None
    assert market.get_quote("0050").data["close"] == 106.9


def test_simulate_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """simulate_failure 為 true 時不發出請求，四個工具都回傳 failed（SIMULATED）。"""
    use_temp_config(monkeypatch, tmp_path, {"market": {"simulate_failure": True},
                                            "market2": {"offline_fixture_dir": ""}})
    market.clear_cache()
    fake = FakeGet()
    monkeypatch.setattr(market.httpx, "get", fake)
    try:
        for result in (market.resolve_name("台積電"), market.get_quote("2330"), market.get_valuation("2330"),
                       market.get_policy_rate()):
            assert result.status == "failed" and result.error.startswith("SIMULATED"), result
        assert fake.urls == []
    finally:
        load_config.cache_clear()


def test_bad_payload_is_failed(online: FakeGet, monkeypatch: pytest.MonkeyPatch) -> None:
    """回應不是非空的 JSON 陣列時回傳 failed。"""

    def empty(url: str, timeout: float) -> httpx.Response:
        """回傳空陣列。"""
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))

    monkeypatch.setattr(market.httpx, "get", empty)
    assert market.get_quote("0050").error.startswith("FETCH_ERROR")


def test_offline_mode_is_snapshot(offline: None) -> None:
    """離線模式讀 tests/fixtures/market，status 為 snapshot，不發出請求。"""
    quote = market.get_quote("2330")
    assert quote.status == "snapshot" and quote.data["close"] == 2385.0
    assert market.get_valuation("2330").status == "snapshot"
    assert market.get_policy_rate().status == "snapshot"
    assert market.resolve_name("元大台灣50").data["matches"] == [{"code": "0050", "name": "元大台灣50"}]


@pytest.mark.live
def test_live_twse_and_cbc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """實際連線證交所與央行：0050 有收盤價、2330 有本益比、央行有調整日期。"""
    use_temp_config(monkeypatch, tmp_path, {"market": {"simulate_failure": False, "enabled": True},
                                            "market2": {"offline_fixture_dir": ""}})
    market.clear_cache()
    try:
        assert market.get_quote("0050").data["close"] > 0
        assert market.get_valuation("2330").status == "ok"
        assert market.get_policy_rate().data["adjust_date"]
    finally:
        load_config.cache_clear()
