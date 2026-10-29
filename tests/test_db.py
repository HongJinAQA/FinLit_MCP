"""shared/db.py 的測試：舊版資料庫升級與市場資料欄位；只用暫存的 SQLite 檔。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config

# M4 版的 turns，沒有 market_codes 與 market_error
OLD_TURNS = """
CREATE TABLE turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
  system TEXT NOT NULL CHECK (system IN ('S1', 'S2')), session_id TEXT NOT NULL,
  user_id TEXT NOT NULL, turn_index INTEGER NOT NULL, question TEXT NOT NULL, answer TEXT,
  retrieved_chunks TEXT, model TEXT NOT NULL, prompt_version TEXT NOT NULL,
  input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER, error TEXT,
  test_case_id TEXT, run_no INTEGER
);
INSERT INTO turns (created_at, system, session_id, user_id, turn_index, question, answer,
                   retrieved_chunks, model, prompt_version)
VALUES ('2026-10-24T16:39:52+08:00', 'S1', 'old-session', 'demo-ya', 1, '舊問題', '舊回答',
        '["labor-pension-01#1"]', '@cf/qwen/qwen3-30b-a3b-fp8', 's1-v1');
"""


@pytest.fixture
def db_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰，並把資料庫換成暫存檔；回傳該檔案路徑。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    path = tmp_path / "test.db"
    cfg = load_config()
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(path)})})
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    yield path
    load_config.cache_clear()


def _columns(path: Path) -> list[str]:
    """回傳 turns 的欄位名稱。"""
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute("PRAGMA table_info(turns)")]


def test_init_db_upgrades_old_database_and_keeps_rows(db_path: Path) -> None:
    """舊版資料庫執行 init_db() 後補上新欄位，舊資料仍在，舊列的 market_codes 讀成空清單、教練欄位為 None。"""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(OLD_TURNS)
    assert "market_codes" not in _columns(db_path)

    db.init_db()
    db.init_db()  # 可重複執行

    columns = _columns(db_path)
    assert columns[-7:] == list(db.ADDED_TURN_COLUMNS) == [
        "market_codes", "market_error", "mode", "account_id", "round_no", "trigger", "eval_target"
    ]
    assert db.count_turns() == 1
    old = db.get_turn(1)
    assert old is not None
    assert (old.question, old.answer) == ("舊問題", "舊回答")
    assert (old.market_codes, old.market_error) == ([], None)
    assert (old.mode, old.account_id, old.round_no, old.trigger, old.eval_target) == (None, None, None, None, None)


def test_log_turn_writes_market_fields(db_path: Path) -> None:
    """market_codes 以 JSON 陣列寫入、讀回清單；market_error 原樣寫入。"""
    turn_id = db.log_turn(
        {
            "system": "S1", "session_id": "s", "user_id": "demo-ya", "question": "0050？",
            "answer": "答", "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
            "market_codes": ["0050", "2330"], "market_error": "SIMULATED",
        }
    )

    with closing(sqlite3.connect(db_path)) as conn:
        raw = conn.execute("SELECT market_codes FROM turns WHERE id = ?", (turn_id,)).fetchone()[0]
    assert raw == '["0050", "2330"]'
    row = db.get_turn(turn_id)
    assert row is not None
    assert (row.market_codes, row.market_error) == (["0050", "2330"], "SIMULATED")


def _log(question: str, test_case_id: str | None = None, error: str | None = None) -> int:
    """寫入一筆最簡單的紀錄並回傳 id。"""
    return db.log_turn(
        {
            "system": "S1", "session_id": question, "user_id": "batch", "question": question,
            "answer": "答", "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
            "error": error, "test_case_id": test_case_id, "run_no": 1 if test_case_id else None,
        }
    )


def test_list_case_results_only_successful_batch_turns_with_latest_judgment(db_path: Path) -> None:
    """只列出有 test_case_id 且成功的紀錄；判定取最新一筆，沒有判定時欄位為 None。"""
    _log("一般對話")
    _log("失敗", "F1-01", error="QuotaExceededError: 額度")
    judged = _log("有判定", "F1-01")
    plain = _log("沒判定", "F1-02")
    db.log_judgment(judged, "wrong")
    latest = db.log_judgment(judged, "maybe_correct")
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE judgments SET is_correct = 1, error_type = 'F1', note = '人工確認' WHERE id = ?",
            (latest,),
        )

    results = db.list_case_results()

    assert [result.id for result in results] == [judged, plain]
    first, second = results
    assert (first.auto_flag, first.is_correct, first.error_type, first.note) == (
        "maybe_correct", 1, "F1", "人工確認"
    )
    assert (second.auto_flag, second.is_correct) == (None, None)


def test_list_turns_returns_all_rows_in_order(db_path: Path) -> None:
    """list_turns() 依 id 列出全部紀錄，包含失敗與非批次的紀錄。"""
    ids = [_log("a"), _log("b", "F1-01", error="LLMError: x")]

    assert [row.id for row in db.list_turns()] == ids


def test_new_database_has_same_columns_as_upgraded(db_path: Path, tmp_path: Path) -> None:
    """新建的資料庫與升級後的舊資料庫有相同的 turns 欄位。"""
    db.init_db()
    fresh = _columns(db_path)

    old_path = tmp_path / "old.db"
    with closing(sqlite3.connect(old_path)) as conn:
        conn.executescript(OLD_TURNS)
    cfg = db.load_config()
    old_cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(old_path)})})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "load_config", lambda: old_cfg)
        db.init_db()
    assert _columns(old_path) == fresh


def test_log_turn_defaults_to_qa_and_writes_coach_fields(db_path: Path) -> None:
    """沒有指定 mode 時為 qa（知識問答）；教練的 account_id、round_no、trigger、eval_target 原樣寫入讀回。"""
    qa_id = _log("知識問答")
    coach_id = db.log_turn(
        {
            "system": "S1", "session_id": "c", "user_id": "demo-ya", "question": "現金多少？",
            "answer": "答", "retrieved_chunks": [], "model": "m", "prompt_version": "coach-s1-v1",
            "mode": "coach", "account_id": 7, "round_no": 3, "trigger": "pre_trade",
            "eval_target": "snapshot.cash",
        }
    )

    qa = db.get_turn(qa_id)
    assert qa is not None
    assert (qa.mode, qa.account_id, qa.round_no, qa.trigger, qa.eval_target) == ("qa", None, None, None, None)
    row = db.get_turn(coach_id)
    assert row is not None
    assert (row.mode, row.account_id, row.round_no, row.trigger, row.eval_target) == (
        "coach", 7, 3, "pre_trade", "snapshot.cash"
    )


def test_list_eval_turns_only_successful_with_target(db_path: Path) -> None:
    """list_eval_turns() 只列出該系統 eval_target 有值且成功的紀錄，依 id 排序。"""
    base = {
        "session_id": "e", "user_id": "script", "question": "q", "answer": "a",
        "retrieved_chunks": [], "model": "m", "prompt_version": "coach-s1-v1", "mode": "coach",
    }
    first = db.log_turn({**base, "system": "S1", "eval_target": "snapshot.cash"})
    db.log_turn({**base, "system": "S1"})
    db.log_turn({**base, "system": "S1", "eval_target": "x", "error": "QuotaExceededError: 額度"})
    db.log_turn({**base, "system": "S2", "eval_target": "snapshot.cash"})
    second = db.log_turn({**base, "system": "S1", "eval_target": "snapshot.value"})

    rows = db.list_eval_turns("S1")

    assert [row.id for row in rows] == [first, second]
    assert [row.eval_target for row in rows] == ["snapshot.cash", "snapshot.value"]


def test_old_check_constraint_rejects_s1plus(db_path: Path) -> None:
    """舊版資料庫的 CHECK 只允許 S1、S2，升級時不重建：S1+ 寫入失敗；新資料庫可以寫入 S1+。"""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(OLD_TURNS)
    record = {
        "system": "S1+", "session_id": "p", "user_id": "u", "question": "q", "answer": "a",
        "retrieved_chunks": [], "model": "m", "prompt_version": "coach-s1plus-v1", "mode": "coach",
    }

    assert db.turns_accepts_s1plus() is False
    with pytest.raises(sqlite3.IntegrityError):
        db.log_turn(record)
    assert db.count_turns() == 1


def test_new_database_accepts_s1plus(db_path: Path) -> None:
    """新建的資料庫 turns.system 可以是 S1+。"""
    assert db.turns_accepts_s1plus() is True
    turn_id = db.log_turn(
        {
            "system": "S1+", "session_id": "p", "user_id": "u", "question": "q", "answer": "a",
            "retrieved_chunks": [], "model": "m", "prompt_version": "coach-s1plus-v1", "mode": "coach",
        }
    )
    assert db.get_turn(turn_id).system == "S1+"
    assert db.list_eval_turns("S1+") == []
