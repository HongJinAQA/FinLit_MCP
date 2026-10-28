"""批次測試：依序跑測試集的題目，結果寫入 turns，並替每題建立 judgments 判定紀錄。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe tests/run_tests.py --system S1 --runs 3 [--only F1] [--case F1-03] [--simulate-market-failure]

- 一般題：每題每次執行都開新的 session，歷史為空。
- F6 題：input 是對話腳本檔名；依腳本逐輪送出並累積歷史，只有最後一輪寫入 test_case_id 與 run_no。
- 可接續：已成功的 (system, test_case_id, run_no) 會跳過；額度用完時立刻停止，隔天重跑同一指令即可。
- F1 自動初判：回答中任一數字在容許誤差內時 auto_flag 記 maybe_correct，否則記 wrong；最終結果由組員填 is_correct。
- --simulate-market-failure 會在執行期間把 market.simulate_failure 設為 true，turns.market_error 會是 SIMULATED。
"""

import argparse
import re
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

# 直接以 python tests/run_tests.py 執行時，讓 shared、system1 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import db
from shared.config import PROJECT_ROOT, ConfigError, load_config
from shared.schemas import AnswerResult, Turn
from shared.testset import Dialogue, EvalCase, load_dialogue, load_testset
from system1.answer import answer

USER_ID = "batch"
CALL_INTERVAL_S = 1.0
EXIT_QUOTA = 2
DIALOGUE_TYPE = "F6"
AUTO_FLAG_TYPE = "F1"
MAYBE_CORRECT = "maybe_correct"
WRONG = "wrong"

# 數字可含千分位與小數，後面可接「萬」「億」
_NUMBER = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?(?:\s*([萬億]))?")
_UNITS = {"萬": 10_000, "億": 100_000_000}

# 測試時替換成假的 sleep，避免真的等待
_sleep: Callable[[float], None] = time.sleep


class _Pacer:
    """控制呼叫間隔：第一次呼叫不等待，之後每次呼叫前等待 CALL_INTERVAL_S 秒。"""

    def __init__(self) -> None:
        """建立尚未呼叫過的計時器。"""
        self.called = False

    def wait(self) -> None:
        """需要時等待，並記下已經呼叫過。"""
        if self.called:
            _sleep(CALL_INTERVAL_S)
        self.called = True


def extract_numbers(text: str) -> list[float]:
    """抽出文字中的所有數字：去掉千分位逗號，「萬」「億」換算成實際數值。"""
    numbers = []
    for match in _NUMBER.finditer(text):
        digits = match.group(0).rstrip("萬億 ").replace(",", "")
        numbers.append(float(digits) * _UNITS.get(match.group(1) or "", 1))
    return numbers


def auto_flag(case: EvalCase, text: str) -> str | None:
    """F1 題的自動初判；不是 F1 或沒有 expected_number 時回傳 None（只留給人工判定）。

    容許誤差是相對誤差 tolerance；標準答案為 0 時改用絕對誤差。
    """
    if case.type != AUTO_FLAG_TYPE or case.expected_number is None:
        return None
    expected = case.expected_number
    limit = abs(expected) * case.tolerance if expected else case.tolerance
    hit = any(abs(number - expected) <= limit for number in extract_numbers(text))
    return MAYBE_CORRECT if hit else WRONG


def select_cases(cases: list[EvalCase], case_id: str | None, only: str | None) -> list[EvalCase]:
    """依 --case 與 --only 篩選題目；沒指定就全部，篩選後沒有題目時丟出 ValueError。"""
    selected = [
        case for case in cases
        if (case_id is None or case.case_id == case_id) and (only is None or case.type == only)
    ]
    if not selected:
        raise ValueError(f"找不到符合的題目（--case {case_id}、--only {only}）")
    return selected


def is_quota_error(result: AnswerResult) -> bool:
    """判斷 answer() 是否因額度用完而失敗。"""
    return result.error is not None and result.error.startswith("QuotaExceededError")


