"""查證模式批次測試：依序把 tests/verify_posts.csv 的貼文送進查證入口，結果寫入 turns 與 verify_claims。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe tests/run_verify.py --system S1|S2 --runs 3 [--case V01] [--yes]

- 只透過 shared/entry.verify_post() 呼叫受測系統（架構書 v3 第 5.12、7.1 節）；test_case_id 為貼文的 post_id。
- 每則貼文每次執行都開新的 session；S2 回傳的逐句標註以 db.log_verify_claims 寫入 verify_claims（重複寫入會覆寫，
  不會重複），並替每筆成功的 turns 建立一筆 judgments 供人工判定。S1 沒有逐句標註（claims 為空）。
- 有人工標註（expected_labels_json）時，印出系統標註與人工標註一致的片段數；這只是初步比對，KPI 以 scripts/kpi_report.py 為準。
- 可接續：已成功的 (system, post_id, run_no) 會跳過；額度用完時立刻停止，隔天重跑同一指令即可。
- 執行前印出尚未完成部分的預估 LLM 呼叫次數與 Neurons（S1 每則 1 次；S2 每則 usage.s2_calls_per_verify_estimate 次）；
  超過 usage.daily_neuron_budget 時要加上 --yes 才執行。
- tests/verify_posts.csv 是虛構教材，不得放進知識庫（主文件 3.7）。
"""

import argparse
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

# 直接以 python tests/run_verify.py 執行時，讓 shared 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import db
from shared.config import PROJECT_ROOT, Config, ConfigError, load_config
from shared.entry import verify_post
from shared.testset import VerifyPost, label_agreement, load_verify_posts

USER_ID = "batch"
CALL_INTERVAL_S = 1.0
EXIT_QUOTA = 2
POSTS_PATH = PROJECT_ROOT / "tests" / "verify_posts.csv"

# 測試時替換成假的 sleep，避免真的等待
_sleep: Callable[[float], None] = time.sleep


def estimate(system: str, posts: int, cfg: Config) -> tuple[float, float]:
    """回傳 posts 則貼文的（預估 LLM 呼叫次數, 預估 neurons）。"""
    usage = cfg.usage
    if system == "S2":
        calls = posts * usage.s2_calls_per_verify_estimate
        return calls, calls * usage.s2_neurons_per_call_estimate
    return float(posts), posts * usage.neurons_per_call_estimate


def select_posts(posts: list[VerifyPost], case_id: str | None) -> list[VerifyPost]:
    """依 --case 篩選貼文；沒指定就全部，篩選後沒有貼文時丟出 ValueError。"""
    selected = [post for post in posts if case_id is None or post.post_id == case_id]
    if not selected:
        raise ValueError(f"找不到符合的貼文（--case {case_id}）")
    return selected


def run(system: str, runs: int, case_id: str | None = None, yes: bool = False,
        path: Path | None = None) -> int:
    """執行查證批次測試並印出結果；正常結束回傳 0，額度用完回傳 EXIT_QUOTA，預估超過每日額度且沒有 yes 時回傳 1。"""
    cfg = load_config()
    posts = select_posts(load_verify_posts(path or POSTS_PATH), case_id)
    total = len(posts) * runs
    pending = sum(
        1 for run_no in range(1, runs + 1) for post in posts
        if db.count_runs(post.post_id, run_no, system) == 0
    )
    calls, neurons = estimate(system, pending, cfg)
    print(
        f"{system} 查證：尚未完成 {pending} 則，預估 LLM 呼叫 {calls:,.0f} 次，約 {neurons:,.0f} neurons"
        f"（每日額度 {cfg.usage.daily_neuron_budget:,.0f}）"
    )
    if neurons > cfg.usage.daily_neuron_budget and not yes:
        print("預估用量超過每日額度；確定要執行請加上 --yes", file=sys.stderr)
        return 1

    finished = skipped = errors = 0
    agree = labeled = 0
    called = False
    for run_no in range(1, runs + 1):
        for post in posts:
            if db.count_runs(post.post_id, run_no, system) > 0:
                skipped += 1
                finished += 1
                continue
            if called:
                _sleep(CALL_INTERVAL_S)
            called = True
            result = verify_post(USER_ID, post.post, uuid.uuid4().hex, test_case_id=post.post_id,
                                 run_no=run_no, system=system)
            if result.error is not None and result.error.startswith("QuotaExceededError"):
                print(f"\n額度用完，已停止。已完成 {finished} / {total}，明天 08:00 後重跑同一指令即可接續")
                return EXIT_QUOTA
            if result.error is not None:
                errors += 1
                print(f"[錯誤] {post.post_id} 第 {run_no} 次：{result.error}")
                continue
            if result.turn_id is not None:
                if result.claims:
                    db.log_verify_claims(result.turn_id, result.claims)
                db.log_judgment(result.turn_id)
            finished += 1
            labels = "、".join(f"{c.span}={c.label}" for c in result.claims) or "（沒有逐句標註）"
            note = ""
            if post.expected and system == "S2":
                hit, count = label_agreement(post.post, post.expected,
                                             [c.model_dump() for c in result.claims])
                agree += hit
                labeled += count
                note = f"；與人工標註一致 {hit} / {count}"
            print(f"[完成] {post.post_id} 第 {run_no} 次（turn_id {result.turn_id}）：{labels}{note}")

    print(f"\n已完成 {finished} / {total}（其中跳過 {skipped}），錯誤 {errors}")
    if labeled:
        print(f"本次新送出的貼文：標註一致 {agree} / {labeled}（{agree / labeled:.0%}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="查證模式批次測試，結果寫入 turns 與 verify_claims")
    parser.add_argument("--system", required=True, choices=["S1", "S2"], help="受測系統")
    parser.add_argument("--runs", type=int, default=3, help="每則貼文執行次數")
    parser.add_argument("--case", help="只跑某一則貼文，例如 V01")
    parser.add_argument("--yes", action="store_true", help="預估用量超過每日額度時仍然執行")
    args = parser.parse_args(argv)

    if args.runs < 1:
        print("--runs 至少為 1", file=sys.stderr)
        return 1
    try:
        return run(args.system, args.runs, args.case, args.yes)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
