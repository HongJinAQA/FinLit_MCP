"""app.py 的畫面測試：用 Streamlit 內建的 AppTest 執行，不連線。

知識問答頁把 answer() 換成假的；投資練習頁用暫存資料庫與 tests/fixtures/history_demo 的模擬行情。
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import shared.sim.engine as engine
import system1.answer as answer_module
import system1.coach as coach_module
from shared import db
from shared.config import load_config
from shared.schemas import AnswerResult, CoachResult, Turn
from shared.sim.exercises import start_month_options
from shared.sim.history import read_history_csv
from shared.sim.models import Order
from shared.sim.strategies import compare_strategies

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

    def fake_answer(user_id: str, message: str, history: list[Turn], session_id: str,
                    test_case_id: str | None = None, run_no: int | None = None) -> AnswerResult:
        """假的 answer()（entry 以 System 1 的完整參數呼叫）。"""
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


# ---------- 投資練習頁 ----------

DEMO_DIR = Path(__file__).resolve().parent / "fixtures" / "history_demo"
REAL_WORDS = ("ETF_A", "STK_A", "台股大盤型 ETF 模擬", "上市個股模擬")
YEAR = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")   # 獨立的年份，不含 102020 這類金額


COACH_CALLS: list[tuple[str, str, int]] = []


def _fake_coach(user_id, session_id, account_id, trigger, message, history, pending_orders=None,
                eval_target=None, test_case_id=None, run_no=None, system=None) -> CoachResult:
    """假的教練：記下觸發方式，回傳固定文字，不呼叫 LLM。"""
    COACH_CALLS.append((trigger, message, len(pending_orders or [])))
    return CoachResult(text=f"教練回覆（{trigger}）", model="fake", prompt_version="fake", latency_ms=1,
                       input_tokens=None, output_tokens=None, turn_id=None, error=None)


@pytest.fixture
def practice_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """填入假金鑰、把資料庫換成暫存檔；起始月份固定為練習的第一個選項，讓結果可重現。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(tmp_path / "test.db")})})
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    monkeypatch.setattr(
        engine, "choose_start_month",
        lambda exercise, start_month=None: start_month or start_month_options(exercise)[0],
    )
    monkeypatch.setattr(coach_module, "coach_reply", _fake_coach)
    COACH_CALLS.clear()
    yield
    load_config.cache_clear()


def _practice(exercise_id: str) -> AppTest:
    """開啟投資練習頁並選好練習。"""
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    app.sidebar.radio(key="mode").set_value("投資練習").run()
    app.selectbox(key="sim_exercise").set_value(exercise_id).run()
    return app


def _texts(app: AppTest) -> list[str]:
    """收集主畫面所有文字（markdown、caption、提示框、標題、表格、指標）。"""
    groups = (app.markdown, app.caption, app.info, app.warning, app.error, app.success, app.subheader, app.title)
    texts = [str(element.value) for group in groups for element in group]
    texts += [frame.value.to_csv() for frame in app.dataframe]
    texts += [f"{metric.label} {metric.value}" for metric in app.metric]
    return texts


def _assert_panel_matches_engine(app: AppTest, account_id: int) -> None:
    """帳戶面板的回合、指標與持股表都和引擎 live_snapshot 一致。"""
    snapshot = engine.live_snapshot(account_id)
    assert {metric.label: metric.value for metric in app.metric} == {
        "現金": f"{snapshot.cash:,} 元",
        "市值": f"{snapshot.value:,} 元",
        "累積報酬率": f"{snapshot.cum_return:.2%}",
        "最大跌幅": f"{snapshot.max_drawdown:.2%}",
    }
    assert app.subheader[0].value == f"第 {snapshot.round_no} 個月（共 12 個月）"
    table = app.dataframe[0].value
    assert list(table["股數"])[:-1] == [f"{h.shares:,}" for h in snapshot.holdings]
    assert list(table["市值"]) == [f"{h.value:,}" for h in snapshot.holdings] + [f"{snapshot.cash:,}"]


def test_mode_switch_keeps_qa_default(practice_db: None) -> None:
    """預設為知識問答（有聊天框）；切到投資練習後顯示固定提示，沒有知識問答的聊天框。

    使用暫存資料庫，避免本機資料庫已有練習帳戶時出現教練聊天框。
    """
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    assert len(app.chat_input) == 1
    app.sidebar.radio(key="mode").set_value("投資練習").run()
    assert app.warning[0].value == "模擬練習，使用虛擬資金與歷史資料，不構成投資建議。"
    assert len(app.chat_input) == 0


