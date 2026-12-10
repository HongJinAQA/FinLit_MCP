"""下載真實歷史行情，產生模擬引擎用的 CSV（開發用工具，CLAUDE.md 第 8 條的例外）。

資料來源：FinMind（https://finmind.github.io/），內容取自證交所公開資料，不需要 Token。
證交所主網站的歷史資料 API 從部分網路連不上，所以改用 FinMind（docs/design/s2_revamp_plan.md 第 5.4 節）。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe scripts/fetch_history.py rank                       # 列出候選標的 2022 年的成交量排名
  .venv\\Scripts\\python.exe scripts/fetch_history.py fetch 0056 00878 2330 ...  # 下載指定標的，寫入 data/history/
  .venv\\Scripts\\python.exe scripts/import_history.py                           # 驗證並匯入資料庫
  .venv\\Scripts\\python.exe scripts/fetch_history.py daily                   # 每日人生用的日收盤與除息日（architecture_daily.md 第 4 節）

只在開發時手動執行；System 1、System 2 與測試執行時都不得呼叫這個腳本。
月資料取每月最後一個交易日的收盤價；現金股利以除息交易日所在的月份記錄；
有股票股利（配股）或減資的標的無法以整數分割表示，下載時會列出並拒絕寫入
（例如長榮 2603 於 2022-09 減資 40%，月收盤跳動 +65%，因此改選陽明 2609）。
"""

import argparse
import csv
import sys
import time
from pathlib import Path

import httpx
from pydantic import BaseModel

# 直接以 python scripts/fetch_history.py 執行時，讓 shared 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.config import PROJECT_ROOT  # noqa: E402

API_URL = "https://api.finmindtrade.com/api/v4/data"
START_DATE = "2021-12-01"   # 取 2021-12 的收盤作為起始價
LEAD_START_DATE = "2021-07-01"   # 每日人生的走勢圖：第 1 天以前約半年的日收盤（architecture_daily.md 第 15 節）
END_DATE = "2022-12-31"
REQUEST_GAP_S = 1.0         # 每次請求間隔，避免超過免費額度
SOURCE = "FinMind TaiwanStockPrice（證交所日成交，月底收盤）"

# 候選標的（2022 年以前上市、在證交所交易）；槓桿與反向 ETF 不適合初學者，只列出比較、不納入
CANDIDATE_ETFS = ["0050", "006208", "0056", "00878", "00881", "00692", "00850", "00891", "00900", "00646", "00757"]
CANDIDATE_BOND_ETFS = ["00679B", "00687B", "00751B", "00720B"]
CANDIDATE_STOCKS = ["2330", "2317", "2303", "2454", "2603", "2609", "2615", "2618", "2610", "2002", "2409", "3481",
                    "2344", "2888", "2883", "2882", "2881", "2891", "2412", "1301", "2301", "3231", "2382", "2356"]
EXCLUDED_FOR_REFERENCE = ["00632R", "00631L", "00637L"]


class DailyBar(BaseModel):
    """FinMind TaiwanStockPrice 的一天。"""

    date: str
    close: float
    volume: int      # 成交股數
    value: int       # 成交金額（元）


class Dividend(BaseModel):
    """一次除權息：現金股利（元／股）與股票股利（元／股，以面額 10 元計）。"""

    month: str
    cash: float
    stock: float


class VolumeRank(BaseModel):
    """一檔標的 2022 年的成交統計。"""

    code: str
    name: str
    kind: str
    volume_lots: int      # 成交張數（1 張 = 1,000 股）
    value_100m: float     # 成交金額（億元）


def fetch_dataset(client: httpx.Client, dataset: str, params: dict[str, str]) -> list[dict]:
    """呼叫 FinMind 取得一個資料集；失敗時丟出 RuntimeError。"""
    response = client.get(API_URL, params={"dataset": dataset, **params}, timeout=60)
    body = response.json()
    if response.status_code != 200 or body.get("msg") != "success":
        raise RuntimeError(f"{dataset} 失敗：HTTP {response.status_code} {body.get('msg')}")
    time.sleep(REQUEST_GAP_S)
    return list(body.get("data") or [])


def parse_daily(rows: list[dict]) -> list[DailyBar]:
    """把 TaiwanStockPrice 的資料轉成 DailyBar，去掉收盤價為 0 的日子（無成交）。"""
    bars = [DailyBar(date=r["date"], close=float(r["close"]), volume=int(r["Trading_Volume"]),
                     value=int(r["Trading_money"])) for r in rows]
    return sorted((b for b in bars if b.close > 0), key=lambda b: b.date)


def monthly_closes(bars: list[DailyBar]) -> dict[str, float]:
    """每月最後一個交易日的收盤價：{"YYYY-MM": close}。"""
    closes: dict[str, float] = {}
    for bar in bars:            # bars 已依日期排序，後面的覆蓋前面的
        closes[bar.date[:7]] = bar.close
    return closes


