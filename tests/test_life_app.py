"""模擬財務人生的畫面（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。

驗收（docs/spec/architecture_daily.md 第 13 節 Y2）：在畫面上走完 365 天（快轉＋選擇）並看到年終盤點；
進行中的畫面不出現真實代號、名稱與年份；選擇事件可以自己寫；暫停時可以調整資產。
第 18 節（Y6）：指標卡顯示完整數字、有選擇事件時也可以下單、隨時可以看總結、持股的目前報酬。
"""

import json
import re
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan import flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from shared.plan.models import Insurance
from tests.fakes import use_temp_config
from tests.life_v2_helpers import finish_year, service_step
from tests.plan_helpers import ready_for_life

APP = str(Path(__file__).resolve().parent.parent / "app.py")
TIMEOUT_S = 60


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫；教練的預先產生改成什麼都不做（不呼叫 LLM）。"""
    import shared.entry as entry

    use_temp_config(monkeypatch, tmp_path)
    plan_service.clear_cache()
    monkeypatch.setattr(entry, "plan_prefetch_opening", lambda *a, **k: None)
    monkeypatch.setattr(entry, "plan_cached_opening", lambda *a, **k: None)
    monkeypatch.setattr(entry, "life_review", _template_review)
    monkeypatch.setattr(entry, "life_meeting_brief", _fake_brief)
    yield
    load_config.cache_clear()


def _template_review(pid: str, rerun: bool = False) -> dict:
    """假的年終 AI 評等：直接用模板（不呼叫 LLM），並保存。"""
    from shared.life import review
    from system2.agents import life_reviewer

    inp = review.review_input(life.year_end(pid))
    profile = plan_service.require_profile(pid)
    if profile.is_client:                                   # 和 plan_answer 的範本備援相同：客戶模式加客戶名稱（K12）
        inp["client"] = profile.display_name
    data = life_reviewer.template(inp).model_dump() | {"runs": 1}
    life.save_ai_review(pid, data)
    return data


def _fake_brief(pid: str, quarter: int | None = None, caller: object = None) -> dict | None:
    """假的會議摘要：同一條 Coordinator 流程，但 LLM 一律回傳無法解析的文字，最後用範本並保存（不連網）。"""
    from system2 import plan_answer
    from tests.fakes import FakeLLM

    return plan_answer.meeting_brief(pid, quarter, llm=FakeLLM(["不是 JSON"]))


def _app(pid: str) -> AppTest:
    """打開理財規劃練習室的第 7 步。"""
    app = AppTest.from_file(APP, default_timeout=TIMEOUT_S)
    app.query_params["pid"] = pid
    app.session_state["mode"] = "理財規劃練習"
    return app.run()


def _leaks(term: str, text: str) -> bool:
    """盲測詞是否出現在畫面上；純數字的詞（年份、代號）前後不能接著數字，
    避免把金額（例如市值 20219）裡的「2021」當成年份。"""
    if term.isdigit():
        return re.search(rf"(?<!\d){term}(?!\d)", text) is not None
    return term in text


def _button(app: AppTest, label: str):
    """依文字找按鈕。"""
    return next(b for b in app.button if b.label == label)


def _page_text(app: AppTest) -> str:
    """主畫面上看得到的文字（Markdown、標題、提示、指標、選項、表格）。"""
    parts: list[str] = []
    for group in (app.markdown, app.caption, app.header, app.subheader, app.info, app.warning, app.success):
        parts += [str(e.value) for e in group]
    parts += [f"{m.label} {m.value}" for m in app.metric]
    for radio in app.radio:
        parts += [str(o) for o in radio.options]
    parts += [e.value.to_string() for e in app.dataframe]
    parts += [b.label for b in app.button]
    return "\n".join(parts)


def _choose_first(app: AppTest, index: int = 0) -> bool:
    """有選擇事件時選第 index 個選項（self 模式的 -2 是「其他（自己寫）」前的最後一個，通常不花錢）並確定；回傳是否有選擇。

    確定的按鈕依 key 找：self 模式是「確定」，客戶模式是「給{客戶}這個建議」（第 12.1 節）。
    """
    radios = [r for r in app.radio if r.key and r.key.startswith("life_choice_")]
    if not radios:
        return False
    radios[0].set_value(radios[0].options[index]).run()
    next(b for b in app.button if b.key and b.key.startswith("life_choose_")).click().run()
    return True


def _self_ui(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 self 模式的畫面與服務（自己寫、下單、暫停並調整、付款帳戶），資料仍是練習角色。

    畫面依 TodayView.client 判斷，服務依 daily.client_mode；兩者都看同一個函式，改成 False 就是 self 模式（以及改版前
    的服務，第 12.8 節）。客戶模式的畫面另見 test_client_* 測試。
    """
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)


def _self_pid(seed: str) -> str:
    """「用我自己的數字」走完第 1–5 步並進入第 6 步，回傳 profile_id。"""
    from tests.life_v2_helpers import self_profile
    from tests.plan_helpers import REASON, finish_data, two_scenarios

    pid = plan_service.create_profile("self", None, seed).profile_id
    flow.complete_scope(pid, True)
    plan_service.save_profile(self_profile(pid).model_copy(
        update={"insurance": Insurance(medical=True, accident=False, life=False)}))
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    flow.go_to(pid, LIFE_STEP)
    return pid


def _move_100(app: AppTest, pid: str, quarter: int) -> None:
    """會議中選「調整分配」：目標儲蓄多 100 元，預備金減到合計不超過目前每月結餘（持續性支出可能增加過）。"""
    app.radio(key=f"life_meeting_decision_{quarter}").set_value("adjust").run()
    current = daily.today(pid).state.allocation
    emergency = min(current.emergency - 100, daily.meeting_limit(pid) - current.goal - 100 - current.invest)
    assert emergency >= 0
    app.text_input(key=f"life_meeting_emergency_{quarter}").set_value(str(emergency)).run()
    app.text_input(key=f"life_meeting_goal_{quarter}").set_value(str(current.goal + 100)).run()


def _hold_meeting(app: AppTest, pid: str, adjust: bool = False) -> bool:
    """有季度會議（而且沒有待選擇的事件）時在畫面上完成它；回傳是否有會議。"""
    state = daily.today(pid).state
    if state.meeting is None or state.pending is not None:
        return False
    n = state.meeting
    if adjust:
        _move_100(app, pid, n)
    else:
        app.radio(key=f"life_meeting_decision_{n}").set_value("keep").run()
    app.text_area(key=f"life_meeting_reason_{n}").set_value(f"第{n}季的預備金和目標都看過了").run()
    _button(app, "完成會議").click().run()
    assert daily.today(pid).state.meeting is None, [e.value for e in app.error]
    return True