def test_missing_history_shows_import_command(practice_db: None) -> None:
    """沒有匯入歷史行情時，顯示匯入指令而不是例外，也不能開始練習。"""
    app = _practice("ex02")
    assert not app.exception
    assert "import_history.py --dir tests\\fixtures\\history_demo" in app.error[0].value
    assert not [button for button in app.button if button.key == "sim_start_btn"]


def test_walk_ex02_through_ui(practice_db: None) -> None:
    """完整走完 ex02：試算、確認下單、前進回合、事件卡片、帳戶數字與引擎一致、揭曉與重新開始。"""
    db.replace_history(*read_history_csv(DEMO_DIR))
    app = _practice("ex02")
    app.button(key="sim_start_btn").click().run()
    account_id = db.find_sim_account("demo-ya", "ex02", "S1")
    assert account_id is not None
    start = engine.get_account(account_id)
    assert start.start_month == "2022-01"
    assert start.cash == 100_000 + 5_000   # 第 1 個月的定期投入在回合開始時入帳
    _assert_panel_matches_engine(app, account_id)

    # 試算：顯示引擎的 TradePreview，不改變帳戶，並觸發教練（目前為預留訊息）
    app.selectbox(key="sim_code_ex02").set_value("ETF_A")
    app.radio(key="sim_side_ex02").set_value("buy")
    app.number_input(key="sim_shares_ex02").set_value(1000)
    app.button(key="sim_preview_btn").click().run()
    expected = engine.preview_trade(account_id, [Order(code="ETF_A", side="buy", shares=1000)])
    assert expected.ok
    summary = f"手續費合計 {expected.fee_total:,} 元｜證交稅合計 0 元｜下單後現金 {expected.cash_after:,} 元"
    assert summary in _texts(app)
    assert engine.get_account(account_id).cash == start.cash
    assert COACH_CALLS[-1] == ("pre_trade", "", 1)
    assert "教練回覆（pre_trade）" in _texts(app)

    # 確認下單才成交
    app.button(key="sim_execute_btn").click().run()
    assert engine.get_account(account_id).cash == expected.cash_after
    assert any(s.value.startswith("已成交：買進 ETF A 1,000 股") for s in app.success)
    _assert_panel_matches_engine(app, account_id)

    # 現金不足時拒絕並顯示原因，帳戶不變
    app.number_input(key="sim_shares_ex02").set_value(100_000)
    app.button(key="sim_execute_btn").click().run()
    assert any("現金不足" in e.value for e in app.error)
    assert engine.get_account(account_id).cash == expected.cash_after

    # 前進回合；第 9 個月有市場新聞、第 11 個月有可疑訊息
    cards: dict[int, list[str]] = {}
    for round_no in range(2, 13):
        app.button(key="sim_next_btn").click().run()
        assert not app.exception
        _assert_panel_matches_engine(app, account_id)
        cards[round_no] = [i.value for i in app.info] + [w.value for w in app.warning]
    assert any(text.startswith("**市場新聞**｜財經新聞") for text in cards[9])
    assert any(text.startswith("**可疑訊息**｜LINE 投資群組") and "保證月報酬 10%" in text for text in cards[11])
    assert not any(text.startswith("**") for text in cards[10])
    assert COACH_CALLS[-1] == ("round_review", "", 0)

    # 教練聊天框以 trigger chat 呼叫
    app.chat_input(key="coach_input").set_value("我現在賺還是賠？").run()
    assert COACH_CALLS[-1] == ("chat", "我現在賺還是賠？", 0)
    assert "教練回覆（chat）" in _texts(app)

    # 最後一個月結束 → 揭曉
    app.button(key="sim_next_btn").click().run()
    assert engine.get_account(account_id).status == "finished"
    assert len(engine.get_snapshots(account_id)) == 12
    _assert_panel_matches_engine(app, account_id)
    assert "實際期間：2022-01 至 2022-12" in _texts(app)
    reveal = app.dataframe[1].value
    assert list(reveal["代稱"]) == ["ETF A", "股票 B"]
    assert list(reveal["代號"]) == ["ETF_A", "STK_A"]

    # 重新開始會建立新帳戶
    app.button(key="sim_restart_btn").click().run()
    assert db.find_sim_account("demo-ya", "ex02", "S1") == account_id + 1
    assert app.subheader[0].value == "第 1 個月（共 12 個月）"