def parse_dividends(rows: list[dict], start: str, end: str) -> list[Dividend]:
    """從 TaiwanStockDividend 取出期間內的除息與除權（以除息、除權交易日所在月份記錄）。"""
    result: dict[str, Dividend] = {}
    for r in rows:
        cash = float(r.get("CashEarningsDistribution") or 0) + float(r.get("CashStatutorySurplus") or 0)
        stock = float(r.get("StockEarningsDistribution") or 0) + float(r.get("StockStatutorySurplus") or 0)
        for amount, kind, date in ((cash, "cash", r.get("CashExDividendTradingDate")),
                                   (stock, "stock", r.get("StockExDividendTradingDate"))):
            if amount <= 0 or not date or not start <= date <= end:
                continue
            month = date[:7]
            item = result.setdefault(month, Dividend(month=month, cash=0.0, stock=0.0))
            if kind == "cash":
                item.cash = round(item.cash + amount, 4)
            else:
                item.stock = round(item.stock + amount, 4)
    return [result[m] for m in sorted(result)]


def year_stats(bars: list[DailyBar], year: str) -> tuple[int, float]:
    """某一年的成交張數與成交金額（億元）。"""
    rows = [b for b in bars if b.date.startswith(year)]
    return sum(b.volume for b in rows) // 1000, round(sum(b.value for b in rows) / 1e8, 1)


def _names(client: httpx.Client) -> dict[str, str]:
    """代號 → 名稱（TaiwanStockInfo）。"""
    return {r["stock_id"]: r["stock_name"] for r in fetch_dataset(client, "TaiwanStockInfo", {})}


def _kind(code: str) -> str:
    """依代號判斷 instruments.csv 的 type。"""
    if code.endswith("B"):
        return "bond_etf"
    return "etf" if code.startswith("00") else "stock"


def rank(client: httpx.Client) -> list[VolumeRank]:
    """下載所有候選標的的 2022 年日資料，依成交張數排序。"""
    names = _names(client)
    ranks: list[VolumeRank] = []
    for code in CANDIDATE_ETFS + CANDIDATE_BOND_ETFS + CANDIDATE_STOCKS + EXCLUDED_FOR_REFERENCE:
        bars = parse_daily(fetch_dataset(client, "TaiwanStockPrice",
                                         {"data_id": code, "start_date": "2022-01-01", "end_date": END_DATE}))
        lots, value = year_stats(bars, "2022")
        kind = "excluded" if code in EXCLUDED_FOR_REFERENCE else _kind(code)
        ranks.append(VolumeRank(code=code, name=names.get(code, ""), kind=kind, volume_lots=lots, value_100m=value))
        print(f"  {code} {names.get(code, '')}：{lots:,} 張", file=sys.stderr)
    return sorted(ranks, key=lambda r: r.volume_lots, reverse=True)


def fetch(client: httpx.Client, codes: list[str], out_dir: Path) -> list[str]:
    """下載指定標的並寫入 instruments、prices、dividends、splits 四個 CSV；回傳問題清單（有問題時不寫入）。"""
    names = _names(client)
    problems: list[str] = []
    instruments, prices, dividends = [], [], []
    for code in codes:
        if code not in names:
            problems.append(f"{code}：FinMind 查不到這個代號")
            continue
        bars = parse_daily(fetch_dataset(client, "TaiwanStockPrice",
                                         {"data_id": code, "start_date": START_DATE, "end_date": END_DATE}))
        closes = monthly_closes(bars)
        if len(closes) != 13:
            problems.append(f"{code}：月收盤只有 {len(closes)} 個月（應為 2021-12 到 2022-12 共 13 個月）")
        divs = parse_dividends(fetch_dataset(client, "TaiwanStockDividend", {"data_id": code, "start_date": "2021-01-01"}),
                               START_DATE, END_DATE)
        for d in divs:
            if d.stock > 0:
                problems.append(f"{code}：{d.month} 有股票股利 {d.stock} 元，引擎無法表示，請改選其他標的")
        reductions = fetch_dataset(client, "TaiwanStockCapitalReductionReferencePrice",
                                   {"data_id": code, "start_date": START_DATE, "end_date": END_DATE})
        for r in reductions:
            problems.append(f"{code}：{r.get('date')} 減資，股數與股價會一起變動，引擎無法表示，請改選其他標的")
        instruments.append({"code": code, "name": names[code], "type": _kind(code), "market": "TWSE", "tradable": "1"})
        prices += [{"month": m, "code": code, "close": c, "source": SOURCE} for m, c in sorted(closes.items())]
        dividends += [{"month": d.month, "code": code, "cash_dividend": d.cash} for d in divs if d.cash > 0]
        print(f"  {code} {names[code]}：{len(closes)} 個月，除息 {len([d for d in divs if d.cash > 0])} 次", file=sys.stderr)
    if problems:
        return problems
    out_dir.mkdir(parents=True, exist_ok=True)
    _write(out_dir / "instruments.csv", ["code", "name", "type", "market", "tradable"], instruments)
    _write(out_dir / "prices.csv", ["month", "code", "close", "source"], prices)
    _write(out_dir / "dividends.csv", ["month", "code", "cash_dividend"], dividends)
    _write(out_dir / "splits.csv", ["month", "code", "ratio", "note"], [])
    return []


