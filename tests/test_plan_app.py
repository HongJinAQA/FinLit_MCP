"""理財規劃練習室的畫面測試（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
from shared.plan import flow, service
from tests.fakes import use_temp_config
from tests.plan_helpers import xiaochen_at

APP = str(Path(__file__).resolve().parent.parent / "app.py")
TIMEOUT_S = 60


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    import shared.entry as entry

    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    # 第 3 步的報告不呼叫 LLM：直接用程式的範本報告（AI 報告另見 tests/test_plan_report.py）
    monkeypatch.setattr(entry, "plan_report", lambda pid, rerun=False: flow.ensure_report(pid))
    # 第 4 步的 AI 方案與第 5 步的取捨草稿也不呼叫 LLM：直接用程式的版本（AI 版本見 tests/test_plan_alt.py）
    monkeypatch.setattr(entry, "plan_alt_scenario", lambda pid: flow.save_alt_scenario(pid, None, ["測試"]))
    monkeypatch.setattr(entry, "plan_tradeoff_draft", lambda pid: flow.save_tradeoff_draft(pid, None))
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
    """照按鈕從第 1 步走到第 4 步；每完成一步，側欄選單的值由程式明確設定為新步驟。

    瀏覽器會記住選單的舊選項；只刪掉 session_state 的值時，下一次互動會被送回舊步驟（第 2 步按完跳回第 1 步）。
    第 2 步要在資料確認表排出五件事並寫下擔心的事，才能完成。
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
    assert _button(app, "資料完成，下一步").disabled
    for i, label in enumerate(["還清高利負債", "存緊急預備金", "為目標儲蓄", "補足基本保障", "開始投資"]):
        app.selectbox(key=f"plan_s2_rank_{i}").set_value(label)
    app.text_area(key="plan_s2_worries").set_value("卡債利息太高")
    _button(app, "確認寫入").click().run()
    assert not app.exception
    _button(app, "資料完成，下一步").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "3. 初步分析報告"
    assert any("初步分析報告" in h.value for h in app.header)
    assert any("預備金可撐 0.5 個月" in m.value for m in app.markdown)     # 第一個角色是阿美
    app.checkbox(key="plan_s3_ok").check().run()
    _button(app, "確認報告，下一步").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "4. 方案試算與比較"
    pid = app.query_params["pid"]
    pid = pid[0] if isinstance(pid, list) else pid
    assert flow.load_state(pid)[1].completed == [1, 2, 3]
    assert service.require_profile(pid).priority_ranking[0] == "high_interest_debt"


def test_steps_render_for_persona_without_llm() -> None:
    """第 4 步存「我的方案」後出現 AI 的方案、選定；第 5 步三欄理由（取捨已草擬）；每一頁都能畫出來（不需要 LLM）。"""
    pid = xiaochen_at(4)
    app = _plan_app(pid)
    assert not app.exception
    assert any("方案試算與比較" in h.value for h in app.header)
    assert not [r for r in app.radio if r.key == "plan_s4_slot"]          # 只有一個編輯區
    assert app.text_input(key="plan_s4_1_debt_extra").value == "4,000"     # 千分位
    _button(app, "存好我的方案").click().run()
    assert not app.exception
    items = flow.scenarios(pid)
    assert [s["slot"] for s in items] == ["1", "2"] and items[1]["source"] == "rule"
    assert any(h.value.startswith("AI 的方案") for h in app.subheader)
    assert any("達到你的目標（3 個月）" in str(df.value.index.tolist()) for df in app.dataframe)
    assert not any("動用存款" in str(df.value.index.tolist()) for df in app.dataframe)
    _button(app, "選定我的方案").click().run()
    assert not app.exception
    assert 4 in flow.load_state(pid)[1].completed
    for page in ["3. 初步分析報告", "4. 方案試算與比較", "學習角落", "資料與隱私", "5. 我的規劃書"]:
        app.sidebar.radio(key="plan_page_radio").set_value(page).run()
        assert not app.exception, page
    assert any("我的規劃書" in h.value for h in app.header)
    assert not [w for w in app.text_input if w.key == "plan_s5_number"]   # 「引用的數字」已刪除
    assert not [w for w in app.text_input if w.key == "plan_s5_goal"]     # 選既有目標時沒有說明欄
    tradeoff = next(a for a in app.text_area if str(a.key).startswith("plan_s5_tradeoff"))
    assert tradeoff.value == flow.current_tradeoff_draft(pid)["text"]
    app.text_area(key="plan_s5_why").set_value("預備金只能撐 1.8 個月，先降低卡債的利息")
    _button(app, "送出理由").click().run()
    assert not app.exception
    state = flow.load_state(pid)[1]
    assert 5 in state.completed and state.reason_struct["number_verified"] is True
    assert state.reason_struct["goal"] == "出國旅遊：60,000 元，12 個月內"
    assert state.research["reason"]["tradeoff_from_ai"] is True
    assert any("已在報告中找到" in c.value for c in app.caption)
    app.selectbox(key="plan_s5_goal_pick").set_value("其他（自己寫）").run()
    assert app.text_input(key="plan_s5_goal") is not None


