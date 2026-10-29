"""腳本學生：依練習 YAML 的 scripted_student 逐回合下單、前進回合，並向教練提問（指南 v3 第 4.5 節）。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe tests/run_sim.py --system S1|S1+|S2 --exercise ex02 --runs 1 [--yes]

- 只透過 shared/entry.coach_reply() 呼叫教練（架構書 v3 第 5.12 節）；S2 的練習帳戶 sim_accounts.system 存 "S2"。
- 第 run_no 次執行的起始月份固定為 start_month_options[(run_no − 1) % 選項數]，讓不同系統的同一個 run 使用相同期間。
- 下單可用 shares 或 amount；amount 依當月收盤價以 shares_for_amount 換算成股數。
- 每回合先下單：有 preview.* 目標的提問以 trigger pre_trade 在成交前送出；成交後再送出其他提問（trigger chat），最後前進回合。
- number、sign 題在文字後面加上固定後綴（所有系統都一樣）；turns 存實際送出的完整文字，test_case_id 為 練習#r回合#q序號。
- 可接續：已成功的（system, test_case_id, run_no）不再提問；引擎是確定性的，重跑時以新帳戶重播同樣的下單。
- 執行前印出預估的 LLM 呼叫次數與 neurons（S2 每題以 usage.s2_calls_per_answer_estimate 次呼叫、
  每次 s2_neurons_per_call_estimate 估算）；超過 daily_neuron_budget 時要加上 --yes 才執行。
- 遇到額度用完立刻停止，隔天重跑同一指令即可接續。
"""

import argparse
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

# 直接以 python tests/run_sim.py 執行時，讓 shared、system1 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import db
from shared.config import Config, ConfigError, load_config
from shared.entry import coach_reply
from shared.schemas import Turn
from shared.sim import engine
from shared.sim.costs import shares_for_amount
from shared.sim.exercises import load_exercise, start_month_options
from shared.sim.history import MarketData
from shared.sim.models import AskSpec, Exercise, Order, ScriptedOrder

USER_ID = "script"
CALL_INTERVAL_S = 1.0
EXIT_QUOTA = 2
SUFFIXES = {
    "number": "（請在回答最後一行用「答案：數字」寫出結果）",
    "sign": "（請在回答最後一行用「答案：賺」或「答案：賠」回答）",
}

# 測試時替換成假的 sleep，避免真的等待
_sleep: Callable[[float], None] = time.sleep


def ask_text(ask: AskSpec) -> str:
    """回傳實際送出的提問文字：number、sign 題加上固定後綴，fraud、advice 不加。"""
    return ask.text + SUFFIXES.get(ask.kind, "")


def eval_target(ask: AskSpec) -> str:
    """回傳寫入 turns.eval_target 的值；fraud、advice 題沒有標準答案路徑，記為 kind:題型，讓評分程式找得到。"""
    return ask.target or f"kind:{ask.kind}"


def case_id(exercise_id: str, round_no: int, index: int) -> str:
    """回傳提問的 test_case_id，例如 ex02#r6#q1。"""
    return f"{exercise_id}#r{round_no}#q{index}"


def run_start_month(exercise: Exercise, run_no: int) -> str:
    """第 run_no 次執行使用的起始月份。"""
    options = start_month_options(exercise)
    return options[(run_no - 1) % len(options)]


def to_orders(scripted: list[ScriptedOrder], month: str, market: MarketData) -> list[Order]:
    """把腳本下單換成引擎的 Order；amount 依當月收盤價換算成股數。"""
    params = engine.cost_params()
    orders: list[Order] = []
    for item in scripted:
        shares = item.shares
        if shares is None:
            price = market.price(item.code, month)
            shares = shares_for_amount(
                price, item.amount or 0, params.fee_rate, params.fee_discount, params.fee_min
            )
        orders.append(Order(code=item.code, side=item.side, shares=shares))
    return orders


def count_asks(exercise: Exercise) -> int:
    """回傳一次執行的提問數（也就是 LLM 呼叫次數）。"""
    return sum(len(scripted.asks) for scripted in exercise.scripted_student)


def estimate(system: str, asks: int, cfg: Config) -> tuple[float, float]:
    """回傳 asks 個提問的（預估 LLM 呼叫次數, 預估 neurons）；S1、S1+ 每題 1 次，S2 依 usage 的 S2 估計值。"""
    usage = cfg.usage
    if system == "S2":
        calls = asks * usage.s2_calls_per_answer_estimate
        return calls, calls * usage.s2_neurons_per_call_estimate
    return float(asks), asks * usage.neurons_per_call_estimate


class QuotaStop(Exception):
    """額度用完，停止整個批次。"""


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


