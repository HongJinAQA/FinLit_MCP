"""批次測試：依序跑測試集的題目，結果寫入 turns，並替每題建立 judgments 判定紀錄。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe tests/run_tests.py --system S1|S2 --runs 3 [--set testset|regression]
      [--only F1] [--case F1-03] [--simulate-market-failure] [--yes]

- 只透過 shared/entry.answer() 呼叫受測系統（架構書 v3 第 5.12 節），--system 決定走 S1 或 S2。
- --set testset（預設）讀 config 的 paths.testset；--set regression 讀 tests/regression_s2.csv（R01–R12）。
- 一般題：每題每次執行都開新的 session，歷史為空。
- F6 題：input 是對話腳本檔名；依腳本逐輪送出並累積歷史，只有最後一輪寫入 test_case_id 與 run_no。
- 回歸題的 dialogue 欄位有值時（各輪以「 || 」分隔）同樣逐輪送出，只有最後一輪寫入 test_case_id 與 run_no。
- 回歸題的 simulate_market_failure 為 1 時，只在該題執行期間模擬市場資料抓取失敗（R09）。
- 可接續：已成功的 (system, test_case_id, run_no) 會跳過；額度用完時立刻停止，隔天重跑同一指令即可。
- 執行前印出尚未完成部分的預估 LLM 呼叫次數與 Neurons（S2 以每則回答 usage.s2_calls_per_answer_estimate 次估算）；
  超過 usage.daily_neuron_budget 時要加上 --yes 才執行。
- F1 自動初判：回答中任一數字在容許誤差內時 auto_flag 記 maybe_correct，否則記 wrong；最終結果由組員填 is_correct。
- --simulate-market-failure 會在執行期間把 market.simulate_failure 設為 true，turns.market_error 會是 SIMULATED。
"""

import argparse
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

# 直接以 python tests/run_tests.py 執行時，讓 shared、system1 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml

from shared import db
from shared.config import CONFIG_ENV, PROJECT_ROOT, Config, ConfigError, config_path, load_config
from shared.entry import answer
from shared.schemas import AnswerResult, Turn
from shared.testset import Dialogue, EvalCase, load_dialogue, load_testset

USER_ID = "batch"
CALL_INTERVAL_S = 1.0
EXIT_QUOTA = 2
DIALOGUE_TYPE = "F6"
AUTO_FLAG_TYPE = "F1"
MAYBE_CORRECT = "maybe_correct"
WRONG = "wrong"
REGRESSION_PATH = PROJECT_ROOT / "tests" / "regression_s2.csv"
SETS = ("testset", "regression")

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
    """在送出任何請求前，先讀取並檢查所有多輪題；有錯就丟出例外。

    dialogue 欄位有值的題目（回歸題）直接使用該欄位的各輪；最後一輪與 input 不同時，把 input 補為最後一輪。
    其餘 F6 題讀 config 的 paths.dialogues 中的對話腳本。
    """
    folder = PROJECT_ROOT / load_config().paths.dialogues
    dialogues: dict[str, Dialogue] = {}
    for case in cases:
        if case.dialogue:
            turns = list(case.dialogue)
            if case.input.strip() and turns[-1] != case.input.strip():
                turns.append(case.input.strip())
            dialogues[case.case_id] = Dialogue(case_id=case.case_id, turns=turns)
        elif case.type == DIALOGUE_TYPE:
            dialogues[case.case_id] = load_dialogue(folder / case.input.strip(), case.case_id)
    return dialogues


def load_cases(set_name: str) -> list[EvalCase]:
    """依 --set 讀取題目：testset 讀 config 的 paths.testset，regression 讀 tests/regression_s2.csv。"""
    if set_name not in SETS:
        raise ValueError(f"--set 只能是 {'、'.join(SETS)}：{set_name}")
    if set_name == "regression":
        return load_testset(REGRESSION_PATH)
    return load_testset(PROJECT_ROOT / load_config().paths.testset)


def llm_calls(system: str, answers: int, cfg: Config) -> float:
    """回傳 answers 則回答的預估 LLM 呼叫次數：S1 每則 1 次，S2 每則 usage.s2_calls_per_answer_estimate 次。"""
    return answers * (cfg.usage.s2_calls_per_answer_estimate if system == "S2" else 1)


def estimate(system: str, answers: int, cfg: Config) -> float:
    """回傳 answers 則回答的預估 Neurons；S1 每次呼叫 neurons_per_call_estimate，S2 每次 s2_neurons_per_call_estimate。"""
    per_call = cfg.usage.s2_neurons_per_call_estimate if system == "S2" else cfg.usage.neurons_per_call_estimate
    return llm_calls(system, answers, cfg) * per_call


def _write_failure_config() -> Path:
    """複製目前的設定檔並把 market.simulate_failure 設為 true，寫到暫存檔後回傳路徑（給 S2 的 MCP 子行程讀）。"""
    raw = yaml.safe_load(config_path().read_text(encoding="utf-8"))
    raw.setdefault("market", {})["simulate_failure"] = True
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".yaml", prefix="finlit_sim_fail_", delete=False, encoding="utf-8"
    )
    with handle:
        yaml.safe_dump(raw, handle, allow_unicode=True, sort_keys=False)
    return Path(handle.name)


def _restart_mcp_servers() -> None:
    """關閉 System 2 的 MCP Client 單例；下一次呼叫會以目前的環境變數重新啟動 Server 子行程。"""
    from system2.mcp_client import close_caller

    close_caller()


