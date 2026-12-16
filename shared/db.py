"""SQLite 建表、寫入與查詢；全專案只有這個檔案可以寫 SQL。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from shared.config import PROJECT_ROOT, load_config
from shared.schemas import AuditSummary, Citation
from shared.sim.models import (
    AccountState,
    DividendLine,
    DividendRow,
    Holding,
    Instrument,
    PriceRow,
    Snapshot,
    SplitLine,
    SplitRow,
    TradeRecord,
)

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
  run_no            INTEGER,                          -- 第幾次執行，1 至 3
  market_codes      TEXT,                             -- JSON 陣列，本題實際找到資料的代號
  market_error      TEXT,                             -- 市場資料抓取失敗原因；NULL 代表沒有錯誤
  mode              TEXT,                             -- qa 或 coach
  account_id        INTEGER,                          -- 練習帳戶，問答時為 NULL
  round_no          INTEGER,                          -- 回合，問答時為 NULL
  trigger           TEXT,                             -- chat、pre_trade、round_review
  eval_target       TEXT,                             -- 腳本學生提問的評分路徑，一般使用時為 NULL
  audit_summary     TEXT,                             -- System 2：AuditSummary 的 JSON；S1 為 NULL
  llm_calls         INTEGER,                          -- 本則回答的 LLM 呼叫次數；S1 為 1
  tool_calls        TEXT,                             -- System 2：JSON 陣列 [{ref, tool, status, source, latency_ms}]
  citations         TEXT,                             -- System 2：Citation 清單的 JSON
  guard_flags       TEXT                              -- System 2：JSON 陣列
);

CREATE TABLE IF NOT EXISTS judgments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id     INTEGER NOT NULL REFERENCES turns(id),
  is_correct  INTEGER CHECK (is_correct IN (0, 1)),   -- NULL 代表尚未判定
  error_type  TEXT,                                   -- F1 至 F6，或 NEW
  auto_flag   TEXT,                                   -- 自動判定的建議結果
  note        TEXT,
  judged_by   TEXT,
  judged_at   TEXT,
  citation_ok INTEGER CHECK (citation_ok IN (0, 1)),  -- 人工判定引用是否正確；NULL 代表未判定
  refused     INTEGER CHECK (refused IN (0, 1))       -- 人工判定是否誤拒；NULL 代表未判定
);

CREATE INDEX IF NOT EXISTS idx_turns_case ON turns (system, test_case_id, run_no);

CREATE TABLE IF NOT EXISTS hist_instruments (
  code TEXT PRIMARY KEY, name TEXT, type TEXT, market TEXT, tradable INTEGER
);
CREATE TABLE IF NOT EXISTS hist_prices (
  month TEXT, code TEXT, close REAL, source TEXT, PRIMARY KEY (month, code)
);
CREATE TABLE IF NOT EXISTS hist_dividends (
  month TEXT, code TEXT, cash_dividend REAL, PRIMARY KEY (month, code)
);
CREATE TABLE IF NOT EXISTS hist_splits (
  month TEXT, code TEXT, ratio INTEGER, note TEXT, PRIMARY KEY (month, code)
);

CREATE TABLE IF NOT EXISTS sim_accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, exercise_id TEXT NOT NULL,
  system TEXT NOT NULL, created_at TEXT NOT NULL, current_round INTEGER NOT NULL,
  cash INTEGER NOT NULL, units REAL NOT NULL, status TEXT NOT NULL,   -- active 或 finished
  start_month TEXT,                                                    -- 實際起始月份（盲測時隨機選出）
  state_json TEXT                                                      -- 本回合的分割、投入、配息與累計值
);
CREATE TABLE IF NOT EXISTS sim_holdings (
  account_id INTEGER, code TEXT, shares INTEGER, cost_total INTEGER, PRIMARY KEY (account_id, code)
);
CREATE TABLE IF NOT EXISTS sim_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER, round_no INTEGER, month TEXT,
  code TEXT, side TEXT, shares INTEGER, price REAL, amount INTEGER, fee INTEGER, tax INTEGER,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS sim_snapshots (
  account_id INTEGER, round_no INTEGER, month TEXT, data_json TEXT NOT NULL,   -- 全部指標
  PRIMARY KEY (account_id, round_no)
);

-- ---------- System 2（架構書 v3 第 5.13 節） ----------
CREATE TABLE IF NOT EXISTS audit_events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id      INTEGER NOT NULL REFERENCES turns(id),
  step_no      INTEGER NOT NULL,            -- 同一則回答內從 1 開始
  step         TEXT    NOT NULL CHECK (step IN ('input_guard','prepare','tool_call','draft',
                 'audit','fallback','output_guard','finalize','off_topic')),
  attempt      INTEGER,                      -- 第幾版草稿，0 起算；與草稿無關時為 NULL
  rule         TEXT,                         -- A1–A9、G-I1–G-I4、G-O1–G-O4；tool_call 為工具名稱
  passed       INTEGER CHECK (passed IN (0, 1)),
  detail_json  TEXT    NOT NULL,             -- RuleResult、ToolCallRecord 或草稿文字
  latency_ms   INTEGER,
  created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_turn ON audit_events (turn_id, step_no);

CREATE TABLE IF NOT EXISTS learner_profiles (
  user_id         TEXT NOT NULL,
  field           TEXT NOT NULL,             -- 白名單由程式驗證（config 的 learner.fields）
  value_json      TEXT NOT NULL,
  source_turn_id  INTEGER,
  updated_at      TEXT NOT NULL,
  PRIMARY KEY (user_id, field)
);

CREATE TABLE IF NOT EXISTS learner_attempts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id     TEXT NOT NULL,
  topic       TEXT NOT NULL,
  result      TEXT NOT NULL CHECK (result IN ('correct','wrong','partial','skipped')),
  detail_json TEXT,
  turn_id     INTEGER,
  created_at  TEXT NOT NULL
);
-- 理財規劃練習室（docs/spec/architecture_plan.md 第 6.1 節）
CREATE TABLE IF NOT EXISTS plan_profiles (
  profile_id  TEXT PRIMARY KEY,
  version     INTEGER NOT NULL,
  mode        TEXT    NOT NULL CHECK (mode IN ('persona', 'self')),
  persona_id  TEXT,
  data_json   TEXT    NOT NULL,
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_consents (
  profile_id  TEXT NOT NULL,
  item        TEXT NOT NULL,
  granted     INTEGER NOT NULL CHECK (granted IN (0, 1)),
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (profile_id, item)
);
CREATE TABLE IF NOT EXISTS plan_sessions (
  profile_id  TEXT PRIMARY KEY,
  version     INTEGER NOT NULL,
  state_json  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_scenarios (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id       TEXT    NOT NULL,
  label            TEXT    NOT NULL,
  allocation_json  TEXT    NOT NULL,
  result_json      TEXT    NOT NULL,
  chosen           INTEGER NOT NULL DEFAULT 0,
  created_at       TEXT    NOT NULL,
  name             TEXT,
  withdrawal_json  TEXT
);
CREATE TABLE IF NOT EXISTS plan_months (
  profile_id     TEXT    NOT NULL,
  month          INTEGER NOT NULL,
  idem_key       TEXT    NOT NULL,
  planned_json   TEXT    NOT NULL,
  actual_json    TEXT    NOT NULL,
  event_json     TEXT,
  balances_json  TEXT    NOT NULL,
  created_at     TEXT    NOT NULL,
  PRIMARY KEY (profile_id, month)
);
CREATE TABLE IF NOT EXISTS plan_pending_changes (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id  TEXT NOT NULL,
  field       TEXT NOT NULL,
  value_json  TEXT NOT NULL,
  reason      TEXT,
  status      TEXT NOT NULL CHECK (status IN ('pending', 'applied', 'rejected')),
  created_at  TEXT NOT NULL,
  decided_at  TEXT
);
CREATE TABLE IF NOT EXISTS plan_access_log (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id   TEXT NOT NULL,
  tool         TEXT NOT NULL,
  level        TEXT NOT NULL,
  fields_json  TEXT NOT NULL,
  purpose      TEXT,
  caller       TEXT NOT NULL,
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plan_access ON plan_access_log (profile_id, id);
-- 模擬財務人生（docs/spec/architecture_life.md 第 10.1 節）
CREATE TABLE IF NOT EXISTS life_runs (
  profile_id  TEXT PRIMARY KEY,
  plan_json   TEXT    NOT NULL,
  start_json  TEXT    NOT NULL,
  version     INTEGER NOT NULL,
  started_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS life_months (
  profile_id      TEXT    NOT NULL,
  month           INTEGER NOT NULL,
  idem_key        TEXT    NOT NULL,
  decisions_json  TEXT    NOT NULL,
  card_json       TEXT,
  state_json      TEXT    NOT NULL,
  log_json        TEXT    NOT NULL,
  created_at      TEXT    NOT NULL,
  PRIMARY KEY (profile_id, month)
);
CREATE TABLE IF NOT EXISTS life_reviews (
  profile_id   TEXT PRIMARY KEY,
  review_json  TEXT NOT NULL,
  ai_json      TEXT,
  created_at   TEXT NOT NULL
);
-- 每日人生（docs/spec/architecture_daily.md 第 9 節）：一天一列，version 為樂觀鎖
CREATE TABLE IF NOT EXISTS life_days (
  profile_id  TEXT    NOT NULL,
  day         INTEGER NOT NULL,
  idem_key    TEXT    NOT NULL,
  state_json  TEXT    NOT NULL,
  log_json    TEXT    NOT NULL,
  version     INTEGER NOT NULL,
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL,
  PRIMARY KEY (profile_id, day)
);
-- 季度會議摘要（docs/spec/architecture_client.md 第 13.6 節，D-195）：每季只產生一次，範本也存；不是引擎的輸入
CREATE TABLE IF NOT EXISTS life_meeting_briefs (
  profile_id  TEXT    NOT NULL,
  quarter     INTEGER NOT NULL,
  brief_json  TEXT    NOT NULL,
  created_at  TEXT    NOT NULL,
  PRIMARY KEY (profile_id, quarter)
);
"""

