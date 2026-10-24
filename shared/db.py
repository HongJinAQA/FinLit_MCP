"""SQLite 建表、寫入與查詢；全專案只有這個檔案可以寫 SQL。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from shared.config import PROJECT_ROOT, load_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at        TEXT    NOT NULL,                 -- ISO 8601，台北時區
  system            TEXT    NOT NULL CHECK (system IN ('S1', 'S2')),
  session_id        TEXT    NOT NULL,
  user_id           TEXT    NOT NULL,
  turn_index        INTEGER NOT NULL,                 -- 同一 session 內從 1 開始
  question          TEXT    NOT NULL,
  answer            TEXT,
  retrieved_chunks  TEXT,                             -- JSON 陣列，存 chunk_id
  model             TEXT    NOT NULL,
  prompt_version    TEXT    NOT NULL,
  input_tokens      INTEGER,
  output_tokens     INTEGER,
  latency_ms        INTEGER,
  error             TEXT,                             -- NULL 代表成功
  test_case_id      TEXT,                             -- 批次測試才填，例如 F1-03
  run_no            INTEGER                           -- 第幾次執行，1 至 3
);

CREATE TABLE IF NOT EXISTS judgments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id     INTEGER NOT NULL REFERENCES turns(id),
  is_correct  INTEGER CHECK (is_correct IN (0, 1)),   -- NULL 代表尚未判定
  error_type  TEXT,                                   -- F1 至 F6，或 NEW
  auto_flag   TEXT,                                   -- 自動判定的建議結果
  note        TEXT,
  judged_by   TEXT,
  judged_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_turns_case ON turns (system, test_case_id, run_no);
"""


class TurnRecord(BaseModel):
    """寫入 turns 的一輪紀錄；created_at 與 turn_index 由 log_turn() 自動產生。"""

    system: Literal["S1", "S2"]
    session_id: str
    user_id: str
    question: str
    answer: str | None
    retrieved_chunks: list[str]
    model: str
    prompt_version: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None
    error: str | None = None
    test_case_id: str | None = None
    run_no: int | None = None


class TurnRow(TurnRecord):
    """從 turns 讀出的一列。"""

    id: int
    created_at: str
    turn_index: int


def _db_path() -> Path:
    """回傳 SQLite 檔案的絕對路徑。"""
    return PROJECT_ROOT / load_config().paths.db


def _connect() -> sqlite3.Connection:
    """開啟資料庫連線（資料夾不存在就建立），並確保資料表存在。"""
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def init_db() -> None:
    """建立 turns、judgments 資料表與索引；可重複執行。"""
    with closing(_connect()):
        pass


def log_turn(record: dict) -> int:
    """寫入一輪紀錄並回傳 id；created_at 存台北時區 ISO 8601，turn_index 為同一 session 的下一號。"""
    turn = TurnRecord(**record)
    created_at = datetime.now(ZoneInfo(load_config().timezone)).isoformat(timespec="seconds")

    with closing(_connect()) as conn, conn:
        (turn_index,) = conn.execute(
            "SELECT COALESCE(MAX(turn_index), 0) + 1 FROM turns WHERE session_id = ?",
            (turn.session_id,),
        ).fetchone()
        cursor = conn.execute(
            """
            INSERT INTO turns (
              created_at, system, session_id, user_id, turn_index, question, answer,
              retrieved_chunks, model, prompt_version, input_tokens, output_tokens,
              latency_ms, error, test_case_id, run_no
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_at, turn.system, turn.session_id, turn.user_id, turn_index,
                turn.question, turn.answer,
                json.dumps(turn.retrieved_chunks, ensure_ascii=False),
                turn.model, turn.prompt_version, turn.input_tokens, turn.output_tokens,
                turn.latency_ms, turn.error, turn.test_case_id, turn.run_no,
            ),
        )
        return int(cursor.lastrowid)


def count_runs(case_id: str, run_no: int, system: str) -> int:
    """回傳某題某次執行在 turns 中已有幾筆；批次測試用來判斷是否跳過。"""
    with closing(_connect()) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM turns WHERE system = ? AND test_case_id = ? AND run_no = ?",
            (system, case_id, run_no),
        ).fetchone()
    return int(count)


def count_turns() -> int:
    """回傳 turns 的總筆數。"""
    with closing(_connect()) as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM turns").fetchone()
    return int(count)


def get_turn(turn_id: int) -> TurnRow | None:
    """依 id 讀出一列 turns；找不到時回傳 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["retrieved_chunks"] = json.loads(data["retrieved_chunks"] or "[]")
    return TurnRow(**data)
