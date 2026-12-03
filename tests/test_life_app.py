"""模擬財務人生的畫面（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。

驗收（docs/spec/architecture_life.md 第 0.2 節 L2）：三個角色都能在畫面上走完 12 個月並看到年終盤點；
第 1–12 個月的畫面不出現真實代號、名稱與年份。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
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


@pytest.mark.parametrize("persona", ["plan_xiaochen", "plan_amei", "plan_zhiming"])
def test_persona_plays_twelve_months_on_screen(persona: str) -> None:
    """開始模擬 → 12 次月結（決策卡選第一個選項）→ 年終盤點與揭曉；每個月的畫面都沒有盲測詞。"""
    pid = ready_for_life(persona)
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert not app.exception
    assert any("模擬財務人生" in h.value for h in app.header)
    _button(app, "開始模擬").click().run()
    assert not app.exception
    terms, _ = life.load_market().blind_terms()
    for month in range(1, 13):
        text = _page_text(app)
        assert f"第 {month} / 12 個月" in text, month
        leaked = [t for t in terms if t in text]
        assert not leaked, (month, leaked)
        card_radio = [r for r in app.radio if r.key == f"life_card_{month}"]
        if card_radio:
            card_radio[0].set_value(card_radio[0].options[0]).run()
        _button(app, "月結，進入下一個月").click().run()
        assert not app.exception, month
    assert life.finished(pid)
    assert any("年終資產盤點" in s.value for s in app.subheader)
    text = _page_text(app)
    assert "參考等第" in text and "2022 年 1 月至 12 月" in text
    assert "AI 評等" in text and "行為建議" in text
    assert "投資行為紀錄" in text and "不亮燈" in text and "投資行為" not in [m.label[2:] for m in app.metric]
    from ui.life_page import full_plan_markdown

    assert "投資行為紀錄" in full_plan_markdown(pid)


def test_start_page_requires_chosen_plan_and_shows_dca_choice() -> None:
    """開始頁顯示計畫 v1 與定期定額的選擇；開始後進入第 1 個月。"""
    pid = ready_for_life()
    flow.go_to(pid, LIFE_STEP)
    app = _app(pid)
    assert any("計畫 v1" in m.value for m in app.markdown)
    assert any("預備金目標**：3 個月" in m.value for m in app.markdown)
    assert app.selectbox(key="life_dca").options[0].startswith("不設定")
    _button(app, "開始模擬").click().run()
    assert life.started(pid)
    assert any("第 1 / 12 個月" in m.value for m in app.metric)