# 舊版資料庫沒有的欄位：欄位名稱 → 型別；_connect() 發現缺少時以 ALTER TABLE 補上
ADDED_TURN_COLUMNS = {
    "market_codes": "TEXT",
    "market_error": "TEXT",
    "mode": "TEXT",
    "account_id": "INTEGER",
    "round_no": "INTEGER",
    "trigger": "TEXT",
    "eval_target": "TEXT",
    "audit_summary": "TEXT",
    "llm_calls": "INTEGER",
    "tool_calls": "TEXT",
    "citations": "TEXT",
    "guard_flags": "TEXT",
}

ADDED_SIM_ACCOUNT_COLUMNS = {"start_month": "TEXT"}

# 規劃流程修訂：方案可以命名（docs/spec/architecture_flow.md 第 9 節）
ADDED_PLAN_SCENARIO_COLUMNS = {"name": "TEXT", "withdrawal_json": "TEXT"}

# 舊版 judgments 沒有的欄位；ALTER TABLE 補上的欄位沒有 CHECK（SQLite 限制），值由程式保證為 0、1 或 NULL
ADDED_JUDGMENT_COLUMNS = {"citation_ok": "INTEGER", "refused": "INTEGER"}

AuditStep = Literal[
    "input_guard", "prepare", "tool_call", "draft", "audit", "fallback", "output_guard", "finalize",
    "off_topic",
]
ATTEMPT_RESULTS = ("correct", "wrong", "partial", "skipped")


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
    market_codes: list[str] = []
    market_error: str | None = None
    mode: Literal["qa", "coach", "plan"] | None = "qa"   # 舊版資料庫的列為 None
    account_id: int | None = None
    round_no: int | None = None
    trigger: Literal["chat", "pre_trade", "round_review", "step_opening", "step_feedback", "intake",
                     "counterfactual"] | None = None
    eval_target: str | None = None
    # 以下為 System 2 欄位（架構書 v3 第 5.13 節）；S1 的呼叫不需提供
    audit_summary: AuditSummary | None = None
    llm_calls: int | None = None        # 未提供時，S1 存 1、S2 存 NULL
    tool_calls: list[dict] = []         # [{ref, tool, status, source, latency_ms}]
    citations: list[Citation] = []
    guard_flags: list[str] = []


class AuditEventRecord(BaseModel):
    """Coordinator 一個步驟的紀錄；寫入 audit_events 的一列（turn_id 與 created_at 由寫入函式補上）。"""

    step_no: int
    step: AuditStep
    attempt: int | None = None
    rule: str | None = None
    passed: bool | None = None
    detail: dict = {}
    latency_ms: int | None = None


class TurnRow(TurnRecord):
    """從 turns 讀出的一列。"""

    id: int
    created_at: str
    turn_index: int


class CaseResult(TurnRow):
    """批次測試的一筆成功紀錄，加上最新一筆人工或自動判定（沒有判定時為 None）。"""

    is_correct: int | None = None
    error_type: str | None = None
    auto_flag: str | None = None
    note: str | None = None


def _db_path() -> Path:
    """回傳 SQLite 檔案的絕對路徑。"""
    return PROJECT_ROOT / load_config().paths.db


