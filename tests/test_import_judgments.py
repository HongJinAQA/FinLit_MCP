"""scripts/import_judgments.py 的測試：資料庫用暫存檔，不連線。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import scripts.import_judgments as import_judgments
from shared import db
from shared.config import load_config

HEADER = "turn_id,編號,is_correct,error_type,citation_ok,refused,note,judged_by\n"


@pytest.fixture
def db_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰並把資料庫換成暫存檔；回傳暫存資料夾。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg.paths.db = str(tmp_path / "test.db")
    yield tmp_path
    load_config.cache_clear()


def _log(case_id: str) -> int:
    """寫入一筆批次紀錄並回傳 id。"""
    return db.log_turn({
        "system": "S1", "session_id": case_id, "user_id": "batch", "question": "題目", "answer": "答",
        "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1", "test_case_id": case_id, "run_no": 1,
    })


def test_import_writes_latest_judgments(db_env: Path) -> None:
    """匯入後 list_case_results 讀到判定；空白欄位為 None。"""
    first, second = _log("R01"), _log("R10")
    path = db_env / "j.csv"
    path.write_text(HEADER + f"{first},R01-1,0,D7,1,0,誤差 0.7%,組員\n{second},R10-1,1,,,,,\n",
                    encoding="utf-8-sig")

    assert import_judgments.import_judgments(path) == 2

    results = {r.id: r for r in db.list_case_results()}
    assert (results[first].is_correct, results[first].error_type, results[first].note) == (0, "D7", "誤差 0.7%")
    assert (results[second].is_correct, results[second].error_type) == (1, None)


def test_bad_row_writes_nothing(db_env: Path) -> None:
    """任何一行格式錯誤時丟 ValueError 並指出行號，前面的行也不寫入。"""
    turn = _log("R01")
    path = db_env / "j.csv"
    path.write_text(HEADER + f"{turn},R01-1,0,D7,,,,\n{turn},R01-1,是,,,,,\n", encoding="utf-8-sig")

    with pytest.raises(ValueError, match="第 3 行"):
        import_judgments.import_judgments(path)
    assert db.list_case_results()[0].is_correct is None
