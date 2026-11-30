"""理財規劃練習室的畫面測試（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
from shared.plan import flow, service
from tests.fakes import use_temp_config

APP = str(Path(__file__).resolve().parent.parent / "app.py")
TIMEOUT_S = 60


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


def _plan_app(pid: str | None = None) -> AppTest:
    """切到理財規劃模式並執行；pid 有值時放進網址查詢參數。"""
    app = AppTest.from_file(APP, default_timeout=TIMEOUT_S)
    if pid:
        app.query_params["pid"] = pid
    app.session_state["mode"] = "理財規劃練習"
    return app.run()


def _button(app: AppTest, label: str):
    """依文字找按鈕。"""
    return next(b for b in app.button if b.label == label)


def test_start_page_creates_persona_profile() -> None:
    """開始頁選擇角色後建立 profile，並進入步驟 1。"""
    app = _plan_app()
    assert not app.exception
    assert any("理財規劃練習室" in t.value for t in app.title)
    _button(app, "用這個角色練習").click().run()
    assert not app.exception
    pid = app.query_params["pid"]
    pid = pid[0] if isinstance(pid, list) else pid
    assert service.load_profile(pid) is not None
    assert any("界定範圍" in h.value for h in app.header)


def test_steps_render_for_persona_without_llm() -> None:
    """走到第 7 步後，每一頁都能畫出來（不需要 LLM）。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債利息太高")
    flow.submit_ranking(pid, ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"])
    app = _plan_app(pid)
    assert not app.exception
    assert any("方案試算" in h.value for h in app.header)
    _button(app, "存成方案 A").click().run()
    assert not app.exception
    _button(app, "選定方案 A").click().run()
    assert not app.exception
    assert any("符合你排出的優先順序" in s.value for s in app.success)
    for page in ["3. 財務健檢", "4. 優先順序", "學習角落", "資料與隱私", "6. 我的規劃書"]:
        app.sidebar.radio(key="plan_page_radio").set_value(page).run()
        assert not app.exception, page
    assert any("我的規劃書" in h.value for h in app.header)


def test_month_advance_from_ui() -> None:
    """第 7 步按「前進一個月」會寫入一個月份。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債")
    flow.submit_ranking(pid, ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"])
    sc = flow.save_scenario(pid, "A", flow.default_allocation(service.require_profile(pid)))
    flow.choose_scenario(pid, sc["id"])
    flow.submit_reason(pid, "先還卡債再存預備金，因為卡債利率 15% 太高，預備金不到 2 個月。")
    app = _plan_app(pid)
    assert not app.exception
    _button(app, "前進一個月").click().run()
    assert not app.exception
    assert len(flow.db.list_plan_months(pid)) == 1