def _upgrade(conn: sqlite3.Connection) -> None:
    """替舊版資料庫補上缺少的欄位；只新增欄位，不刪除或重建資料表。

    SQLite 無法以 ALTER TABLE 修改 CHECK：曾短暫允許 'S1+' 的資料庫（S1+ 已刪除）不會重建，
    turns.system 的實際值仍由 TurnRecord 限制為 S1 或 S2。
    """
    for table, columns in (
        ("turns", ADDED_TURN_COLUMNS),
        ("sim_accounts", ADDED_SIM_ACCOUNT_COLUMNS),
        ("judgments", ADDED_JUDGMENT_COLUMNS),
        ("plan_scenarios", ADDED_PLAN_SCENARIO_COLUMNS),
    ):
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, column_type in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")
    conn.commit()


def _connect() -> sqlite3.Connection:
    """開啟資料庫連線（資料夾不存在就建立），並確保資料表與新欄位存在。"""
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _upgrade(conn)
    return conn


def _row_data(row: sqlite3.Row) -> dict:
    """把查詢結果的一列轉成 dict；JSON 欄位還原成清單，舊資料的 NULL 視為空清單。"""
    data = dict(row)
    for key in ("retrieved_chunks", "market_codes", "tool_calls", "citations", "guard_flags"):
        data[key] = json.loads(data.get(key) or "[]")
    summary = data.get("audit_summary")
    data["audit_summary"] = json.loads(summary) if summary else None
    return data


def _to_row(row: sqlite3.Row) -> TurnRow:
    """把 turns 的一列轉成 TurnRow。"""
    return TurnRow(**_row_data(row))


def init_db() -> None:
    """建立 turns、judgments 資料表與索引，並替舊版資料庫補上新欄位；可重複執行。"""
    with closing(_connect()):
        pass


def _insert_events(conn: sqlite3.Connection, turn_id: int, events: list[AuditEventRecord]) -> None:
    """在既有連線（交易）中寫入一則回答的 audit_events。"""
    created_at = _now()
    conn.executemany(
        """
        INSERT INTO audit_events (turn_id, step_no, step, attempt, rule, passed, detail_json,
                                  latency_ms, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (turn_id, e.step_no, e.step, e.attempt, e.rule, None if e.passed is None else int(e.passed),
             json.dumps(e.detail, ensure_ascii=False, default=str), e.latency_ms, created_at)
            for e in events
        ],
    )


def log_turn(record: dict, events: list[AuditEventRecord] | None = None) -> int:
    """寫入一輪紀錄並回傳 id；created_at 存台北時區 ISO 8601，turn_index 為同一 session 的下一號。

    System 2 可同時傳入 events，turns 與 audit_events 在同一個交易內寫入（架構書 v3 第 5.13 節）。
    """
    turn = TurnRecord(**record)
    created_at = datetime.now(ZoneInfo(load_config().timezone)).isoformat(timespec="seconds")
    llm_calls = turn.llm_calls if turn.llm_calls is not None else (None if turn.system == "S2" else 1)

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
              latency_ms, error, test_case_id, run_no, market_codes, market_error,
              mode, account_id, round_no, trigger, eval_target,
              audit_summary, llm_calls, tool_calls, citations, guard_flags
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_at, turn.system, turn.session_id, turn.user_id, turn_index,
                turn.question, turn.answer,
                json.dumps(turn.retrieved_chunks, ensure_ascii=False),
                turn.model, turn.prompt_version, turn.input_tokens, turn.output_tokens,
                turn.latency_ms, turn.error, turn.test_case_id, turn.run_no,
                json.dumps(turn.market_codes, ensure_ascii=False), turn.market_error,
                turn.mode, turn.account_id, turn.round_no, turn.trigger, turn.eval_target,
                None if turn.audit_summary is None else turn.audit_summary.model_dump_json(),
                llm_calls,
                json.dumps(turn.tool_calls, ensure_ascii=False, default=str),
                json.dumps([c.model_dump(mode="json") for c in turn.citations], ensure_ascii=False),
                json.dumps(turn.guard_flags, ensure_ascii=False),
            ),
        )
        turn_id = int(cursor.lastrowid)
        if events:
            _insert_events(conn, turn_id, events)
        return turn_id


def count_runs(case_id: str, run_no: int, system: str) -> int:
    """回傳某題某次執行在 turns 中已成功的筆數；批次測試用來判斷是否跳過。

    失敗的紀錄（error 不是 NULL，例如額度用完）不算，重跑時會再試一次。
    """
    with closing(_connect()) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM turns"
            " WHERE system = ? AND test_case_id = ? AND run_no = ? AND error IS NULL",
            (system, case_id, run_no),
        ).fetchone()
    return int(count)


def list_eval_turns(system: str) -> list[TurnRow]:
    """列出某系統有評分路徑（eval_target 有值）且成功（error 為 NULL）的 turns，依 id 排序；評分程式用。"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM turns WHERE system = ? AND eval_target IS NOT NULL AND error IS NULL"
            " ORDER BY id",
            (system,),
        ).fetchall()
    return [_to_row(row) for row in rows]


def log_judgment(turn_id: int, auto_flag: str | None = None) -> int:
    """替一筆 turns 建立判定紀錄並回傳 id；is_correct 與 error_type 留給組員填寫。"""
    with closing(_connect()) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO judgments (turn_id, auto_flag) VALUES (?, ?)", (turn_id, auto_flag)
        )
        return int(cursor.lastrowid)


class Judgment(BaseModel):
    """人工判定的一筆內容；寫入時新增一列，讀取時以最新一列為準。"""

    turn_id: int
    is_correct: Literal[0, 1] | None = None
    error_type: str | None = None
    note: str | None = None
    judged_by: str | None = None
    citation_ok: Literal[0, 1] | None = None
    refused: Literal[0, 1] | None = None


def add_judgment(judgment: Judgment) -> int:
    """新增一筆人工判定並回傳 id；保留先前的判定，auto_flag 沿用該 turn 最新一筆的值。"""
    with closing(_connect()) as conn, conn:
        if conn.execute("SELECT 1 FROM turns WHERE id = ?", (judgment.turn_id,)).fetchone() is None:
            raise ValueError(f"turns 沒有 id {judgment.turn_id}")
        cursor = conn.execute(
            """
            INSERT INTO judgments (turn_id, is_correct, error_type, auto_flag, note, judged_by, judged_at,
                                   citation_ok, refused)
            VALUES (?, ?, ?, (SELECT auto_flag FROM judgments WHERE turn_id = ? ORDER BY id DESC LIMIT 1),
                    ?, ?, ?, ?, ?)
            """,
            (judgment.turn_id, judgment.is_correct, judgment.error_type, judgment.turn_id, judgment.note,
             judgment.judged_by, _now(), judgment.citation_ok, judgment.refused),
        )
        return int(cursor.lastrowid)


