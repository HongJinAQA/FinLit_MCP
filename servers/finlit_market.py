"""finlit-market MCP Server：證交所與央行的市場資料（架構書 v3 第 5.2 節）。

System 2 中唯一呼叫外部 API 的地方。依規格不 import system1/market_context.py（S1 維持原樣），
自己實作抓取與快取；端點、逾時、快取秒數、max_codes、simulate_failure 沿用 config 的 market 區段。

與 S1 的差別：
- 每個工具回傳 ToolResult，附 source、retrieved_at、data_date（證交所 Date 欄的民國年轉西元）。
- 快取過期且重新抓取失敗時回傳 failed，**不回傳過期資料**（R5-1）。
- BWIBBU_ALL 不含 ETF：get_valuation 對 ETF（代號 00 開頭）與不在 BWIBBU_ALL 的代號回傳 NOT_COVERED。
- market2.offline_fixture_dir 非空時改讀該資料夾的 STOCK_DAY_ALL.json、BWIBBU_ALL.json、cbc_6022.json，
  status 為 snapshot（單元測試、整合測試與批次測試用，不連網）。

Resources（唯讀，架構書 v3 第 5.2 節「Resources 與 Prompts」）：market://quote/{code}、market://valuation/{code}，
內容與 get_quote、get_valuation 工具的結果相同（ToolResult JSON），快取與失敗規則也相同。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_market
"""

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import httpx
from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, resource_json, run_stdio, tool_function
from shared.config import PROJECT_ROOT, Config, load_config
from shared.schemas import ToolResult

SERVER_NAME = "finlit-market"
NAME_MIN_CHARS = 3   # resolve_name：名稱至少 3 個字才比對，避免太短的名稱誤判

DAILY = "STOCK_DAY_ALL"
VALUATION = "BWIBBU_ALL"
RATES = "cbc_6022"
SOURCES = {DAILY: "twse:STOCK_DAY_ALL", VALUATION: "twse:BWIBBU_ALL", RATES: "cbc:6022"}
RATE_FIELDS = {"rediscount": "重貼現率", "secured": "擔保放款融通利率", "short_term": "短期融通利率"}

# 每個網址的完整回應：網址 → (取得時間, 資料)；測試時可替換 _now
_cache: dict[str, tuple[float, list[dict]]] = {}
_now: Callable[[], float] = time.monotonic


class FetchError(Exception):
    """抓取失敗；code 為 ToolResult.error 的代碼（SIMULATED、DISABLED、FETCH_ERROR）。"""

    def __init__(self, code: str, message: str) -> None:
        """記下錯誤代碼與說明。"""
        super().__init__(message)
        self.code = code


def clear_cache() -> None:
    """清空記憶體中的回應快取。"""
    _cache.clear()


def _url(dataset: str, cfg: Config) -> str:
    """回傳資料集的網址。"""
    market = cfg.market
    if dataset == DAILY:
        return market.twse_base_url + market.twse_daily_path
    if dataset == VALUATION:
        return market.twse_base_url + market.twse_valuation_path
    return market.cbc_rates_url


def _check_rows(data: object, where: str) -> list[dict]:
    """確認資料是非空的 JSON 物件陣列，否則丟出 ValueError。"""
    if not isinstance(data, list) or not data or not all(isinstance(row, dict) for row in data):
        raise ValueError(f"回應格式不符，預期非空的 JSON 陣列：{where}")
    return data


