"""模擬財務人生的行情與盲測代稱（docs/spec/architecture_life.md 第 3.1 節）。

行情直接讀 data/history/ 的 CSV（決策 D-20），不經過資料庫。第 n 個月對應 start_month 往後 n − 1 個月；
第 0 個月是 base_month（起始價）。

每日人生（docs/spec/architecture_daily.md 第 4 節）另讀 daily_prices.csv 與 daily_dividends.csv：
第 day 天是 start_month 第 1 日往後 day − 1 天；沒有日資料時，每日相關的方法丟出 ValueError。
"""

import bisect
import csv
import datetime as dt
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel

from shared.config import PROJECT_ROOT
from shared.sim.history import MarketData
from shared.sim.models import InstrumentType

DEFAULT_MARKET_FILE = "exercises/life/market.yaml"
DEFAULT_HISTORY_DIR = "data/history"
BLIND_YEARS = ["2021", "2022", "2023", "110 年", "111 年", "112 年", "民國 110", "民國 111", "民國 112"]
YEAR_REPLACEMENT = "某一年"


class AliasInfo(BaseModel):
    """一檔標的的盲測代稱。"""

    code: str
    alias: str
    kind_label: str


class MarketSpec(BaseModel):
    """exercises/life/market.yaml 的內容。"""

    period_label: str
    start_month: str
    base_month: str
    benchmark: str
    instruments: list[AliasInfo]


def _month_add(month: str, n: int) -> str:
    """YYYY-MM 往後 n 個月。"""
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + n
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


class DailyData(BaseModel):
    """日資料：每檔的交易日與收盤（依日期排序）、除息日的每股現金股利。"""

    dates: dict[str, list[str]]
    closes: dict[str, list[float]]
    dividends: dict[tuple[str, str], float] = {}


def load_daily(history_dir: Path) -> DailyData | None:
    """讀取 daily_prices.csv 與 daily_dividends.csv；檔案不存在時回傳 None。"""
    prices_file = history_dir / "daily_prices.csv"
    if not prices_file.exists():
        return None
    rows: dict[str, list[tuple[str, float]]] = {}
    with prices_file.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            rows.setdefault(row["code"], []).append((row["date"], float(row["close"])))
    dividends: dict[tuple[str, str], float] = {}
    div_file = history_dir / "daily_dividends.csv"
    if div_file.exists():
        with div_file.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                dividends[(row["date"], row["code"])] = float(row["cash_dividend"])
    ordered = {code: sorted(items) for code, items in rows.items()}
    return DailyData(dates={c: [d for d, _ in v] for c, v in ordered.items()},
                     closes={c: [p for _, p in v] for c, v in ordered.items()}, dividends=dividends)


