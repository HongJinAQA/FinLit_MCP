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
from shared.schemas import AuditSummary, Citation, ClaimVerdict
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
  mode              TEXT,                             -- qa、coach 或 verify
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

CREATE TABLE IF NOT EXISTS verify_claims (
  turn_id        INTEGER NOT NULL REFERENCES turns(id),
  claim_no       INTEGER NOT NULL,
  span           TEXT NOT NULL,
  label          TEXT NOT NULL CHECK (label IN ('red','yellow','green')),
  reasons_json   TEXT NOT NULL,
  evidence_json  TEXT NOT NULL,
  PRIMARY KEY (turn_id, claim_no)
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
    mode: Literal["qa", "coach", "verify"] | None = "qa"   # 舊版資料庫的列為 None
    account_id: int | None = None
    round_no: int | None = None
    trigger: Literal["chat", "pre_trade", "round_review"] | None = None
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


# ---------- System 2：Audit 紀錄、學習者檔案、查證結果、KPI（架構書 v3 第 5.13 節） ----------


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


def log_verify_claims(turn_id: int, claims: list[ClaimVerdict]) -> None:
    """寫入查證模式的逐句標註；同一則回答的同一個 claim 編號重複寫入時覆寫。"""
    with closing(_connect()) as conn, conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO verify_claims (turn_id, claim_no, span, label, reasons_json, evidence_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (turn_id, c.id, c.span, c.label, json.dumps(c.reasons, ensure_ascii=False),
                 json.dumps(c.evidence_refs))
                for c in claims
            ],
        )


def list_verify_claims(turn_id: int) -> list[dict]:
    """列出某則回答的查證標註，依 claim_no 排序；reasons、evidence 還原成清單。"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM verify_claims WHERE turn_id = ? ORDER BY claim_no", (turn_id,)
        ).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        data["reasons"] = json.loads(data.pop("reasons_json"))
        data["evidence"] = json.loads(data.pop("evidence_json"))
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