def _fetch(dataset: str) -> tuple[list[dict], bool]:
    """取得資料集的完整內容，回傳 (資料, 是否為離線快照)；失敗時丟出 FetchError。

    - offline_fixture_dir 非空：讀 <資料夾>/<dataset>.json，視為 snapshot。
    - simulate_failure 為 true：不發出請求，丟出 SIMULATED。
    - 快取在 cache_ttl_s 秒內直接使用；過期就重新抓取，重新抓取失敗時丟出 FETCH_ERROR（不使用舊值）。
    """
    cfg = load_config()
    offline = cfg.market2.offline_fixture_dir.strip()
    if offline:
        path = Path(offline)
        path = (path if path.is_absolute() else PROJECT_ROOT / path) / f"{dataset}.json"
        try:
            return _check_rows(json.loads(path.read_text(encoding="utf-8")), str(path)), True
        except Exception as exc:
            raise FetchError("FETCH_ERROR", f"離線資料讀取失敗：{type(exc).__name__}: {exc}") from exc
    if not cfg.market.enabled:
        raise FetchError("DISABLED", "config 的 market.enabled 為 false")
    if cfg.market.simulate_failure:
        raise FetchError("SIMULATED", "模擬抓取失敗（market.simulate_failure）")

    url = _url(dataset, cfg)
    cached = _cache.get(url)
    if cached is not None and _now() - cached[0] < cfg.market.cache_ttl_s:
        return cached[1], False
    _cache.pop(url, None)   # 過期的資料不保留，避免之後被誤用
    try:
        if not url:
            raise ValueError(f"{dataset} 的網址尚未設定")
        response = httpx.get(url, timeout=cfg.market.timeout_s)
        response.raise_for_status()
        if not response.content:
            raise ValueError(f"回應內容為空：{url}")
        rows = _check_rows(response.json(), url)
    except Exception as exc:
        raise FetchError("FETCH_ERROR", f"{type(exc).__name__}: {exc}") from exc
    _cache[url] = (_now(), rows)
    return rows, False


def roc_to_iso(text: str) -> str | None:
    """把證交所的民國年日期（例如 1151022）轉成西元 YYYY-MM-DD（2026-10-22）；格式不符時回傳 None。"""
    digits = str(text).strip()
    if not digits.isdigit() or len(digits) not in (6, 7):
        return None
    year, month, day = int(digits[:-4]) + 1911, int(digits[-4:-2]), int(digits[-2:])
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def slash_to_iso(text: str) -> str | None:
    """把央行的調整日期（例如 2024/3/22）轉成 YYYY-MM-DD；格式不符時回傳 None。"""
    try:
        year, month, day = (int(part) for part in str(text).strip().split("/"))
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def to_number(text: object) -> float | None:
    """把證交所的數字字串（可能有千分位、正負號、空白或 --）轉成浮點數；無法轉換時回傳 None。"""
    if isinstance(text, (int, float)):
        return float(text)
    cleaned = str(text or "").replace(",", "").replace(" ", "").strip()
    if cleaned in ("", "-", "--", "---", "X"):
        return None
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    try:
        return float(cleaned)
    except ValueError:
        return None


def is_etf(code: str) -> bool:
    """代號以 00 開頭視為 ETF（證交所慣例；是否有例外待確認）。"""
    return code.startswith("00")


def _status(snapshot: bool) -> Literal["ok", "snapshot"]:
    """離線快照為 snapshot，其餘為 ok。"""
    return "snapshot" if snapshot else "ok"


def _fail(tool: str, dataset: str, exc: FetchError) -> ToolResult:
    """把抓取錯誤轉成 failed。"""
    return failed(tool, SOURCES[dataset], f"{exc.code}: {exc}")


def _by_code(rows: list[dict]) -> dict[str, dict]:
    """依 Code 建立對照表。"""
    return {str(row.get("Code", "")).strip(): row for row in rows}


@tool_function(SOURCES[DAILY])
def resolve_name(text: str) -> ToolResult:
    """從一段文字中找出完整出現的證券名稱（至少 3 個字），回傳對應的代號；依名稱出現位置排序。

    Args:
        text: 使用者的問題或貼文，例如「元大台灣50 的收盤價是多少」
    """
    try:
        rows, snapshot = _fetch(DAILY)
    except FetchError as exc:
        return _fail("resolve_name", DAILY, exc)
    found: list[tuple[int, str, str]] = []
    for row in rows:
        name = str(row.get("Name", "")).strip()
        code = str(row.get("Code", "")).strip()
        if code and len(name) >= NAME_MIN_CHARS and name in text:
            found.append((text.index(name), code, name))
    matches: list[dict] = []
    seen: set[str] = set()
    for _, code, name in sorted(found):
        if code not in seen:
            seen.add(code)
            matches.append({"code": code, "name": name})
    matches = matches[: load_config().market.max_codes]
    return ok("resolve_name", SOURCES[DAILY], {"matches": matches},
              data_date=roc_to_iso(rows[0].get("Date", "")), status=_status(snapshot))