class LifeMarket:
    """模擬財務人生用的行情：以第 n 個月（或第 day 天）查價格、漲跌與股利，並提供代稱與盲測詞。"""

    def __init__(self, spec: MarketSpec, data: MarketData, daily: DailyData | None = None) -> None:
        """由規格與行情建立；spec 中的每一檔都必須有行情；有日資料時檢查月底收盤與月資料一致。"""
        self.spec = spec
        self.data = data
        self.daily = daily
        self._by_code = {i.code: i for i in spec.instruments}
        self._by_alias = {i.alias: i for i in spec.instruments}
        for info in spec.instruments:
            data.instrument(info.code)          # 不存在時丟出 KeyError
        if daily is not None:
            self._check_daily()

    def month_of(self, n: int) -> str:
        """第 n 個月對應的行情月份（n = 0 為起始價的月份）。"""
        return self.spec.base_month if n == 0 else _month_add(self.spec.start_month, n - 1)

    def codes(self) -> list[str]:
        """可交易的代號（依 market.yaml 的順序）。"""
        return [i.code for i in self.spec.instruments]

    def alias(self, code: str) -> str:
        """代號 → 代稱。"""
        return self._by_code[code].alias

    def code_of(self, alias: str) -> str:
        """代稱 → 代號；不存在時丟出 KeyError。"""
        return self._by_alias[alias].code

    def kind_label(self, code: str) -> str:
        """標的類型的說明（例如「市值型 ETF」）。"""
        return self._by_code[code].kind_label

    def instrument_type(self, code: str) -> InstrumentType:
        """引擎用的標的類型（stock、etf、bond_etf）。"""
        return self.data.instrument(code).type

    def name(self, code: str) -> str:
        """真實名稱（只在揭曉時使用）。"""
        return self.data.instrument(code).name

    def price(self, code: str, n: int) -> float:
        """第 n 個月的收盤價。"""
        return self.data.price(code, self.month_of(n))

    def change(self, code: str, n: int) -> float:
        """第 n 個月相對前一個月的價格漲跌（小數，不含股利）。"""
        return self.price(code, n) / self.price(code, n - 1) - 1

    def dividend(self, code: str, n: int) -> float:
        """第 n 個月除息的每股現金股利。"""
        return self.data.dividend(code, self.month_of(n))

    def benchmark_change(self, n: int) -> float:
        """大盤（benchmark）第 n 個月的漲跌。"""
        return self.change(self.spec.benchmark, n)

    # ---------------------------------------------------------------- 每日（architecture_daily.md 第 4 節）

    def _require_daily(self) -> DailyData:
        """日資料；沒有時丟出 ValueError。"""
        if self.daily is None:
            raise ValueError("沒有日資料（data/history/daily_prices.csv），請先執行 scripts/fetch_history.py daily")
        return self.daily

    def _check_daily(self) -> None:
        """每檔、每個月（第 0–12 個月）最後一個交易日的收盤必須等於月資料。"""
        daily = self._require_daily()
        for code in self.codes():
            if code not in daily.dates:
                raise ValueError(f"日資料沒有 {code}")
            last: dict[str, float] = {}
            for date, close in zip(daily.dates[code], daily.closes[code]):
                last[date[:7]] = close
            for n in range(0, 13):
                month = self.month_of(n)
                if month in last and abs(last[month] - self.price(code, n)) > 1e-9:
                    raise ValueError(f"{code} {month} 的月底收盤和日資料不一致")

    @property
    def start_date(self) -> dt.date:
        """第 1 天的日期（start_month 的 1 日）。"""
        return dt.date.fromisoformat(self.spec.start_month + "-01")

    def day_count(self, months: int = 12) -> int:
        """months 個月共有幾天。"""
        end = dt.date.fromisoformat(_month_add(self.spec.start_month, months) + "-01")
        return (end - self.start_date).days

    def date_of(self, day: int) -> dt.date:
        """第 day 天的日期（內部使用，不顯示在畫面上）。"""
        return self.start_date + dt.timedelta(days=day - 1)

    def month_day(self, day: int) -> tuple[int, int, int]:
        """第 day 天是（第幾個月, 幾日, 星期幾：0 為星期一）。"""
        date = self.date_of(day)
        start = self.start_date
        return (date.year - start.year) * 12 + date.month - start.month + 1, date.day, date.weekday()

    def last_day_of_month(self, day: int) -> bool:
        """第 day 天是不是當月最後一天。"""
        return self.date_of(day + 1).month != self.date_of(day).month

    def is_trading(self, day: int) -> bool:
        """第 day 天是不是交易日（以基準標的有沒有收盤判斷）。"""
        daily = self._require_daily()
        dates = daily.dates[self.spec.benchmark]
        key = self.date_of(day).isoformat()
        i = bisect.bisect_left(dates, key)
        return i < len(dates) and dates[i] == key

    def _index(self, code: str, date: str) -> int:
        """code 在 date 當天或之前最近一個交易日的索引；沒有時為 −1。"""
        return bisect.bisect_right(self._require_daily().dates[code], date) - 1

    def close(self, code: str, day: int) -> float:
        """第 day 天（休市時為之前最近一個交易日）的收盤；day 為 0 時是起始價。"""
        if day <= 0:
            return self.price(code, 0)
        i = self._index(code, self.date_of(day).isoformat())
        return self.price(code, 0) if i < 0 else self._require_daily().closes[code][i]

    def day_change(self, code: str, day: int) -> float:
        """交易日相對前一個交易日的漲跌（小數）；休市日為 0。"""
        if day <= 0 or not self.is_trading(day):
            return 0.0
        i = self._index(code, self.date_of(day).isoformat())
        closes = self._require_daily().closes[code]
        return closes[i] / closes[i - 1] - 1 if i > 0 else 0.0

    def month_to_date(self, code: str, day: int) -> float:
        """第 day 天的收盤相對上個月底收盤的漲跌（恐慌賣出判斷用）。"""
        month = self.month_day(day)[0]
        return self.close(code, day) / self.price(code, month - 1) - 1

    def ex_dividend(self, code: str, day: int) -> float:
        """第 day 天除息的每股現金股利。"""
        return self._require_daily().dividends.get((self.date_of(day).isoformat(), code), 0.0)

    def recent_closes(self, code: str, day: int, n: int = 30) -> list[float]:
        """第 day 天以前（含）最近 n 個交易日的收盤；含第 1 天以前的前導行情（architecture_daily.md 第 15 節）。"""
        return [close for _, close in self.price_history(code, day, n)]

    def price_history(self, code: str, day: int, n: int = 120) -> list[tuple[int, float]]:
        """第 day 天以前（含）最近 n 個交易日的（距今第幾個交易日, 收盤）；今天（或最近交易日）為 0，之前為負數。

        含第 1 天以前的前導行情，所以第 1 天就有完整的走勢；只回傳相對序號，不回傳日期（盲測）。
        """
        daily = self._require_daily()
        i = self._index(code, self.date_of(max(day, 1)).isoformat())
        if i < 0:
            return [(0, self.price(code, 0))]
        start = max(0, i - n + 1)
        return [(k - i, daily.closes[code][k]) for k in range(start, i + 1)]

    def blind_terms(self) -> tuple[list[str], dict[str, str]]:
        """盲測不得出現的詞與替換表：代號與名稱換成代稱，年份換成「某一年」。"""
        terms: list[str] = []
        replacements: dict[str, str] = {}
        for info in self.spec.instruments:
            for term in (info.code, self.name(info.code)):
                terms.append(term)
                replacements[term] = info.alias
        for year in BLIND_YEARS:
            terms.append(year)
            replacements[year] = YEAR_REPLACEMENT
        return terms, replacements


def _settings() -> tuple[str, str]:
    """設定中的 market_file 與 history_dir；讀不到設定時用預設值。"""
    try:
        from shared.config import load_config

        life = load_config().life
        return life.market_file, life.history_dir
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        return DEFAULT_MARKET_FILE, DEFAULT_HISTORY_DIR


def _path(path: str) -> Path:
    """相對專案根目錄的路徑轉成絕對路徑。"""
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


@lru_cache(maxsize=4)
def load_market(market_file: str | None = None, history_dir: str | None = None) -> LifeMarket:
    """讀取並快取行情與代稱；省略參數時讀設定。"""
    default_file, default_dir = _settings()
    spec = MarketSpec(**yaml.safe_load(_path(market_file or default_file).read_text(encoding="utf-8")))
    history = _path(history_dir or default_dir)
    return LifeMarket(spec, MarketData.from_csv(history), load_daily(history))