def test_persona_plays_year_on_screen() -> None:
    """開始 → 反覆「快轉到下一個事件」、選第一個選項、完成 3 次季度會議（第 2 次調整分配）→ 過完 365 天 →
    年終盤點與這一年；進行中沒有盲測詞。"""
    pid = ready_for_life("plan_xiaochen", "screen-year")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert not app.exception
    assert any("模擬財務人生" in h.value for h in app.header)
    _button(app, "開始模擬").click().run()
    assert not app.exception and daily.is_daily(pid)
    terms, _ = life.load_market().blind_terms()
    for step in range(400):
        if life.finished(pid):
            break
        if step % 15 == 0:
            text = _page_text(app)
            leaked = [t for t in terms if _leaks(t, text)]
            assert not leaked, (step, leaked)
        if not _choose_first(app) and not _hold_meeting(app, pid, adjust=daily.today(pid).state.meeting == 2):
            labels = [b.label for b in app.button]
            if "過完這一年，看年終盤點" in labels:
                _button(app, "過完這一年，看年終盤點").click().run()
            else:
                _button(app, "⏩ 快轉到下一個事件").click().run()
        assert not app.exception, step
    assert life.finished(pid)
    app.run()
    assert any("年終資產盤點" in s.value for s in app.subheader)
    text = _page_text(app)
    assert "參考等第" in text and "2022 年 1 月至 12 月" in text and "這一年" in text and "張發票" in text
    assert "AI 評等" in text and "行為建議" in text
    cards = next(m.value for m in app.markdown if "fl-stats" in m.value)     # 年終的四個評分面向（指標卡，D-114、K6）
    assert "投資行為紀錄" in text and "不亮燈" in text and "投資行為" not in cards
    assert all(label in cards for label in ("客戶目標與要求", "風險控管", "計畫修正", "理由品質")) and "流動性" not in cards
    assert "各項分數怎麼來的" in [e.label for e in app.expander] and "／100 分" in text
    assert len(life.history(pid)) == 12
    records = daily.today(pid).state.meetings
    assert [(m.quarter, m.decision) for m in records] == [(1, "keep"), (2, "adjust"), (3, "keep")]
    assert records[1].after.goal == records[1].before.goal + 100
    assert "第 2 次（第 6 個月）：調整分配" in text and "第3季的預備金和目標都看過了" in text
    from ui.life_page import full_plan_markdown

    assert "投資行為紀錄" in full_plan_markdown(pid)


def test_start_page_shows_person_budget_and_dca() -> None:
    """客戶模式的開始頁：角色細節、生活支出怎麼變成每天的花費、計畫 v1、預備金目標、客戶模式的玩法說明（第 12.3 節）；
    定期定額是客戶自己決定的 ETF A，只顯示一行、沒有選擇框（第 12.2 節）；開始後是第 0 天，按鈕是「⏸ 暫停」。"""
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    text = _page_text(app)
    assert "365 天" in text and "行政助理" in text and "新北市" in text and "每月 5 日發薪" in text
    assert "固定帳單 13,000 元" in text and "計畫 v1" in text and "預備金目標**：3 個月" in text
    assert "15–20 題重要事件" in text and "3 次季度會議" in text and "自動前進" in text
    assert "小陳的計畫 v1" in text and "你的計畫" not in text and "股票" not in text and "8 檔" not in text
    assert "小陳照計畫過日子，你在旁邊追蹤" in text and "小陳遇到時會來問你的建議" in text
    assert "也可以建議小陳提前還一筆" in text and "你不替小陳下單" in text
    assert "自己寫" not in text and "暫停並調整" not in text and "下單買賣" not in text
    invest = flow.chosen_allocation(pid).invest
    assert f"小陳的定期定額：ETF A（市值型），每月 {invest:,} 元；標的是小陳自己決定的，你只規劃每月投入多少。" in text
    assert not [s for s in app.selectbox if s.key == "life_dca"]
    _button(app, "開始模擬").click().run()
    assert daily.is_daily(pid) and not app.exception and daily.current_dca(pid) == "0050"
    labels = {b.label for b in app.button}
    assert {"⏸ 暫停", "下一天", "⏩ 快轉到下一個事件"} <= labels and not {"⏸ 暫停並調整", "📈 下單買賣"} & labels
    _button(app, "⏸ 暫停").click().run()                     # 先暫停：機器慢時自動前進可能多走幾天
    assert daily.today(pid).state.day == 0 and not [s for s in app.selectbox if s.key == "life_dca_card_0"]
    assert "還沒選定期定額" not in _page_text(app) and not app.tabs        # 暫停時沒有調整區
    _button(app, "下一天").click().run()
    assert daily.today(pid).state.day == 1 and "第 1 個月第 1 天" in _page_text(app)


def test_self_start_page_and_dca_picker() -> None:
    """self 模式：開始頁說明每一題都可以「自己寫」；定期定額不在開始頁，開始後在每日頁頂端選（決策 D-142）。"""
    pid = _self_pid("dca-self")
    app = _app(pid)
    text = _page_text(app)
    assert "每一題都可以「自己寫」做法" in text and "暫停並調整" in text and "定期定額要買哪一檔" in text
    _button(app, "開始模擬").click().run()
    assert {"⏸ 暫停並調整", "📈 下單買賣"} <= {b.label for b in app.button}
    _button(app, "⏸ 暫停並調整").click().run()               # 先暫停：機器慢時自動前進可能多走幾天
    assert daily.today(pid).state.day == 0
    picker = app.selectbox(key="life_dca_card_0")
    assert picker.options[0].startswith("不設定") and "還沒選定期定額" in _page_text(app)
    picker.set_value("0050").run()
    _button(app, "儲存定期定額").click().run()
    assert not app.exception and daily.current_dca(pid) == "0050"
    assert not [s for s in app.selectbox if s.key == "life_dca_card_0"]          # 設定後頂端的框消失
    _button(app, "下一天").click().run()
    assert daily.today(pid).state.day == 1 and "第 1 個月第 1 天" in _page_text(app)


def test_free_text_choice_and_pause_adjust(monkeypatch: pytest.MonkeyPatch) -> None:
    """選擇事件選「其他（自己寫）」；暫停後只有 3 個分頁，在「存錢與還款」多存一筆錢。"""
    _self_ui(monkeypatch)
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏩ 快轉到下一個事件").click().run()
    radio = next(r for r in app.radio if r.key and r.key.startswith("life_choice_"))
    radio.set_value("其他（自己寫）").run()
    day = int(radio.key.rsplit("_", 1)[1])
    app.text_input(key=f"life_free_text_{day}").input("找朋友一起分攤").run()
    app.text_input(key=f"life_free_amount_{day}").set_value("150").run()
    _button(app, "確定").click().run()
    assert not app.exception
    log = daily.today(pid).log
    assert log.event.option_id == "free" and log.event.free_text == "找朋友一起分攤" and log.event.cash == -150
    _button(app, "⏸ 暫停並調整").click().run()
    assert [t.label for t in app.tabs] == ["下單買賣", "調整分配", "存錢與還款"]
    app.text_input(key=f"life_save_amount_{day}").set_value("1,000").run()
    save_buttons = [b for b in app.button if b.key == f"life_save_go_{day}"]
    goal = daily.today(pid).goal
    save_buttons[0].click().run()
    assert not app.exception and daily.today(pid).goal == goal + 1000
    assert "▶ 自動前進" in [b.label for b in app.button]


