"""模擬財務人生的 MCP 工具：權限分層、盲測與存取紀錄（docs/spec/architecture_life.md 第 12 節；不連網）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice, finlit_profile
from shared import db
from shared.config import load_config
from shared.life import service as life
from shared.life.models import CardChoice, MonthDecisions, OrderInput
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from shared.schemas import ToolResult
from tests.fakes import use_temp_config
from tests.plan_helpers import ready_for_life

RAW_KEYS = ("cash", "net_worth", "annual_income", "total_assets", "total_debt", "plan_allocation")


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫與簽章金鑰。"""
    use_temp_config(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    plan_service.clear_cache()
    yield
    load_config.cache_clear()


def _cap(pid: str, levels: list[str]) -> str:
    """第 7 步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


def _code(result: ToolResult) -> str | None:
    """錯誤代碼。"""
    return result.error.split(":", 1)[0] if result.error else None


def _play(pid: str, months: int, orders: dict[int, list[OrderInput]] | None = None) -> None:
    """月結 months 個月（決策卡選第一個選項）。"""
    for n in range(1, months + 1):
        preview = life.preview(pid)
        option = preview.card.options[0]["id"] if preview.card.kind == "decision" else None
        life.advance(pid, n, f"k{n}", MonthDecisions(card=CardChoice(card_id=preview.card.id, option_id=option),
                                                     orders=(orders or {}).get(n, [])))


def _assert_blind(data: object) -> None:
    """工具結果沒有真實代號、名稱、年份，也沒有卡片的效果。"""
    text = str(data)
    terms, _ = life.load_market().blind_terms()
    # 數字代號要整個出現才算（例如 3.2618 個月不是代號 2618）
    assert not [t for t in terms if re.search(rf"(?<![\d.]){re.escape(t)}(?!\d)", text)]
    assert "effects" not in text and "over_plan" not in text


def test_tools_list_replaces_old_step_seven_tools() -> None:
    """finlit-practice 提供三個模擬工具，舊的 check_unlock、get_month_review 已移除。"""
    names = {t.__name__ for t in finlit_practice.TOOLS}
    assert {"get_life_month", "get_behaviors", "get_life_review"} <= names
    assert not {"check_unlock", "get_month_review"} & names
    assert "get_fact_sheet" in {t.__name__ for t in finlit_profile.TOOLS}


def test_fact_sheet_layers_and_access_log() -> None:
    """客戶資料表：D 只有比例與月數；R 加上年薪、總資產、淨值；每次讀取都有存取紀錄。"""
    pid = ready_for_life()
    derived = finlit_profile.get_fact_sheet(cap=_cap(pid, ["D"])).data
    assert derived["emergency_months"] is not None and derived["has_high_interest_debt"] is True
    assert not [k for k in RAW_KEYS if k in derived]
    life.start(pid, "0050")
    raw = finlit_profile.get_fact_sheet(cap=_cap(pid, ["D", "R"])).data
    assert raw["monthly_income"] == 36000 and raw["annual_income"] > 36000 * 12
    assert raw["dca_alias"] == "ETF A"
    _assert_blind(raw)
    logs = db.list_plan_access(pid)
    assert [(r["tool"], r["level"]) for r in logs[:2]] == [("get_fact_sheet", "R"), ("get_fact_sheet", "D")]


def test_life_month_hides_amounts_and_effects() -> None:
    """還沒開始時 NOT_FOUND；D 的卡片金額換成「（金額見畫面）」，R 才有金額；不含效果與盲測詞。"""
    pid = ready_for_life()
    assert _code(finlit_practice.get_life_month(cap=_cap(pid, ["D"]))) == "NOT_FOUND"
    life.start(pid)
    derived = finlit_practice.get_life_month(cap=_cap(pid, ["D"])).data
    assert derived["month"] == 1 and derived["status"] == "deciding"
    assert "（金額見畫面）" in derived["card"]["text"] and "cash" not in derived
    assert len(derived["market"]) == 8 and derived["market"][0]["alias"] == "ETF A"
    _assert_blind(derived)
    raw = finlit_practice.get_life_month(cap=_cap(pid, ["D", "R"])).data
    assert "（金額見畫面）" not in raw["card"]["text"] and raw["cash"] == 50000
    _assert_blind(raw)


def test_settled_month_behaviors_and_out_of_range() -> None:
    """已月結的月份有選擇與行為；行為工具列出紀錄；超出範圍 NOT_FOUND。"""
    pid = ready_for_life()
    life.start(pid)
    _play(pid, 2, {2: [OrderInput(code="2609", side="buy", shares=100)]})
    month2 = finlit_practice.get_life_month(month=2, cap=_cap(pid, ["D"])).data
    assert month2["status"] == "settled" and "invest_unprepared" in month2["behaviors"]
    assert {h["alias"] for h in month2["holdings_share"]} == {"股票 B"}
    _assert_blind(month2)
    behaviors = finlit_practice.get_behaviors(cap=_cap(pid, ["D"])).data["behaviors"]
    assert {"invest_unprepared", "concentration"} <= {b["id"] for b in behaviors}
    _assert_blind(behaviors)
    assert _code(finlit_practice.get_life_month(month=5, cap=_cap(pid, ["D"]))) == "NOT_FOUND"


def test_life_review_after_twelve_months_without_raw_amounts() -> None:
    """年終盤點完成後才有；D 的負債指標是文字，不是金額。"""
    pid = ready_for_life()
    life.start(pid)
    assert _code(finlit_practice.get_life_review(cap=_cap(pid, ["D"]))) == "NOT_FOUND"
    _play(pid, 12)
    data = finlit_practice.get_life_review(cap=_cap(pid, ["D"])).data
    debt = next(i for i in data["indicators"] if i["key"] == "debt")
    assert isinstance(debt["value"], str)
    assert data["reference_grade"] in data["allowed_grades"]
    _assert_blind(data)
    step = finlit_practice.get_plan_step(cap=_cap(pid, ["D"])).data
    assert step["life_finished"] is True and step["life_months_done"] == 12


def test_forged_capability_is_forbidden() -> None:
    """偽造的憑證一律 FORBIDDEN。"""
    pid = ready_for_life()
    life.start(pid)
    for tool in (finlit_practice.get_life_month, finlit_practice.get_behaviors, finlit_practice.get_life_review,
                 finlit_profile.get_fact_sheet):
        assert _code(tool(cap="forged.token")) == "FORBIDDEN"