@tool_function(SOURCES[DAILY])
def get_quote(code: str) -> ToolResult:
    """查詢一檔上市證券最近一個交易日的收盤行情（證交所每日收盤行情）。

    Args:
        code: 證券代號，例如 2330、0050
    """
    try:
        rows, snapshot = _fetch(DAILY)
    except FetchError as exc:
        return _fail("get_quote", DAILY, exc)
    row = _by_code(rows).get(code.strip())
    if row is None:
        return failed("get_quote", SOURCES[DAILY], f"NOT_FOUND: 證交所每日收盤行情沒有代號 {code}")
    volume = to_number(row.get("TradeVolume"))
    return ok("get_quote", SOURCES[DAILY], {
        "code": code.strip(),
        "name": str(row.get("Name", "")).strip(),
        "close": to_number(row.get("ClosingPrice")),
        "change": to_number(row.get("Change")),
        "open": to_number(row.get("OpeningPrice")),
        "high": to_number(row.get("HighestPrice")),
        "low": to_number(row.get("LowestPrice")),
        "volume": None if volume is None else int(volume),
        "is_etf": is_etf(code.strip()),
    }, data_date=roc_to_iso(row.get("Date", "")), status=_status(snapshot))


@tool_function(SOURCES[VALUATION])
def get_valuation(code: str) -> ToolResult:
    """查詢一檔上市股票的本益比、殖利率（%）與股價淨值比（證交所 BWIBBU_ALL；不含 ETF）。

    Args:
        code: 股票代號，例如 2330
    """
    code = code.strip()
    if is_etf(code):
        return failed("get_valuation", SOURCES[VALUATION], f"NOT_COVERED: BWIBBU_ALL 不含 ETF（{code}）")
    try:
        rows, snapshot = _fetch(VALUATION)
    except FetchError as exc:
        return _fail("get_valuation", VALUATION, exc)
    row = _by_code(rows).get(code)
    if row is None:
        return failed("get_valuation", SOURCES[VALUATION], f"NOT_COVERED: BWIBBU_ALL 不含代號 {code}（ETF 不在涵蓋範圍）")
    return ok("get_valuation", SOURCES[VALUATION], {
        "code": code,
        "name": str(row.get("Name", "")).strip(),
        "pe_ratio": to_number(row.get("PEratio")),
        "dividend_yield": to_number(row.get("DividendYield")),
        "pb_ratio": to_number(row.get("PBratio")),
    }, data_date=roc_to_iso(row.get("Date", "")), status=_status(snapshot))


@tool_function(SOURCES[RATES])
def get_policy_rate(kind: Literal["rediscount", "secured", "short_term", "all"] = "all") -> ToolResult:
    """查詢中央銀行最新一次調整的貼放利率（單位 %）。

    Args:
        kind: rediscount 重貼現率、secured 擔保放款融通利率、short_term 短期融通利率，all 為全部（預設）
    """
    try:
        rows, snapshot = _fetch(RATES)
        latest = max(rows, key=lambda row: slash_to_iso(row.get("調整日期", "")) or "")
    except FetchError as exc:
        return _fail("get_policy_rate", RATES, exc)
    adjust_date = slash_to_iso(latest.get("調整日期", ""))
    if adjust_date is None:
        return failed("get_policy_rate", SOURCES[RATES], "FETCH_ERROR: 央行資料沒有可辨識的調整日期")
    kinds = list(RATE_FIELDS) if kind == "all" else [kind]
    rates = {name: to_number(latest.get(RATE_FIELDS[name])) for name in kinds}
    return ok("get_policy_rate", SOURCES[RATES], {"adjust_date": adjust_date, "rates": rates},
              data_date=adjust_date, status=_status(snapshot))


TOOLS = [resolve_name, get_quote, get_valuation, get_policy_rate]


def build_server() -> FastMCP:
    """建立 finlit-market 的 FastMCP Server，註冊工具與 Resources；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)

    @mcp.resource("market://quote/{code}", name="market_quote", mime_type="application/json",
                  description="一檔上市證券最近一個交易日的收盤行情；內容與 get_quote 相同（ToolResult JSON）")
    def market_quote(code: str) -> str:
        """market://quote/{code}。"""
        return resource_json(get_quote(code))

    @mcp.resource("market://valuation/{code}", name="market_valuation", mime_type="application/json",
                  description="一檔上市股票的本益比、殖利率與股價淨值比；內容與 get_valuation 相同（ToolResult JSON）")
    def market_valuation(code: str) -> str:
        """market://valuation/{code}。"""
        return resource_json(get_valuation(code))

    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
