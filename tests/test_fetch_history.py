"""scripts/fetch_history.py 的解析函式與 data/history/ 的真實行情（不連網）。"""

from pathlib import Path

from scripts.fetch_history import DailyBar, monthly_closes, parse_daily, parse_dividends, year_stats
from shared.config import PROJECT_ROOT
from shared.sim.history import read_history_csv, validate_history

HISTORY_DIR = PROJECT_ROOT / "data" / "history"


def _row(date: str, close: float, volume: int = 1000, value: int = 10000) -> dict:
    """FinMind TaiwanStockPrice 的一列。"""
    return {"date": date, "close": close, "Trading_Volume": volume, "Trading_money": value}


def test_parse_daily_sorts_and_drops_zero_close() -> None:
    """依日期排序，去掉收盤價為 0（無成交）的日子。"""
    bars = parse_daily([_row("2022-01-04", 10), _row("2022-01-03", 9), _row("2022-01-05", 0)])
    assert [b.date for b in bars] == ["2022-01-03", "2022-01-04"]


def test_monthly_closes_take_last_trading_day() -> None:
    """每月取最後一個交易日的收盤價。"""
    bars = [DailyBar(date=d, close=c, volume=0, value=0)
            for d, c in [("2022-01-03", 9), ("2022-01-28", 11), ("2022-02-07", 12)]]
    assert monthly_closes(bars) == {"2022-01": 11, "2022-02": 12}


def test_year_stats_lots_and_value() -> None:
    """成交張數 = 股數 ÷ 1,000；成交金額以億元計。"""
    bars = parse_daily([_row("2022-03-01", 10, 2_500_000, 300_000_000), _row("2021-12-30", 10, 9_000_000, 1)])
    assert year_stats(bars, "2022") == (2500, 3.0)


def test_parse_dividends_by_ex_date_month() -> None:
    """現金股利以除息交易日的月份記錄；期間外的不算；股票股利另外記錄。"""
    rows = [
        {"CashEarningsDistribution": 2.5, "CashStatutorySurplus": 0.25, "CashExDividendTradingDate": "2022-06-16",
         "StockEarningsDistribution": 0, "StockExDividendTradingDate": ""},
        {"CashEarningsDistribution": 1.0, "CashStatutorySurplus": 0, "CashExDividendTradingDate": "2023-01-10",
         "StockEarningsDistribution": 0, "StockExDividendTradingDate": ""},
        {"CashEarningsDistribution": 0, "CashStatutorySurplus": 0, "CashExDividendTradingDate": "",
         "StockEarningsDistribution": 0.5, "StockExDividendTradingDate": "2022-08-01"},
    ]
    result = parse_dividends(rows, "2021-12-01", "2022-12-31")
    assert [(d.month, d.cash, d.stock) for d in result] == [("2022-06", 2.75, 0.0), ("2022-08", 0.0, 0.5)]


def test_downloaded_history_is_valid() -> None:
    """data/history/ 的 2022 年真實行情通過模擬引擎的格式與完整性檢查（13 個月、8 檔、沒有股票股利）。"""
    instruments, prices, dividends, splits = read_history_csv(Path(HISTORY_DIR))
    assert validate_history(instruments, prices, dividends, splits) == []
    assert len(instruments) == 8
    months = sorted({p.month for p in prices})
    assert months[0] == "2021-12" and months[-1] == "2022-12" and len(months) == 13
    assert not splits