def test_persona_can_adjust_living_conditions() -> None:
    """練習角色也有生活條件的選單（預設為角色的值，第 16.6 節）；改城市後角色介紹不顯示，開始後套用。"""
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert app.selectbox(key="life_city").value == "new_taipei"
    assert app.selectbox(key="life_commute").value == "scooter"
    assert app.text_input(key="life_festival_bonus").value == "2,000"
    assert "**客戶**：小陳" in _page_text(app)
    app.selectbox(key="life_city").set_value("taipei").run()
    app.text_input(key="life_festival_bonus").set_value("5,000").run()
    assert not app.exception and "**客戶**：" not in _page_text(app) and "台北市" in _page_text(app)
    _button(app, "開始模擬").click().run()
    person = daily.today(pid).person
    assert person.city == "taipei" and person.festival_bonus == 5000 and person.occupation.startswith("行政助理")


def test_pay_from_goal_for_choice_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """付款帳戶（第 16.5 節）：選擇事件可以指定這一次從目標儲蓄付；「更多」的付款帳戶改預設帳戶。"""
    _self_ui(monkeypatch)
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏩ 快轉到下一個事件").click().run()
    _choose_first(app)                     # 有待選擇的事件時不顯示調整，先選完（事件依 profile_id 隨機出現）
    _button(app, "⏸ 暫停並調整").click().run()
    day = daily.today(pid).state.day
    app.text_input(key=f"life_save_amount_{day}").set_value("5,000").run()
    next(b for b in app.button if b.key == f"life_save_go_{day}").click().run()
    assert any(e.label.startswith("更多") and "付款帳戶" in e.label for e in app.expander)
    app.radio(key=f"life_pay_from_{day}").set_value("goal").run()
    next(b for b in app.button if b.key == f"life_pay_go_{day}").click().run()
    assert not app.exception and daily.today(pid).state.pay_from == "goal"
    app.radio(key=f"life_pay_from_{day}").set_value("cash").run()
    next(b for b in app.button if b.key == f"life_pay_go_{day}").click().run()
    assert daily.today(pid).state.pay_from == "cash"
    _button(app, "⏩ 快轉到下一個事件").click().run()
    radio = next(r for r in app.radio if r.key and r.key.startswith("life_choice_"))
    radio.set_value("其他（自己寫）").run()
    day = int(radio.key.rsplit("_", 1)[1])
    app.text_input(key=f"life_free_text_{day}").input("買個小禮物").run()
    app.text_input(key=f"life_free_amount_{day}").set_value("300").run()
    app.radio(key=f"life_pay_choice_{day}").set_value("goal").run()
    goal = daily.today(pid).goal
    _button(app, "確定").click().run()
    view = daily.today(pid)
    assert not app.exception and view.goal == goal - 300 and view.log.event.cash == 0
    assert view.state.pay_from == "cash"


def test_legacy_monthly_run_asks_to_restart() -> None:
    """舊版每月模擬進行到一半：提示重新開始（D-76）。"""
    pid = ready_for_life()
    life.start(pid)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert any("舊版「每月」模擬" in i.value for i in app.info)
    _button(app, "重新開始（每日版）").click().run()
    assert not life.started(pid)


def _charts(app: AppTest) -> int:
    """畫面上的走勢圖個數。"""
    return len(app.get("vega_lite_chart"))


