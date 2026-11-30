"""讀取與驗證歷史行情（instruments.csv、prices.csv、dividends.csv、splits.csv），並提供查價用的 MarketData。

CSV 由組員下載後放在 config.yaml 的 simulation.history_dir；本模組只讀取與驗證，不寫資料庫。
cash 類型（以及代號 CASH）不需要價格，價格恆為 1。
splits.csv 可以省略（代表沒有分割）；prices.csv 必須是未還原的實際收盤價。
"""

import csv
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

from shared.sim.models import CASH_CODE, DividendRow, Instrument, InstrumentType, PriceRow, SplitRow

INSTRUMENTS_FILE = "instruments.csv"
PRICES_FILE = "prices.csv"
DIVIDENDS_FILE = "dividends.csv"
SPLITS_FILE = "splits.csv"

INSTRUMENT_COLUMNS = ["code", "name", "type", "market", "tradable"]
PRICE_COLUMNS = ["month", "code", "close", "source"]
DIVIDEND_COLUMNS = ["month", "code", "cash_dividend"]
SPLIT_COLUMNS = ["month", "code", "ratio", "note"]

# 相鄰兩個月經分割調整後的價格變動超過此幅度，視為疑似未登錄的分割或資料錯誤
MAX_JUMP = 0.5

INSTRUMENT_TYPES = get_args(InstrumentType)
MARKETS = ("TWSE", "TPEx", "NONE")

_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class HistoryFormatError(ValueError):
    """CSV 格式有問題時丟出；problems 收集所有問題（含檔名與行號），不是只有第一個。"""

    def __init__(self, problems: list[str]) -> None:
        """以問題清單建立錯誤；訊息為每行一個問題。"""
        super().__init__("\n".join(problems))
        self.problems = problems


def is_month(text: str) -> bool:
    """判斷文字是否為 YYYY-MM 格式的月份（月份 01 至 12）。"""
    return bool(_MONTH.match(text))