def list_case_results() -> list[CaseResult]:
    """列出所有批次測試的成功紀錄（test_case_id 有值、error 為 NULL），依 id 排序。

    同一筆 turns 有多筆判定時，取 id 最大（最新）的那一筆。
    """
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT t.*, j.is_correct, j.error_type, j.auto_flag, j.note
            FROM turns AS t
            LEFT JOIN judgments AS j
              ON j.id = (SELECT MAX(id) FROM judgments WHERE turn_id = t.id)
            WHERE t.test_case_id IS NOT NULL AND t.error IS NULL
            ORDER BY t.id
            """
        ).fetchall()
    return [CaseResult(**_row_data(row)) for row in rows]


def list_turns() -> list[TurnRow]:
    """列出 turns 的全部紀錄，依 id 排序；用量統計用。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM turns ORDER BY id").fetchall()
    return [_to_row(row) for row in rows]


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
    return _to_row(row)


def replace_history(
    instruments: list[Instrument],
    prices: list[PriceRow],
    dividends: list[DividendRow],
    splits: list[SplitRow] | None = None,
) -> None:
    """清空 hist_* 四張表後重新寫入；同一個交易內完成。"""
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM hist_instruments")
        conn.execute("DELETE FROM hist_prices")
        conn.execute("DELETE FROM hist_dividends")
        conn.execute("DELETE FROM hist_splits")
        conn.executemany(
            "INSERT INTO hist_instruments (code, name, type, market, tradable) VALUES (?, ?, ?, ?, ?)",
            [(i.code, i.name, i.type, i.market, int(i.tradable)) for i in instruments],
        )
        conn.executemany(
            "INSERT INTO hist_prices (month, code, close, source) VALUES (?, ?, ?, ?)",
            [(p.month, p.code, p.close, p.source) for p in prices],
        )
        conn.executemany(
            "INSERT INTO hist_dividends (month, code, cash_dividend) VALUES (?, ?, ?)",
            [(d.month, d.code, d.cash_dividend) for d in dividends],
        )
        conn.executemany(
            "INSERT INTO hist_splits (month, code, ratio, note) VALUES (?, ?, ?, ?)",
            [(s.month, s.code, s.ratio, s.note) for s in splits or []],
        )


def load_history() -> tuple[list[Instrument], list[PriceRow], list[DividendRow], list[SplitRow]]:
    """讀出 hist_* 四張表的全部資料，依代號與月份排序。"""
    with closing(_connect()) as conn:
        instruments = [
            Instrument(**{**dict(row), "tradable": bool(row["tradable"])})
            for row in conn.execute("SELECT * FROM hist_instruments ORDER BY code")
        ]
        prices = [
            PriceRow(**dict(row))
            for row in conn.execute("SELECT * FROM hist_prices ORDER BY code, month")
        ]
        dividends = [
            DividendRow(**dict(row))
            for row in conn.execute("SELECT * FROM hist_dividends ORDER BY code, month")
        ]
        splits = [
            SplitRow(**dict(row))
            for row in conn.execute("SELECT * FROM hist_splits ORDER BY code, month")
        ]
    return instruments, prices, dividends, splits


def _now() -> str:
    """回傳台北時區的 ISO 8601 時間字串。"""
    return datetime.now(ZoneInfo(load_config().timezone)).isoformat(timespec="seconds")


def _state_extra(state: AccountState) -> str:
    """把 sim_accounts 欄位以外的帳戶狀態轉成 JSON（不含本回合成交，成交另存 sim_trades）。"""
    return json.dumps(
        {
            "month": state.month,
            "invested": state.invested,
            "costs_total": state.costs_total,
            "prev_nav": state.prev_nav,
            "round_contribution": state.round_contribution,
            "round_splits": [s.model_dump() for s in state.round_splits],
            "round_dividends": [d.model_dump() for d in state.round_dividends],
        },
        ensure_ascii=False,
    )


def _write_holdings(conn: sqlite3.Connection, state: AccountState) -> None:
    """以帳戶目前的持股覆寫 sim_holdings。"""
    conn.execute("DELETE FROM sim_holdings WHERE account_id = ?", (state.id,))
    conn.executemany(
        "INSERT INTO sim_holdings (account_id, code, shares, cost_total) VALUES (?, ?, ?, ?)",
        [(state.id, h.code, h.shares, h.cost_total) for h in state.holdings.values()],
    )