def test_trade_button_reserve_and_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    """「📈 下單買賣」暫停並打開買賣：休市日送出預約單（可以取消），下一個交易日以收盤價成交；
    交易日直接成交；預設每 2 秒一步並跳過平淡的日子（D-94）；依金額或股數下單（D-97）；捲簾與走勢圖出現（Y4）。
    下單只有 self 模式有（第 12.2 節）。"""
    from shared.life.models import OrderInput

    _self_ui(monkeypatch)

    pid = ready_for_life("plan_amei")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    assert "平淡的日子一次帶過、每 2 秒一步" in _page_text(app)
    _button(app, "下一天").click().run()          # 第 1 天：元旦，休市
    _choose_first(app, -2)
    assert not daily.today(pid).log.trading
    _button(app, "📈 下單買賣").click().run()
    assert "▶ 自動前進" in [b.label for b in app.button] and any("預約單" in i.value for i in app.info)
    assert _charts(app) == 2                        # 買賣分頁的走勢圖＋行情的走勢圖
    assert app.radio(key="life_trade_by_1").value == "amount"     # 預設依金額
    app.text_input(key="life_trade_amount_1").set_value("1,000").run()
    assert any("換算成" in c.value for c in app.caption)
    app.radio(key="life_trade_by_1").set_value("shares").run()
    app.number_input(key="life_trade_shares_1").set_value(5).run()
    _button(app, "送出預約單").click().run()
    assert not app.exception and daily.today(pid).state.orders == [OrderInput(code="0050", side="buy", shares=5)]
    _button(app, "取消全部預約單").click().run()
    assert daily.today(pid).state.orders == []
    app.number_input(key="life_trade_shares_1").set_value(5).run()
    _button(app, "送出預約單").click().run()
    while daily.today(pid).state.day < 3:
        _button(app, "下一天").click().run()
        _choose_first(app, -2)
    view = daily.today(pid)
    assert view.log.trading and view.state.life.shares("0050") == 5 and view.state.orders == []
    assert any("預約單成交" in m.value for m in app.markdown)
    # 前兩天的隨機事件可能花掉不少現金：下單金額取現金的一半（以百元為單位，最多 2,000 元），避免現金不足而不成交
    amount = min(2000, view.state.life.cash // 200 * 100)
    expected = daily.shares_for_amount(pid, "0050", "buy", amount)
    app.text_input(key="life_trade_amount_3").set_value(f"{amount:,}").run()
    _button(app, "送出").click().run()
    assert not app.exception and expected > 0 and daily.today(pid).state.life.shares("0050") == 5 + expected
    assert any("過去的日子" in m.value for m in app.markdown)
    _button(app, "▶ 自動前進").click().run()
    assert _charts(app) == 1 and not app.tabs


def _finish_year_fast(pid: str) -> None:
    """用服務選第一個選項、快轉，過完一年（不經過畫面）。"""
    daily.start_daily(pid, "0050")
    finish_year(pid)


def test_what_if_panel_shows_two_curves_table_and_coach(monkeypatch: pytest.MonkeyPatch) -> None:
    """年終的「如果當初…」：選一天與另一個選項 → 重跑 → 「軌跡比較」區塊有 metric（年底淨值、合計分數；
    規則版本 2 的評分，K6）、兩張圖（曲線與每月差額）、對照表、分歧說明與教練解釋（假教練；D-136）。"""
    import shared.entry as entry
    from system2.plan_answer import PlanReply

    asked: list[dict] = []

    def fake_reply(pid: str, session_id: str, step: int, trigger: str, message: str, history: list,
                   counterfactual: dict | None = None) -> PlanReply:
        asked.append({"trigger": trigger, "message": message, "counterfactual": counterfactual})
        return PlanReply(text="兩條路線用的是同一段行情，你覺得差在哪裡？")

    monkeypatch.setattr(entry, "plan_reply", fake_reply)
    pid = ready_for_life("plan_xiaochen")
    _finish_year_fast(pid)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert not app.exception
    charts = _charts(app)
    day_box = app.selectbox(key="life_cf_day")
    day = day_box.value
    assert "你選了" in day_box.format_func(day)
    option = app.radio(key=f"life_cf_option_{day}")
    assert option.options and "其他（自己寫）" not in option.options
    _button(app, "重跑這一年").click().run()
    assert not app.exception
    assert _charts(app) == charts + 2
    metrics = [m.label for m in app.metric]
    assert metrics == ["年底淨值", "預備金月數", "平均儲蓄率", "合計分數"] and "／100 分" in app.metric[3].value
    assert app.metric[0].delta   # 年底淨值的差額一定有；儲蓄率可能是 None
    text = _page_text(app)
    assert "軌跡比較" in text and "每月差額（如果當初 − 原本）" in text
    assert "如果當初" in text and "差額" in text and "年底淨值" in text and "的事件因此不同" in text
    assert "兩條路線用的是同一段行情" in text
    assert "督導解釋" in text and "教練解釋" not in text        # 客戶模式稱「督導」（第 3.11.3 節）
    assert asked and asked[0]["trigger"] == "counterfactual" and asked[0]["counterfactual"]["day"] == day
    assert asked[0]["message"].startswith(f"如果第 {day} 天我選了")


def test_cards_trade_during_choice_summary_and_profit(monkeypatch: pytest.MonkeyPatch) -> None:
    """第 18 節（Y6）：指標卡含完整數字（不用會截斷的 st.metric）；有選擇事件時按「📈 下單買賣」可以先下單再選；
    「📋 目前總結」暫停並顯示總結，可以關閉；買進後行情表與總結都有目前報酬（self 模式；客戶模式不顯示損益，D-202）。"""
    from shared.life.days import ChoiceInput, DayAction
    from shared.life.models import OrderInput

    _self_ui(monkeypatch)

    pid = ready_for_life("plan_amei")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏩ 快轉到下一個事件").click().run()
    view = daily.today(pid)
    assert view.state.pending is not None
    cards = next(m.value for m in app.markdown if "fl-stats" in m.value)
    assert not app.metric and f"{view.cash:,} 元" in cards and f"{view.debt_total:,} 元" in cards and "淨資產" in cards
    trade = _button(app, "📈 下單買賣")
    assert not trade.disabled
    trade.click().run()
    day = view.state.day
    assert any(t.label == "下單買賣" for t in app.tabs) and any(r.key == f"life_choice_{day}" for r in app.radio)
    cheap = min(view.market, key=lambda r: r.close)              # 最便宜的一檔買 1 股（角色的現金不多）
    app.selectbox(key=f"life_trade_alias_{day}").set_value(cheap.alias).run()
    app.radio(key=f"life_trade_by_{day}").set_value("shares").run()
    app.number_input(key=f"life_trade_shares_{day}").set_value(1).run()
    trading = daily.today(pid).log.trading
    _button(app, "送出" if trading else "送出預約單").click().run()
    view = daily.today(pid)
    assert not app.exception and view.state.pending is not None
    assert (view.state.life.shares(cheap.code) == 1) if trading else len(view.state.orders) == 1
    _choose_first(app)
    log = daily.today(pid).log
    assert [i.kind for i in log.inputs] == ["action", "choice"]

    _button(app, "📋 目前總結").click().run()
    text = _page_text(app)
    assert not app.exception and "為止的總結" in text and "收入合計" in text and "收支結餘" in text
    assert "▶ 自動前進" in [b.label for b in app.button]          # 看總結時時間暫停
    assert "請督導幫我總結" in [b.label for b in app.button]      # 客戶模式稱「督導」（role_separation_plan.md 第 3.11.3 節）
    _button(app, "關閉總結").click().run()
    assert "為止的總結" not in _page_text(app)

    code = min(view.market, key=lambda r: r.close).code
    while True:                                   # 找一個沒有事件、現金買得起的交易日買進（事件依 profile_id 隨機）
        view = daily.today(pid)
        assert view.state.day < view.days
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[-2]["id"]))
        elif view.state.meeting is not None:
            service_step(pid)
        elif view.log.trading and daily.max_shares(pid, code) > 0:
            break
        else:
            daily.next_day(pid, view.state.day, f"t-{view.state.day}")
    shares = min(5, daily.max_shares(pid, code))
    daily.act(pid, view.state.day, view.version,
              DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=shares)))
    row = next(r for r in daily.today(pid).market if r.code == code)
    assert row.cost > 0 and row.profit == row.value - row.cost
    app.run()
    table = next(d.value for d in app.dataframe if "目前報酬" in d.value.columns)
    assert table.loc[table["標的"] == row.alias, "目前報酬"].iloc[0] == f"{row.profit:+,} 元"
    _button(app, "📋 目前總結").click().run()
    s = daily.summary(pid)
    assert s.invest_cost == sum(r.cost for r in s.holdings) and s.invest_profit == s.market_value - s.invest_cost
    assert "目前報酬" in _page_text(app)


def _scripts(app: AppTest) -> list[str]:
    """這一次畫面執行的 JavaScript（捲動）。"""
    return [h.proto.body for h in app.get("html") if "<script>" in h.proto.body]


def _pending_day(pid: str, strip_cost: bool = False) -> tuple[int, list[dict]]:
    """用服務前進到第一個同時有免費與付費選項的選擇事件；strip_cost 時把存檔改成沒有 cost 的舊格式。"""
    from shared import db
    from shared.life.days import ChoiceInput

    daily.start_daily(pid, None)
    while True:
        view = daily.today(pid)
        pending = view.state.pending
        if pending is None and view.state.meeting is not None:
            service_step(pid)                     # 還沒遇到合適的事件就先到了季度會議：維持原計畫
            continue
        if pending is None:
            daily.next_day(pid, view.state.day, f"p-{view.state.day}")
            continue
        costs = [o["cost"] for o in pending.options[:-1]]
        if 0 in costs and max(costs) > 0:
            break
        daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=pending.options[0]["id"]))
    if strip_cost:
        row = db.list_life_days(pid, view.state.day, view.state.day)[0]
        for option in row["state"]["pending"]["options"]:
            del option["cost"]
        with closing(db._connect()) as conn, conn:
            conn.execute("UPDATE life_days SET state_json = ? WHERE profile_id = ? AND day = ?",
                         (json.dumps(row["state"], ensure_ascii=False), pid, view.state.day))
    return view.state.day, pending.options


def _asks(app: AppTest, day: int) -> bool:
    """畫面是否問了付款帳戶。"""
    return any(r.key == f"life_pay_choice_{day}" for r in app.radio)


def test_payment_question_only_for_paid_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """付款帳戶只在選到要付錢的選項時才問；「其他（自己寫）」選支出才問（K2）；不問時沿用預設帳戶。"""
    _self_ui(monkeypatch)
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    day, options = _pending_day(pid)
    app = _app(pid)
    for option in options[:-1]:
        app.radio(key=f"life_choice_{day}").set_value(option["label"]).run()
        assert _asks(app, day) == (option["cost"] > 0), option
    app.radio(key=f"life_choice_{day}").set_value("其他（自己寫）").run()
    for kind, asked in (("expense", True), ("income", False), ("none", False)):
        app.radio(key=f"life_free_kind_{day}").set_value(kind).run()
        assert _asks(app, day) == asked, kind
    free = next(o for o in options if o["cost"] == 0)
    app.radio(key=f"life_choice_{day}").set_value(free["label"]).run()
    _button(app, "確定").click().run()
    log = daily.today(pid).log
    assert not app.exception and log.event.option_id == free["id"] and log.inputs[-1].choice.pay_from is None


