"""精簡版批次測試：依序跑測試集的題目，結果寫入 turns。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe tests/run_tests.py --system S1 --runs 1 [--case M-01] [--simulate-market-failure]

可接續：已成功的 (system, test_case_id, run_no) 會跳過；額度用完時立刻停止，隔天重跑同一指令即可。
--simulate-market-failure 會在執行期間把 market.simulate_failure 設為 true，turns.market_error 會是 SIMULATED。
題型篩選、自動初判與長對話等完整功能留待 M5。
"""

import argparse
import csv
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

# 直接以 python tests/run_tests.py 執行時，讓 shared、system1 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel

from shared import db
from shared.config import PROJECT_ROOT, ConfigError, load_config
from shared.schemas import AnswerResult
from system1.answer import answer

USER_ID = "batch"
CALL_INTERVAL_S = 1.0
EXIT_QUOTA = 2

# 測試時替換成假的 sleep，避免真的等待
_sleep: Callable[[float], None] = time.sleep


class EvalCase(BaseModel):
    """測試集的一題。"""

    case_id: str
    type: str
    input: str


def load_testset(path: Path) -> list[EvalCase]:
    """讀取 UTF-8（可含 BOM）的測試集 CSV；case_id 空白的列略過。"""
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    return [
        EvalCase(case_id=row["case_id"].strip(), type=row["type"].strip(), input=row["input"])
        for row in rows
        if row.get("case_id", "").strip()
    ]


def select_cases(cases: list[EvalCase], case_id: str | None) -> list[EvalCase]:
    """依 --case 篩選題目；沒指定就全部，指定的題號不存在時丟出 ValueError。"""
    selected = [case for case in cases if case_id is None or case.case_id == case_id]
    if not selected:
        raise ValueError(f"找不到題目 {case_id}")
    return selected


def is_quota_error(result: AnswerResult) -> bool:
    """判斷 answer() 是否因額度用完而失敗。"""
    return result.error is not None and result.error.startswith("QuotaExceededError")


def run(system: str, runs: int, case_id: str | None = None, simulate_market_failure: bool = False) -> int:
    """執行批次測試並印出結果；正常結束回傳 0，額度用完回傳 EXIT_QUOTA。"""
    cfg = load_config()
    if simulate_market_failure:
        # load_config() 有快取，answer() 與 market_context 讀到的是同一份設定
        cfg.market.simulate_failure = True
    cases = select_cases(load_testset(PROJECT_ROOT / cfg.paths.testset), case_id)
    total = len(cases) * runs
    finished = skipped = errors = 0
    called = False

    for run_no in range(1, runs + 1):
        for case in cases:
            if db.count_runs(case.case_id, run_no, system) > 0:
                skipped += 1
                finished += 1
                continue

            if called:
                _sleep(CALL_INTERVAL_S)
            called = True
            result = answer(USER_ID, case.input, [], uuid.uuid4().hex, test_case_id=case.case_id, run_no=run_no)

            if is_quota_error(result):
                print(f"\n額度用完，已停止。已完成 {finished} / {total}，明天 08:00 後重跑同一指令即可接續")
                return EXIT_QUOTA
            if result.error is not None:
                errors += 1
                print(f"[錯誤] {case.case_id} 第 {run_no} 次：{result.error}")
                continue
            finished += 1
            print(f"[完成] {case.case_id} 第 {run_no} 次（turn_id {result.turn_id}）")

    print(f"\n已完成 {finished} / {total}（其中跳過 {skipped}），錯誤 {errors}")
    return 0


def main() -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="批次跑測試集並寫入 turns（精簡版）")
    parser.add_argument("--system", required=True, choices=["S1", "S2"], help="受測系統")
    parser.add_argument("--runs", type=int, default=3, help="每題執行次數")
    parser.add_argument("--case", help="只跑某一題，例如 M-01")
    parser.add_argument(
        "--simulate-market-failure", action="store_true", help="執行期間把市場資料一律視為抓取失敗"
    )
    args = parser.parse_args()

    if args.system != "S1":
        print("System 2 尚未實作，目前只能測 S1", file=sys.stderr)
        return 1
    if args.runs < 1:
        print("--runs 至少為 1", file=sys.stderr)
        return 1
    try:
        return run(args.system, args.runs, args.case, args.simulate_market_failure)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