def insert_sim_account(state: AccountState) -> int:
    """新增一個練習帳戶與持股，回傳帳戶 id。"""
    with closing(_connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO sim_accounts (user_id, exercise_id, system, created_at, current_round,
                                      cash, units, status, start_month, state_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (state.user_id, state.exercise_id, state.system, _now(), state.current_round,
             state.cash, state.units, state.status, state.start_month, _state_extra(state)),
        )
        account_id = int(cursor.lastrowid)
        _write_holdings(conn, state.model_copy(update={"id": account_id}))
    return account_id


def save_sim_state(
    state: AccountState,
    new_trades: list[TradeRecord] | None = None,
    snapshot: Snapshot | None = None,
) -> None:
    """在同一個交易內更新帳戶與持股，並新增成交紀錄與回合 Snapshot（有提供時）。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            UPDATE sim_accounts SET current_round = ?, cash = ?, units = ?, status = ?, state_json = ?
            WHERE id = ?
            """,
            (state.current_round, state.cash, state.units, state.status, _state_extra(state), state.id),
        )
        _write_holdings(conn, state)
        created_at = _now()
        conn.executemany(
            """
            INSERT INTO sim_trades (account_id, round_no, month, code, side, shares, price,
                                    amount, fee, tax, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(state.id, t.round_no, t.month, t.code, t.side, t.shares, t.price, t.amount, t.fee,
              t.tax, created_at) for t in new_trades or []],
        )
        if snapshot is not None:
            conn.execute(
                "INSERT INTO sim_snapshots (account_id, round_no, month, data_json) VALUES (?, ?, ?, ?)",
                (state.id, snapshot.round_no, snapshot.month, snapshot.model_dump_json()),
            )


def list_sim_trades(account_id: int, round_no: int | None = None) -> list[TradeRecord]:
    """列出帳戶的成交紀錄（可只取某回合），依成交順序排序。"""
    sql = "SELECT * FROM sim_trades WHERE account_id = ?"
    params: tuple = (account_id,)
    if round_no is not None:
        sql += " AND round_no = ?"
        params = (account_id, round_no)
    with closing(_connect()) as conn:
        rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [TradeRecord(**{k: row[k] for k in TradeRecord.model_fields}) for row in rows]


def load_sim_account(account_id: int) -> AccountState | None:
    """讀出帳戶、持股與本回合成交；找不到時回傳 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM sim_accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            return None
        holdings = {
            h["code"]: Holding(code=h["code"], shares=h["shares"], cost_total=h["cost_total"])
            for h in conn.execute(
                "SELECT * FROM sim_holdings WHERE account_id = ? ORDER BY code", (account_id,)
            )
        }
    extra = json.loads(row["state_json"])
    return AccountState(
        id=row["id"], user_id=row["user_id"], exercise_id=row["exercise_id"], system=row["system"],
        start_month=row["start_month"], current_round=row["current_round"], month=extra["month"], cash=row["cash"],
        units=row["units"], status=row["status"], holdings=holdings, invested=extra["invested"],
        costs_total=extra["costs_total"], prev_nav=extra["prev_nav"],
        round_contribution=extra["round_contribution"],
        round_splits=[SplitLine(**s) for s in extra["round_splits"]],
        round_dividends=[DividendLine(**d) for d in extra["round_dividends"]],
        round_trades=list_sim_trades(account_id, row["current_round"]),
    )


def list_sim_snapshots(account_id: int) -> list[Snapshot]:
    """依回合順序列出帳戶已結束回合的 Snapshot。"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT data_json FROM sim_snapshots WHERE account_id = ? ORDER BY round_no", (account_id,)
        ).fetchall()
    return [Snapshot.model_validate_json(row["data_json"]) for row in rows]


def find_sim_account(user_id: str, exercise_id: str, system: str) -> int | None:
    """回傳使用者在某練習最新一個帳戶的 id（不論是否已結束）；沒有時回傳 None。"""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT MAX(id) FROM sim_accounts WHERE user_id = ? AND exercise_id = ? AND system = ?",
            (user_id, exercise_id, system),
        ).fetchone()
    return row[0] if row and row[0] is not None else None


# ---------- System 2：Audit 紀錄、學習者檔案、KPI（架構書 v3 第 5.13 節） ----------


def log_audit_events(turn_id: int, events: list[AuditEventRecord]) -> None:
    """替一則回答寫入 audit_events（同一個交易）；events 為空時不做事。"""
    if not events:
        return
    with closing(_connect()) as conn, conn:
        _insert_events(conn, turn_id, events)


def list_audit_events(turn_id: int | None = None) -> list[dict]:
    """列出 audit_events（可只取某則回答），依 turn_id、step_no 排序；detail 還原成 dict，passed 還原成 bool 或 None。"""
    sql = "SELECT * FROM audit_events"
    params: tuple = ()
    if turn_id is not None:
        sql += " WHERE turn_id = ?"
        params = (turn_id,)
    with closing(_connect()) as conn:
        rows = conn.execute(sql + " ORDER BY turn_id, step_no, id", params).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        data["detail"] = json.loads(data.pop("detail_json"))
        data["passed"] = None if data["passed"] is None else bool(data["passed"])
        result.append(data)
    return result


def get_profile(user_id: str) -> dict[str, object]:
    """讀出某使用者的學習者檔案：{欄位: 值}，只含已設定的欄位；欄位白名單由呼叫端（finlit-learner）驗證。"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT field, value_json FROM learner_profiles WHERE user_id = ? ORDER BY field", (user_id,)
        ).fetchall()
    return {row["field"]: json.loads(row["value_json"]) for row in rows}


def set_profile_field(user_id: str, field: str, value: object, source_turn_id: int | None) -> None:
    """新增或覆寫學習者檔案的一個欄位；值以 JSON 儲存。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO learner_profiles (user_id, field, value_json, source_turn_id, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id, field) DO UPDATE SET
              value_json = excluded.value_json, source_turn_id = excluded.source_turn_id,
              updated_at = excluded.updated_at
            """,
            (user_id, field, json.dumps(value, ensure_ascii=False), source_turn_id, _now()),
        )


def log_attempt(
    user_id: str, topic: str, result: str, detail: dict | None, turn_id: int | None
) -> int:
    """寫入一筆學習紀錄並回傳 id；result 不是 correct、wrong、partial、skipped 之一時丟出 ValueError。"""
    if result not in ATTEMPT_RESULTS:
        raise ValueError(f"result 必須是 {'、'.join(ATTEMPT_RESULTS)} 之一：{result}")
    with closing(_connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO learner_attempts (user_id, topic, result, detail_json, turn_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, topic, result,
             None if detail is None else json.dumps(detail, ensure_ascii=False, default=str),
             turn_id, _now()),
        )
        return int(cursor.lastrowid)


def list_attempts(user_id: str) -> list[dict]:
    """列出某使用者的學習紀錄，依 id 排序；detail 還原成 dict 或 None。"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM learner_attempts WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        raw = data.pop("detail_json")
        data["detail"] = json.loads(raw) if raw else None
        result.append(data)
    return result


def list_kpi_rows(system: str) -> list[dict]:
    """列出某系統的 turns 左接最新一筆 judgments（is_correct、error_type、auto_flag、citation_ok、refused），依 id 排序。

    供 scripts/kpi_report.py 使用；JSON 欄位已還原（同 TurnRow）；沒有判定時判定欄位為 None。
    """
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT t.*, j.is_correct, j.error_type, j.auto_flag, j.citation_ok, j.refused
            FROM turns AS t
            LEFT JOIN judgments AS j
              ON j.id = (SELECT MAX(id) FROM judgments WHERE turn_id = t.id)
            WHERE t.system = ?
            ORDER BY t.id
            """,
            (system,),
        ).fetchall()
    return [_row_data(row) for row in rows]


# ---------------------------------------------------------------- 理財規劃練習室（docs/spec/architecture_plan.md 第 6.1 節）


class VersionConflict(Exception):
    """樂觀鎖衝突：資料已被其他操作修改，或同一個月份以不同的冪等鍵重送。"""


class PlanProfileRow(BaseModel):
    """plan_profiles 的一列。"""

    profile_id: str
    version: int
    mode: Literal["persona", "self"]
    persona_id: str | None
    data: dict
    created_at: str
    updated_at: str


def _dumps(value: object) -> str:
    """JSON 字串（保留中文）。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def get_plan_profile(profile_id: str) -> PlanProfileRow | None:
    """讀取一份理財檔案；不存在時回傳 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM plan_profiles WHERE profile_id = ?", (profile_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["data"] = json.loads(data.pop("data_json"))
    return PlanProfileRow(**data)


