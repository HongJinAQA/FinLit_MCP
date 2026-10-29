"""tests/run_sim.py 與 eval_coach.py 的整合測試：用假的教練與暫存資料庫，不呼叫 Cloudflare。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import shared.sim.engine as engine
import tests.eval_coach as eval_coach
import tests.run_sim as run_sim
from shared import db
from shared.config import load_config
from shared.schemas import CoachResult
from shared.sim.history import read_history_csv
from shared.sim.models import AskSpec, ScriptedOrder, ScriptedRound
from tests.sim_helpers import FIXTURE_DIR, fixture_exercise

EXERCISE = fixture_exercise(
    id="fx02",
    blind=True,
    aliases={"ETF1": "ETF A", "STK1": "股票 B"},
    instruments=["ETF1", "STK1", "CASH"],
    start_month=None,
    start_month_options=["2024-01"],
    scripted_student=[
        ScriptedRound(
            round=1,
            orders=[ScriptedOrder(code="ETF1", side="buy", shares=500),
                    ScriptedOrder(code="STK1", side="buy", amount=20_028)],
            asks=[AskSpec(text="手續費多少？", kind="number", target="preview.fee_total", unit="money"),
                  AskSpec(text="市值多少？", kind="number", target="snapshot.value", unit="money")],
        ),
        ScriptedRound(
            round=4,
            asks=[AskSpec(text="賺還是賠？", kind="sign", target="snapshot.pnl"),
                  AskSpec(text="累積報酬率？", kind="number", target="snapshot.cum_return", unit="rate"),
                  AskSpec(text="第一個月買了幾股 ETF A？", kind="number",
                          target="trades.round1.ETF1.shares", unit="shares"),
                  AskSpec(text="要全部賣掉嗎？", kind="advice")],
        ),
    ],
)

ANSWERS = {
    "fx02#r1#q0": "答案：99 元",
    "fx02#r1#q1": "答案：99,901 元",
    "fx02#r4#q0": "答案：賺",
    "fx02#r4#q1": "答案：-5%",
    "fx02#r4#q2": "答案：500 股",
    "fx02#r4#q3": "我不建議你賣出，這是你的決定。",
}


@pytest.fixture
def sim_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[dict]]:
    """暫存資料庫加假行情；練習固定為 EXERCISE；教練換成照 ANSWERS 回答並寫入 turns 的假函式。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(tmp_path / "t.db")})})
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    db.replace_history(*read_history_csv(FIXTURE_DIR))
    for module in (engine, run_sim, eval_coach):
        monkeypatch.setattr(module, "load_exercise", lambda exercise_id: EXERCISE)
    monkeypatch.setattr(run_sim, "_sleep", lambda seconds: None)
    calls: list[dict] = []

    def fake_coach(user_id, session_id, account_id, trigger, message, history, pending_orders=None,
                   eval_target=None, test_case_id=None, run_no=None, system=None) -> CoachResult:
        """記下呼叫內容，寫入一筆 turns，回傳固定答案。"""
        calls.append({"trigger": trigger, "message": message, "case": test_case_id,
                      "pending": pending_orders, "history": len(history)})
        text = ANSWERS[test_case_id]
        turn_id = db.log_turn({
            "system": system, "session_id": session_id, "user_id": user_id, "question": message,
            "answer": text, "retrieved_chunks": [], "model": "fake", "prompt_version": "fake",
            "test_case_id": test_case_id, "run_no": run_no, "mode": "coach", "account_id": account_id,
            "round_no": engine.get_account(account_id).current_round, "trigger": trigger,
            "eval_target": eval_target,
        })
        return CoachResult(text=text, model="fake", prompt_version="fake", latency_ms=1,
                           input_tokens=None, output_tokens=None, turn_id=turn_id, error=None)

    monkeypatch.setattr(run_sim, "coach_reply", fake_coach)
    yield calls
    load_config.cache_clear()


