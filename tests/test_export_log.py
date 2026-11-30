"""scripts/export_log.py 的測試：資料庫與測試集都用暫存檔，不連線。"""

import csv
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

import scripts.export_log as export_log
from shared import db
from shared.config import load_config

TESTSET = (
    "case_id,type,input,expected,expected_number,tolerance,basis,judge_rule\n"
    "F1-01,F1,題目,\"約 2,310,204 元\",2310204,0.001,組員手算,誤差超過 0.1% 即錯\n"
    "M-01,M,0050 的殖利率是多少？,,,,,\n"
)


@pytest.fixture
def log_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰，資料庫與測試集換成暫存檔；回傳暫存資料夾。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    testset = tmp_path / "testset.csv"
    testset.write_text(TESTSET, encoding="utf-8-sig")
    cfg = load_config()
    cfg.paths.db = str(tmp_path / "test.db")
    cfg.paths.testset = str(testset)
    yield tmp_path
    load_config.cache_clear()


def _log(test_case_id: str | None, system: str = "S1", error: str | None = None,
         input_tokens: int | None = 100, output_tokens: int | None = 50) -> int:
    """寫入一筆紀錄並回傳 id。"""
    return db.log_turn({
        "system": system, "session_id": "s", "user_id": "batch", "question": "題目",
        "answer": "約 2,310,204 元", "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
        "input_tokens": input_tokens, "output_tokens": output_tokens, "latency_ms": 1234,
        "error": error, "test_case_id": test_case_id, "run_no": 2 if test_case_id else None,
    })


def _set_created_at(turn_id: int, created_at: str) -> None:
    """測試用：直接改寫某筆紀錄的時間。"""
    with closing(db._connect()) as conn, conn:
        conn.execute("UPDATE turns SET created_at = ? WHERE id = ?", (created_at, turn_id))


def test_export_writes_bom_csv_with_spec_columns(log_env: Path) -> None:
    """只匯出成功的批次紀錄；UTF-8 BOM、欄位依規格，標準答案與依據來自測試集，判定取最新一筆。"""
    _log(None)                                  # 一般對話，不匯出
    _log("F1-01", error="LLMError: 失敗")        # 失敗，不匯出
    judged = _log("F1-01")
    _log("M-01")
    with closing(db._connect()) as conn, conn:
        conn.execute(
            "INSERT INTO judgments (turn_id, is_correct, error_type, auto_flag, note)"
            " VALUES (?, 0, 'F1', 'maybe_correct', '月初月底搞混')",
            (judged,),
        )

    path = log_env / "logs" / export_log.LOG_FILE
    assert export_log.export_log(path) == 2

    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        assert reader.fieldnames == export_log.LOG_COLUMNS
        first, second = list(reader)
    assert first["編號"] == "F1-01-2"
    assert first["版本"] == "S1"
    assert (first["是否正確"], first["錯誤類型"], first["可能原因"]) == ("否", "F1", "月初月底搞混")
    assert first["標準答案與依據"] == "約 2,310,204 元（依據：組員手算）"
    assert (first["模型"], first["提示詞版本"], first["耗時"]) == ("m", "s1-v1", "1234")
    assert (second["編號"], second["是否正確"], second["標準答案與依據"]) == ("M-01-2", "", "")


def test_usage_groups_by_utc_date_and_system(log_env: Path) -> None:
    """台北 08:00 前的紀錄算前一天（UTC）；呼叫次數含失敗，token 為 NULL 時當 0。"""
    early = _log(None)
    late = _log("F1-01", error="QuotaExceededError: 額度", input_tokens=None, output_tokens=None)
    next_day = _log(None, input_tokens=10, output_tokens=5)
    s2 = _log(None, system="S2")
    _set_created_at(early, "2026-10-28T07:59:59+08:00")   # UTC 10/27
    _set_created_at(late, "2026-10-27T20:00:00+08:00")    # UTC 10/27
    _set_created_at(next_day, "2026-10-28T08:00:00+08:00")  # UTC 10/28
    _set_created_at(s2, "2026-10-28T09:00:00+08:00")      # UTC 10/28

    settings = load_config().usage
    rows = export_log.usage_rows(db.list_turns(), settings)

    assert [(row.date, row.system, row.calls, row.input_tokens, row.output_tokens) for row in rows] == [
        ("2026-10-27", "S1", 2, 100, 50),
        ("2026-10-28", "S1", 1, 10, 5),
        ("2026-10-28", "S2", 1, 100, 50),
    ]
    assert rows[0].neurons == 2 * settings.neurons_per_call_estimate


def test_print_usage_shows_budget_share(log_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """印出的表格含預估 Neurons 與占每日額度的比例；沒有紀錄時說明。"""
    settings = load_config().usage.model_copy(update={"neurons_per_call_estimate": 24, "daily_neuron_budget": 10000})
    row = export_log.UsageRow(date="2026-10-28", system="S1", calls=100, input_tokens=1, output_tokens=1, neurons=2400)

    export_log.print_usage([row], settings)
    export_log.print_usage([], settings)

    out = capsys.readouterr().out
    assert "2,400" in out and "24.0%" in out
    assert "（沒有任何紀錄）" in out
