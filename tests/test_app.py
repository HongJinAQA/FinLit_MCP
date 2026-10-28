"""app.py 的畫面測試：用 Streamlit 內建的 AppTest 執行，answer() 換成假的，不連線。"""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import system1.answer as answer_module
from shared.schemas import AnswerResult, Turn

APP = str(Path(__file__).resolve().parent.parent / "app.py")
APP_TIMEOUT_S = 30


def _result(market_codes: list[str], market_text: str, market_error: str | None) -> AnswerResult:
    """建立一個成功的假回答，只有市場資料欄位不同。"""
    return AnswerResult(
        text="教育用途的回答。", retrieved=[], model="m", prompt_version="s1-v1",
        input_tokens=1, output_tokens=1, latency_ms=1200, turn_id=1, error=None,
        market_codes=market_codes, market_text=market_text, market_error=market_error,
    )


def _ask(monkeypatch: pytest.MonkeyPatch, result: AnswerResult) -> AppTest:
    """讓 answer() 固定回傳 result，送出一題後回傳執行完的 AppTest。"""

    def fake_answer(user_id: str, message: str, history: list[Turn], session_id: str) -> AnswerResult:
        """假的 answer()。"""
        return result

    monkeypatch.setattr(answer_module, "answer", fake_answer)
    # 第一次執行要載入 chromadb 等套件，預設 3 秒逾時在冷啟動時可能不夠
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    app.chat_input[0].set_value("問題").run()
    return app


def _market_expander(app: AppTest):
    """找出「使用的市場資料」區塊。"""
    return next(expander for expander in app.expander if expander.label == "使用的市場資料")


def test_market_expander_lists_codes_and_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """有市場資料時列出代號與實際放進提示詞的文字。"""
    text = "0050 元大台灣50：日期 1151022、收盤價 106.90"
    app = _ask(monkeypatch, _result(["0050"], text, None))

    expander = _market_expander(app)
    assert expander.markdown[0].value == "代號：0050"
    assert expander.code[0].value == text


def test_market_expander_shows_none_and_hides_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """沒有市場資料時顯示（無）；即使抓取失敗，畫面上也看不到 market_error。"""
    app = _ask(monkeypatch, _result([], "", "SIMULATED"))

    expander = _market_expander(app)
    assert expander.markdown[0].value == "（無）"
    shown = [element.value for element in app.markdown] + [element.value for element in app.caption]
    assert not any("SIMULATED" in str(value) for value in shown)
