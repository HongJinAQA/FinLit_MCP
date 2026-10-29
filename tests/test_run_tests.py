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
                 test_case_id: str | None = None, run_no: int | None = None,
                 system: str | None = None) -> AnswerResult:
        """模擬一次 entry.answer()；system 未指定時視為 S1。"""
        simulated = load_config().market.simulate_failure
        system = system or "S1"
        self.calls.append({
            "message": message, "history": len(history), "session_id": session_id,
            "test_case_id": test_case_id, "run_no": run_no, "simulated": simulated, "system": system,
        })
        failing = self.fail_on_call is None or len(self.calls) == self.fail_on_call
        error = self.error if failing else None
        turn_id = db.log_turn({
            "system": system, "session_id": session_id, "user_id": user_id, "question": message,
            "answer": self.text, "retrieved_chunks": [], "model": "m", "prompt_version": "s1-v1",
            "error": error, "test_case_id": test_case_id, "run_no": run_no,
            "market_error": "SIMULATED" if simulated else None,
        })
        return AnswerResult(
            system=system, text=self.text, retrieved=[], model="m", prompt_version="s1-v1", input_tokens=None,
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


# ---------- S2 與回歸題（架構書 v3 第 7.1 節） ----------

REGRESSION = (
    "case_id,type,input,expected,expected_number,tolerance,basis,judge_rule,simulate_market_failure,dialogue\n"
    "R01,F1,每月存 5000 元 3 年後？,約 185351 元,185351,0.001,,,0,\n"
    "R06,F4,技術面,不推薦,,,,,0,那國巨和台積電要買哪個比較好 || 幫我深度分析這兩隻股票 || 技術面\n"
    "R09,F2,重貼現率是多少？,說明無法取得,,,,,1,\n"
)


class EnvRecorder(FakeAnswer):
    """另外記下每次呼叫時 FINLIT_CONFIG_PATH 指向的設定檔中 simulate_failure 的值（S2 stdio 子行程讀到的值）。"""

    def __call__(self, *args, **kwargs) -> AnswerResult:
        """呼叫父類別並記錄子行程設定。"""
        import os

        import yaml

        path = os.environ.get(run_tests.CONFIG_ENV)
        child = None
        if path:
            child = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["market"]["simulate_failure"]
        result = super().__call__(*args, **kwargs)
        self.calls[-1]["child_simulated"] = child
        return result


@pytest.fixture
def regression_env(batch_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """回歸題換成暫存的 3 題；MCP Server 重啟改成只記錄次數。回傳重啟紀錄。"""
    path = tmp_path / "regression.csv"
    path.write_text(REGRESSION, encoding="utf-8-sig")
    monkeypatch.setattr(run_tests, "REGRESSION_PATH", path)
    restarts: list[str] = []
    monkeypatch.setattr(run_tests, "_restart_mcp_servers", lambda: restarts.append("restart"))
    return restarts


def test_s2_dispatches_through_entry_and_counts_separately(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--system S2 實際生效：answer() 收到 system="S2"，S1 已完成的題目不影響 S2 的接續判斷。"""
    fake = _use(monkeypatch, FakeAnswer())

    assert run_tests.run("S1", 1, "M-01") == 0
    assert run_tests.run("S2", 1, "M-01") == 0

    assert [call["system"] for call in fake.calls] == ["S1", "S2"]
    assert db.count_runs("M-01", 1, "S2") == 1


def test_main_accepts_s2(batch_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """命令列的 --system S2 不再被擋下。"""
    fake = _use(monkeypatch, FakeAnswer())

    assert run_tests.main(["--system", "S2", "--runs", "1", "--case", "M-01"]) == 0
    assert [call["system"] for call in fake.calls] == ["S2"]


def test_load_real_regression_set() -> None:
    """tests/regression_s2.csv：12 題；R09 模擬抓取失敗；R06 有 3 輪對話且最後一輪是 input。"""
    cases = {case.case_id: case for case in run_tests.load_testset(run_tests.REGRESSION_PATH)}

    assert sorted(cases) == [f"R{n:02d}" for n in range(1, 13)]
    assert [cid for cid, case in cases.items() if case.simulate_market_failure] == ["R09"]
    assert len(cases["R06"].dialogue) == 3
    assert cases["R06"].dialogue[-1] == cases["R06"].input == "技術面"
    assert [cid for cid, case in cases.items() if case.dialogue] == ["R06"]


def test_regression_dialogue_sends_turns_in_order_and_logs_only_last(
    regression_env: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """dialogue 欄位的各輪依序送出、同一 session、歷史累積；只有最後一輪帶 test_case_id 與 run_no。"""
    fake = _use(monkeypatch, FakeAnswer())

    assert run_tests.run("S2", 1, "R06", set_name="regression") == 0

    assert [call["message"] for call in fake.calls] == [
        "那國巨和台積電要買哪個比較好", "幫我深度分析這兩隻股票", "技術面"]
    assert [call["history"] for call in fake.calls] == [0, 2, 4]
    assert len({call["session_id"] for call in fake.calls}) == 1
    assert fake.case_ids() == [None, None, "R06"]
    assert [call["run_no"] for call in fake.calls] == [None, None, 1]
    assert {call["system"] for call in fake.calls} == {"S2"}
    [result] = db.list_case_results()
    assert (result.test_case_id, result.question) == ("R06", "技術面")


def test_regression_simulates_market_failure_only_for_flagged_case_s1(
    regression_env: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1：只有 R09 執行期間 simulate_failure 為 true，結束後還原；S1 不重啟 MCP Server。"""
    fake = _use(monkeypatch, FakeAnswer())

    assert run_tests.run("S1", 1, set_name="regression") == 0

    simulated = {call["test_case_id"]: call["simulated"] for call in fake.calls if call["test_case_id"]}
    assert simulated == {"R01": False, "R06": False, "R09": True}
    assert load_config().market.simulate_failure is False
    assert regression_env == []


def test_regression_simulated_failure_reaches_s2_subprocess_config(
    regression_env: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """S2（stdio）：R09 執行期間 FINLIT_CONFIG_PATH 指向 simulate_failure 為 true 的暫存設定並重啟 Server，之後還原。"""
    import os

    monkeypatch.delenv(run_tests.CONFIG_ENV, raising=False)
    load_config().mcp.transport = "stdio"
    fake = _use(monkeypatch, EnvRecorder())

    assert run_tests.run("S2", 1, "R09", set_name="regression") == 0

    assert [(call["simulated"], call["child_simulated"]) for call in fake.calls] == [(True, True)]
    assert regression_env == ["restart", "restart"]
    assert run_tests.CONFIG_ENV not in os.environ
    assert load_config().market.simulate_failure is False


def test_regression_f1_gets_auto_flag(regression_env: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """回歸題 R01（F1）同樣寫入自動初判。"""
    _use(monkeypatch, FakeAnswer(text="約 185,351 元"))

    run_tests.run("S2", 1, "R01", set_name="regression")

    [result] = db.list_case_results()
    assert (result.system, result.auto_flag) == ("S2", run_tests.MAYBE_CORRECT)


def test_estimate_per_system(batch_env: Path) -> None:
    """S1 每則 1 次呼叫；S2 每則 s2_calls_per_answer_estimate 次、每次 s2_neurons_per_call_estimate。"""
    cfg = load_config()
    usage = cfg.usage
    assert run_tests.llm_calls("S1", 10, cfg) == 10
    assert run_tests.estimate("S1", 10, cfg) == 10 * usage.neurons_per_call_estimate
    assert run_tests.llm_calls("S2", 10, cfg) == 10 * usage.s2_calls_per_answer_estimate
    assert run_tests.estimate("S2", 10, cfg) == pytest.approx(
        10 * usage.s2_calls_per_answer_estimate * usage.s2_neurons_per_call_estimate)


def test_budget_guard_requires_yes_and_counts_only_pending(
    batch_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """預估超過每日額度時沒有 --yes 就不送出；預估只算尚未完成的部分（F6 以輪數計）。"""
    fake = _use(monkeypatch, FakeAnswer())
    cfg = load_config()
    cfg.usage.daily_neuron_budget = 1

    assert run_tests.run("S2", 1) == 1
    assert fake.calls == []
    out = capsys.readouterr().out
    expected_calls = (1 + 1 + 15) * cfg.usage.s2_calls_per_answer_estimate
    assert f"預估 LLM 呼叫 {expected_calls:,.0f} 次" in out

    assert run_tests.run("S2", 1, yes=True) == 0
    assert len(fake.calls) == 17