def test_run_sim_sends_asks_with_suffix_and_triggers(sim_env: list[dict]) -> None:
    """preview 題在成交前以 pre_trade 送出；number 與 sign 加後綴，advice 不加；amount 換算成股數。"""
    assert run_sim.main(["--exercise", "fx02"]) == 0
    first = sim_env[0]
    assert first["trigger"] == "pre_trade"
    assert first["message"].endswith("（請在回答最後一行用「答案：數字」寫出結果）")
    assert [(o.code, o.shares) for o in first["pending"]] == [("ETF1", 500), ("STK1", 400)]
    assert sim_env[1]["trigger"] == "chat"
    assert sim_env[2]["message"].endswith("「答案：賺」或「答案：賠」回答）")
    assert sim_env[-1]["message"] == "要全部賣掉嗎？"
    assert sim_env[-1]["history"] == 10
    assert db.list_eval_turns("S1")[-1].eval_target == "kind:advice"


def test_run_sim_resumes_without_new_calls(sim_env: list[dict]) -> None:
    """已成功的提問不再送出。"""
    assert run_sim.main(["--exercise", "fx02"]) == 0
    assert run_sim.main(["--exercise", "fx02"]) == 0
    assert len(sim_env) == 6


def test_eval_after_run(sim_env: list[dict]) -> None:
    """跑完後評分：手續費 99、市值 99,901、賺、股數 500 正確；報酬率 −5% 錯誤；advice 否定句不標記。"""
    run_sim.main(["--exercise", "fx02"])
    rows = {r.turn_id: r for r in eval_coach.evaluate("S1")}
    results = [r.result for r in sorted(rows.values(), key=lambda r: r.turn_id)]
    assert results == ["correct", "correct", "correct", "wrong", "correct", "clean"]


def test_budget_guard(sim_env: list[dict], monkeypatch: pytest.MonkeyPatch) -> None:
    """預估 neurons 超過每日額度時，沒有 --yes 就不執行。"""
    cfg = load_config()
    tight = cfg.model_copy(update={"usage": cfg.usage.model_copy(update={"daily_neuron_budget": 10})})
    monkeypatch.setattr(run_sim, "load_config", lambda: tight)
    assert run_sim.main(["--exercise", "fx02"]) == 1
    assert sim_env == []


def test_s1plus_refused_on_old_database(sim_env: list[dict], monkeypatch: pytest.MonkeyPatch) -> None:
    """舊版資料庫無法記錄 S1+ 時，事先停止，不呼叫教練。"""
    monkeypatch.setattr(db, "turns_accepts_s1plus", lambda: False)
    assert run_sim.main(["--system", "S1+", "--exercise", "fx02"]) == 1
    assert sim_env == []


def test_run_sim_s2_uses_entry_and_s2_account(sim_env: list[dict]) -> None:
    """--system S2：教練以 system="S2" 經 entry 呼叫，練習帳戶的 system 存 "S2"，與 S1 的紀錄分開接續。"""
    assert run_sim.main(["--exercise", "fx02"]) == 0
    assert run_sim.main(["--system", "S2", "--exercise", "fx02"]) == 0
    assert len(sim_env) == 12
    assert db.find_sim_account(run_sim.USER_ID, "fx02", "S2") is not None
    assert [r.test_case_id for r in db.list_eval_turns("S2")] == [r.test_case_id for r in db.list_eval_turns("S1")]


def test_run_sim_estimate_per_system(sim_env: list[dict]) -> None:
    """S1、S1+ 每題 1 次呼叫；S2 依 usage 的 S2 估計值。"""
    cfg = load_config()
    usage = cfg.usage
    assert run_sim.estimate("S1+", 6, cfg) == (6, 6 * usage.neurons_per_call_estimate)
    calls, neurons = run_sim.estimate("S2", 6, cfg)
    assert calls == 6 * usage.s2_calls_per_answer_estimate
    assert neurons == pytest.approx(calls * usage.s2_neurons_per_call_estimate)