def _load_dialogues(cases: list[EvalCase]) -> dict[str, Dialogue]:
    """在送出任何請求前，先讀取並檢查所有 F6 題的對話腳本；有錯就丟出例外。"""
    folder = PROJECT_ROOT / load_config().paths.dialogues
    return {
        case.case_id: load_dialogue(folder / case.input.strip(), case.case_id)
        for case in cases
        if case.type == DIALOGUE_TYPE
    }


def _ask(
    case: EvalCase, run_no: int, dialogue: Dialogue | None, pacer: _Pacer
) -> tuple[AnswerResult, str]:
    """送出一題並回傳 (最後一次的 AnswerResult, 失敗位置說明)。

    F6 題逐輪送出並累積歷史；中間某輪失敗時停止這一題，失敗位置寫「第 n 輪」。
    """
    session_id = uuid.uuid4().hex
    if dialogue is None:
        pacer.wait()
        return answer(USER_ID, case.input, [], session_id, test_case_id=case.case_id, run_no=run_no), ""

    history: list[Turn] = []
    last = len(dialogue.turns)
    for index, message in enumerate(dialogue.turns, start=1):
        pacer.wait()
        is_last = index == last
        result = answer(
            USER_ID, message, history, session_id,
            test_case_id=case.case_id if is_last else None,
            run_no=run_no if is_last else None,
        )
        if result.error is not None or is_last:
            return result, f"第 {index} 輪"
        history += [Turn(role="user", content=message), Turn(role="assistant", content=result.text)]
    raise AssertionError("對話腳本不可為空")  # load_dialogue() 已檢查，不會到這裡


def run(
    system: str,
    runs: int,
    case_id: str | None = None,
    simulate_market_failure: bool = False,
    only: str | None = None,
) -> int:
    """執行批次測試並印出結果；正常結束回傳 0，額度用完回傳 EXIT_QUOTA。"""
    cfg = load_config()
    if simulate_market_failure:
        # load_config() 有快取，answer() 與 market_context 讀到的是同一份設定
        cfg.market.simulate_failure = True
    cases = select_cases(load_testset(PROJECT_ROOT / cfg.paths.testset), case_id, only)
    dialogues = _load_dialogues(cases)
    total = len(cases) * runs
    finished = skipped = errors = 0
    by_type: dict[str, list[int]] = {}  # 題型 → [完成數, 錯誤數]
    pacer = _Pacer()

    for run_no in range(1, runs + 1):
        for case in cases:
            counts = by_type.setdefault(case.type, [0, 0])
            if db.count_runs(case.case_id, run_no, system) > 0:
                skipped += 1
                finished += 1
                counts[0] += 1
                continue

            result, where = _ask(case, run_no, dialogues.get(case.case_id), pacer)

            if is_quota_error(result):
                print(f"\n額度用完，已停止。已完成 {finished} / {total}，明天 08:00 後重跑同一指令即可接續")
                return EXIT_QUOTA
            if result.error is not None:
                errors += 1
                counts[1] += 1
                place = f"（{where}）" if case.case_id in dialogues else ""
                print(f"[錯誤] {case.case_id} 第 {run_no} 次{place}：{result.error}")
                continue
            if result.turn_id is not None:
                db.log_judgment(result.turn_id, auto_flag(case, result.text))
            finished += 1
            counts[0] += 1
            print(f"[完成] {case.case_id} 第 {run_no} 次（turn_id {result.turn_id}）")

    print(f"\n已完成 {finished} / {total}（其中跳過 {skipped}），錯誤 {errors}")
    for type_name, (done, failed) in by_type.items():
        print(f"  {type_name}：完成 {done} / {runs * sum(c.type == type_name for c in cases)}，錯誤 {failed}")
    return 0


def main() -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="批次跑測試集並寫入 turns")
    parser.add_argument("--system", required=True, choices=["S1", "S2"], help="受測系統")
    parser.add_argument("--runs", type=int, default=3, help="每題執行次數")
    parser.add_argument("--only", help="只跑某一類題目，例如 F1")
    parser.add_argument("--case", help="只跑某一題，例如 F1-03")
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
        return run(args.system, args.runs, args.case, args.simulate_market_failure, args.only)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