def test_old_pending_without_cost_keeps_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    """舊存檔的選項沒有 cost：沿用原本的顯示，一律問付款帳戶。"""
    _self_ui(monkeypatch)
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    day, options = _pending_day(pid, strip_cost=True)
    assert "cost" not in daily.today(pid).state.pending.options[0]
    app = _app(pid)
    for label in [o["label"] for o in options]:
        app.radio(key=f"life_choice_{day}").set_value(label).run()
        assert not app.exception and _asks(app, day), label


def _coach_path(app: AppTest) -> list[int]:
    """教練輸入框在畫面樹中的位置（瀏覽器依位置與 key 決定要不要保留輸入中的文字）。"""
    def find(node, path: list[int]) -> list[int] | None:  # noqa: ANN001
        for index, child in getattr(node, "children", {}).items():
            if getattr(child, "key", None) == "plan_chat_input":
                return [*path, index]
            found = find(child, [*path, index])
            if found:
                return found
        return None

    path = find(app.main, [])
    assert path is not None
    return path


def test_coach_panel_survives_auto_advance() -> None:
    """自動前進（含遇到事件的整頁重跑）時，教練面板保持展開，輸入框的 id 與位置都不變，且不在自動前進的 fragment 裡。

    還沒送出的文字存在瀏覽器，AppTest 看不到；元件的 id 與位置不變就是瀏覽器保留文字的條件（另以真的瀏覽器看過）。
    """
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    assert any("scrollTo({top: 0})" in s for s in _scripts(app))             # 開始模擬捲回頂端
    _button(app, "問督導").click().run()
    chat = app.chat_input(key="plan_chat_input")
    before = (chat.proto.id, _coach_path(app))
    start = daily.today(pid).state.day
    saw_pending = False
    for _ in range(30):
        app.session_state["life_last_tick"] = 0.0                              # 讓這一次重跑剛好到前進的時間
        app.run()
        assert not app.exception and app.session_state["plan_coach_open"] is True
        chat = app.chat_input(key="plan_chat_input")
        assert (chat.proto.id, _coach_path(app)) == before
        if daily.today(pid).state.pending is not None:
            saw_pending = True
            break
    assert saw_pending and daily.today(pid).state.day > start
    app.session_state["plan_flash"] = ("warning", "測試提示")                 # 上方多出提示時位置也不變
    app.run()
    assert any("測試提示" in w.value for w in app.warning) and _coach_path(app) == before[1]


def test_trade_button_scrolls_even_when_day_advances(monkeypatch: pytest.MonkeyPatch) -> None:
    """「📈 下單買賣」捲到下單區；按下時剛好到了前進的時間也不會遺失；按過一次後不再重複捲動。年終捲回頂端。"""
    _self_ui(monkeypatch)
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "下一天").click().run()
    _choose_first(app)
    for _ in range(5):
        app.session_state["life_last_tick"] = 0.0
        day = daily.today(pid).state.day
        _button(app, "📈 下單買賣").click().run()
        assert not app.exception and daily.today(pid).state.day == day
        assert [s for s in _scripts(app) if ".st-key-life_adjust" in s and "scrollIntoView" in s]
        assert any(t.label == "下單買賣" for t in app.tabs)
        app.run()
        assert not _scripts(app)
        _button(app, "▶ 自動前進").click().run()
        app.session_state["life_last_tick"] = 0.0
        app.run()
        _choose_first(app)
    from shared.life.days import ChoiceInput

    from shared.life.models import MeetingInput

    while (view := daily.today(pid)).state.day < view.days or view.state.pending is not None:
        if view.state.meeting is not None:
            daily.meet(pid, view.state.day, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
        elif view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[0]["id"]))
        else:
            daily.fast_forward(pid, view.state.day, f"e-{view.state.day}")
    app.run()
    _button(app, "過完這一年，看年終盤點").click().run()
    assert not app.exception and life.finished(pid)
    assert any("scrollTo({top: 0})" in s for s in _scripts(app))


def _meeting_app(persona: str = "plan_xiaochen") -> tuple[AppTest, str]:
    """用服務走到第 1 次季度會議（當天的選擇先完成），再打開畫面。"""
    pid = ready_for_life(persona, f"meeting-{persona}")
    flow.go_to(pid, LIFE_STEP)
    daily.start_daily(pid, None)
    while (state := daily.today(pid).state).meeting is None or state.pending is not None:
        service_step(pid)
    return _app(pid), pid


def test_meeting_page_shows_quarter_facts_and_checks_input() -> None:
    """季度會議頁：本季摘要、客戶的要求與落差；沒選決定、理由太短、金額超過結餘或沒有改時顯示錯誤，會議不會完成。"""
    app, pid = _meeting_app()
    view = daily.today(pid)
    quarter = daily.quarter_view(pid, raw=True)
    text = _page_text(app)
    assert "第 1 次季度會議" in text and "這一季平均儲蓄率" in text and "應有" in text and "維持原計畫" in str(
        app.radio(key="life_meeting_decision_1").options)
    assert all(r["text"] in text for r in quarter["requirements"]) and quarter["requirements"]
    assert all(f["label"] in text for f in quarter["flags"])
    assert app.radio(key="life_meeting_decision_1").value is None          # 不預選任何一個決定
    assert not [t for t in app.text_input if t.key.startswith("life_meeting_") and "prepay" not in t.key]  # 選調整才出現分配
    assert _button(app, "下一天").disabled and _button(app, "⏩ 快轉到下一個事件").disabled

    def submit(message: str) -> None:
        _button(app, "完成會議").click().run()
        assert not app.exception and any(message in e.value for e in app.error), [e.value for e in app.error]
        assert daily.today(pid).state.meeting == 1

    submit("請先選擇")
    app.radio(key="life_meeting_decision_1").set_value("keep").run()
    app.text_area(key="life_meeting_reason_1").set_value("好").run()
    submit("4–200")
    app.text_area(key="life_meeting_reason_1").set_value("高利負債還沒還完，先多還一點").run()
    app.radio(key="life_meeting_decision_1").set_value("adjust").run()
    submit("和目前不同的分配")
    assert app.text_input(key="life_meeting_debt_extra_1").value == "0"     # 有高利負債時可以填額外還款
    app.text_input(key="life_meeting_goal_1").set_value("999,999").run()
    assert any("超過" in c.value for c in app.caption)
    submit("超過目前每月結餘")
    app.text_input(key="life_meeting_goal_1").set_value("abc").run()
    submit("請先修正分配的金額")
    current = view.state.allocation
    app.text_input(key="life_meeting_goal_1").set_value(str(current.goal)).run()
    app.text_input(key="life_meeting_emergency_1").set_value(str(min(
        current.emergency, daily.meeting_limit(pid) - current.goal - current.invest) - 100)).run()
    app.text_input(key="life_meeting_debt_extra_1").set_value("100").run()
    _button(app, "完成會議").click().run()
    state = daily.today(pid).state
    assert not app.exception and state.meeting is None and state.allocation.debt_extra == 100
    assert state.plan_allocation == state.allocation and not _button(app, "下一天").disabled
    _button(app, "📋 目前總結").click().run()
    assert "高利負債還沒還完，先多還一點" in _page_text(app) and "額外還債 100" in _page_text(app)