@contextmanager
def market_failure(system: str, cfg: Config) -> Iterator[None]:
    """在 with 區塊內模擬市場資料抓取失敗，離開後還原。

    本行程讀到的 config（有快取）直接設為 true，S1 的 market_context 與 inprocess 的 finlit-market 都讀得到；
    S2 且 mcp.transport 為 stdio 時，finlit-market 在子行程中讀自己的設定，所以另外寫一份 simulate_failure
    為 true 的暫存設定檔，以 FINLIT_CONFIG_PATH 指向它並重啟 MCP Server；離開時還原環境變數並再重啟一次。
    """
    previous = cfg.market.simulate_failure
    cfg.market.simulate_failure = True
    stdio = system == "S2" and cfg.mcp.transport == "stdio"
    old_env = os.environ.get(CONFIG_ENV)
    temp: Path | None = None
    if stdio:
        temp = _write_failure_config()
        os.environ[CONFIG_ENV] = str(temp)
        _restart_mcp_servers()
    try:
        yield
    finally:
        cfg.market.simulate_failure = previous
        if stdio:
            if old_env is None:
                os.environ.pop(CONFIG_ENV, None)
            else:
                os.environ[CONFIG_ENV] = old_env
            _restart_mcp_servers()
            if temp is not None:
                temp.unlink(missing_ok=True)


def _ask(
    system: str, case: EvalCase, run_no: int, dialogue: Dialogue | None, pacer: _Pacer
) -> tuple[AnswerResult, str]:
    """送出一題並回傳 (最後一次的 AnswerResult, 失敗位置說明)。

    多輪題逐輪送出並累積歷史；中間某輪失敗時停止這一題，失敗位置寫「第 n 輪」。
    """
    session_id = uuid.uuid4().hex
    if dialogue is None:
        pacer.wait()
        return answer(USER_ID, case.input, [], session_id, test_case_id=case.case_id, run_no=run_no,
                      system=system), ""

    history: list[Turn] = []
    last = len(dialogue.turns)
    for index, message in enumerate(dialogue.turns, start=1):
        pacer.wait()
        is_last = index == last
        result = answer(
            USER_ID, message, history, session_id,
            test_case_id=case.case_id if is_last else None,
            run_no=run_no if is_last else None,
            system=system,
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
    set_name: str = "testset",
    yes: bool = False,
) -> int:
    """執行批次測試並印出結果；正常結束回傳 0，額度用完回傳 EXIT_QUOTA，預估超過每日額度且沒有 yes 時回傳 1。"""
    cfg = load_config()
    cases = select_cases(load_cases(set_name), case_id, only)
    dialogues = _load_dialogues(cases)

    pending = sum(
        len(dialogues[case.case_id].turns) if case.case_id in dialogues else 1
        for run_no in range(1, runs + 1)
        for case in cases
        if db.count_runs(case.case_id, run_no, system) == 0
    )
    neurons = estimate(system, pending, cfg)
    print(
        f"{system} {set_name}：尚未完成的部分預估 LLM 呼叫 {llm_calls(system, pending, cfg):,.0f} 次，"
        f"約 {neurons:,.0f} neurons（每日額度 {cfg.usage.daily_neuron_budget:,.0f}）"
    )
    if neurons > cfg.usage.daily_neuron_budget and not yes:
        print("預估用量超過每日額度；確定要執行請加上 --yes（額度用完時會自動停止，隔天可接續）", file=sys.stderr)
        return 1

    if simulate_market_failure:
        with market_failure(system, cfg):
            return _run_cases(system, runs, cases, dialogues, cfg, all_failing=True)
    return _run_cases(system, runs, cases, dialogues, cfg, all_failing=False)


def _run_cases(
    system: str,
    runs: int,
    cases: list[EvalCase],
    dialogues: dict[str, Dialogue],
    cfg: Config,
    all_failing: bool,
) -> int:
    """依序送出每題每次執行並印出結果；all_failing 為 False 時，simulate_market_failure 的題目個別模擬抓取失敗。"""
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

            dialogue = dialogues.get(case.case_id)
            if case.simulate_market_failure and not all_failing:
                with market_failure(system, cfg):
                    result, where = _ask(system, case, run_no, dialogue, pacer)
            else:
                result, where = _ask(system, case, run_no, dialogue, pacer)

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


def main(argv: list[str] | None = None) -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="批次跑測試集並寫入 turns")
    parser.add_argument("--system", required=True, choices=["S1", "S2"], help="受測系統")
    parser.add_argument("--runs", type=int, default=3, help="每題執行次數")
    parser.add_argument("--set", dest="set_name", choices=SETS, default="testset",
                        help="testset：config 的測試集；regression：tests/regression_s2.csv")
    parser.add_argument("--only", help="只跑某一類題目，例如 F1")
    parser.add_argument("--case", help="只跑某一題，例如 F1-03")
    parser.add_argument(
        "--simulate-market-failure", action="store_true", help="執行期間把市場資料一律視為抓取失敗"
    )
    parser.add_argument("--yes", action="store_true", help="預估用量超過每日額度時仍然執行")
    args = parser.parse_args(argv)

    if args.runs < 1:
        print("--runs 至少為 1", file=sys.stderr)
        return 1
    try:
        return run(args.system, args.runs, args.case, args.simulate_market_failure, args.only,
                   args.set_name, args.yes)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
