"""模擬財務人生的畫面（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。

驗收（docs/spec/architecture_daily.md 第 13 節 Y2）：在畫面上走完 365 天（快轉＋選擇）並看到年終盤點；
進行中的畫面不出現真實代號、名稱與年份；選擇事件可以自己寫；暫停時可以調整資產。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan import flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from tests.fakes import use_temp_config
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
    yield
    load_config.cache_clear()


def _template_review(pid: str, rerun: bool = False) -> dict:
    """假的年終 AI 評等：直接用模板（不呼叫 LLM），並保存。"""
    from shared.life import review
    from system2.agents import life_reviewer

    data = life_reviewer.template(review.review_input(life.year_end(pid))).model_dump() | {"runs": 1}
    life.save_ai_review(pid, data)
    return data


def _app(pid: str) -> AppTest:
    """打開理財規劃練習室的第 7 步。"""
    app = AppTest.from_file(APP, default_timeout=TIMEOUT_S)
    app.query_params["pid"] = pid
    app.session_state["mode"] = "理財規劃練習"
    return app.run()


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


def _choose_first(app: AppTest) -> bool:
    """有選擇事件時選第一個選項並確定；回傳是否有選擇。"""
    radios = [r for r in app.radio if r.key and r.key.startswith("life_choice_")]
    if not radios:
        return False
    radios[0].set_value(radios[0].options[0]).run()
    _button(app, "確定").click().run()
    return True


def test_persona_plays_year_on_screen() -> None:
    """開始 → 反覆「快轉到下一個事件」並選第一個選項 → 過完 365 天 → 年終盤點與這一年；進行中沒有盲測詞。"""
    pid = ready_for_life("plan_xiaochen")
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
            leaked = [t for t in terms if t in text]
            assert not leaked, (step, leaked)
        if not _choose_first(app):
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
    assert "投資行為紀錄" in text and "不亮燈" in text and "投資行為" not in [m.label[2:] for m in app.metric]
    assert len(life.history(pid)) == 12
    from ui.life_page import full_plan_markdown

    assert "投資行為紀錄" in full_plan_markdown(pid)


def test_start_page_shows_person_budget_and_dca() -> None:
    """開始頁：角色細節、生活支出怎麼變成每天的花費、計畫 v1、預備金目標、定期定額；開始後是第 0 天。"""
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    text = _page_text(app)
    assert "365 天" in text and "行政助理" in text and "新北市" in text and "每月 5 日發薪" in text
    assert "固定帳單 13,000 元" in text and "計畫 v1" in text and "預備金目標**：3 個月" in text
    assert app.selectbox(key="life_dca").options[0].startswith("不設定")
    _button(app, "開始模擬").click().run()
    assert daily.is_daily(pid) and not app.exception
    assert {"⏸ 暫停並調整", "下一天", "⏩ 快轉到下一個事件"} <= {b.label for b in app.button}
    _button(app, "下一天").click().run()
    assert daily.today(pid).state.day == 1 and "第 1 個月第 1 天" in _page_text(app)


def test_free_text_choice_and_pause_adjust() -> None:
    """選擇事件選「其他（自己寫）」；暫停後在「存錢與領錢」多存一筆錢。"""
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    _button(app, "開始模擬").click().run()
    _button(app, "⏩ 快轉到下一個事件").click().run()
    radio = next(r for r in app.radio if r.key and r.key.startswith("life_choice_"))
    radio.set_value("其他（自己寫）").run()
    day = int(radio.key.rsplit("_", 1)[1])
    app.text_input(key=f"life_free_text_{day}").input("找朋友一起分攤").run()
    app.number_input(key=f"life_free_amount_{day}").set_value(150).run()
    _button(app, "確定").click().run()
    assert not app.exception
    log = daily.today(pid).log
    assert log.event.option_id == "free" and log.event.free_text == "找朋友一起分攤" and log.event.cash == -150
    _button(app, "⏸ 暫停並調整").click().run()
    assert any(t.label == "存錢與領錢" for t in app.tabs)
    app.number_input(key=f"life_save_amount_{day}").set_value(1000).run()
    save_buttons = [b for b in app.button if b.key == f"life_save_go_{day}"]
    goal = daily.today(pid).goal
    save_buttons[0].click().run()
    assert not app.exception and daily.today(pid).goal == goal + 1000
    assert "▶ 自動前進" in [b.label for b in app.button]


def test_legacy_monthly_run_asks_to_restart() -> None:
    """舊版每月模擬進行到一半：提示重新開始（D-76）。"""
    pid = ready_for_life()
    life.start(pid)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert any("舊版「每月」模擬" in i.value for i in app.info)
    _button(app, "重新開始（每日版）").click().run()
    assert not life.started(pid)
