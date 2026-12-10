"""把 SQLite 的批次測試紀錄匯出成 Verification Log v1.0，或統計每日用量。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe scripts/export_log.py           # 產出 logs/verification_log_v1.csv
  .venv\\Scripts\\python.exe scripts/export_log.py --usage   # 依 UTC 日期與系統印出呼叫次數、token 與預估 Neurons
  加上 --system S1|S2 只匯出或統計該系統。

Verification Log 只收批次測試中成功的紀錄（test_case_id 有值、error 為 NULL），
判定欄位取 judgments 最新一筆；輸出 UTF-8 BOM 的 CSV，Excel 開啟中文才不會亂碼。
用量統計把 turns 的每一筆算成 llm_calls 次呼叫（S2 有記錄；沒有時算 1 次，含失敗），
預估 Neurons = 呼叫次數 × neurons_per_call_estimate（S2 用 s2_neurons_per_call_estimate）。
標準答案與依據同時查 config 的測試集、tests/regression_s2.csv 與 tests/regression_life.csv。
"""

import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

# 直接以 python scripts/export_log.py 執行時，讓 shared 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel

from shared import db
from shared.config import PROJECT_ROOT, ConfigError, UsageSettings, load_config
from shared.testset import EvalCase, load_testset

LOG_FILE = "verification_log_v1.csv"
REGRESSION_PATH = PROJECT_ROOT / "tests" / "regression_s2.csv"
REGRESSION_LIFE_PATH = PROJECT_ROOT / "tests" / "regression_life.csv"   # 平行人生 CF01（architecture_daily.md 第 17.9 節）
LOG_COLUMNS = [
    "編號", "日期", "版本", "輸入", "輸出", "錯誤類型", "是否正確",
    "標準答案與依據", "可能原因", "模型", "提示詞版本", "耗時",
]
CORRECT_TEXT = {1: "是", 0: "否"}


class UsageRow(BaseModel):
    """某個 UTC 日期、某個系統的用量。"""

    date: str
    system: str
    calls: int
    input_tokens: int
    output_tokens: int
    neurons: float


def _expected(case: EvalCase | None) -> str:
    """組出「標準答案（依據：…）」；測試集找不到這題時回傳空字串。"""
    if case is None:
        return ""
    if case.basis:
        return f"{case.expected}（依據：{case.basis}）"
    return case.expected


def build_log_rows(results: list[db.CaseResult], cases: list[EvalCase]) -> list[dict[str, str]]:
    """把批次測試紀錄轉成 Verification Log 的列；標準答案與依據從測試集對應 case_id 取得。"""
    by_id = {case.case_id: case for case in cases}
    return [
        {
            "編號": f"{result.test_case_id}-{result.run_no}",
            "日期": result.created_at[:10],
            "版本": result.system,
            "輸入": result.question,
            "輸出": result.answer or "",
            "錯誤類型": result.error_type or "",
            "是否正確": CORRECT_TEXT.get(result.is_correct, ""),
            "標準答案與依據": _expected(by_id.get(result.test_case_id or "")),
            "可能原因": result.note or "",
            "模型": result.model,
            "提示詞版本": result.prompt_version,
            "耗時": "" if result.latency_ms is None else str(result.latency_ms),
        }
        for result in results
    ]


def export_log(path: Path, system: str | None = None) -> int:
    """匯出 Verification Log 到 path（UTF-8 BOM），回傳寫入筆數；system 有值時只匯出該系統。"""
    cfg = load_config()
    testset = PROJECT_ROOT / cfg.paths.testset
    cases = load_testset(testset) if testset.exists() else []
    for extra in (REGRESSION_PATH, REGRESSION_LIFE_PATH):
        if extra.exists():
            cases += load_testset(extra)
    results = [r for r in db.list_case_results() if system is None or r.system == system]
    rows = build_log_rows(results, cases)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=LOG_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def _utc_date(created_at: str) -> str:
    """把台北時區的 ISO 8601 時間轉成 UTC 日期（Cloudflare 免費額度以 UTC 00:00 重置）。"""
    return datetime.fromisoformat(created_at).astimezone(timezone.utc).date().isoformat()


def usage_rows(turns: list[db.TurnRow], settings: UsageSettings) -> list[UsageRow]:
    """依 UTC 日期與系統統計呼叫次數、token 合計與預估 Neurons，依日期、系統排序。"""
    groups: dict[tuple[str, str], list[int]] = {}  # (日期, 系統) → [呼叫次數, input, output]
    for turn in turns:
        totals = groups.setdefault((_utc_date(turn.created_at), turn.system), [0, 0, 0])
        totals[0] += turn.llm_calls or 1
        totals[1] += turn.input_tokens or 0
        totals[2] += turn.output_tokens or 0
    return [
        UsageRow(
            date=date, system=system, calls=calls, input_tokens=input_tokens,
            output_tokens=output_tokens,
            neurons=calls * (settings.s2_neurons_per_call_estimate if system == "S2"
                             else settings.neurons_per_call_estimate),
        )
        for (date, system), (calls, input_tokens, output_tokens) in sorted(groups.items())
    ]


def print_usage(rows: list[UsageRow], settings: UsageSettings) -> None:
    """印出用量表；最後一欄是預估 Neurons 占每日免費額度的比例。"""
    print("日期（UTC）  系統  呼叫次數  input_tokens  output_tokens  預估 Neurons  占每日額度")
    for row in rows:
        share = row.neurons / settings.daily_neuron_budget
        print(
            f"{row.date}  {row.system:<4}  {row.calls:>8}  {row.input_tokens:>12}  "
            f"{row.output_tokens:>13}  {row.neurons:>12,.0f}  {share:>10.1%}"
        )
    if not rows:
        print("（沒有任何紀錄）")


def main() -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="匯出 Verification Log 或統計每日用量")
    parser.add_argument("--usage", action="store_true", help="依 UTC 日期與系統印出用量統計")
    parser.add_argument("--system", choices=["S1", "S2"], help="只匯出或統計這個系統")
    args = parser.parse_args()

    try:
        cfg = load_config()
        if args.usage:
            turns = [t for t in db.list_turns() if args.system is None or t.system == args.system]
            print_usage(usage_rows(turns, cfg.usage), cfg.usage)
            return 0
        path = PROJECT_ROOT / cfg.paths.logs / LOG_FILE
        count = export_log(path, args.system)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1
    print(f"已匯出 {count} 筆：{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
