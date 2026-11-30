"""把人工判定的 CSV 匯入 judgments，供 Verification Log 與 KPI 報表使用。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe scripts/import_judgments.py logs/judgments_s1_regression.csv

CSV 欄位：turn_id、編號（只供閱讀，例如 R01-1）、is_correct、error_type、citation_ok、refused、note、judged_by。
is_correct、citation_ok、refused 填 1、0 或留空（未判定）。每次匯入都新增一筆判定，
讀取時以最新一筆為準，所以修改 CSV 後重新匯入即可覆蓋先前的結果。
"""

import argparse
import csv
import sys
from pathlib import Path

# 直接以 python scripts/import_judgments.py 執行時，讓 shared 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError

from shared import db
from shared.config import ConfigError


def _flag(value: str | None) -> int | None:
    """把 CSV 的 1、0、空白轉成 1、0、None；其他值丟 ValueError。"""
    text = (value or "").strip()
    if text == "":
        return None
    if text in ("0", "1"):
        return int(text)
    raise ValueError(f"只能填 1、0 或留空：{text!r}")


def read_judgments(path: Path) -> list[db.Judgment]:
    """讀取判定 CSV（UTF-8，可含 BOM），回傳 Judgment 清單；格式錯誤時丟 ValueError 並指出行號。"""
    judgments = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for line_no, row in enumerate(csv.DictReader(handle), start=2):
            try:
                judgments.append(db.Judgment(
                    turn_id=int(row["turn_id"]),
                    is_correct=_flag(row.get("is_correct")),
                    error_type=(row.get("error_type") or "").strip() or None,
                    citation_ok=_flag(row.get("citation_ok")),
                    refused=_flag(row.get("refused")),
                    note=(row.get("note") or "").strip() or None,
                    judged_by=(row.get("judged_by") or "").strip() or None,
                ))
            except (KeyError, ValueError, ValidationError) as exc:
                raise ValueError(f"第 {line_no} 行格式錯誤：{exc}") from exc
    return judgments


def import_judgments(path: Path) -> int:
    """讀取並寫入所有判定，回傳筆數；任何一行有錯時一筆都不寫。"""
    judgments = read_judgments(path)
    db.init_db()
    for judgment in judgments:
        db.add_judgment(judgment)
    return len(judgments)


def main() -> int:
    """命令列入口。"""
    parser = argparse.ArgumentParser(description="匯入人工判定 CSV 到 judgments")
    parser.add_argument("path", type=Path, help="判定 CSV 的路徑")
    args = parser.parse_args()
    try:
        count = import_judgments(args.path)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"執行失敗：{exc}", file=sys.stderr)
        return 1
    print(f"已匯入 {count} 筆判定：{args.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
