"""tests/run_tests.py（精簡版批次測試）的測試：answer() 換成假的，資料庫用暫存檔，不連線。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import tests.run_tests as run_tests
from shared import db
from shared.config import load_config
from shared.schemas import AnswerResult

TESTSET = "case_id,type,input\nM-01,M,0050 的殖利率是多少？\nM-02,M,重貼現率是多少？\n"


class FakeAnswer:
    """假的 answer()：記下每次呼叫時的 simulate_failure 設定，成功時照常寫入 turns。"""

    def __init__(self, error: str | None = None) -> None:
        """error 有值時，每次都回傳失敗。"""
        self.error = error
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, user_id: str, message: str, history: list, session_id: str,
                 test_case_id: str | None = None, run_no: int | None = None) -> AnswerResult:
        """模擬一次 answer()。"""
        simulated = load_config().market.simulate_failure
        self.calls.append((test_case_id or "", simulated))
        turn_id = db.log_turn({
            "system": "S1", "session_id": session_id, "user_id": user_id, "question": message,
            "answer": "答", "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
            "error": self.error, "test_case_id": test_case_id, "run_no": run_no,
            "market_error": "SIMULATED" if simulated else None,
        })
        return AnswerResult(
            text="答", retrieved=[], model="m", prompt_version="s1-v1", input_tokens=None,
            output_tokens=None, latency_ms=1, turn_id=turn_id, error=self.error,
            market_codes=[], market_text="", market_error="SIMULATED" if simulated else None,
        )


@pytest.fixture
def batch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """填入假金鑰，資料庫與測試集都換成暫存檔，並取消呼叫間的等待。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    testset = tmp_path / "testset.csv"
    testset.write_text(TESTSET, encoding="utf-8-sig")
    cfg = load_config()
    cfg.paths.db = str(tmp_path / "test.db")
    cfg.paths.testset = str(testset)
    monkeypatch.setattr(run_tests, "_sleep", lambda seconds: None)
    yield
    load_config.cache_clear()


def test_load_testset_reads_bom_csv(batch_env: None) -> None:
    """測試集可含 BOM，讀出題號、題型與題目。"""
    cases = run_tests.load_testset(Path(load_config().paths.testset))

    assert [(case.case_id, case.type, case.input) for case in cases] == [
        ("M-01", "M", "0050 的殖利率是多少？"),
        ("M-02", "M", "重貼現率是多少？"),
    ]


def test_simulate_market_failure_flag_is_seen_by_answer(
    batch_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """加上 --simulate-market-failure 時，answer() 執行期間 simulate_failure 為 true。"""
    fake = FakeAnswer()
    monkeypatch.setattr(run_tests, "answer", fake)

    assert run_tests.run("S1", 1, "M-01", simulate_market_failure=True) == 0
    assert fake.calls == [("M-01", True)]


def test_without_flag_simulate_failure_stays_false(
    batch_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒加旗標時維持 config.yaml 的 false。"""
    fake = FakeAnswer()
    monkeypatch.setattr(run_tests, "answer", fake)

    run_tests.run("S1", 1)

    assert fake.calls == [("M-01", False), ("M-02", False)]


def test_rerun_skips_successful_runs(batch_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """已成功的 (題號, 第幾次) 重跑時跳過，只跑新的那一次。"""
    fake = FakeAnswer()
    monkeypatch.setattr(run_tests, "answer", fake)

    run_tests.run("S1", 1, "M-01")
    run_tests.run("S1", 2, "M-01")

    assert fake.calls == [("M-01", False), ("M-01", False)]
    assert db.count_runs("M-01", 1, "S1") == 1
    assert db.count_runs("M-01", 2, "S1") == 1


def test_quota_error_stops_immediately_and_is_retried_later(
    batch_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """額度用完時立刻停止並回傳 EXIT_QUOTA；失敗紀錄不算完成，重跑會再試。"""
    quota = FakeAnswer(error="QuotaExceededError: 額度已用完")
    monkeypatch.setattr(run_tests, "answer", quota)

    assert run_tests.run("S1", 1) == run_tests.EXIT_QUOTA
    assert quota.calls == [("M-01", False)]
    assert db.count_runs("M-01", 1, "S1") == 0


def test_unknown_case_raises(batch_env: None) -> None:
    """指定不存在的題號時丟出 ValueError。"""
    with pytest.raises(ValueError):
        run_tests.run("S1", 1, "X-99")