def month_add(month: str, n: int) -> str:
    """回傳 month 加上 n 個月後的月份，例如 2024-11 加 3 為 2025-02；n 可為負數。"""
    if not is_month(month):
        raise ValueError(f"月份格式錯誤：{month!r}，應為 YYYY-MM")
    year, mon = int(month[:4]), int(month[5:])
    total = year * 12 + (mon - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def month_range(start: str, end: str) -> list[str]:
    """回傳 start 到 end（含兩端）的所有月份；start 晚於 end 時回傳空清單。"""
    months: list[str] = []
    current = start
    while current <= end:
        months.append(current)
        current = month_add(current, 1)
    return months


def _parse_month(text: str) -> str:
    """解析月份欄位；格式不是 YYYY-MM 時丟出 ValueError。"""
    if not is_month(text):
        raise ValueError(f"月份格式錯誤：{text!r}，應為 YYYY-MM")
    return text


def _parse_number(text: str, column: str) -> float:
    """解析數值欄位；不是數字時丟出 ValueError。"""
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{column} 不是數字：{text!r}") from None


def _parse_instrument(row: dict[str, str]) -> Instrument:
    """把 instruments.csv 的一列轉成 Instrument；任一欄位不合法時丟出 ValueError（列出該列所有問題）。"""
    errors: list[str] = []
    if not row["code"]:
        errors.append("code 不可為空")
    if row["type"] not in INSTRUMENT_TYPES:
        errors.append(f"type 不合法：{row['type']!r}，應為 {'、'.join(INSTRUMENT_TYPES)}")
    if row["market"] not in MARKETS:
        errors.append(f"market 不合法：{row['market']!r}，應為 {'、'.join(MARKETS)}")
    if row["tradable"] not in ("0", "1"):
        errors.append(f"tradable 應為 0 或 1：{row['tradable']!r}")
    if errors:
        raise ValueError("；".join(errors))
    return Instrument(
        code=row["code"], name=row["name"], type=row["type"], market=row["market"],
        tradable=row["tradable"] == "1",
    )


def _parse_price(row: dict[str, str]) -> PriceRow:
    """把 prices.csv 的一列轉成 PriceRow；任一欄位不合法時丟出 ValueError（列出該列所有問題）。"""
    errors: list[str] = []
    values: dict[str, Any] = {"code": row["code"], "source": row["source"]}
    for column, parse in (("month", _parse_month), ("close", lambda t: _parse_number(t, "close"))):
        try:
            values[column] = parse(row[column])
        except ValueError as exc:
            errors.append(str(exc))
    if not row["code"]:
        errors.append("code 不可為空")
    if errors:
        raise ValueError("；".join(errors))
    return PriceRow(**values)


def _parse_dividend(row: dict[str, str]) -> DividendRow:
    """把 dividends.csv 的一列轉成 DividendRow；任一欄位不合法時丟出 ValueError（列出該列所有問題）。"""
    errors: list[str] = []
    values: dict[str, Any] = {"code": row["code"]}
    parsers: tuple[tuple[str, Callable[[str], Any]], ...] = (
        ("month", _parse_month),
        ("cash_dividend", lambda t: _parse_number(t, "cash_dividend")),
    )
    for column, parse in parsers:
        try:
            values[column] = parse(row[column])
        except ValueError as exc:
            errors.append(str(exc))
    if not row["code"]:
        errors.append("code 不可為空")
    if errors:
        raise ValueError("；".join(errors))
    return DividendRow(**values)


def _parse_split(row: dict[str, str]) -> SplitRow:
    """把 splits.csv 的一列轉成 SplitRow；ratio 必須是大於等於 2 的整數。"""
    month = _parse_month(row["month"])
    if not row["code"]:
        raise ValueError("code 不可為空")
    if not row["ratio"].isdigit() or int(row["ratio"]) < 2:
        raise ValueError(f"ratio 必須是大於等於 2 的整數：{row['ratio']!r}")
    return SplitRow(month=month, code=row["code"], ratio=int(row["ratio"]), note=row["note"])


def _read_csv(
    path: Path, columns: list[str], parse: Callable[[dict[str, str]], Any], problems: list[str]
) -> list[Any]:
    """讀取一個 CSV（容許 UTF-8 BOM），逐列以 parse 轉換；問題附上檔名與行號加入 problems。"""
    if not path.exists():
        problems.append(f"{path.name}：找不到檔案 {path}")
        return []
    results: list[Any] = []
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        header = [name.strip() for name in reader.fieldnames or []]
        missing = [name for name in columns if name not in header]
        if missing:
            problems.append(f"{path.name}：缺少欄位 {'、'.join(missing)}")
            return []
        reader.fieldnames = header
        for row in reader:
            if not any((value or "").strip() for value in row.values() if isinstance(value, str)):
                continue  # 略過空白列
            cleaned = {name: (row.get(name) or "").strip() for name in columns}
            try:
                results.append(parse(cleaned))
            except ValueError as exc:
                problems.append(f"{path.name} 第 {reader.line_num} 行：{exc}")
    return results


def read_history_csv(
    history_dir: Path,
) -> tuple[list[Instrument], list[PriceRow], list[DividendRow], list[SplitRow]]:
    """讀取 history_dir 下的 CSV（splits.csv 可省略）；有任何格式問題時丟出 HistoryFormatError，列出全部問題。

    這裡只檢查格式（欄位、月份、數字、type、tradable）；資料是否齊全由 validate_history() 檢查。
    """
    problems: list[str] = []
    instruments = _read_csv(history_dir / INSTRUMENTS_FILE, INSTRUMENT_COLUMNS, _parse_instrument, problems)
    prices = _read_csv(history_dir / PRICES_FILE, PRICE_COLUMNS, _parse_price, problems)
    dividends = _read_csv(history_dir / DIVIDENDS_FILE, DIVIDEND_COLUMNS, _parse_dividend, problems)
    splits: list[SplitRow] = []
    if (history_dir / SPLITS_FILE).exists():
        splits = _read_csv(history_dir / SPLITS_FILE, SPLIT_COLUMNS, _parse_split, problems)
    if problems:
        raise HistoryFormatError(problems)
    return instruments, prices, dividends, splits


def validate_history(
    instruments: list[Instrument],
    prices: list[PriceRow],
    dividends: list[DividendRow],
    splits: list[SplitRow] | None = None,
    allow_jumps: set[tuple[str, str]] | None = None,
) -> list[str]:
    """檢查歷史資料並回傳所有問題（空清單代表通過）。

    檢查項目：代號不重複；月份格式；價格大於 0；prices、dividends、splits 的代號存在於 instruments；
    同一 (month, code) 不重複；每個可交易、非 cash 的標的在整體期間（prices 的最早到最晚月份）每個月都有價格；
    價格跳動：相鄰兩月 close(t) × ratio(t) ÷ close(t−1) − 1 的絕對值大於 0.5 時視為錯誤，
    allow_jumps 中的（代號, 月份）不檢查。
    """
    splits = splits or []
    allow_jumps = allow_jumps or set()
    problems: list[str] = []
    by_code: dict[str, Instrument] = {}
    for instrument in instruments:
        if instrument.code in by_code:
            problems.append(f"instruments：代號 {instrument.code} 重複")
        by_code[instrument.code] = instrument

    price_months: dict[str, set[str]] = {}
    for row in prices:
        if not is_month(row.month):
            problems.append(f"prices：{row.code} 的月份格式錯誤：{row.month!r}，應為 YYYY-MM")
            continue
        if row.close <= 0:
            problems.append(f"prices：{row.code} 在 {row.month} 的價格必須大於 0：{row.close}")
        if row.code not in by_code:
            problems.append(f"prices：代號 {row.code} 不在 instruments 中（{row.month}）")
        months = price_months.setdefault(row.code, set())
        if row.month in months:
            problems.append(f"prices：{row.code} 在 {row.month} 有重複的價格")
        months.add(row.month)

    dividend_keys: set[tuple[str, str]] = set()
    for row in dividends:
        if not is_month(row.month):
            problems.append(f"dividends：{row.code} 的月份格式錯誤：{row.month!r}，應為 YYYY-MM")
            continue
        if row.code not in by_code:
            problems.append(f"dividends：代號 {row.code} 不在 instruments 中（{row.month}）")
        if row.cash_dividend < 0:
            problems.append(f"dividends：{row.code} 在 {row.month} 的現金股利不可為負：{row.cash_dividend}")
        if (row.month, row.code) in dividend_keys:
            problems.append(f"dividends：{row.code} 在 {row.month} 有重複的股利")
        dividend_keys.add((row.month, row.code))

    split_ratio: dict[tuple[str, str], int] = {}
    for row in splits:
        if row.code not in by_code:
            problems.append(f"splits：代號 {row.code} 不在 instruments 中（{row.month}）")
        if (row.code, row.month) in split_ratio:
            problems.append(f"splits：{row.code} 在 {row.month} 有重複的分割")
        split_ratio[(row.code, row.month)] = row.ratio

    closes = {(row.code, row.month): row.close for row in prices if is_month(row.month)}
    for (code, month), close in sorted(closes.items()):
        previous = closes.get((code, month_add(month, -1)))
        if previous is None or previous <= 0 or close <= 0 or (code, month) in allow_jumps:
            continue
        change = close * split_ratio.get((code, month), 1) / previous - 1
        if abs(change) > MAX_JUMP:
            problems.append(f"prices：疑似未登錄的分割或資料錯誤：{code}、{month}、變動 {change:+.0%}")

    all_months = sorted(set().union(*price_months.values())) if price_months else []
    if all_months:
        period = month_range(all_months[0], all_months[-1])
        for instrument in instruments:
            if not instrument.tradable or instrument.type == "cash":
                continue
            have = price_months.get(instrument.code, set())
            for month in period:
                if month not in have:
                    problems.append(f"prices：可交易標的 {instrument.code} 缺少 {month} 的價格")
    return problems


class MarketData:
    """歷史行情的查詢介面：依代號與月份查價格、股利與標的資料；cash 類型與代號 CASH 的價格恆為 1。"""

    def __init__(
        self,
        instruments: list[Instrument],
        prices: list[PriceRow],
        dividends: list[DividendRow],
        splits: list[SplitRow] | None = None,
    ) -> None:
        """由清單建立索引；不做驗證，資料應先通過 validate_history()。"""
        self._instruments = {i.code: i for i in instruments}
        self._prices = {(p.code, p.month): p.close for p in prices}
        self._dividends = {(d.code, d.month): d.cash_dividend for d in dividends}
        self._splits = {(s.code, s.month): s.ratio for s in splits or []}
        self._months = sorted({p.month for p in prices})

    @classmethod
    def from_db(cls) -> "MarketData":
        """從資料庫的 hist_* 資料表讀出全部資料並建立 MarketData。"""
        from shared import db  # 延後 import，只用 CSV 時不需要設定檔與金鑰

        return cls(*db.load_history())

    @classmethod
    def from_csv(cls, history_dir: Path) -> "MarketData":
        """從 history_dir 的三個 CSV 建立 MarketData；格式有問題時丟出 HistoryFormatError。"""
        return cls(*read_history_csv(history_dir))

    def _is_cash(self, code: str) -> bool:
        """判斷代號是否為現金（代號 CASH 或 type 為 cash）。"""
        instrument = self._instruments.get(code)
        return code == CASH_CODE or (instrument is not None and instrument.type == "cash")

    def price(self, code: str, month: str) -> float:
        """回傳 code 在 month 的收盤價；現金恆為 1.0，找不到價格時丟出 KeyError。"""
        if self._is_cash(code):
            return 1.0
        try:
            return self._prices[(code, month)]
        except KeyError:
            raise KeyError(f"找不到 {code} 在 {month} 的價格") from None

    def dividend(self, code: str, month: str) -> float:
        """回傳 code 在 month 除息的每股現金股利；當月沒有除息時回傳 0.0。"""
        return self._dividends.get((code, month), 0.0)

    def split(self, code: str, month: str) -> int:
        """回傳 code 在 month 的分割比例（一股變成幾股）；當月沒有分割時回傳 1。"""
        return self._splits.get((code, month), 1)

    def instrument(self, code: str) -> Instrument:
        """回傳代號對應的 Instrument；不存在時丟出 KeyError。"""
        try:
            return self._instruments[code]
        except KeyError:
            raise KeyError(f"找不到標的 {code}") from None

    def months(self) -> list[str]:
        """回傳有價格資料的所有月份，由早到晚排序。"""
        return list(self._months)
