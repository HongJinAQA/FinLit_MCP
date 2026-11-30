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


def test_step_buttons_advance_and_set_nav(monkeypatch: pytest.MonkeyPatch) -> None:
    """照按鈕從第 1 步走到第 3 步；每完成一步，側欄選單的值由程式明確設定為新步驟。

    瀏覽器會記住選單的舊選項；只刪掉 session_state 的值時，下一次互動會被送回舊步驟（第 2 步按完跳回第 1 步）。
    """
    import shared.entry as entry
    import ui.plan_page as plan_page

    monkeypatch.setattr(entry, "plan_prefetch_opening", lambda *a, **k: None)
    monkeypatch.setattr(entry, "plan_cached_opening", lambda *a, **k: None)
    app = _plan_app()
    _button(app, "用這個角色練習").click().run()
    app.checkbox(key="plan_s1_accept").check().run()
    _button(app, "確認範圍，下一步").click().run()
    assert not app.exception
    assert app.session_state[plan_page.NAV_KEY] == "2. 蒐集資料"
    assert plan_page.NAV_RESET not in app.session_state
    _button(app, "資料完成，下一步").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "3. 財務健檢"
    assert any("財務健檢" in h.value for h in app.header)
    pid = app.query_params["pid"]
    pid = pid[0] if isinstance(pid, list) else pid
    assert flow.load_state(pid)[1].completed == [1, 2]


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


def test_coach_panel_shows_checked_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """教練回答下方顯示「數字已查核 n/n」與固定揭露；待確認的變更以確認卡呈現，按確認後才套用。"""
    import system2.plan_answer as plan_answer

    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    change = service.propose_change(pid, "expense:餐飲", 6000, "想少吃外食")

    import system2.plan_stream as plan_stream

    def fake_stream(profile_id, session_id, step, trigger, message, history, caller=None, llm=None, stream=None):
        """假的串流回覆：一句通過查核的句子，最後是完整回答。"""
        reply = plan_answer.PlanReply(text="你的每月結餘是 8,000 元 [1]。", checked=1, numbers=1,
                                      formulas=[plan_answer.FormulaView(name="每月結餘", formula="收入 − 支出")])
        yield plan_stream.PlanStreamEvent(type="sentence", text="你的每月結餘是 8,000 元 [1]。")
        yield plan_stream.PlanStreamEvent(type="done", reply=reply)

    monkeypatch.setattr(plan_stream, "plan_reply_stream", fake_stream)
    app = _plan_app(pid)
    app.chat_input(key="plan_chat_input").set_value("我的狀況如何").run()
    assert not app.exception
    assert any("數字已查核 1/1" in e.label for e in app.expander)
    assert any("教育用途，非投資建議" in c.value for c in app.caption)
    _button(app, "確認").click().run()
    assert not app.exception
    assert service.require_profile(pid).expenses[1].monthly == 6000
    assert not service.pending_changes(pid)
    assert change
