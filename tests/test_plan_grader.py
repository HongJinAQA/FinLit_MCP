"""評分員 v2、教練 v2 與 get_plan_scenarios（docs/spec/architecture_flow.md 第 10.3、11 節）。

腳本化 FakeLLM、InProcessCaller（假知識庫、暫存資料庫）；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_profile
from shared import db
from shared.plan import capability, flow, service
from shared.plan.models import Allocation, Withdrawal
from system2 import plan_answer, plan_prepare
from tests.fakes import FakeLLM
from tests.plan_helpers import REASON, xiaochen_at
from tests.s2_helpers import caller, setup_s2, teardown_s2


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫；每個測試重設保護元件。"""
    setup_s2(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _grade(goal: int = 2, numbers: int = 2, tradeoff: int = 1, feedback: str = "可以再說清楚延後出國的代價。") -> str:
    """評分員的 JSON 輸出。"""
    return json.dumps({"goal": goal, "numbers": numbers, "tradeoff": tradeoff, "feedback": feedback},
                      ensure_ascii=False)


def test_grader_v3_parses_and_sends_structured_reason() -> None:
    """v3 評分表：goal、numbers、tradeoff；輸入有三欄理由、選定方案與數字比對結果，沒有金額。"""
    pid = xiaochen_at(5)
    llm = FakeLLM([_grade()])
    grade = plan_answer.plan_grade_reason(pid, REASON, llm=llm)
    assert grade == {"goal": 2, "numbers": 2, "tradeoff": 1, "feedback": "可以再說清楚延後出國的代價。", "by": "llm"}
    content = llm.calls[0]["messages"][1]["content"]
    assert "<number_check>true</number_check>" in content and "接受的取捨" in content and "方案 1" in content
    assert "36000" not in content and "8000" not in content
    assert "規劃書評分員" in llm.calls[0]["messages"][0]["content"] and "goal" in llm.calls[0]["messages"][0]["content"]


def test_numbers_forced_to_zero_when_number_not_in_report() -> None:
    """「為什麼」裡的數字不在報告中時，即使模型給 2 分，numbers 也強制為 0（決策 D-39）。"""
    pid = xiaochen_at(5)
    llm = FakeLLM([_grade(numbers=2)])
    grade = plan_answer.plan_grade_reason(pid, {**REASON, "scenario_why": "預備金只能撐 9.9 個月，所以先補"}, llm=llm)
    assert grade["numbers"] == 0
    assert "<number_check>false</number_check>" in llm.calls[0]["messages"][1]["content"]


def test_unparsable_or_advice_feedback() -> None:
    """無法解析或分數超出範圍時回傳 None（改用規則評分）；feedback 有投資建議時換成規則評分的 feedback。"""
    pid = xiaochen_at(5)
    assert plan_answer.plan_grade_reason(pid, REASON, llm=FakeLLM(["不是 JSON"])) is None
    assert plan_answer.plan_grade_reason(pid, REASON, llm=FakeLLM([_grade(goal=5)])) is None
    advice = plan_answer.plan_grade_reason(pid, REASON, llm=FakeLLM([_grade(feedback="建議你買進 0050 分散風險。")]))
    assert advice is not None and "0050" not in advice["feedback"]


def test_submit_reason_with_llm_grade() -> None:
    """送出理由時採用評分員的結果；程式的數字比對仍然優先。"""
    pid = xiaochen_at(5)
    grade = plan_answer.plan_grade_reason(pid, REASON, llm=FakeLLM([_grade()]))
    state = flow.submit_reason(pid, REASON, grade)
    assert state.reason_grade["by"] == "llm" and state.research["reason"] == {"number_verified": True, "by": "llm", "tradeoff_from_ai": False}


def test_coach_uses_v2_prompt_and_scenario_tools() -> None:
    """教練改用 v2 提示詞；第 4 步預先呼叫 get_plan_scenarios，第 3 步沒有方案工具。"""
    pid = xiaochen_at(5)
    llm = FakeLLM(["你覺得這兩個方案最大的差別是什麼？"])
    plan_answer.plan_reply(pid, "s1", 4, "chat", "兩個方案差在哪", [], caller=caller(), llm=llm)
    system = llm.calls[0]["messages"][0]["content"]
    assert "也不評論哪個方案比較好" in system
    assert "get_plan_scenarios" in llm.calls[0]["messages"][1]["content"]
    assert "get_plan_scenarios" in {t["function"]["name"] for t in llm.calls[0]["tools"]}
    assert "get_plan_scenarios" not in plan_prepare.allowed_tools(3, ["D", "W"])
    assert db.list_plan_turns(pid)[0].prompt_version == "plan-v2"


def test_get_plan_scenarios_layers_and_forbidden() -> None:
    """D 只有比例與月份；R 加上金額；偽造的憑證為 FORBIDDEN；每次呼叫都寫存取紀錄。"""
    pid = xiaochen_at(5)
    derived = finlit_profile.get_plan_scenarios(cap=capability.issue(pid, ["D"], 4)).data
    assert [s["name"] for s in derived["scenarios"]] == ["方案 1", "方案 2"]
    first = derived["scenarios"][0]
    assert first["chosen"] and first["shares"]["debt_extra"] == 0.5 and "allocation" not in first
    assert first["shock"]["has_cash_shortfall"] is False and derived["warnings"] == []
    assert "4000" not in json.dumps(derived)
    raw = finlit_profile.get_plan_scenarios(cap=capability.issue(pid, ["D", "R"], 4)).data
    assert raw["scenarios"][0]["allocation"]["debt_extra"] == 4000 and raw["detail_level"] == "raw"
    forged = finlit_profile.get_plan_scenarios(cap="forged.token")
    assert forged.status == "failed" and "FORBIDDEN" in forged.error
    assert sum(a["tool"] == "get_plan_scenarios" for a in db.list_plan_access(pid)) == 2


def test_grader_and_coach_see_withdrawal_without_amount() -> None:
    """動用存款的方案：評分員輸入有覆蓋月數與 risk_note_required、沒有金額；第 5 步預先試算包含動用。"""
    pid = xiaochen_at(4)
    first = flow.save_scenario(pid, 1, Allocation(debt_extra=8000), withdrawal=Withdrawal(amount=31000))
    flow.save_scenario(pid, 2, Allocation(emergency=8000))
    flow.choose_scenario(pid, first["id"])
    llm = FakeLLM([_grade()])
    assert plan_answer.plan_grade_reason(pid, REASON, llm=llm) is not None
    sent = json.dumps(llm.calls[0]["messages"][1:], ensure_ascii=False)
    assert "risk_note_required" in sent and "coverage_after" in sent
    assert "31000" not in sent and "31,000" not in sent
    specs = {s[0]: s[1] for s in plan_prepare._specs(5, flow.load_state(pid)[1], pid, "", False)}
    assert specs["try_allocation"]["withdraw_amount"] == 31000