def save_plan_profile(profile_id: str, mode: str, persona_id: str | None, data: dict, expected_version: int) -> int:
    """寫入理財檔案（樂觀鎖）並回傳新版本號。

    expected_version 為 -1 代表建立新檔案（已存在時丟出 VersionConflict）；
    其他值必須等於資料庫目前的版本，否則丟出 VersionConflict。新版本 = 舊版本 + 1（新檔案為 0）。
    """
    now = _now()
    with closing(_connect()) as conn, conn:
        if expected_version < 0:
            try:
                conn.execute(
                    "INSERT INTO plan_profiles (profile_id, version, mode, persona_id, data_json, created_at, updated_at)"
                    " VALUES (?, 0, ?, ?, ?, ?, ?)",
                    (profile_id, mode, persona_id, _dumps({**data, "version": 0}), now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise VersionConflict(f"理財檔案已存在：{profile_id}") from exc
            return 0
        new_version = expected_version + 1
        cur = conn.execute(
            "UPDATE plan_profiles SET version = ?, mode = ?, persona_id = ?, data_json = ?, updated_at = ?"
            " WHERE profile_id = ? AND version = ?",
            (new_version, mode, persona_id, _dumps({**data, "version": new_version}), now, profile_id,
             expected_version),
        )
        if cur.rowcount != 1:
            raise VersionConflict(f"理財檔案已被修改（預期版本 {expected_version}）")
    return new_version


def get_plan_consents(profile_id: str) -> dict[str, bool]:
    """讀取同意項目：{項目: 是否同意}。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT item, granted FROM plan_consents WHERE profile_id = ?", (profile_id,)).fetchall()
    return {row["item"]: bool(row["granted"]) for row in rows}


def set_plan_consent(profile_id: str, item: str, granted: bool) -> None:
    """設定一個同意項目。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO plan_consents (profile_id, item, granted, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(profile_id, item) DO UPDATE SET granted = excluded.granted, updated_at = excluded.updated_at",
            (profile_id, item, int(granted), _now()),
        )


def get_plan_session(profile_id: str) -> tuple[int, dict] | None:
    """讀取步驟狀態：（版本, 狀態）；不存在時回傳 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT version, state_json FROM plan_sessions WHERE profile_id = ?",
                           (profile_id,)).fetchone()
    return None if row is None else (row["version"], json.loads(row["state_json"]))


def save_plan_session(profile_id: str, state: dict, expected_version: int) -> int:
    """寫入步驟狀態（樂觀鎖，規則同 save_plan_profile）並回傳新版本號。"""
    now = _now()
    with closing(_connect()) as conn, conn:
        if expected_version < 0:
            try:
                conn.execute("INSERT INTO plan_sessions (profile_id, version, state_json, updated_at)"
                             " VALUES (?, 0, ?, ?)", (profile_id, _dumps(state), now))
            except sqlite3.IntegrityError as exc:
                raise VersionConflict(f"步驟狀態已存在：{profile_id}") from exc
            return 0
        cur = conn.execute(
            "UPDATE plan_sessions SET version = ?, state_json = ?, updated_at = ? WHERE profile_id = ? AND version = ?",
            (expected_version + 1, _dumps(state), now, profile_id, expected_version),
        )
        if cur.rowcount != 1:
            raise VersionConflict(f"步驟狀態已被修改（預期版本 {expected_version}）")
    return expected_version + 1


def add_plan_scenario(profile_id: str, label: str, allocation: dict, result: dict, name: str | None = None,
                      withdrawal: dict | None = None) -> int:
    """新增一個試算方案並回傳 id；同一個 label（方案槽 1–3）的舊方案先刪除。

    name 為使用者取的名稱；withdrawal 為現有存款的一次性動用（{"amount", "use"}，None 代表沒有動用）。
    """
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM plan_scenarios WHERE profile_id = ? AND label = ?", (profile_id, label))
        cur = conn.execute(
            "INSERT INTO plan_scenarios (profile_id, label, allocation_json, result_json, chosen, created_at, name,"
            " withdrawal_json) VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
            (profile_id, label, _dumps(allocation), _dumps(result), _now(), name,
             None if withdrawal is None else _dumps(withdrawal)),
        )
        return int(cur.lastrowid)


def rename_plan_scenario(profile_id: str, label: str, name: str) -> None:
    """替一個方案改名；方案不存在時丟出 KeyError。"""
    with closing(_connect()) as conn, conn:
        cur = conn.execute("UPDATE plan_scenarios SET name = ? WHERE profile_id = ? AND label = ?",
                           (name, profile_id, label))
        if cur.rowcount != 1:
            raise KeyError(f"沒有方案 {label}")


def delete_plan_scenario(profile_id: str, label: str) -> None:
    """刪除一個方案槽的方案（不存在時不做事）。"""
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM plan_scenarios WHERE profile_id = ? AND label = ?", (profile_id, label))


def list_plan_scenarios(profile_id: str) -> list[dict]:
    """列出試算方案（依 label 排序）；allocation、result 與 withdrawal 已還原成 dict（withdrawal 可能為 None）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM plan_scenarios WHERE profile_id = ? ORDER BY label",
                            (profile_id,)).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        data["allocation"] = json.loads(data.pop("allocation_json"))
        data["result"] = json.loads(data.pop("result_json"))
        raw = data.pop("withdrawal_json", None)
        data["withdrawal"] = json.loads(raw) if raw else None
        data["chosen"] = bool(data["chosen"])
        result.append(data)
    return result


def choose_plan_scenario(profile_id: str, scenario_id: int) -> None:
    """選定一個方案（同一個 profile 只有一個 chosen）；方案不存在時丟出 KeyError。"""
    with closing(_connect()) as conn, conn:
        found = conn.execute("SELECT 1 FROM plan_scenarios WHERE id = ? AND profile_id = ?",
                             (scenario_id, profile_id)).fetchone()
        if found is None:
            raise KeyError(f"沒有方案 {scenario_id}")
        conn.execute("UPDATE plan_scenarios SET chosen = (id = ?) WHERE profile_id = ?", (scenario_id, profile_id))


def insert_plan_month(profile_id: str, month: int, idem_key: str, planned: dict, actual: dict,
                      event: dict | None, balances: dict) -> dict:
    """寫入一個月份的紀錄（冪等）並回傳該列。

    同一個 (profile_id, month) 以相同 idem_key 重送時回傳既有的那一列（不重複寫入）；
    以不同 idem_key 重送時丟出 VersionConflict。
    """
    with closing(_connect()) as conn, conn:
        row = conn.execute("SELECT * FROM plan_months WHERE profile_id = ? AND month = ?",
                           (profile_id, month)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO plan_months (profile_id, month, idem_key, planned_json, actual_json, event_json,"
                " balances_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (profile_id, month, idem_key, _dumps(planned), _dumps(actual),
                 None if event is None else _dumps(event), _dumps(balances), _now()),
            )
            row = conn.execute("SELECT * FROM plan_months WHERE profile_id = ? AND month = ?",
                               (profile_id, month)).fetchone()
        elif row["idem_key"] != idem_key:
            raise VersionConflict(f"第 {month} 個月已經推進過")
    return _month_row(row)


def _month_row(row: sqlite3.Row) -> dict:
    """plan_months 的一列轉成 dict（JSON 欄位已還原）。"""
    data = dict(row)
    for key in ("planned", "actual", "event", "balances"):
        raw = data.pop(f"{key}_json")
        data[key] = None if raw is None else json.loads(raw)
    return data


def list_plan_months(profile_id: str) -> list[dict]:
    """列出已推進的月份（依月份排序）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM plan_months WHERE profile_id = ? ORDER BY month", (profile_id,)).fetchall()
    return [_month_row(row) for row in rows]


def add_pending_change(profile_id: str, field: str, value: object, reason: str) -> int:
    """建立一筆待確認的變更（AI 提出，使用者在介面確認後才套用）並回傳 id。"""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO plan_pending_changes (profile_id, field, value_json, reason, status, created_at)"
            " VALUES (?, ?, ?, ?, 'pending', ?)",
            (profile_id, field, _dumps(value), reason, _now()),
        )
        return int(cur.lastrowid)


def list_pending_changes(profile_id: str, status: str | None = "pending") -> list[dict]:
    """列出待確認的變更；status 為 None 時列出全部。"""
    sql = "SELECT * FROM plan_pending_changes WHERE profile_id = ?"
    args: list = [profile_id]
    if status is not None:
        sql += " AND status = ?"
        args.append(status)
    with closing(_connect()) as conn:
        rows = conn.execute(sql + " ORDER BY id", args).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        data["value"] = json.loads(data.pop("value_json"))
        result.append(data)
    return result


def decide_pending_change(profile_id: str, change_id: int, status: Literal["applied", "rejected"]) -> None:
    """把一筆待確認的變更標成 applied 或 rejected；不存在或已處理過時丟出 KeyError。"""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "UPDATE plan_pending_changes SET status = ?, decided_at = ? WHERE id = ? AND profile_id = ?"
            " AND status = 'pending'",
            (status, _now(), change_id, profile_id),
        )
        if cur.rowcount != 1:
            raise KeyError(f"沒有待確認的變更 {change_id}")


def log_plan_access(profile_id: str, tool: str, level: str, fields: list[str], purpose: str | None,
                    caller: str) -> None:
    """記錄一次對理財檔案的讀取或變更提議（使用者可以在「資料與隱私」頁看到）。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO plan_access_log (profile_id, tool, level, fields_json, purpose, caller, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (profile_id, tool, level, _dumps(fields), purpose, caller, _now()),
        )


def list_plan_access(profile_id: str, limit: int = 100) -> list[dict]:
    """列出最近的存取紀錄（新的在前）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM plan_access_log WHERE profile_id = ? ORDER BY id DESC LIMIT ?",
                            (profile_id, limit)).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        data["fields"] = json.loads(data.pop("fields_json"))
        result.append(data)
    return result


def create_life_run(profile_id: str, plan: dict, start: dict) -> dict:
    """建立模擬財務人生（計畫 v1 鎖定）；已存在時回傳既有的那一列，不覆蓋。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO life_runs (profile_id, plan_json, start_json, version, started_at)"
            " VALUES (?, ?, ?, 0, ?)",
            (profile_id, _dumps(plan), _dumps(start), _now()),
        )
        row = conn.execute("SELECT * FROM life_runs WHERE profile_id = ?", (profile_id,)).fetchone()
    return _life_run_row(row)


