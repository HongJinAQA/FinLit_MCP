"""模擬財務人生的行情與盲測代稱（docs/spec/architecture_life.md 第 3.1 節）。

行情直接讀 data/history/ 的 CSV（決策 D-20），不經過資料庫。第 n 個月對應 start_month 往後 n − 1 個月；
第 0 個月是 base_month（起始價）。
"""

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


class LifeMarket:
    """模擬財務人生用的行情：以第 n 個月查價格、漲跌與股利，並提供代稱與盲測詞。"""

    def __init__(self, spec: MarketSpec, data: MarketData) -> None:
        """由規格與行情建立；spec 中的每一檔都必須有行情。"""
        self.spec = spec
        self.data = data
        self._by_code = {i.code: i for i in spec.instruments}
        self._by_alias = {i.alias: i for i in spec.instruments}
        for info in spec.instruments:
            data.instrument(info.code)          # 不存在時丟出 KeyError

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
    return LifeMarket(spec, MarketData.from_csv(_path(history_dir or default_dir)))