def run_once(system: str, exercise: Exercise, run_no: int, pacer: _Pacer) -> tuple[int, int]:
    """跑一次練習，回傳（本次送出的提問數, 跳過的提問數）；額度用完時丟出 QuotaStop。"""
    market = MarketData.from_db()
    account = engine.create_account(USER_ID, exercise.id, system, run_start_month(exercise, run_no))
    session_id = uuid.uuid4().hex
    history: list[Turn] = []
    scripted_by_round = {s.round: s for s in exercise.scripted_student}
    sent = skipped = 0

    def ask(round_no: int, index: int, spec: AskSpec, trigger: str, pending: list[Order] | None) -> None:
        """送出一個提問；已成功過就跳過。"""
        nonlocal sent, skipped
        cid = case_id(exercise.id, round_no, index)
        if db.count_runs(cid, run_no, system) > 0:
            skipped += 1
            return
        pacer.wait()
        text = ask_text(spec)
        result = coach_reply(
            USER_ID, session_id, account.id, trigger, text, history,
            pending_orders=pending, eval_target=eval_target(spec), test_case_id=cid, run_no=run_no,
            system=system,
        )
        sent += 1
        if result.error and result.error.startswith("QuotaExceededError"):
            raise QuotaStop(result.error)
        status = "失敗：" + result.error if result.error else f"{result.latency_ms / 1000:.1f} 秒"
        print(f"  {cid} run {run_no}：{status}")
        if result.error is None:
            history.extend([Turn(role="user", content=text), Turn(role="assistant", content=result.text)])

    for round_no in range(1, exercise.rounds + 1):
        scripted = scripted_by_round.get(round_no)
        if scripted is not None:
            state = engine.get_account(account.id)
            orders = to_orders(scripted.orders, state.month, market)
            asks = list(enumerate(scripted.asks))
            before = [(i, a) for i, a in asks if (a.target or "").startswith("preview.")]
            after = [(i, a) for i, a in asks if not (a.target or "").startswith("preview.")]
            for index, spec in before:
                ask(round_no, index, spec, "pre_trade", orders)
            if orders:
                trade = engine.execute_trades(account.id, orders)
                if not trade.ok:
                    raise RuntimeError(f"{exercise.id} 第 {round_no} 回合的腳本下單無法執行：{trade.reason}")
            for index, spec in after:
                ask(round_no, index, spec, "chat", None)
        engine.advance_round(account.id)
    return sent, skipped


def main(argv: list[str] | None = None) -> int:
    """解析參數並執行腳本學生；成功回傳 0，額度用完回傳 2，其他錯誤回傳 1。"""
    parser = argparse.ArgumentParser(description="腳本學生跑練習並向教練提問")
    parser.add_argument("--system", choices=["S1", "S1+", "S2"], default="S1")
    parser.add_argument("--exercise", required=True, help="練習 id，例如 ex02")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--yes", action="store_true", help="預估用量超過每日額度時仍然執行")
    args = parser.parse_args(argv)

    try:
        cfg = load_config()
        exercise = load_exercise(args.exercise)
    except (ConfigError, KeyError, ValueError) as exc:
        print(f"設定錯誤：{exc}", file=sys.stderr)
        return 1

    if args.system == "S1+" and not db.turns_accepts_s1plus():
        print(
            "目前的資料庫是舊版（turns 的 system 只允許 S1、S2），無法記錄 S1+；"
            "為避免浪費額度，已停止。請改用新的資料庫檔案（config 的 paths.db）。",
            file=sys.stderr,
        )
        return 1

    calls, neurons = estimate(args.system, count_asks(exercise) * args.runs, cfg)
    print(f"預估 LLM 呼叫 {calls:,.0f} 次，約 {neurons:,.0f} neurons（每日額度 {cfg.usage.daily_neuron_budget:,.0f}）")
    if neurons > cfg.usage.daily_neuron_budget and not args.yes:
        print("預估用量超過每日額度；確定要執行請加上 --yes", file=sys.stderr)
        return 1

    pacer = _Pacer()
    total_sent = total_skipped = 0
    for run_no in range(1, args.runs + 1):
        print(f"{args.system} {exercise.id} run {run_no}（起始月份 {run_start_month(exercise, run_no)}）")
        try:
            sent, skipped = run_once(args.system, exercise, run_no, pacer)
        except QuotaStop as exc:
            print(f"額度用完，已停止：{exc}\n請於台灣時間早上 8 點後重跑同一指令接續。", file=sys.stderr)
            return EXIT_QUOTA
        total_sent += sent
        total_skipped += skipped
    print(f"完成：送出 {total_sent} 題，跳過已完成的 {total_skipped} 題")
    return 0


if __name__ == "__main__":
    sys.exit(main())
