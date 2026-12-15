"""客戶資料與要求的檢查（docs/spec/architecture_client.md 第 1 節）。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from shared.plan import calc, client
from shared.plan.client import Requirement
from shared.plan.models import Allocation, Withdrawal
from shared.plan.personas import list_personas, load_persona
from tests.plan_helpers import rules


def _checks(persona: str, allocation: Allocation, withdrawal: Withdrawal | None = None) -> dict[str, bool]:
    """某位客戶在一個方案下的檢查結果。"""
    info = load_persona(persona)
    profile = info.to_profile("c")
    metrics = calc.scenario_metrics(profile, allocation, rules(), 60, withdrawal).data
    surplus = calc.summarize(profile, rules()).data["surplus"]
    return {c["id"]: c["met"] for c in client.plan_checks(info.client, profile, surplus, allocation, withdrawal,
                                                          metrics["goals"])}


def test_every_client_has_two_requirements_and_values() -> None:
    """四位客戶都有背景、在意的事與剛好 2 項要求，介紹不用第二人稱。"""
    for persona in list_personas():
        assert persona.client is not None
        assert len(persona.client.requirements) == 2 and persona.client.values
        assert "你" not in persona.client.background


@pytest.mark.parametrize(("persona", "allocation"), [
    ("plan_amei", Allocation(emergency=500, invest=500)),
    ("plan_xiaochen", Allocation(emergency=5000, invest=1000)),
    ("plan_xiaoya", Allocation(goal=2000, emergency=1000)),
    ("plan_zhiming", Allocation(goal=6000, emergency=8000)),
])
def test_both_requirements_are_achievable(persona: str, allocation: Allocation) -> None:
    """每位客戶的兩項要求都能同時符合（要求不是陷阱題）。"""
    assert all(_checks(persona, allocation).values())


def test_requirements_detect_violation() -> None:
    """五種要求都能判斷出不符合。"""
    assert _checks("plan_amei", Allocation(emergency=2000, invest=600)) == {"friends_budget": False, "invest_cap": False}
    assert _checks("plan_xiaochen", Allocation(), Withdrawal(amount=30000, use="debt_extra")) == {
        "invest_start": False, "cash_floor": False}
    assert _checks("plan_xiaoya", Allocation(emergency=3000))["trip_deadline"] is False


def test_life_checks_count_months() -> None:
    """執行階段逐月判斷；goal_deadline 看最後一個月。"""
    info = load_persona("plan_xiaoya")
    profile = info.to_profile("c")
    logs = [SimpleNamespace(month=m, cash_end=cash, goal_end=goal, reserve_paid=0, allocation_used=Allocation())
            for m, cash, goal in ((1, 13000, 0), (2, 11000, 4000))]
    by_id = {c["id"]: c for c in client.life_checks(info.client, profile, logs)}
    assert (by_id["cash_floor"]["met"], by_id["cash_floor"]["months_met"]) == (False, 1)
    assert (by_id["trip_deadline"]["met"], by_id["trip_deadline"]["months_met"]) == (True, 1)
    assert client.life_checks(None, profile, logs) == []


def test_requirement_needs_its_fields() -> None:
    """缺少必要欄位的要求在載入時就擋下。"""
    with pytest.raises(ValidationError):
        Requirement(id="x", kind="slot_min", amount=1, text="每月投入")
    with pytest.raises(ValidationError):
        Requirement(id="x", kind="goal_deadline", text="存到錢")