def test_blind_screen_hides_real_codes_and_months(practice_db: None) -> None:
    """揭曉前的畫面（含試算、成交訊息、事件卡片）不出現真實代號、真實名稱或年份。"""
    db.replace_history(*read_history_csv(DEMO_DIR))
    app = _practice("ex02")
    app.button(key="sim_start_btn").click().run()
    app.selectbox(key="sim_code_ex02").set_value("STK_A")
    app.number_input(key="sim_shares_ex02").set_value(10)
    app.button(key="sim_preview_btn").click().run()
    screens = ["\n".join(_texts(app))]
    app.button(key="sim_execute_btn").click().run()
    screens.append("\n".join(_texts(app)))
    app.number_input(key="sim_shares_ex02").set_value(100_000)
    app.button(key="sim_preview_btn").click().run()   # 不可執行的試算，原因中的代號也要轉成代稱
    screens.append("\n".join(_texts(app)))
    for _ in range(10):
        app.button(key="sim_next_btn").click().run()
        screens.append("\n".join(_texts(app)))
    for screen in screens:
        for word in REAL_WORDS:
            assert word not in screen, word
        assert not YEAR.search(screen)


def test_ex01_reveal_shows_strategy_comparison(practice_db: None) -> None:
    """ex01 結束後的揭曉區塊顯示單筆與定期定額的比較，數字與 compare_strategies 一致。"""
    db.replace_history(*read_history_csv(DEMO_DIR))
    app = _practice("ex01")
    app.button(key="sim_start_btn").click().run()
    for _ in range(12):
        app.button(key="sim_next_btn").click().run()
    assert not app.exception
    assert "實際期間：2020-01 至 2020-12" in _texts(app)
    comparison = compare_strategies("ETF_A", "2020-01", 12, 60_000)
    table = app.dataframe[2].value
    assert list(table["策略"]) == ["單筆投入", "定期定額"]
    assert list(table["期末市值"]) == [f"{comparison.lump_sum.final_value:,}", f"{comparison.dca.final_value:,}"]


# ---------- 查證模式與開發用 S1／S2 切換 ----------

import shared.entry as entry_module  # noqa: E402
from shared.schemas import Citation, ClaimVerdict, VerifyResult  # noqa: E402

VERIFY_POST = "老師保證每月獲利 10%，賣出 ETF 證交稅 0.1%。"
CITATION = Citation(no=1, ref=1, kind="kb", title="D-02 證券交易稅", chunk_id="D-02#1",
                    source_url="https://example.org/d-02", version_date="2026-01-01", data_date=None)


