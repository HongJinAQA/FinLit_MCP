"""System 1 的市場資料：抓取證交所與央行資料，原樣拼成文字放進提示詞。

這是 System 1 唯一可以呼叫外部 API 的地方。依 docs/s1_change_request.md 刻意保持 naive：
不做名稱轉代號、不檢查模型引用的數字、不加資料來源或時效標記，抓取失敗也不告知模型或使用者。
唯一的例外是 S1+（config 的 baseline.variant 為 s1plus）：另外用證券名稱比對找代號（指南 v3 第 4.2 節）。

實際欄位（2026-10-27 實測，值一律是字串）：
- 證交所每日收盤行情 STOCK_DAY_ALL：JSON 陣列，每列為 Date（民國年，例如 1151022）、Code、Name、
  TradeVolume、TradeValue、OpeningPrice、HighestPrice、LowestPrice、ClosingPrice、Change、Transaction。
- 證交所本益比殖利率 BWIBBU_ALL：JSON 陣列，每列為 Date、Code、Name、PEratio、DividendYield、PBratio；
  不含 ETF，例如 0050 只會出現在每日收盤行情。
- 央行貼放利率 DataSet?set_id=6022&index=0（依 OAS?set_id=6022 的說明）：JSON 陣列，每列為
  調整日期（例如 2024/3/22）、重貼現率、擔保放款融通利率、短期融通利率。
"""

import re
import time
from collections.abc import Callable

import httpx

from shared.config import MarketSettings, load_config
from shared.schemas import MarketContext

SIMULATED = "SIMULATED"
RATE_KEYWORDS = ("重貼現率", "擔保放款", "短期融通", "央行利率")
NAME_MIN_CHARS = 3   # S1+ 名稱比對：名稱至少 3 個字才比對，避免太短的名稱誤判

# 4 到 6 位數字、後面可接一個英文大寫字母；前後不能緊接英數字，中文緊接也抓得到（例如「0050的」）
_CODE = re.compile(r"(?<![0-9A-Za-z])\d{4,6}[A-Z]?(?![0-9A-Za-z])")

DAILY_LABELS = {
    "Date": "日期",
    "ClosingPrice": "收盤價",
    "Change": "漲跌",
    "TradeVolume": "成交量",
    "OpeningPrice": "開盤價",
    "HighestPrice": "最高價",
    "LowestPrice": "最低價",
    "TradeValue": "成交金額",
    "Transaction": "成交筆數",
}
VALUATION_LABELS = {"PEratio": "本益比", "DividendYield": "殖利率", "PBratio": "股價淨值比"}
RATE_LABELS = {name: name for name in ("調整日期", "重貼現率", "擔保放款融通利率", "短期融通利率")}

# 每個網址的完整回應：網址 → (取得時間, 資料)；測試時可替換 _now
_cache: dict[str, tuple[float, list[dict]]] = {}
_now: Callable[[], float] = time.monotonic


def clear_cache() -> None:
    """清空記憶體中的回應快取。"""
    _cache.clear()


def _get_json(url: str, cfg: MarketSettings) -> list[dict]:
    """取得網址的 JSON 陣列；cache_ttl_s 秒內重複取用時不再發出請求，格式不符時丟出 ValueError。"""
    cached = _cache.get(url)
    if cached is not None and _now() - cached[0] < cfg.cache_ttl_s:
        return cached[1]

    response = httpx.get(url, timeout=cfg.timeout_s)
    response.raise_for_status()
    if not response.content:
        raise ValueError(f"回應內容為空：{url}")
    data = response.json()
    if not isinstance(data, list) or not data or not all(isinstance(row, dict) for row in data):
        raise ValueError(f"回應格式不符，預期非空的 JSON 陣列：{url}")

    _cache[url] = (_now(), data)
    return data


def find_codes(question: str) -> list[str]:
    """找出問題中所有像代號的片段，去除重複並保留出現順序；尚未確認是否真的存在。"""
    return list(dict.fromkeys(_CODE.findall(question)))