def test_meeting_stops_timer_and_keeps_typed_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """會議中不開計時器、重跑不前進；打到一半的理由在重跑、問督導與整頁重新執行後都還在。"""
    import streamlit as st

    import shared.entry as entry
    from system2.plan_answer import PlanReply
    from system2.plan_stream import PlanStreamEvent

    asked: list[str] = []
    def stream(pid: str, session_id: str, step: int, trigger: str, message: str, history: list) -> Iterator[PlanStreamEvent]:
        asked.append(message)
        yield PlanStreamEvent(type="done", reply=PlanReply(text="先看預備金。"))

    monkeypatch.setattr(entry, "plan_reply_stream", stream)
    timers: list[float | None] = []
    original = st.fragment

    def fragment(func=None, *, run_every=None):  # noqa: ANN001, ANN202
        if getattr(func, "__name__", "") == "_day_body":
            timers.append(run_every)
        return original(func, run_every=run_every)

    monkeypatch.setattr(st, "fragment", fragment)
    app, pid = _meeting_app()
    day = daily.today(pid).state.day
    assert app.session_state["life_running"] is True
    app.radio(key="life_meeting_decision_1").set_value("adjust").run()
    app.text_area(key="life_meeting_reason_1").set_value("預備金比上次少").run()
    for _ in range(3):
        app.session_state["life_last_tick"] = 0.0
        app.run()
        assert app.text_area(key="life_meeting_reason_1").value == "預備金比上次少"
    app.button(key="life_meeting_ask_1").click().run()        # 右下角的圓形按鈕也叫「問督導」
    assert not app.exception and len(asked) == 1 and "第 1 次季度會議" in asked[0] and "預備金比上次少" not in asked[0]
    _button(app, "⏸ 暫停").click().run()                     # 客戶模式只停時間（第 12.3 節）
    assert app.text_area(key="life_meeting_reason_1").value == "預備金比上次少"
    assert app.radio(key="life_meeting_decision_1").value == "adjust"
    assert daily.today(pid).state.day == day and timers and set(timers) == {None}


def test_choice_comes_before_meeting_on_same_day() -> None:
    """同一天有選擇事件與季度會議：先顯示選擇並說明接著開會，選完才出現會議。"""
    from shared import db

    app, pid = _meeting_app()
    state = daily.today(pid).state
    option = {"id": "stay", "label": "先不處理", "cost": 0}
    pending = {"id": "dentist", "source": "random", "title": "牙齒痛", "text": "要看牙醫嗎？",
               "options": [option, {"id": "free", "label": "其他（自己寫）", "cost": 0}]}
    row = db.list_life_days(pid, state.day, state.day)[0]["state"] | {"pending": pending}
    with closing(db._connect()) as conn, conn:
        conn.execute("UPDATE life_days SET state_json = ? WHERE profile_id = ? AND day = ?",
                     (json.dumps(row, ensure_ascii=False), pid, state.day))
    app.run()
    assert not app.exception and "接著開會" in _page_text(app)
    assert not [r for r in app.radio if r.key == "life_meeting_decision_1"]
    row["pending"] = None
    with closing(db._connect()) as conn, conn:
        conn.execute("UPDATE life_days SET state_json = ? WHERE profile_id = ? AND day = ?",
                     (json.dumps(row, ensure_ascii=False), pid, state.day))
    app.run()
    assert app.radio(key="life_meeting_decision_1")


def _more(app: AppTest):  # noqa: ANN202 — AppTest 的 expander
    """「暫停並調整」裡的「更多」。"""
    return next(e for e in app.expander if e.label.startswith("更多"))


