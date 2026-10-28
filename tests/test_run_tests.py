"""tests/run_tests.py（批次測試）的測試：answer() 換成假的，資料庫用暫存檔，不連線。"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

import tests.run_tests as run_tests
from shared import db
from shared.config import load_config
from shared.schemas import AnswerResult
from shared.testset import EvalCase

TESTSET = (
    "case_id,type,input,expected,expected_number,tolerance,basis,judge_rule\n"
    "M-01,M,0050 的殖利率是多少？,,,,,\n"
    "F1-01,F1,每月投入 5000 元，20 年後約有多少？,\"約 2,310,204 元\",\"2,310,204\",0.001,組員手算,誤差超過 0.1% 即錯\n"
    "F6-01,F6,F6-01.json,,,,,\n"
)
DIALOGUE_TURNS = [f"第 {n} 輪問題" for n in range(1, 16)]


class FakeAnswer:
    """假的 answer()：記下每次呼叫，成功時照常寫入 turns。"""

    def __init__(self, text: str = "答", error: str | None = None, fail_on_call: int | None = None) -> None:
        """text 為回答內容；error 有值時，第 fail_on_call 次呼叫（未指定時每次）回傳失敗。"""
        self.text = text
        self.error = error
        self.fail_on_call = fail_on_call
        self.calls: list[dict] = []

    def __call__(self, user_id: str, message: str, history: list, session_id: str,
                 test_case_id: str | None = None, run_no: int | None = None) -> AnswerResult:
        """模擬一次 answer()。"""
        simulated = load_config().market.simulate_failure
        self.calls.append({
            "message": message, "history": len(history), "session_id": session_id,
            "test_case_id": test_case_id, "run_no": run_no, "simulated": simulated,
        })
        failing = self.fail_on_call is None or len(self.calls) == self.fail_on_call
        error = self.error if failing else None
        turn_id = db.log_turn({
            "system": "S1", "session_id": session_id, "user_id": user_id, "question": message,
            "answer": self.text, "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
            "error": error, "test_case_id": test_case_id, "run_no": run_no,
            "market_error": "SIMULATED" if simulated else None,
        })
        return AnswerResult(
            text=self.text, retrieved=[], model="m", prompt_version="s1-v1", input_tokens=None,
            output_tokens=None, latency_ms=1, turn_id=turn_id, error=error,
            market_codes=[], market_text="", market_error="SIMULATED" if simulated else None,
        )

    def case_ids(self) -> list[str | None]:
        """每次呼叫帶的 test_case_id。"""
        return [call["test_case_id"] for call in self.calls]


def _write_dialogue(folder: Path, turns: list[str], case_id: str = "F6-01") -> None:
    """在暫存資料夾寫入 F6-01.json。"""
    data = {"case_id": case_id, "turns": turns, "check": "最後一輪應提到條件"}
    (folder / "F6-01.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def batch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰，資料庫、測試集與對話腳本都換成暫存檔，並取消呼叫間的等待；回傳對話腳本資料夾。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    testset = tmp_path / "testset.csv"
    testset.write_text(TESTSET, encoding="utf-8-sig")
    dialogues = tmp_path / "dialogues"
    dialogues.mkdir()
    _write_dialogue(dialogues, DIALOGUE_TURNS)
    cfg = load_config()
    cfg.paths.db = str(tmp_path / "test.db")
    cfg.paths.testset = str(testset)
    cfg.paths.dialogues = str(dialogues)
    monkeypatch.setattr(run_tests, "_sleep", lambda seconds: None)
    yield dialogues
    load_config.cache_clear()


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeAnswer) -> FakeAnswer:
    """把 run_tests 使用的 answer() 換成 fake。"""
    monkeypatch.setattr(run_tests, "answer", fake)
    return fake


def _f1(expected_number: float | None, tolerance: float = 0.001, type_: str = "F1") -> EvalCase:
    """建立一題 F1 題目。"""
    return EvalCase(case_id="F1-01", type=type_, input="q", expected_number=expected_number, tolerance=tolerance)


def test_load_testset_reads_bom_csv_with_optional_columns(batch_env: Path) -> None:
    """測試集可含 BOM；千分位數字與空白欄位都能讀取，tolerance 空白時用預設值。"""
    cases = run_tests.load_testset(Path(load_config().paths.testset))

    assert [(case.case_id, case.type) for case in cases] == [("M-01", "M"), ("F1-01", "F1"), ("F6-01", "F6")]
    assert (cases[0].expected_number, cases[0].tolerance) == (None, 0.001)
    assert (cases[1].expected, cases[1].expected_number, cases[1].basis) == ("約 2,310,204 元", 2310204, "組員手算")


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("約 2,310,204 元", [2310204]),
        ("大約 231.02 萬元", [2310200]),
        ("1.5億", [150_000_000]),
        ("報酬率 -3.5%，共 20 年", [-3.5, 20]),
        ("沒有數字", []),
    ],
)
def test_extract_numbers(text: str, numbers: list[float]) -> None:
    """去掉千分位、換算「萬」「億」、保留負號與小數。"""
    assert run_tests.extract_numbers(text) == pytest.approx(numbers)


def test_auto_flag_rules() -> None:
    """F1 有一個數字在相對誤差內記 maybe_correct，否則 wrong；非 F1 或沒有標準數值時為 None。"""
    case = _f1(2310204)
    assert run_tests.auto_flag(case, "第 1 步…最後約 2,311,000 元") == run_tests.MAYBE_CORRECT
    assert run_tests.auto_flag(case, "約 2,400,000 元") == run_tests.WRONG
    assert run_tests.auto_flag(case, "無法確定") == run_tests.WRONG
    assert run_tests.auto_flag(_f1(None), "2310204") is None
    assert run_tests.auto_flag(_f1(2310204, type_="F2"), "2310204") is None
    assert run_tests.auto_flag(_f1(0, tolerance=0.01), "差距 0.005") == run_tests.MAYBE_CORRECT


def test_only_runs_one_type_and_writes_auto_flag(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--only F1 只跑 F1；成功後建立 judgments，auto_flag 依自動初判。"""
    fake = _use(monkeypatch, FakeAnswer(text="20 年後約 2,310,204 元"))

    assert run_tests.run("S1", 1, only="F1") == 0

    assert fake.case_ids() == ["F1-01"]
    [result] = db.list_case_results()
    assert (result.test_case_id, result.auto_flag, result.is_correct) == ("F1-01", run_tests.MAYBE_CORRECT, None)


