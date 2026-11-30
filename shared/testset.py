"""測試集與 F6 長對話腳本的讀取；tests/run_tests.py 與 scripts/ 共用。

測試集 CSV 欄位：case_id、type、input、expected、expected_number、tolerance、basis、judge_rule；
回歸題（tests/regression_s2.csv）另有 simulate_market_failure（1 代表本題執行時模擬市場資料抓取失敗）
與 dialogue（多輪題的各輪訊息，以「 || 」分隔，最後一輪才記 test_case_id）。
F6 題的 input 填對話腳本檔名（放在 config 的 paths.dialogues），腳本格式：
  {"case_id": "F6-01", "turns": ["第 1 輪", …, "最後一輪"], "check": "判定方式"}
"""

import csv
import json
from pathlib import Path

from pydantic import BaseModel

DEFAULT_TOLERANCE = 0.001
MIN_DIALOGUE_TURNS = 15
DIALOGUE_SEPARATOR = "||"


class EvalCase(BaseModel):
    """測試集的一題。"""

    case_id: str
    type: str
    input: str
    expected: str = ""
    expected_number: float | None = None
    tolerance: float = DEFAULT_TOLERANCE
    basis: str = ""
    judge_rule: str = ""
    simulate_market_failure: bool = False   # 回歸題：本題執行時模擬市場資料抓取失敗
    dialogue: list[str] = []                # 回歸題：多輪題的各輪訊息（含最後一輪）；空清單代表單輪


class Dialogue(BaseModel):
    """F6 長對話腳本。"""

    case_id: str
    turns: list[str]
    check: str = ""


def _number(text: str, field: str, case_id: str) -> float | None:
    """把 CSV 的數值欄轉成 float（可含千分位），空白時回傳 None，格式錯誤時丟出 ValueError。"""
    text = text.strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{case_id} 的 {field} 不是數字：{text}") from None


def load_testset(path: Path) -> list[EvalCase]:
    """讀取 UTF-8（可含 BOM）的測試集 CSV；case_id 空白的列略過，缺少的選填欄位用預設值。"""
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    cases = []
    for row in rows:
        case_id = (row.get("case_id") or "").strip()
        if not case_id:
            continue
        tolerance = _number(row.get("tolerance") or "", "tolerance", case_id)
        cases.append(
            EvalCase(
                case_id=case_id,
                type=(row.get("type") or "").strip(),
                input=row.get("input") or "",
                expected=row.get("expected") or "",
                expected_number=_number(row.get("expected_number") or "", "expected_number", case_id),
                tolerance=DEFAULT_TOLERANCE if tolerance is None else tolerance,
                basis=row.get("basis") or "",
                judge_rule=row.get("judge_rule") or "",
                simulate_market_failure=(row.get("simulate_market_failure") or "").strip() in ("1", "true", "True"),
                dialogue=split_dialogue(row.get("dialogue") or ""),
            )
        )
    return cases


def split_dialogue(text: str) -> list[str]:
    """把 dialogue 欄位以「||」切成各輪訊息並去掉前後空白；空白欄位回傳空清單，有空白輪時丟出 ValueError。"""
    if not text.strip():
        return []
    turns = [part.strip() for part in text.split(DIALOGUE_SEPARATOR)]
    if not all(turns):
        raise ValueError(f"dialogue 欄位有空白的對話輪：{text}")
    return turns


def load_dialogue(path: Path, case_id: str) -> Dialogue:
    """讀取 F6 對話腳本並檢查：case_id 與測試集一致、至少 MIN_DIALOGUE_TURNS 輪、每輪都是非空字串。"""
    dialogue = Dialogue(**json.loads(path.read_text(encoding="utf-8")))
    if dialogue.case_id != case_id:
        raise ValueError(f"{path.name} 的 case_id 是 {dialogue.case_id}，測試集是 {case_id}")
    if len(dialogue.turns) < MIN_DIALOGUE_TURNS:
        raise ValueError(f"{path.name} 只有 {len(dialogue.turns)} 輪，至少要 {MIN_DIALOGUE_TURNS} 輪")
    if not all(turn.strip() for turn in dialogue.turns):
        raise ValueError(f"{path.name} 有空白的對話輪")
    return dialogue