def cash_ex_dates(rows: list[dict], start: str, end: str) -> list[tuple[str, float]]:
    """TaiwanStockDividend 中期間內的現金除息：[(除息交易日, 每股現金股利)]，同一天合併。"""
    result: dict[str, float] = {}
    for r in rows:
        cash = float(r.get("CashEarningsDistribution") or 0) + float(r.get("CashStatutorySurplus") or 0)
        date = r.get("CashExDividendTradingDate")
        if cash > 0 and date and start <= date <= end:
            result[date] = round(result.get(date, 0.0) + cash, 4)
    return sorted(result.items())


def fetch_daily(client: httpx.Client, codes: list[str], out_dir: Path) -> list[str]:
    """下載日收盤與除息日，寫入 daily_prices.csv 與 daily_dividends.csv；月底收盤必須和 prices.csv 相同。

    日收盤從 LEAD_START_DATE 開始（走勢圖用的前導行情）；除息日與月底收盤的比對仍從 START_DATE 開始。
    """
    monthly: dict[tuple[str, str], float] = {}
    with (out_dir / "prices.csv").open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            monthly[(row["code"], row["month"])] = float(row["close"])
    problems: list[str] = []
    prices, dividends = [], []
    for code in codes:
        bars = parse_daily(fetch_dataset(client, "TaiwanStockPrice",
                                         {"data_id": code, "start_date": LEAD_START_DATE, "end_date": END_DATE}))
        for month, close in monthly_closes(bars).items():
            if month >= START_DATE[:7] and monthly.get((code, month)) != close:
                problems.append(f"{code}：{month} 月底收盤 {close} 和 prices.csv 的 {monthly.get((code, month))} 不同")
        prices += [{"date": b.date, "code": code, "close": b.close} for b in bars]
        divs = cash_ex_dates(fetch_dataset(client, "TaiwanStockDividend", {"data_id": code, "start_date": "2021-01-01"}),
                             START_DATE, END_DATE)
        dividends += [{"date": d, "code": code, "cash_dividend": c} for d, c in divs]
        print(f"  {code}：{len(bars)} 個交易日，除息 {len(divs)} 次", file=sys.stderr)
    if problems:
        return problems
    _write(out_dir / "daily_prices.csv", ["date", "code", "close"], prices)
    _write(out_dir / "daily_dividends.csv", ["date", "code", "cash_dividend"], dividends)
    return []


def _write(path: Path, columns: list[str], rows: list[dict]) -> None:
    """寫出 UTF-8 CSV。"""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    """命令列進入點。"""
    parser = argparse.ArgumentParser(description="下載 2022 年真實行情（開發用）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("rank", help="列出候選標的 2022 年的成交量排名")
    fetch_parser = sub.add_parser("fetch", help="下載指定標的並寫入 CSV")
    fetch_parser.add_argument("codes", nargs="+")
    fetch_parser.add_argument("--out", default=str(PROJECT_ROOT / "data" / "history"))
    daily_parser = sub.add_parser("daily", help="下載 instruments.csv 中標的的日收盤與除息日")
    daily_parser.add_argument("--out", default=str(PROJECT_ROOT / "data" / "history"))
    args = parser.parse_args(argv)
    with httpx.Client(headers={"User-Agent": "finlit-mcp-dev"}) as client:
        if args.command == "rank":
            for i, r in enumerate(rank(client), 1):
                print(f"{i:>2}. {r.code:<7} {r.name:<10} {r.kind:<9} {r.volume_lots:>12,} 張 {r.value_100m:>10,.1f} 億元")
            return 0
        if args.command == "daily":
            out = Path(args.out)
            with (out / "instruments.csv").open(encoding="utf-8") as handle:
                codes = [row["code"] for row in csv.DictReader(handle)]
            problems = fetch_daily(client, codes, out)
        else:
            problems = fetch(client, args.codes, Path(args.out))
    if problems:
        print(f"共 {len(problems)} 個問題，未寫入：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"已寫入 {args.out}；接著執行 scripts/import_history.py 驗證並匯入")
    return 0


if __name__ == "__main__":
    sys.exit(main())