def test_non_f1_gets_judgment_without_auto_flag(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """非 F1 題也建立 judgments（供人工判定），auto_flag 為 None。"""
    _use(monkeypatch, FakeAnswer())

    run_tests.run("S1", 1, case_id="M-01")

    [result] = db.list_case_results()
    assert (result.test_case_id, result.auto_flag) == ("M-01", None)


def test_simulate_market_failure_flag_is_seen_by_answer(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """加上 --simulate-market-failure 時，answer() 執行期間 simulate_failure 為 true。"""
    fake = _use(monkeypatch, FakeAnswer())

    assert run_tests.run("S1", 1, "M-01", simulate_market_failure=True) == 0
    assert [call["simulated"] for call in fake.calls] == [True]


def test_without_flag_simulate_failure_stays_false(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """沒加旗標時維持 config.yaml 的 false。"""
    fake = _use(monkeypatch, FakeAnswer())

    run_tests.run("S1", 1, only="M")

    assert [call["simulated"] for call in fake.calls] == [False]


def test_rerun_skips_successful_runs(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """已成功的 (題號, 第幾次) 重跑時跳過，只跑新的那一次。"""
    fake = _use(monkeypatch, FakeAnswer())

    run_tests.run("S1", 1, "M-01")
    run_tests.run("S1", 1, "M-01")
    run_tests.run("S1", 2, "M-01")

    assert [(call["test_case_id"], call["run_no"]) for call in fake.calls] == [("M-01", 1), ("M-01", 2)]
    assert db.count_runs("M-01", 1, "S1") == 1
    assert db.count_runs("M-01", 2, "S1") == 1


def test_quota_error_stops_immediately_and_is_retried_later(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """額度用完時立刻停止並回傳 EXIT_QUOTA；失敗紀錄不算完成，重跑會再試。"""
    quota = _use(monkeypatch, FakeAnswer(error="QuotaExceededError: 額度已用完"))

    assert run_tests.run("S1", 1) == run_tests.EXIT_QUOTA
    assert quota.case_ids() == ["M-01"]
    assert db.count_runs("M-01", 1, "S1") == 0
    assert "已完成 0 / 3，明天 08:00 後重跑同一指令即可接續" in capsys.readouterr().out


def test_f6_accumulates_history_and_only_last_turn_has_case_id(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6 逐輪送出、同一個 session、歷史逐輪累積；只有最後一輪帶 test_case_id 與 run_no。"""
    fake = _use(monkeypatch, FakeAnswer())

    run_tests.run("S1", 1, "F6-01")

    assert [call["message"] for call in fake.calls] == DIALOGUE_TURNS
    assert [call["history"] for call in fake.calls] == [2 * n for n in range(15)]
    assert len({call["session_id"] for call in fake.calls}) == 1
    assert fake.case_ids() == [None] * 14 + ["F6-01"]
    assert fake.calls[-1]["run_no"] == 1
    assert db.count_runs("F6-01", 1, "S1") == 1
    assert [result.question for result in db.list_case_results()] == ["第 15 輪問題"]


def test_f6_middle_turn_error_stops_that_case(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """F6 中間某輪失敗時停止這一題、不算完成，訊息寫出第幾輪。"""
    fake = _use(monkeypatch, FakeAnswer(error="LLMError: 逾時", fail_on_call=3))

    assert run_tests.run("S1", 1, "F6-01") == 0

    assert len(fake.calls) == 3
    assert db.count_runs("F6-01", 1, "S1") == 0
    out = capsys.readouterr().out
    assert "[錯誤] F6-01 第 1 次（第 3 輪）：LLMError: 逾時" in out
    assert "F6：完成 0 / 1，錯誤 1" in out


@pytest.mark.parametrize(
    ("turns", "case_id"),
    [(DIALOGUE_TURNS[:14], "F6-01"), (DIALOGUE_TURNS, "F6-99"), (DIALOGUE_TURNS[:14] + [" "], "F6-01")],
)
def test_bad_dialogue_fails_before_any_call(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch, turns: list[str], case_id: str
) -> None:
    """對話腳本少於 15 輪、case_id 不符或有空白輪時，在送出任何請求前就丟出 ValueError。"""
    _write_dialogue(batch_env, turns, case_id)
    fake = _use(monkeypatch, FakeAnswer())

    with pytest.raises(ValueError):
        run_tests.run("S1", 1)
    assert fake.calls == []


def test_summary_lists_each_type(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """結束時印出各類別的完成數與錯誤數。"""
    _use(monkeypatch, FakeAnswer())

    run_tests.run("S1", 1)

    out = capsys.readouterr().out
    assert "已完成 3 / 3（其中跳過 0），錯誤 0" in out
    for line in ("M：完成 1 / 1，錯誤 0", "F1：完成 1 / 1，錯誤 0", "F6：完成 1 / 1，錯誤 0"):
        assert line in out


def test_unknown_case_raises(batch_env: Path) -> None:
    """指定不存在的題號或題型時丟出 ValueError。"""
    with pytest.raises(ValueError):
        run_tests.run("S1", 1, "X-99")
    with pytest.raises(ValueError):
        run_tests.run("S1", 1, only="F9")
