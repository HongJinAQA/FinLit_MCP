"""shared/db.py 的測試：舊版資料庫升級與市場資料欄位；只用暫存的 SQLite 檔。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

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
    assert columns[-len(db.ADDED_TURN_COLUMNS):] == list(db.ADDED_TURN_COLUMNS) == [
        "market_codes", "market_error", "mode", "account_id", "round_no", "trigger", "eval_target",
        "audit_summary", "llm_calls", "tool_calls", "citations", "guard_flags",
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


def test_add_judgment_becomes_latest_and_keeps_auto_flag(db_path: Path) -> None:
    """add_judgment 新增一列成為最新判定，沿用 auto_flag；turn 不存在時丟 ValueError。"""
    turn = _log("有判定", "R01")
    db.log_judgment(turn, "wrong")
    db.add_judgment(db.Judgment(turn_id=turn, is_correct=0, error_type="D7", note="誤差 0.7%",
                                judged_by="組員", citation_ok=1, refused=0))

    result = db.list_case_results()[0]
    assert (result.is_correct, result.error_type, result.auto_flag, result.note) == (0, "D7", "wrong", "誤差 0.7%")
    row = db.list_kpi_rows("S1")[0]
    assert (row["citation_ok"], row["refused"]) == (1, 0)
    with pytest.raises(ValueError):
        db.add_judgment(db.Judgment(turn_id=9999, is_correct=1))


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


def test_log_turn_rejects_unknown_system(db_path: Path) -> None:
    """turns.system 只能是 S1 或 S2：其他值（例如已刪除的 S1+）在寫入前就被拒絕。"""
    record = {
        "system": "S1+", "session_id": "p", "user_id": "u", "question": "q", "answer": "a",
        "retrieved_chunks": [], "model": "m", "prompt_version": "coach-s1-v1", "mode": "coach",
    }

    with pytest.raises(ValidationError):
        db.log_turn(record)
    assert db.count_turns() == 0


# ---------- System 2（架構書 v3 第 5.13 節） ----------

# M4 版的 judgments，沒有 citation_ok 與 refused
OLD_JUDGMENTS = """
CREATE TABLE judgments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id INTEGER NOT NULL REFERENCES turns(id),
  is_correct INTEGER CHECK (is_correct IN (0, 1)), error_type TEXT, auto_flag TEXT, note TEXT,
  judged_by TEXT, judged_at TEXT
);
INSERT INTO judgments (turn_id, is_correct, error_type) VALUES (1, 0, 'F2');
"""


def _table_columns(path: Path, table: str) -> list[str]:
    """回傳某資料表的欄位名稱。"""
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _s2_record(**overrides: object) -> dict:
    """一筆 System 2 的 turns 紀錄。"""
    record: dict = {
        "system": "S2", "session_id": "s2", "user_id": "u", "question": "q", "answer": "a",
        "retrieved_chunks": ["labor-pension-01#2"], "model": "m", "prompt_version": "s2-v1",
    }
    record.update(overrides)
    return record


def test_old_judgments_upgraded_and_new_tables_created(db_path: Path) -> None:
    """舊資料庫升級：judgments 補上 citation_ok、refused 且舊判定仍在；四張新資料表建立。"""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(OLD_TURNS + OLD_JUDGMENTS)
    db.init_db()
    db.init_db()

    assert _table_columns(db_path, "judgments")[-2:] == list(db.ADDED_JUDGMENT_COLUMNS) == ["citation_ok", "refused"]
    rows = db.list_kpi_rows("S1")
    assert len(rows) == 1
    assert (rows[0]["is_correct"], rows[0]["error_type"], rows[0]["citation_ok"], rows[0]["refused"]) == (0, "F2", None, None)
    assert (rows[0]["tool_calls"], rows[0]["citations"], rows[0]["guard_flags"], rows[0]["audit_summary"]) == ([], [], [], None)
    with closing(sqlite3.connect(db_path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"audit_events", "learner_profiles", "learner_attempts", "verify_claims"} <= tables


def test_new_database_judgments_match_upgraded(db_path: Path, tmp_path: Path) -> None:
    """新建與升級後的 judgments 欄位相同。"""
    db.init_db()
    fresh = _table_columns(db_path, "judgments")
    old_path = tmp_path / "old_j.db"
    with closing(sqlite3.connect(old_path)) as conn:
        conn.executescript(OLD_TURNS + OLD_JUDGMENTS)
    cfg = db.load_config()
    old_cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(old_path)})})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "load_config", lambda: old_cfg)
        db.init_db()
    assert _table_columns(old_path, "judgments") == fresh


def test_log_turn_s2_fields_and_events_in_one_call(db_path: Path) -> None:
    """S2 欄位寫入讀回；events 與 turns 同時寫入；S1 未提供 llm_calls 時存 1、S2 存 NULL；mode 可為 verify。"""
    from shared.schemas import AuditSummary, Citation

    summary = AuditSummary(passed=True, failed_rules=[], retries=1, fallback=False, llm_calls=3,
                           guard_flags=["injection"])
    citation = Citation(no=1, ref=2, kind="kb", title="勞工退休金", chunk_id="labor-pension-01#2",
                        source_url="https://example.com", version_date="2026-10-16", data_date=None)
    events = [
        db.AuditEventRecord(step_no=1, step="input_guard", rule="G-I1", passed=False, detail={"flags": ["injection"]}),
        db.AuditEventRecord(step_no=2, step="tool_call", rule="search_docs", detail={"ref": 1}, latency_ms=12),
        db.AuditEventRecord(step_no=3, step="audit", attempt=0, rule="A3", passed=True, detail={}),
    ]
    turn_id = db.log_turn(
        _s2_record(mode="verify", audit_summary=summary, llm_calls=3, citations=[citation],
                   tool_calls=[{"ref": 1, "tool": "search_docs", "status": "ok", "source": "kb:x", "latency_ms": 12}],
                   guard_flags=["injection"]),
        events=events,
    )
    row = db.get_turn(turn_id)
    assert row.mode == "verify" and row.llm_calls == 3
    assert row.audit_summary == summary
    assert row.citations == [citation]
    assert row.tool_calls[0]["tool"] == "search_docs"
    assert row.guard_flags == ["injection"]

    listed = db.list_audit_events(turn_id)
    assert [(e["step_no"], e["step"], e["rule"], e["passed"], e["attempt"]) for e in listed] == [
        (1, "input_guard", "G-I1", False, None), (2, "tool_call", "search_docs", None, None), (3, "audit", "A3", True, 0)]
    assert listed[0]["detail"] == {"flags": ["injection"]} and listed[1]["latency_ms"] == 12

    s1_id = _log("S1 題")
    assert db.get_turn(s1_id).llm_calls == 1
    assert db.get_turn(db.log_turn(_s2_record())).llm_calls is None


def test_log_audit_events_and_bad_step(db_path: Path) -> None:
    """log_audit_events 可單獨寫入；不在 CHECK 清單的 step 被 pydantic 擋下。"""
    turn_id = db.log_turn(_s2_record())
    db.log_audit_events(turn_id, [db.AuditEventRecord(step_no=1, step="finalize", detail={"text": "答"})])
    db.log_audit_events(turn_id, [])
    assert [e["step"] for e in db.list_audit_events()] == ["finalize"]
    with pytest.raises(ValueError):
        db.AuditEventRecord(step_no=1, step="hack", detail={})


def test_learner_profile_and_attempts(db_path: Path) -> None:
    """學習者檔案以 key/value 覆寫；學習紀錄依序寫入，result 必須在允許值內。"""
    assert db.get_profile("u") == {}
    db.set_profile_field("u", "horizon_months", 36, None)
    db.set_profile_field("u", "horizon_months", 48, 7)
    db.set_profile_field("u", "completed_exercises", ["ex01"], None)
    db.set_profile_field("other", "horizon_months", 1, None)
    assert db.get_profile("u") == {"completed_exercises": ["ex01"], "horizon_months": 48}

    first = db.log_attempt("u", "ex01:fee", "wrong", None, None)
    second = db.log_attempt("u", "ex01:fee", "correct", {"answer": 71}, 3)
    assert second == first + 1
    assert [(a["result"], a["detail"]) for a in db.list_attempts("u")] == [("wrong", None), ("correct", {"answer": 71})]
    with pytest.raises(ValueError):
        db.log_attempt("u", "t", "great", None, None)


def test_verify_claims_round_trip(db_path: Path) -> None:
    """查證標註寫入讀回；同一 claim 編號重複寫入時覆寫。"""
    from shared.schemas import ClaimVerdict

    turn_id = db.log_turn(_s2_record(mode="verify"))
    claim = ClaimVerdict(id=1, span="穩穩月賺 10%", start=0, end=7, claim="月賺 10%", label="red",
                         reasons=["保證獲利"], evidence_refs=[2], calc=None)
    db.log_verify_claims(turn_id, [claim, claim.model_copy(update={"id": 2, "label": "yellow"})])
    db.log_verify_claims(turn_id, [claim.model_copy(update={"label": "green"})])
    rows = db.list_verify_claims(turn_id)
    assert [(r["claim_no"], r["label"], r["reasons"], r["evidence"]) for r in rows] == [
        (1, "green", ["保證獲利"], [2]), (2, "yellow", ["保證獲利"], [2])]


def test_list_kpi_rows_latest_judgment(db_path: Path) -> None:
    """list_kpi_rows 只列指定系統，左接最新一筆判定（含 citation_ok、refused）。"""
    s2 = db.log_turn(_s2_record())
    db.log_turn(_s2_record(system="S1"))
    db.log_judgment(s2)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("INSERT INTO judgments (turn_id, is_correct, citation_ok, refused) VALUES (?, 1, 1, 0)", (s2,))
    rows = db.list_kpi_rows("S2")
    assert len(rows) == 1
    assert (rows[0]["id"], rows[0]["is_correct"], rows[0]["citation_ok"], rows[0]["refused"]) == (s2, 1, 1, 0)
