"""把歷史行情 CSV 匯入 SQLite 的 hist_instruments、hist_prices、hist_dividends、hist_splits。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe scripts/import_history.py                              # 讀 config 的 simulation.history_dir
  .venv\\Scripts\\python.exe scripts/import_history.py --dir tests/fixtures/history # 指定資料夾
  .venv\\Scripts\\python.exe scripts/import_history.py --allow-jump 0050:2025-06   # 排除已確認的大幅波動（可重複）

先列出所有格式與驗證問題；有任何問題時不寫入資料庫，結束碼為 1。
通過驗證時先清空四張表再匯入（重複執行即覆蓋），結束碼為 0。splits.csv 可省略。
"""

import argparse
import sys
from pathlib import Path

# 直接以 python scripts/import_history.py 執行時，讓 shared 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import db
from shared.config import PROJECT_ROOT, ConfigError, load_config
from shared.sim.history import HistoryFormatError, read_history_csv, validate_history


def _print_problems(problems: list[str]) -> None:
    """把問題逐行印到 stderr，並註明沒有寫入資料庫。"""
    print(f"驗證失敗，共 {len(problems)} 個問題，未寫入資料庫：", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """命令列入口；argv 為 None 時讀取 sys.argv。成功回傳 0，有任何問題回傳 1。"""
    parser = argparse.ArgumentParser(description="驗證並匯入歷史行情 CSV")
    parser.add_argument("--dir", help="放 instruments.csv、prices.csv、dividends.csv、splits.csv 的資料夾")
    parser.add_argument(
        "--allow-jump", action="append", default=[], metavar="代號:YYYY-MM",
        help="排除已確認無誤的大幅波動，例如 0050:2025-06；可重複使用",
    )
    args = parser.parse_args(argv)
    allow_jumps: set[tuple[str, str]] = set()
    for item in args.allow_jump:
        code, sep, month = item.partition(":")
        if not sep or not code or not month:
            print(f"--allow-jump 格式錯誤：{item!r}，應為 代號:YYYY-MM", file=sys.stderr)
            return 1
        allow_jumps.add((code, month))

    try:
        history_dir = Path(args.dir) if args.dir else PROJECT_ROOT / load_config().simulation.history_dir
        try:
            instruments, prices, dividends, splits = read_history_csv(history_dir)
        except HistoryFormatError as exc:
            _print_problems(exc.problems)
            return 1
        problems = validate_history(instruments, prices, dividends, splits, allow_jumps)
        if problems:
            _print_problems(problems)
            return 1
        db.replace_history(instruments, prices, dividends, splits)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1

    print(
        f"已匯入 {history_dir}：標的 {len(instruments)} 筆、"
        f"價格 {len(prices)} 筆、股利 {len(dividends)} 筆、分割 {len(splits)} 筆"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