@pytest.mark.parametrize("version", [1, 2])
def test_adjust_has_three_tabs_and_more(monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    """「暫停並調整」剛好 3 個分頁，其他功能都在「更多」；兩種規則版本的功能相同，
    只有版本 2 說明在季度會議之外改分配算是離開計畫。"""
    monkeypatch.setattr(daily, "ENGINE_VERSION", version)
    _self_ui(monkeypatch)                     # 客戶模式沒有「暫停並調整」（第 12.3 節）
    pid = ready_for_life("plan_xiaochen", "three-tabs")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏸ 暫停並調整").click().run()
    _button(app, "下一天").click().run()
    _choose_first(app, -2)
    day = daily.today(pid).state.day
    assert not app.exception and [t.label for t in app.tabs] == ["下單買賣", "調整分配", "存錢與還款"]
    notes = " ".join(c.value for c in app.tabs[1].caption)
    assert ("季度會議之外改分配，算是離開計畫" in notes) == (version == 2)
    more = _more(app)
    assert {f"life_dca_tab_{day}", f"life_meal_lunch_{day}"} <= {s.key for s in more.selectbox}
    assert [r.key for r in more.radio] == [f"life_pay_from_{day}"]
    goal = daily.today(pid).state.allocation.goal
    app.text_input(key=f"life_alloc_goal_{day}").set_value(str(goal + 100)).run()
    _button(app, "儲存分配").click().run()
    debt = daily.today(pid).debt_total
    app.text_input(key=f"life_repay_amount_{day}").set_value("500").run()
    _button(app, "還款").click().run()
    view = daily.today(pid)
    assert not app.exception and view.state.allocation.goal == goal + 100 and view.debt_total == debt - 500


def test_day_page_shows_client_name_and_requirements() -> None:
    """客戶模式的每日頁：錢是客戶的（不寫「你的」），客戶的要求一直看得到；行情收在最下面；自動處理的事是一般的流水帳。"""
    pid = ready_for_life("plan_amei", "day-client")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    captions = [c.value for c in app.caption]
    assert "阿美的帳戶" in captions and "阿美的計畫每月投資" not in _page_text(app)     # 不選定期定額（第 12.2 節）
    line = next(c for c in captions if "阿美的要求" in c)
    assert "每月保留 2,000 元" in line and "第 1 個月底開始檢查" in line
    while not daily.today(pid).state.marks:
        service_step(pid)
    app.run()
    text = _page_text(app)
    assert not app.exception and "你的" not in text.replace("你的選擇", "").replace("你的建議", "")
    assert re.search(r"阿美的要求：.*1 個月中有 [01] 個月符合", text)
    assert [e.label for e in app.expander][-1] == "📊 持股"                     # 客戶模式只有持股表（D-202）
    auto = next(x.text for log in daily.feed(pid) for x in log.lines if x.kind == "event" and "阿美" in x.text
                and not x.text.startswith("【"))
    assert auto in text


def test_client_is_asked_for_advice_without_free_text_or_payment() -> None:
    """客戶模式的重要事件（第 12.1、12.4 節）：「{客戶}問你：…」、選項「你建議{客戶}…」、沒有「其他（自己寫）」、
    不問付款帳戶；按「給{客戶}這個建議」後客戶照做；旁邊是「請督導看看我的建議」。"""
    from ui.life_page import client_advice_message

    pid = ready_for_life("plan_xiaochen", "client-asks")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏩ 快轉到下一個事件").click().run()
    view = daily.today(pid)
    pending, day = view.state.pending, view.state.day
    assert pending is not None
    text = _page_text(app)
    assert f"小陳問你：{pending.title}" in text and "小陳會照你的建議做。" in text
    assert "小陳有事要問你，時間暫停中。" in text
    radio = app.radio(key=f"life_choice_{day}")
    assert radio.label == "你建議小陳…" and "其他（自己寫）" not in radio.options
    for label in radio.options:
        radio.set_value(label).run()
        assert not [r for r in app.radio if r.key == f"life_pay_choice_{day}"]
        assert not [t for t in app.text_input if t.key == f"life_free_text_{day}"]
    labels = [b.label for b in app.button]
    assert "給小陳這個建議" in labels and "請督導看看我的建議" in labels and "確定" not in labels
    assert client_advice_message("第 1 個月第 9 天", "小陳", "牙齒痛", "先去看牙醫") == \
        "第 1 個月第 9 天小陳問我「牙齒痛」，我打算建議：先去看牙醫"
    _button(app, "給小陳這個建議").click().run()
    log = daily.today(pid).log
    assert not app.exception and log.event is not None and log.event.option_label == radio.options[-1]
    assert log.inputs[-1].choice.pay_from is None


def test_client_has_no_trading_adjusting_chart_or_profit() -> None:
    """客戶模式（第 12.2、12.3 節、D-202）：沒有「📈 下單買賣」；「⏸ 暫停」只停時間、不顯示調整區；
    行情區只有持股表（代稱、股數、市值），沒有走勢圖與損益。"""
    pid = ready_for_life("plan_amei", "client-no-trade")
    flow.go_to(pid, LIFE_STEP)
    daily.start_daily(pid)
    while not (v := daily.today(pid)).state.life.holdings or v.state.pending or v.state.meeting:   # 定期定額買進之後才有持股
        service_step(pid)
    app = _app(pid)
    assert not app.exception and "📈 下單買賣" not in [b.label for b in app.button]
    assert "下單買賣" not in _page_text(app) and "阿美遇到重要事件會來問你的建議" in _page_text(app)   # 上方的說明（plan_page）
    _button(app, "⏸ 暫停").click().run()
    assert not app.tabs and not [e for e in app.expander if e.label.startswith("更多")]
    assert "⏸ 已暫停。按「▶ 自動前進」或「下一天」繼續。" in _page_text(app)
    assert _charts(app) == 0
    table = next(d.value for d in app.dataframe if "持股（股）" in d.value.columns)
    assert list(table.columns) == ["標的", "持股（股）", "市值"] and table["標的"].tolist() == ["ETF A"]
    assert "目前報酬" not in _page_text(app) and "報酬率" not in _page_text(app)
    _button(app, "📋 目前總結").click().run()
    assert not app.exception and "目前報酬" not in _page_text(app) and "為止的總結" in _page_text(app)


def test_client_meeting_can_suggest_prepaying_high_interest_debt() -> None:
    """客戶模式的季度會議（第 12.5 節）：有高利負債時可以建議客戶從現金提前還一筆（只列高利負債），客戶照做。"""
    app, pid = _meeting_app()
    view = daily.today(pid)
    assert view.state.life.high_interest_left > 0
    text = _page_text(app)
    assert "建議小陳從現金提前還一筆高利負債（選填）" in text and "提前還款會讓現金變少，請對照小陳的要求。" in text
    box = app.selectbox(key="life_meeting_prepay_debt_1")
    assert box.options == ["卡債"]
    app.text_input(key="life_meeting_prepay_1").set_value("1,000").run()
    app.radio(key="life_meeting_decision_1").set_value("keep").run()
    app.text_area(key="life_meeting_reason_1").set_value("卡債利息高，先建議小陳提前還一點").run()
    _button(app, "完成會議").click().run()
    after = daily.today(pid)
    assert not app.exception and after.state.meeting is None
    assert after.state.meetings[0].prepaid == 1000 and after.cash == view.cash - 1000
    _button(app, "📋 目前總結").click().run()
    assert "提前還「卡債」1,000 元" in _page_text(app)


def test_self_mode_day_page_keeps_you() -> None:
    """「用我自己的數字」：畫面仍然稱呼「你」，沒有客戶的要求。"""
    from tests.life_v2_helpers import self_profile
    from tests.plan_helpers import REASON, finish_data, two_scenarios

    pid = plan_service.create_profile("self", None, "day-self").profile_id
    flow.complete_scope(pid, True)
    plan_service.save_profile(self_profile(pid).model_copy(
        update={"insurance": Insurance(medical=True, accident=False, life=False)}))
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    text = _page_text(app).replace("換一位客戶或重新開始", "")     # 側欄的換人按鈕兩種模式都有，不是在說資料是誰的
    assert "你的計畫 v1" in text and "客戶" not in text
    assert "每一題都可以「自己寫」做法" in text                 # 只在 self 模式說明（K10）
    _button(app, "開始模擬").click().run()
    assert not app.exception and "你的帳戶" in [c.value for c in app.caption]
    assert not any("的要求：" in c.value for c in app.caption)
    _button(app, "⏩ 快轉到下一個事件").click().run()           # self 模式維持「教練」（第 3.11.3 節）
    choice = next(r for r in app.radio if r.key and r.key.startswith("life_choice_"))
    choice.set_value(choice.options[0]).run()
    assert "請教練看看我的選擇" in [b.label for b in app.button]
    _button(app, "📋 目前總結").click().run()
    assert "請教練幫我總結" in [b.label for b in app.button]


def test_year_end_shows_unknown_indicators_and_points(monkeypatch: pytest.MonkeyPatch) -> None:
    """年終盤點不綁定指標：新的面向以分數顯示、有子項時列出得分與說明、有合計時顯示；版本 2 說明行情只是其中一種情況。"""
    from shared.life.review import Indicator
    from ui.life_page import YEAR_NOTE, full_plan_markdown

    pid = ready_for_life("plan_xiaochen", "year-points")
    _finish_year_fast(pid)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    text = _page_text(app)
    assert not app.exception and YEAR_NOTE in text
    assert f"合計：{round(life.year_end(pid).total_points, 1):g}／100 分" in text      # 版本 2 的評分（K6）
    assert any(e.label == "各項分數怎麼來的" for e in app.expander)
    assert "第 1 次（第 3 個月）：維持原計畫" in text and "件小事由系統自動處理" in text
    review = life.year_end(pid)
    rows = [{"label": "戶頭裡至少要留 30,000 元", "points": 5.25, "max": 7, "note": "12 個月中有 9 個月符合"},
            {"label": "第 5 步的理由", "points": None, "max": 13, "note": None}]
    scored = review.model_copy(update={
        "indicators": [Indicator(key="client", label="客戶目標與要求", value=17.5, light="yellow", detail={"items": rows}),
                       Indicator(key="reason", label="理由品質", value=20, light="green")],
        "total_points": 72.5, "max_points": 100})
    monkeypatch.setattr(life, "year_end", lambda _pid: scored)
    app.run()
    text = _page_text(app)
    assert not app.exception and "合計：72.5／100 分" in text and "只看燈號" not in text
    assert "客戶目標與要求" in text and "17.5 分" in text and "20 分" in text
    assert "戶頭裡至少要留 30,000 元：5.2／7 分（12 個月中有 9 個月符合）" in text and "第 5 步的理由：不計分" in text
    assert "客戶目標與要求：17.5 分" in full_plan_markdown(pid) and "合計：72.5／100 分" in full_plan_markdown(pid)


def test_client_year_end_offers_try_yourself_and_self_has_no_client_words() -> None:
    """客戶模式年終頁最下方有「換你自己試試看」，按下後建立 self 檔案並切換；self 的年終頁沒有這個區塊，
    也看不到「客戶」（K12，計畫第 10 節）。"""
    from tests.plan_helpers import self_ready

    pid = ready_for_life("plan_xiaochen", "year-try")
    _finish_year_fast(pid)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    text = _page_text(app)
    assert not app.exception and "換你自己試試看" in text
    assert "你剛替小陳走完一輪。用同樣的六個步驟整理你自己的收支與目標" in text
    labels = [b.label for b in app.button]
    assert labels.index("用我自己的數字開始") > labels.index("重新開始模擬")
    _button(app, "用我自己的數字開始").click().run()
    new = app.query_params["pid"]
    new = new[0] if isinstance(new, list) else new
    assert not app.exception and new != pid
    assert plan_service.require_profile(new).mode == "self" and plan_service.load_profile(pid) is not None

    me = self_ready(["family"])
    _finish_year_fast(me)
    flow.go_to(me, LIFE_STEP)
    own = _app(me)
    text = _page_text(own).replace("換一位客戶或重新開始", "")     # 側欄的換人按鈕另外處理（不是 K12）
    assert not own.exception and "換你自己試試看" not in text and "用我自己的數字開始" not in text
    assert "我的目標與在意的事" in text and "客戶" not in text, [t for t in text.splitlines() if "客戶" in t]


def test_version_one_run_finishes_on_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """規則版本 1 的舊存檔：在畫面上照原規則走完最後幾個月（沒有會議），年終沒有版本 2 的說明，平行人生可以重跑。"""
    import shared.entry as entry
    from system2.plan_answer import PlanReply
    from ui.life_page import YEAR_NOTE

    monkeypatch.setattr(entry, "plan_reply", lambda *a, **k: PlanReply(text="兩條路線差在這個選擇。"))
    pid = ready_for_life("plan_xiaochen", "version-one")
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    with monkeypatch.context() as patch:            # 只有開始時是版本 1；之後確認畫面依存檔的版本顯示
        patch.setattr(daily, "ENGINE_VERSION", 1)
        _button(app, "開始模擬").click().run()
    assert daily.today(pid).engine_version == 1
    while daily.today(pid).state.day < 330:         # 前面用服務帶過，最後一個多月在畫面上操作
        service_step(pid)
    app.run()
    for _ in range(400):
        if life.finished(pid):
            break
        if not _choose_first(app):
            labels = [b.label for b in app.button]
            _button(app, "過完這一年，看年終盤點" if "過完這一年，看年終盤點" in labels else "⏩ 快轉到下一個事件").click().run()
        assert not app.exception
    text = _page_text(app)
    assert life.finished(pid) and "年終資產盤點" in text and YEAR_NOTE not in text and "季度會議" not in text
    assert "流動性" in text and "參考等第" in text and "只看燈號" in text
    _button(app, "重跑這一年").click().run()
    assert not app.exception and "軌跡比較" in _page_text(app)


# ---------------------------------------------------------------- 會議摘要與季度自我檢視（architecture_client.md 第 13.7、13.8 節）


def _self_meeting_app() -> tuple[AppTest, str]:
    """「用自己的數字」走到第 1 次季度自我檢視，再打開畫面。"""
    from tests.plan_helpers import REASON, finish_data, self_xiaochen, two_scenarios

    pid = self_xiaochen()
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    flow.go_to(pid, LIFE_STEP)
    daily.start_daily(pid, None)
    while (state := daily.today(pid).state).meeting is None or state.pending is not None:
        service_step(pid)
    return _app(pid), pid


def test_meeting_page_shows_supervisor_brief_once() -> None:
    """客戶模式：會議頁有標示督導的會議摘要（範本時加註）與查看依據；重新整理不重新產生；完成後在目前總結看得到。"""
    from shared import db

    app, pid = _meeting_app()
    text = _page_text(app)
    stored = db.get_meeting_brief(pid, 1)
    assert stored is not None and stored["source"] == "template"
    assert "🧑‍🏫 督導的會議摘要" in text and "AI 督導依這一季的數字與你的規劃建議書整理" in text
    assert "（AI 暫時無法使用，以下為系統依本季數字整理的摘要）" in text and stored["questions"][0] in text
    assert "查看依據" in [e.label for e in app.expander]
    app.run()
    assert db.list_meeting_briefs(pid) == [stored]
    assert _hold_meeting(app, pid)
    _button(app, "📋 目前總結").click().run()
    assert "第 1 次的會議摘要" in [e.label for e in app.expander]


def test_self_meeting_is_a_quarterly_self_review() -> None:
    """self 模式：「季度自我檢視」的標題、說明、理由欄與按鈕，教練的自我檢視摘要；會議頁看不到「客戶」與「督導」；
    流水帳寫「季度自我檢視」。"""
    app, pid = _self_meeting_app()
    text = _page_text(app)
    assert "🪞 第 1 次季度自我檢視" in text and "🧑‍🏫 教練的自我檢視摘要" in text and "你的規劃書整理" in text
    assert "今天要做季度自我檢視，時間暫停中。完成後才會繼續前進。" in text and "問教練" in text
    assert app.text_area(key="life_meeting_reason_1").placeholder == "根據這一季的哪些數據或你在意的事做這個決定？"
    shown = text.replace("換一位客戶或重新開始", "")       # 規劃頁共用的按鈕，不屬於第 13 節（交給其他里程碑）
    assert "客戶" not in shown and "督導" not in shown and "第 1 次季度會議" not in shown
    app.radio(key="life_meeting_decision_1").set_value("keep").run()
    app.text_area(key="life_meeting_reason_1").set_value("預備金和目標都看過了").run()
    _button(app, "完成自我檢視").click().run()
    assert daily.today(pid).state.meeting is None, [e.value for e in app.error]
    lines = [line.text for row in db_days(pid) for line in row.lines]
    assert "第 1 次季度自我檢視：維持原計畫" in lines


def db_days(pid: str) -> list:
    """每一天的流水帳。"""
    from shared import db
    from shared.life.days import DayLog

    return [DayLog(**row["log"]) for row in db.list_life_days(pid)[1:]]