def test_coach_panel_shows_checked_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """教練回答下方顯示「數字已查核 n/n」與固定揭露；待確認的變更以確認卡呈現，按確認後才套用。"""
    import system2.plan_answer as plan_answer

    pid = xiaochen_at(3)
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


def _fixed_boxes(node) -> list:
    """找出畫面中所有固定高度（可捲動）的容器。"""
    found = []
    for child in getattr(node, "children", {}).values():
        proto = getattr(child, "proto", None)
        if proto is not None and hasattr(proto, "height_config") and proto.height_config.pixel_height:
            found.append(child)
        found += _fixed_boxes(child)
    return found


def test_chat_box_is_fixed_height_with_messages_inside(monkeypatch: pytest.MonkeyPatch) -> None:
    """第 2 步的對話放在固定高度、可捲動的對話框內，並注入「使用者靠右、AI 靠左」的樣式。"""
    import shared.entry as entry
    import ui.plan_page as plan_page
    from system2.plan_answer import IntakeReply

    pid = xiaochen_at(2)
    monkeypatch.setattr(entry, "plan_intake", lambda *a, **k: IntakeReply(text="收到，房租是 9,000 元。"))
    app = _plan_app(pid)
    app.chat_input(key="plan_intake_input").set_value("房租 9000").run()
    assert not app.exception
    boxes = _fixed_boxes(app.main)
    assert len(boxes) == 1 and boxes[0].proto.height_config.pixel_height == plan_page.CHAT_HEIGHT
    roles = [m.name for m in boxes[0].chat_message]
    assert roles[-2:] == ["user", "assistant"]
    assert any("stChatMessageAvatarUser" in h.proto.body for h in app.get("html"))


def test_step4_target_hints_and_money_input() -> None:
    """第 4 步：自訂預備金目標；低於目標只用 info 提示、可以存；金額輸入接受千分位，不合法時顯示錯誤；沒有動用存款的欄位。"""
    pid = xiaochen_at(4)
    app = _plan_app(pid)
    assert not [n for n in app.number_input if str(n.key).startswith("plan_s4_1_w_")]
    app.number_input(key="plan_s4_target").set_value(5.0).run()
    assert not app.exception
    assert flow.target_months(flow.load_state(pid)[1]) == 5.0
    assert any("目前預備金可撐 1.8 個月，低於你設定的 5 個月" in i.value for i in app.info)
    app.text_input(key="plan_s4_1_debt_extra").set_value("3000").run()
    assert app.text_input(key="plan_s4_1_debt_extra").value == "3,000"
    assert any("還差 1,000 元" in str(pr.proto.text) for pr in app.get("progress"))
    app.text_input(key="plan_s4_1_emergency").set_value("3,400 元").run()
    assert not app.exception and app.text_input(key="plan_s4_1_emergency").value == "3,400"
    _button(app, "存好我的方案").click().run()
    assert flow.user_scenario(pid)["allocation"].emergency == 3400
    app.text_input(key="plan_s4_1_goal").set_value("一千").run()
    assert any("請輸入整數金額" in e.value for e in app.error)