@pytest.fixture
def ui_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict]]:
    """填入假金鑰並開啟開發用切換（預設系統 S1）；回傳記錄 entry 呼叫的清單。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg.ui.dev_switch = True
    cfg.system = "S1"
    calls: list[dict] = []

    def fake_verify(user_id, post, session_id, test_case_id=None, run_no=None, system=None) -> VerifyResult:
        """假的 entry.verify_post：S2 回傳兩句標註、引用與提示，S1 只有文字。"""
        calls.append({"fn": "verify", "post": post, "system": system})
        claims = []
        if system == "S2":
            for no, (span, label) in enumerate([("保證每月獲利 10%", "red"), ("賣出 ETF 證交稅 0.1%", "green")], 1):
                start = post.index(span)
                claims.append(ClaimVerdict(id=no, span=span, start=start, end=start + len(span), claim=f"說法{no}",
                                           label=label, reasons=[f"理由{no}"], evidence_refs=[1],
                                           calc={"tool": "x"} if no == 1 else None))
        return VerifyResult(text=f"{system} 的說明", claims=claims, tip="先問是年化還是月報酬" if claims else "",
                            citations=[CITATION] if claims else [], model="m", prompt_version="p",
                            latency_ms=1500, input_tokens=1, output_tokens=1, turn_id=1, error=None)

    def fake_answer(user_id, message, history, session_id, test_case_id=None, run_no=None,
                    system=None) -> AnswerResult:
        """假的 entry.answer：S2 回傳一筆引用。"""
        calls.append({"fn": "answer", "system": system})
        result = _result([], "", None)
        if system == "S2":
            result = result.model_copy(update={"system": "S2", "citations": [CITATION]})
        return result

    monkeypatch.setattr(entry_module, "verify_post", fake_verify)
    monkeypatch.setattr(entry_module, "answer", fake_answer)
    yield calls
    load_config.cache_clear()


def _verify(system: str | None, post: str = VERIFY_POST) -> AppTest:
    """切到查證模式（可先切換系統），貼上貼文並按「查證」。"""
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    app.sidebar.radio(key="mode").set_value("查證").run()
    if system is not None:
        app.radio(key="system_choice").set_value(system).run()
    app.text_area(key="verify_post").set_value(post)
    app.button(key="verify_btn").click().run()
    return app


def test_verify_mode_s2_colors_claims_and_shows_details(ui_env: list[dict]) -> None:
    """S2：原文中每個說法依標註上底色；每句可展開理由、依據與計算；顯示說明、引用與提示。"""
    app = _verify("S2")

    assert not app.exception
    assert ui_env == [{"fn": "verify", "post": VERIFY_POST, "system": "S2"}]
    markdown = [m.value for m in app.markdown]
    highlighted = next(v for v in markdown if ":red-background[" in v)
    assert ":red-background[保證每月獲利 10%]" in highlighted
    assert ":green-background[賣出 ETF 證交稅 0.1%]" in highlighted
    labels = [e.label for e in app.expander]
    assert "紅：有詐騙特徵或與資料不符｜保證每月獲利 10%" in labels
    assert "綠：有依據｜賣出 ETF 證交稅 0.1%" in labels
    claim = next(e for e in app.expander if e.label.endswith("保證每月獲利 10%"))
    texts = "\n".join(m.value for m in claim.markdown)
    assert "理由1" in texts
    assert "D-02 證券交易稅（版本日期 2026-01-01） https://example.org/d-02" in texts
    assert len(claim.json) == 1
    assert "S2 的說明" in markdown
    assert any("**引用**" in v and "D-02 證券交易稅" in v for v in markdown)
    assert [i.value for i in app.info] == ["先問是年化還是月報酬"]


def test_verify_mode_s1_shows_text_only(ui_env: list[dict]) -> None:
    """S1（預設）：只顯示整體說明，沒有逐句標註、引用或提示。"""
    app = _verify(None)

    assert ui_env[0]["system"] == "S1"
    assert "S1 的說明" in [m.value for m in app.markdown]
    assert "逐句標註" not in [s.value for s in app.subheader]
    assert [e.label for e in app.expander] == ["開發用"]   # 只有側欄的開發用切換
    assert not app.info


def test_verify_empty_post_does_not_call(ui_env: list[dict]) -> None:
    """沒有貼上內容時提示，不呼叫查證。"""
    app = _verify("S2", post="  ")

    assert ui_env == []
    assert app.warning[0].value == "請先貼上要查證的內容。"


def test_qa_s2_lists_citations_after_switch(ui_env: list[dict]) -> None:
    """開發用切換到 S2 後，知識問答以 system="S2" 呼叫 entry.answer，回答下方列出引用的標題、版本日期與網址。"""
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    assert app.radio(key="system_choice").value == "S1"
    app.radio(key="system_choice").set_value("S2").run()
    app.chat_input[0].set_value("ETF 證交稅？").run()

    assert ui_env == [{"fn": "answer", "system": "S2"}]
    assert any("[1] D-02 證券交易稅（版本日期 2026-01-01） https://example.org/d-02" in m.value
               for m in app.markdown)
    assert "System 2 · 教育用途，不提供個人化投資建議" in [c.value for c in app.caption]


def test_qa_s1_has_no_citation_block(ui_env: list[dict]) -> None:
    """S1 的回答沒有引用，不顯示引用區塊。"""
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()
    app.chat_input[0].set_value("問題").run()

    assert ui_env == [{"fn": "answer", "system": "S1"}]
    assert not any("**引用**" in m.value for m in app.markdown)


def test_dev_switch_hidden_when_flag_off(ui_env: list[dict]) -> None:
    """ui.dev_switch 為 false 時不顯示「開發用」；系統依 config 的 system。"""
    cfg = load_config()
    cfg.ui.dev_switch = False
    cfg.system = "S2"
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S).run()

    assert not [r for r in app.radio if r.key == "system_choice"]
    assert "開發用" not in [e.label for e in app.sidebar.expander]
    app.chat_input[0].set_value("問題").run()
    assert ui_env == [{"fn": "answer", "system": "S2"}]