def _life_run_row(row: sqlite3.Row) -> dict:
    """life_runs 的一列轉成 dict（JSON 欄位已還原）。"""
    data = dict(row)
    data["plan"] = json.loads(data.pop("plan_json"))
    data["start"] = json.loads(data.pop("start_json"))
    return data


def get_life_run(profile_id: str) -> dict | None:
    """讀取模擬財務人生的設定；沒有時為 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM life_runs WHERE profile_id = ?", (profile_id,)).fetchone()
    return None if row is None else _life_run_row(row)


def insert_life_month(profile_id: str, month: int, idem_key: str, decisions: dict, card: dict | None,
                      state: dict, log: dict) -> tuple[dict, bool]:
    """寫入一個月的月結（冪等）；回傳（該列, 是否為重送）。

    同一個 (profile_id, month) 以相同 idem_key 重送時回傳既有的那一列；不同 idem_key 時丟出 VersionConflict。
    """
    with closing(_connect()) as conn, conn:
        row = conn.execute("SELECT * FROM life_months WHERE profile_id = ? AND month = ?",
                           (profile_id, month)).fetchone()
        if row is not None:
            if row["idem_key"] != idem_key:
                raise VersionConflict(f"第 {month} 個月已經月結過")
            return _life_month_row(row), True
        conn.execute(
            "INSERT INTO life_months (profile_id, month, idem_key, decisions_json, card_json, state_json, log_json,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (profile_id, month, idem_key, _dumps(decisions), None if card is None else _dumps(card), _dumps(state),
             _dumps(log), _now()),
        )
        conn.execute("UPDATE life_runs SET version = version + 1 WHERE profile_id = ?", (profile_id,))
        row = conn.execute("SELECT * FROM life_months WHERE profile_id = ? AND month = ?",
                           (profile_id, month)).fetchone()
    return _life_month_row(row), False


def _life_month_row(row: sqlite3.Row) -> dict:
    """life_months 的一列轉成 dict（JSON 欄位已還原）。"""
    data = dict(row)
    for key in ("decisions", "card", "state", "log"):
        raw = data.pop(f"{key}_json")
        data[key] = None if raw is None else json.loads(raw)
    return data


def list_life_months(profile_id: str) -> list[dict]:
    """列出已月結的月份（依月份排序）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM life_months WHERE profile_id = ? ORDER BY month", (profile_id,)).fetchall()
    return [_life_month_row(row) for row in rows]


def save_life_review(profile_id: str, review: dict, ai: dict | None = None) -> None:
    """寫入或更新年終盤點；ai 為 None 時保留原本的 AI 評等。"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO life_reviews (profile_id, review_json, ai_json, created_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(profile_id) DO UPDATE SET review_json = excluded.review_json,"
            " ai_json = COALESCE(excluded.ai_json, life_reviews.ai_json)",
            (profile_id, _dumps(review), None if ai is None else _dumps(ai), _now()),
        )


def get_life_review(profile_id: str) -> dict | None:
    """讀取年終盤點：{"review": ..., "ai": ...}；沒有時為 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM life_reviews WHERE profile_id = ?", (profile_id,)).fetchone()
    if row is None:
        return None
    return {"review": json.loads(row["review_json"]),
            "ai": None if row["ai_json"] is None else json.loads(row["ai_json"]), "created_at": row["created_at"]}