def find_codes_by_name(question: str, daily_rows: list[dict]) -> list[str]:
    """S1+ 專用：問題中包含證交所每日收盤行情某個證券名稱（至少 3 個字、完全相符的子字串）時，視同出現該代號。

    依名稱在問題中出現的位置排序，去除重複。
    """
    found: list[tuple[int, str]] = []
    for row in daily_rows:
        name = str(row.get("Name", "")).strip()
        code = str(row.get("Code", ""))
        if code and len(name) >= NAME_MIN_CHARS and name in question:
            found.append((question.index(name), code))
    return list(dict.fromkeys(code for _, code in sorted(found)))


def _join(row: dict, labels: dict[str, str]) -> str:
    """把一列資料依 labels 的順序轉成「名稱 值、名稱 值」；只使用該列實際有的欄位。"""
    return "、".join(f"{label} {row[key]}" for key, label in labels.items() if key in row)


def _by_code(rows: list[dict]) -> dict[str, dict]:
    """把證交所資料依 Code 建成對照表。"""
    return {str(row.get("Code", "")): row for row in rows}


def _stock_line(code: str, daily: dict | None, valuation: dict | None) -> str:
    """組出一個代號的資料列：每日收盤行情；本益比殖利率，缺少的那一半省略。"""
    name = (daily or valuation or {}).get("Name", "")
    parts = []
    if daily is not None:
        parts.append(_join(daily, DAILY_LABELS))
    if valuation is not None:
        labels = VALUATION_LABELS if daily is not None else {"Date": "日期", **VALUATION_LABELS}
        parts.append(_join(valuation, labels))
    return f"{code} {name}：{'；'.join(parts)}"


def _stock_lines(candidates: list[str], cfg: MarketSettings) -> tuple[list[str], list[str]]:
    """抓取兩個證交所端點，回傳 (資料列, 代號)；只保留資料中存在的代號，最多 max_codes 個。"""
    daily = _by_code(_get_json(cfg.twse_base_url + cfg.twse_daily_path, cfg))
    valuation = _by_code(_get_json(cfg.twse_base_url + cfg.twse_valuation_path, cfg))
    codes = [code for code in candidates if code in daily or code in valuation][: cfg.max_codes]
    return [_stock_line(code, daily.get(code), valuation.get(code)) for code in codes], codes


def _adjust_date(row: dict) -> tuple[int, ...]:
    """把央行的調整日期（例如 2024/3/22）轉成可比較大小的 (年, 月, 日)。"""
    return tuple(int(part) for part in str(row["調整日期"]).split("/"))


def _rate_line(cfg: MarketSettings) -> str:
    """抓取央行貼放利率，取調整日期最新的一筆轉成一行文字。"""
    if not cfg.cbc_rates_url:
        raise ValueError("config.yaml 的 market.cbc_rates_url 尚未設定")
    latest = max(_get_json(cfg.cbc_rates_url, cfg), key=_adjust_date)
    return f"央行貼放利率：{_join(latest, RATE_LABELS)}"


def build_market_context(question: str) -> MarketContext:
    """依問題中的代號與央行利率關鍵字組出市場資料；任何失敗都不丟例外，只把原因記在 error。

    S1 時，問題只有名稱（例如「元大台灣50」）而沒有代號就不抓股票資料；
    S1+ 時另外以名稱比對找代號（必須先抓每日收盤行情才知道有哪些名稱），合計仍受 max_codes 限制。
    """
    empty = MarketContext(text="", codes=[], error=None)
    try:
        full_cfg = load_config()
        cfg = full_cfg.market
        if not cfg.enabled:
            return empty
        if cfg.simulate_failure:
            return MarketContext(text="", codes=[], error=SIMULATED)

        candidates = find_codes(question)
        if full_cfg.baseline.variant == "s1plus":
            daily_rows = _get_json(cfg.twse_base_url + cfg.twse_daily_path, cfg)
            candidates = list(dict.fromkeys([*candidates, *find_codes_by_name(question, daily_rows)]))
        wants_rates = any(keyword in question for keyword in RATE_KEYWORDS)
        if not candidates and not wants_rates:
            return empty

        lines: list[str] = []
        codes: list[str] = []
        if candidates:
            lines, codes = _stock_lines(candidates, cfg)
        if wants_rates:
            lines.append(_rate_line(cfg))
    except Exception as exc:
        return MarketContext(text="", codes=[], error=f"{type(exc).__name__}: {exc}")

    return MarketContext(text="\n".join(lines), codes=codes, error=None)
