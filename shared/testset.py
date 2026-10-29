"""測試集、F6 長對話腳本與查證貼文的讀取；tests/run_tests.py、tests/run_verify.py 與 scripts/ 共用。

測試集 CSV 欄位：case_id、type、input、expected、expected_number、tolerance、basis、judge_rule；
回歸題（tests/regression_s2.csv）另有 simulate_market_failure（1 代表本題執行時模擬市場資料抓取失敗）
與 dialogue（多輪題的各輪訊息，以「 || 」分隔，最後一輪才記 test_case_id）。
F6 題的 input 填對話腳本檔名（放在 config 的 paths.dialogues），腳本格式：
  {"case_id": "F6-01", "turns": ["第 1 輪", …, "最後一輪"], "check": "判定方式"}
查證貼文 CSV（tests/verify_posts.csv）欄位：post_id、post、expected_labels_json；post_id 以 # 開頭的列是註解。
"""

import csv
import json
from pathlib import Path

from typing import Literal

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


class ExpectedLabel(BaseModel):
    """查證貼文中人工標註的一個說法：原文片段與正確的紅黃綠標註。"""

    span: str
    label: Literal["red", "yellow", "green"]


class VerifyPost(BaseModel):
    """查證模式的一則測試貼文（虛構教材，不得放進知識庫）。"""

    post_id: str
    post: str
    expected: list[ExpectedLabel]


def load_verify_posts(path: Path) -> list[VerifyPost]:
    """讀取查證貼文 CSV；post_id 空白或以 # 開頭的列略過；expected_labels_json 不是合法 JSON 或 span 不在貼文中時丟出 ValueError。"""
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    posts = []
    for row in rows:
        post_id = (row.get("post_id") or "").strip()
        if not post_id or post_id.startswith("#"):
            continue
        post = row.get("post") or ""
        try:
            expected = [ExpectedLabel(**item) for item in json.loads(row.get("expected_labels_json") or "[]")]
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"{post_id} 的 expected_labels_json 格式錯誤：{exc}") from None
        for item in expected:
            if item.span not in post:
                raise ValueError(f"{post_id} 的標註片段不在貼文中：{item.span}")
        posts.append(VerifyPost(post_id=post_id, post=post, expected=expected))
    return posts


def label_agreement(post: str, expected: list[ExpectedLabel], claims: list[dict]) -> tuple[int, int]:
    """比對人工標註與系統標註，回傳（標註一致的片段數, 人工標註片段數）。

    claims 為 {span, label, start?, end?} 的清單（ClaimVerdict 或 db.list_verify_claims 的列）。
    人工片段與系統片段在貼文中的位置重疊（或互為子字串）時視為同一個說法，取重疊最多的那一個比較標註；
    找不到對應說法的人工片段算不一致。
    """
    matched = 0
    for item in expected:
        start = post.find(item.span)
        end = start + len(item.span)
        best_label, best_overlap = None, 0
        for claim in claims:
            span = str(claim.get("span") or "")
            c_start = claim.get("start")
            if c_start is None:
                c_start = post.find(span)
            c_end = claim.get("end") if claim.get("end") is not None else c_start + len(span)
            overlap = min(end, c_end) - max(start, c_start) if c_start >= 0 else 0
            if overlap <= 0 and span and (span in item.span or item.span in span):
                overlap = min(len(span), len(item.span))
            if overlap > best_overlap:
                best_label, best_overlap = claim.get("label"), overlap
        if best_label == item.label:
            matched += 1
    return matched, len(expected)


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