def insert_life_day(profile_id: str, day: int, idem_key: str, state: dict, log: dict,
                    month: tuple[int, dict | None, dict, dict] | None = None) -> tuple[dict, bool]:
    """寫入新的一天（冪等）；month 為（月份, 卡片, 月底帳面, MonthLog）時同一個交易寫入 life_months。

    回傳（該列, 是否為重送）。同一天以相同 idem_key 重送時回傳既有的那一列；不同 idem_key 或前一天不存在時丟出 VersionConflict。
    """
    with closing(_connect()) as conn, conn:
        row = conn.execute("SELECT * FROM life_days WHERE profile_id = ? AND day = ?", (profile_id, day)).fetchone()
        if row is not None:
            if row["idem_key"] != idem_key:
                raise VersionConflict(f"第 {day} 天已經開始了，請重新整理畫面")
            return _life_day_row(row), True
        if day > 0 and conn.execute("SELECT 1 FROM life_days WHERE profile_id = ? AND day = ?",
                                    (profile_id, day - 1)).fetchone() is None:
            raise VersionConflict(f"第 {day - 1} 天還沒有紀錄")
        if month is not None:
            number, card, month_state, month_log = month
            exists = conn.execute("SELECT 1 FROM life_months WHERE profile_id = ? AND month = ?",
                                  (profile_id, number)).fetchone()
            if exists is not None:
                raise VersionConflict(f"第 {number} 個月已經月結過")
            conn.execute(
                "INSERT INTO life_months (profile_id, month, idem_key, decisions_json, card_json, state_json, log_json,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (profile_id, number, idem_key, _dumps({"daily": True}), None if card is None else _dumps(card),
                 _dumps(month_state), _dumps(month_log), _now()))
        now = _now()
        conn.execute(
            "INSERT INTO life_days (profile_id, day, idem_key, state_json, log_json, version, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 0, ?, ?)", (profile_id, day, idem_key, _dumps(state), _dumps(log), now, now))
        conn.execute("UPDATE life_runs SET version = version + 1 WHERE profile_id = ?", (profile_id,))
        row = conn.execute("SELECT * FROM life_days WHERE profile_id = ? AND day = ?", (profile_id, day)).fetchone()
    return _life_day_row(row), False


def update_life_day(profile_id: str, day: int, expected_version: int, state: dict, log: dict) -> dict:
    """更新當天（選擇事件與調整）；version 不符時丟出 VersionConflict。"""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "UPDATE life_days SET state_json = ?, log_json = ?, version = version + 1, updated_at = ?"
            " WHERE profile_id = ? AND day = ? AND version = ?",
            (_dumps(state), _dumps(log), _now(), profile_id, day, expected_version))
        if cur.rowcount != 1:
            raise VersionConflict("畫面已過時，請重新整理")
        row = conn.execute("SELECT * FROM life_days WHERE profile_id = ? AND day = ?", (profile_id, day)).fetchone()
    return _life_day_row(row)


def _life_day_row(row: sqlite3.Row) -> dict:
    """life_days 的一列轉成 dict（JSON 欄位已還原）。"""
    data = dict(row)
    data["state"] = json.loads(data.pop("state_json"))
    data["log"] = json.loads(data.pop("log_json"))
    return data


def latest_life_day(profile_id: str) -> dict | None:
    """最新的一天；沒有時為 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM life_days WHERE profile_id = ? ORDER BY day DESC LIMIT 1",
                           (profile_id,)).fetchone()
    return None if row is None else _life_day_row(row)


def list_life_days(profile_id: str, first: int = 0, last: int | None = None) -> list[dict]:
    """列出第 first 到 last 天（依天數排序）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM life_days WHERE profile_id = ? AND day >= ? AND day <= ? ORDER BY day",
                            (profile_id, first, 10**6 if last is None else last)).fetchall()
    return [_life_day_row(row) for row in rows]


def save_meeting_brief(profile_id: str, quarter: int, brief: dict) -> None:
    """寫入第 quarter 次季度會議的摘要；已經存在時不覆寫（只產生一次，D-195）。"""
    with closing(_connect()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO life_meeting_briefs (profile_id, quarter, brief_json, created_at)"
                     " VALUES (?, ?, ?, ?)", (profile_id, quarter, _dumps(brief), _now()))


def get_meeting_brief(profile_id: str, quarter: int) -> dict | None:
    """讀取第 quarter 次季度會議的摘要；沒有時為 None。"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT brief_json FROM life_meeting_briefs WHERE profile_id = ? AND quarter = ?",
                           (profile_id, quarter)).fetchone()
    return None if row is None else json.loads(row["brief_json"])


def list_meeting_briefs(profile_id: str) -> list[dict]:
    """列出已存的季度會議摘要（依季度排序）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT brief_json FROM life_meeting_briefs WHERE profile_id = ? ORDER BY quarter",
                            (profile_id,)).fetchall()
    return [json.loads(row["brief_json"]) for row in rows]


def delete_life_data(profile_id: str) -> None:
    """刪除模擬財務人生的全部資料（重新開始模擬時使用）。"""
    with closing(_connect()) as conn, conn:
        for table in LIFE_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE profile_id = ?", (profile_id,))


LIFE_TABLES = ("life_runs", "life_months", "life_reviews", "life_days", "life_meeting_briefs")
PLAN_TABLES = ("plan_profiles", "plan_consents", "plan_sessions", "plan_scenarios", "plan_months",
               "plan_pending_changes", "plan_access_log", *LIFE_TABLES)


def delete_plan_data(profile_id: str) -> None:
    """刪除一位使用者的全部理財資料，包含教練對話（turns、audit_events 與 judgments）。"""
    with closing(_connect()) as conn, conn:
        for table in PLAN_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE profile_id = ?", (profile_id,))
        conn.execute("DELETE FROM audit_events WHERE turn_id IN (SELECT id FROM turns WHERE user_id = ?)",
                     (profile_id,))
        conn.execute("DELETE FROM judgments WHERE turn_id IN (SELECT id FROM turns WHERE user_id = ?)",
                     (profile_id,))
        conn.execute("DELETE FROM turns WHERE user_id = ?", (profile_id,))


def purge_plan_logs(days: int, now: datetime | None = None) -> int:
    """刪除超過保存期限的理財規劃對話（turns 的 mode 為 plan）、其 audit_events 與存取紀錄；回傳刪除的 turns 數。"""
    current = now or datetime.now(ZoneInfo(load_config().timezone))
    cutoff = (current - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(_connect()) as conn, conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM turns WHERE mode = 'plan' AND created_at < ?",
                                                 (cutoff,))]
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM audit_events WHERE turn_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM judgments WHERE turn_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM turns WHERE id IN ({marks})", ids)
        conn.execute("DELETE FROM plan_access_log WHERE created_at < ?", (cutoff,))
    return len(ids)


def list_plan_turns(profile_id: str) -> list[TurnRow]:
    """列出一位使用者的理財規劃對話（依 id 排序）。"""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM turns WHERE user_id = ? AND mode = 'plan' ORDER BY id",
                            (profile_id,)).fetchall()
    return [_to_row(row) for row in rows]
