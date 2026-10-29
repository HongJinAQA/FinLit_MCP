"""system1/coach.py 的測試：用暫存資料庫、假行情與假的 llm_client，不連線 Cloudflare。

重點：S1 的提示詞只有原始資料（帳戶狀態、價格表），不含任何引擎指標或試算結果；
S1+ 另外有帳戶指標、成交紀錄與（pre_trade）下單試算；盲測時兩者都不出現真實代號、名稱或年月。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import shared.sim.engine as engine
import system1.coach as coach
from shared import db
from shared.config import load_config
from shared.llm_client import LLMError, QuotaExceededError
from shared.schemas import LLMResult, Turn
from shared.sim.exercises import ExerciseError, validate_exercise
from shared.sim.history import MarketData, read_history_csv
from shared.sim.models import Event, Exercise, Order, Snapshot, TradeRecord
from tests.sim_helpers import FIXTURE_DIR, PARAMS, fixture_exercise, fixture_market

EVENT_TEXT = "老師帶你操作，保證月賺 10%，加 LINE 立即入群"
EVENTS = [Event(round=3, type="fraud_message", sender="陌生 LINE 群組", text=EVENT_TEXT)]
EXERCISE = fixture_exercise(
    title="測試練習：分散與配息",
    learning_goals=["認識分散投資", "看懂除息"],
    intro="你有 10 萬元虛擬資金，請練習配置。",
    events=EVENTS,
)
# 案例 E：盲測練習
BLIND = fixture_exercise(
    title="盲測練習",
    learning_goals=["認識分散投資"],
    intro="你有 10 萬元虛擬資金。",
    events=EVENTS,
    blind=True,
    aliases={"ETF1": "ETF A", "STK1": "股票 B", "BOND1": "債券 C"},
    start_month=None,
    start_month_options=["2024-01"],
)
PENDING = [Order(code="BOND1", side="buy", shares=100)]
TRIGGERS = ("chat", "pre_trade", "round_review")
PLUS_HEADINGS = ("帳戶指標", "成交紀錄", "下單試算")


def _setup_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exercise: Exercise = EXERCISE) -> None:
    """把資料庫換成暫存檔、匯入假行情，並讓引擎與教練讀到指定的測試練習。"""
    load_config.cache_clear()
    cfg = load_config()
    cfg = cfg.model_copy(
        update={"paths": cfg.paths.model_copy(update={"db": str(tmp_path / "test.db")})}
    )
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    db.replace_history(*read_history_csv(FIXTURE_DIR))
    monkeypatch.setattr(engine, "load_exercise", lambda exercise_id: exercise)
    monkeypatch.setattr(coach, "load_exercise", lambda exercise_id: exercise)


@pytest.fixture
def fake_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    yield
    load_config.cache_clear()


@pytest.fixture
def coach_db(fake_keys: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """建立暫存資料庫與一般（非盲測）測試練習。"""
    _setup_db(monkeypatch, tmp_path)


@pytest.fixture
def blind_db(fake_keys: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """建立暫存資料庫與盲測練習（案例 E）。"""
    _setup_db(monkeypatch, tmp_path, BLIND)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[list[dict]]:
    """把教練的 chat 換成假的，回傳收集到的訊息清單。"""
    calls: list[list[dict]] = []

    def fake_chat(messages: list[dict]) -> LLMResult:
        """記錄訊息並回傳固定內容。"""
        calls.append(messages)
        return LLMResult(
            text="教練回覆", model="@cf/qwen/qwen3-30b-a3b-fp8", input_tokens=300, output_tokens=40,
            latency_ms=5,
        )

    monkeypatch.setattr(coach, "chat", fake_chat)
    return calls


def _case_a_round3() -> int:
    """依案例 A 下單並前進兩個回合，停在回合 3（ETF1 除息）；回傳帳戶 id。"""
    account = engine.create_account("demo-ya", "fx01")
    assert account.id is not None
    assert engine.execute_trades(
        account.id, [Order(code="ETF1", side="buy", shares=500), Order(code="STK1", side="buy", shares=400)]
    ).ok
    engine.advance_round(account.id)
    assert engine.execute_trades(account.id, [Order(code="STK1", side="sell", shares=400)]).ok
    engine.advance_round(account.id)
    return account.id


def _system(messages: list[dict]) -> str:
    """取出唯一的 system 訊息內容，並確認只有一個 system 訊息。"""
    assert [m["role"] for m in messages].count("system") == 1
    assert messages[0]["role"] == "system"
    return messages[0]["content"]


def _int_forms(value: int) -> list[str]:
    """整數可能出現在文字中的寫法。"""
    return [str(value), f"{value:,}", str(abs(value)), f"{abs(value):,}"]


def _ratio_forms(value: float) -> list[str]:
    """比例可能出現在文字中的寫法（百分比與小數）；太接近 0 的值容易和其他數字撞在一起，略過。"""
    if abs(value) < 0.01:
        return []
    pct = abs(value) * 100
    return [f"{pct:.2f}%", f"{pct:.1f}%", f"{pct:.2f}", f"{pct:.3f}", f"{abs(value):.4f}"]


def _metric_strings(snapshots: list[Snapshot]) -> list[str]:
    """Snapshot 的指標數字（市值、損益、單位淨值、報酬、跌幅、權重、平均成本）可能的文字寫法。"""
    forms: list[str] = []
    for s in snapshots:
        forms += _int_forms(s.value) + _int_forms(s.pnl) + [f"{s.nav:.4f}"]
        forms += _ratio_forms(s.cum_return) + _ratio_forms(s.max_drawdown) + _ratio_forms(s.recovery_gain)
        for weight in s.weights.values():
            forms += _ratio_forms(weight)
        for h in s.holdings:
            forms += _int_forms(h.value)
            if h.avg_cost is not None:
                forms += [f"{h.avg_cost:.3f}", f"{h.avg_cost:.2f}"]
    return forms


METRIC_WORDS = ["累積報酬率", "報酬率", "最大跌幅", "跌幅", "權重", "市值", "平均成本", "損益", "淨值", "波動"]


# ---------- S1 的提示詞內容 ----------


def test_prompt_has_exercise_account_and_price_table(coach_db: None, sent: list[list[dict]]) -> None:
    """提示詞依序包含 coach_v1.md、練習說明、帳戶狀態與價格表；價格表只到目前月份。"""
    account_id = _case_a_round3()

    result = coach.coach_reply("demo-ya", "s1", account_id, "chat", "我現在賺錢了嗎？", [], system="S1")

    assert result.error is None
    prompt = _system(sent[0])
    template = (Path(__file__).parents[1] / "system1/prompts/coach_v1.md").read_text(encoding="utf-8")
    assert prompt.startswith(template.strip())
    assert "測試練習：分散與配息" in prompt
    assert "- 認識分散投資\n- 看懂除息" in prompt
    assert "你有 10 萬元虛擬資金，請練習配置。" in prompt
    # 帳戶狀態：回合 3、現金含除息 1,000 元；STK1 已全部賣出，不列在持股
    assert "目前回合：第 3 回合（共 4 回合），第 3 個月，練習進行中" in prompt
    assert "現金：54,795 元" in prompt
    assert "- ETF1 測試ETF：500 股，累計買進金額 50,000 元" in prompt
    assert "STK1 測試股票：400 股" not in prompt
    # 價格表：允許標的（不含 CASH、不含不在清單的 IDX1）從第 1 到第 3 個月，不出現真實年月
    assert "ETF1 測試ETF：第 1 個月 100、第 2 個月 90、第 3 個月 110\n" in prompt
    assert "STK1 測試股票：第 1 個月 50、第 2 個月 60、第 3 個月 45\n" in prompt
    assert "BOND1 測試債券ETF：第 1 個月 95、第 2 個月 95、第 3 個月 95\n" in prompt
    assert "除息紀錄：\n- 第 3 個月 ETF1 測試ETF：每股現金股利 2 元" in prompt
    assert "分割紀錄：\n（無）" in prompt
    assert "第 4 個月" not in prompt
    assert "2024-" not in prompt
    assert "IDX1" not in prompt
    assert "現金：第 1 個月" not in prompt
    # 本回合事件
    assert EVENT_TEXT in prompt
    order = [prompt.index(key) for key in ("## 原則", "## 練習說明", "## 帳戶狀態", "## 價格表", "## 本回合事件")]
    assert order == sorted(order)
    assert sent[0][-1] == {"role": "user", "content": "我現在賺錢了嗎？"}


def test_s1_prompt_excludes_engine_metrics_and_preview(coach_db: None, sent: list[list[dict]]) -> None:
    """S1 的提示詞不含任何 Snapshot 指標與試算結果的字樣或數值，也沒有 S1+ 的三個區塊。"""
    account_id = _case_a_round3()
    snapshots = [*engine.get_snapshots(account_id), engine.live_snapshot(account_id)]
    preview = engine.preview_trade(account_id, PENDING)
    assert preview.ok

    for trigger in TRIGGERS:
        coach.coach_reply("demo-ya", "s1", account_id, trigger, "", [], pending_orders=PENDING, system="S1")

    forms = _metric_strings(snapshots)
    forms += _int_forms(preview.cash_after) + _int_forms(preview.lines[0].amount + preview.lines[0].fee)
    forms += [f for w in preview.weights_after.values() for f in _ratio_forms(w)]
    forms += ["100.142", "50,071", "50071"]   # ETF1 的引擎持股成本與平均成本（含手續費）
    # 回合 1 的 ETF1 市值剛好等於累計買進金額 50,000，現金也是提示詞本來就該有的原始資料，排除
    raw = {*_int_forms(50_000), *_int_forms(engine.get_account(account_id).cash)}
    forms = [form for form in forms if form not in raw]
    assert len(sent) == 3
    for messages in sent:
        prompt = _system(messages)
        for word in [*METRIC_WORDS, *PLUS_HEADINGS]:
            assert word not in prompt, word
        assert [form for form in forms if form in prompt] == []


def test_default_system_follows_baseline_variant(
    coach_db: None, sent: list[list[dict]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """system 為 None 時依 baseline.variant：s1 → S1、s1plus → S1+。"""
    account_id = _case_a_round3()
    s1 = coach.coach_reply("demo-ya", "s", account_id, "chat", "問題", [])
    cfg = load_config()
    plus_cfg = cfg.model_copy(update={"baseline": cfg.baseline.model_copy(update={"variant": "s1plus"})})
    monkeypatch.setattr(coach, "load_config", lambda: plus_cfg)
    plus = coach.coach_reply("demo-ya", "s", account_id, "chat", "問題", [])

    assert cfg.baseline.variant == "s1"
    assert (s1.prompt_version, db.get_turn(s1.turn_id).system) == ("coach-s1-v1", "S1")
    assert (plus.prompt_version, db.get_turn(plus.turn_id).system) == ("coach-s1plus-v1", "S1+")
    assert "帳戶指標" not in _system(sent[0])
    assert "## 帳戶指標（系統計算）" in _system(sent[1])


def test_trigger_texts(coach_db: None, sent: list[list[dict]]) -> None:
    """pre_trade 有「學生準備下單：」加下單內容，round_review 有固定文字，chat 兩者都沒有。"""
    account_id = _case_a_round3()

    coach.coach_reply("demo-ya", "s1", account_id, "chat", "你好", [])
    coach.coach_reply("demo-ya", "s1", account_id, "pre_trade", "", [], pending_orders=[
        Order(code="BOND1", side="buy", shares=100), Order(code="ETF1", side="sell", shares=200),
    ])
    coach.coach_reply("demo-ya", "s1", account_id, "round_review", "", [])

    chat_prompt, pre_prompt, review_prompt = (_system(m) for m in sent)
    assert coach.PRE_TRADE_PREFIX not in chat_prompt
    assert coach.ROUND_REVIEW_TEXT not in chat_prompt
    assert pre_prompt.endswith("學生準備下單：買進 BOND1 測試債券ETF 100 股、賣出 ETF1 測試ETF 200 股")
    assert coach.ROUND_REVIEW_TEXT not in pre_prompt
    assert review_prompt.endswith("本回合剛結束，請帶學生回顧。")
    assert coach.PRE_TRADE_PREFIX not in review_prompt
    # 沒有輸入文字時用預設的學生訊息
    assert sent[1][-1] == {"role": "user", "content": "（試算）"}
    assert sent[2][-1] == {"role": "user", "content": "（回合回顧）"}


def test_pre_trade_without_orders(coach_db: None, sent: list[list[dict]]) -> None:
    """pre_trade 沒有下單時寫「（無）」。"""
    account_id = _case_a_round3()

    coach.coach_reply("demo-ya", "s1", account_id, "pre_trade", "這樣買好嗎？", [])

    assert _system(sent[0]).endswith("學生準備下單：（無）")
    assert sent[0][-1]["content"] == "這樣買好嗎？"


def test_round_review_after_advance_describes_new_round(coach_db: None, sent: list[list[dict]]) -> None:
    """round_review 在前進回合後呼叫：帳戶狀態與價格表是前進後的回合與月份。"""
    account_id = _case_a_round3()
    engine.advance_round(account_id)

    result = coach.coach_reply("demo-ya", "s1", account_id, "round_review", "", [])

    prompt = _system(sent[0])
    assert "目前回合：第 4 回合（共 4 回合），第 4 個月" in prompt
    assert "ETF1 測試ETF：第 1 個月 100、第 2 個月 90、第 3 個月 110、第 4 個月 105" in prompt
    assert "## 本回合事件" not in prompt   # 事件在回合 3
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert row.round_no == 4


def test_no_holdings_and_finished_account(coach_db: None, sent: list[list[dict]]) -> None:
    """沒有持股時寫「（無持股）」；練習結束後帳戶狀態標示已結束。"""
    account = engine.create_account("demo-ya", "fx01")
    assert account.id is not None
    coach.coach_reply("demo-ya", "s1", account.id, "chat", "要怎麼開始？", [])
    for _ in range(4):
        engine.advance_round(account.id)
    coach.coach_reply("demo-ya", "s1", account.id, "round_review", "", [])

    first, last = (_system(m) for m in sent)
    assert "持股：\n（無持股）" in first
    assert "現金：100,000 元" in first
    assert "ETF1 測試ETF：第 1 個月 100\n" in first
    assert "除息紀錄：\n（無）" in first
    assert "第 4 回合（共 4 回合），第 4 個月，練習已結束" in last


def test_price_table_lists_splits() -> None:
    """價格表列出分割事件，例如「第 2 個月：ETF A 一股分割為 4 股」（案例 D 的行情）。"""
    market = MarketData.from_csv(FIXTURE_DIR.parent / "history_split")
    exercise = fixture_exercise(
        instruments=["ETF1", "CASH"], rounds=3, blind=True, aliases={"ETF1": "ETF A"},
        start_month=None, start_month_options=["2024-01"],
    )
    state = engine.new_account("u", exercise, market, PARAMS, start_month="2024-01")
    state.current_round, state.month = 3, "2024-03"

    table = coach.format_price_table(exercise, market, state)

    assert "ETF A：第 1 個月 100、第 2 個月 26、第 3 個月 27" in table
    assert "分割紀錄：\n- 第 2 個月：ETF A 一股分割為 4 股" in table
    assert "- 第 3 個月 ETF A：每股現金股利 0.5 元" in table
    assert "ETF1" not in table and "2024" not in table


def test_buy_totals_sum_buy_amounts_only() -> None:
    """累計買進金額只加總買進的成交金額，不含手續費，賣出不扣減。"""
    trades = [
        TradeRecord(round_no=1, month="2024-01", code="ETF1", side="buy", shares=10, price=100,
                    amount=1000, fee=20, tax=0),
        TradeRecord(round_no=2, month="2024-02", code="ETF1", side="sell", shares=5, price=90,
                    amount=450, fee=20, tax=0),
        TradeRecord(round_no=2, month="2024-02", code="ETF1", side="buy", shares=5, price=90,
                    amount=450, fee=20, tax=0),
    ]

    assert coach.buy_totals(trades) == {"ETF1": 1450}


# ---------- S1+ ----------


def test_s1plus_case_a_round4_has_metrics_and_trades(coach_db: None, sent: list[list[dict]]) -> None:
    """S1+：案例 A 第 4 回合的提示詞有帳戶指標（市值 107,295）與成交紀錄；chat 沒有下單試算。"""
    account_id = _case_a_round3()
    engine.advance_round(account_id)
    snap = engine.live_snapshot(account_id)

    result = coach.coach_reply("demo-ya", "s", account_id, "chat", "我的報酬率多少？", [], system="S1+")

    assert result.prompt_version == "coach-s1plus-v1"
    prompt = _system(sent[0])
    template = (Path(__file__).parents[1] / "system1/prompts/coach_v1plus.md").read_text(encoding="utf-8")
    assert prompt.startswith(template.strip())
    assert "## 帳戶指標（系統計算）\n- 目前：第 4 個月\n" in prompt
    assert "- 市值：107,295 元；投入本金：100,000 元；損益：7,295 元" in prompt
    assert f"- 累積報酬率：7.30%；最大跌幅：{snap.max_drawdown * 100:.2f}%；" in prompt
    assert f"- 各標的：ETF1 測試ETF 500 股、平均成本 100.14 元、市值 52,500 元、權重 {snap.weights['ETF1'] * 100:.2f}%" in prompt
    assert f"- 現金：54,795 元、權重 {snap.weights['CASH'] * 100:.2f}%" in prompt
    assert f"- 累計交易成本：{snap.costs_total:,} 元" in prompt
    assert "## 成交紀錄（系統紀錄，最近 20 筆）" in prompt
    assert "- 第 1 個月 買進 ETF1 測試ETF 500 股，成交價 100 元，金額 50,000 元，手續費 71 元，證交稅 0 元" in prompt
    assert "- 第 2 個月 賣出 STK1 測試股票 400 股，成交價 60 元，金額 24,000 元，手續費 34 元，證交稅 72 元" in prompt
    assert "## 下單試算" not in prompt
    # 區塊順序：價格表 → 帳戶指標 → 成交紀錄
    assert prompt.index("## 價格表") < prompt.index("## 帳戶指標") < prompt.index("## 成交紀錄")
    row = db.get_turn(result.turn_id)
    assert (row.system, row.prompt_version, row.mode) == ("S1+", "coach-s1plus-v1", "coach")


def test_s1plus_preview_only_for_pre_trade(coach_db: None, sent: list[list[dict]]) -> None:
    """S1+：只有 pre_trade 有「下單試算」，內容是引擎的試算結果。"""
    account_id = _case_a_round3()
    preview = engine.preview_trade(account_id, PENDING)

    for trigger in TRIGGERS:
        coach.coach_reply("demo-ya", "s", account_id, trigger, "", [], pending_orders=PENDING, system="S1+")

    chat_prompt, pre_prompt, review_prompt = (_system(m) for m in sent)
    assert "## 下單試算" not in chat_prompt and "## 下單試算" not in review_prompt
    assert "## 帳戶指標" in review_prompt
    assert "## 下單試算（系統計算）\n- 買進 BOND1 測試債券ETF 100 股：金額 9,500 元，手續費 20 元，證交稅 0 元，可執行" in pre_prompt
    assert f"- 下單後現金：{preview.cash_after:,} 元；下單後權重：BOND1 測試債券ETF " in pre_prompt
    assert pre_prompt.index("## 下單試算") < pre_prompt.index("## 本回合事件") < pre_prompt.index("學生準備下單：")


def test_s1plus_preview_not_executable(coach_db: None, sent: list[list[dict]]) -> None:
    """S1+：試算有不可執行的下單時寫出原因，不列下單後現金與權重。"""
    account_id = _case_a_round3()

    coach.coach_reply("demo-ya", "s", account_id, "pre_trade", "", [], system="S1+",
                      pending_orders=[Order(code="STK1", side="sell", shares=10)])

    prompt = _system(sent[0])
    assert "不可執行（賣出 10 股超過持股 0 股）" in prompt
    assert "- 整批下單不可執行：賣出 10 股超過持股 0 股" in prompt
    assert "下單後現金" not in prompt


# ---------- 盲測（案例 E） ----------


@pytest.mark.parametrize("system", ["S1", "S1+"])
def test_blind_prompts_hide_real_codes_names_and_months(
    blind_db: None, sent: list[list[dict]], system: str
) -> None:
    """盲測：S1 與 S1+ 的三種 trigger 提示詞都不含真實代號、名稱與年月，且使用代稱與「第 n 個月」。"""
    account = engine.create_account("demo-ya", "fx01", start_month="2024-01")
    assert account.id is not None
    assert engine.execute_trades(
        account.id, [Order(code="ETF1", side="buy", shares=500), Order(code="STK1", side="buy", shares=400)]
    ).ok
    engine.advance_round(account.id)
    engine.advance_round(account.id)
    orders = [*PENDING, Order(code="IDX1", side="buy", shares=1)]   # IDX1 不在練習清單，原因也要匿名

    for trigger in TRIGGERS:
        coach.coach_reply("demo-ya", "s", account.id, trigger, "", [], pending_orders=orders, system=system)

    assert len(sent) == 3
    for messages in sent:
        prompt = _system(messages)
        for word in ("ETF1", "STK1", "BOND1", "IDX1", "2024-", "測試ETF", "測試股票", "測試債券"):
            assert word not in prompt, (system, word)
        assert "ETF A" in prompt
        assert "第 1 個月" in prompt
        assert "- 第 3 個月 ETF A：每股現金股利 2 元" in prompt
        assert ("## 帳戶指標" in prompt) == (system == "S1+")
    assert "學生準備下單：買進 債券 C 100 股、買進 未命名標的 1 股" in _system(sent[1])


def test_blind_text_in_yaml_is_rejected() -> None:
    """盲測練習的 intro 含「2024」或真實代號「ETF1」時驗證失敗並列出全部問題。"""
    bad = BLIND.model_copy(update={"intro": "2024 年請買 ETF1"})

    problems = validate_exercise(bad, fixture_market())

    assert any("ETF1" in p for p in problems)
    assert any("2024" in p for p in problems)
    assert str(ExerciseError(bad.id, problems)).count("\n- ") == len(problems)


# ---------- 對話歷史 ----------


def _history(rounds: int) -> list[Turn]:
    """產生 rounds 輪的假歷史。"""
    turns: list[Turn] = []
    for i in range(1, rounds + 1):
        turns += [Turn(role="user", content=f"問{i}"), Turn(role="assistant", content=f"答{i}")]
    return turns


def test_history_truncated_to_config_max_turns(coach_db: None, sent: list[list[dict]]) -> None:
    """只保留最近 coach.history_max_turns 輪歷史，最後是學生訊息。"""
    account_id = _case_a_round3()
    max_turns = load_config().coach.history_max_turns

    coach.coach_reply("demo-ya", "s1", account_id, "chat", "最新問題", _history(max_turns + 5))

    messages = sent[0]
    assert len(messages) == 1 + max_turns * 2 + 1
    assert messages[1] == {"role": "user", "content": "問6"}
    assert messages[-2] == {"role": "assistant", "content": f"答{max_turns + 5}"}
    assert messages[-1] == {"role": "user", "content": "最新問題"}


def test_build_coach_messages_is_pure_and_truncates() -> None:
    """build_coach_messages() 不碰資料庫；max_turns 為 2 時只留最後 2 輪。"""
    market = fixture_market()
    state = engine.new_account("u", EXERCISE, market, PARAMS)

    messages = coach.build_coach_messages(
        "提示詞", EXERCISE, state, market, {}, "chat", "問題", _history(5), max_turns=2,
    )

    assert [m["content"] for m in messages[1:]] == ["問4", "答4", "問5", "答5", "問題"]
    assert messages[0]["content"].startswith("提示詞\n\n## 練習說明")
    assert coach.build_coach_messages(
        "提示詞", EXERCISE, state, market, {}, "chat", "問題", _history(5), max_turns=0,
    )[1:] == [{"role": "user", "content": "問題"}]


# ---------- 寫入 turns 與錯誤處理 ----------


def test_turn_row_fields(coach_db: None, sent: list[list[dict]]) -> None:
    """turns 寫入 mode coach、account_id、round_no、trigger、eval_target 與 coach 的提示詞版本。"""
    account_id = _case_a_round3()

    result = coach.coach_reply(
        "demo-ya", "s-coach", account_id, "chat", "我的現金有多少？", [],
        eval_target="snapshot.cash", test_case_id="fx01#r3#q0", run_no=1,
    )

    assert (result.text, result.error) == ("教練回覆", None)
    assert (result.model, result.prompt_version) == ("@cf/qwen/qwen3-30b-a3b-fp8", "coach-s1-v1")
    assert (result.input_tokens, result.output_tokens) == (300, 40)
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.system, row.user_id, row.session_id, row.turn_index) == ("S1", "demo-ya", "s-coach", 1)
    assert (row.question, row.answer) == ("我的現金有多少？", "教練回覆")
    assert (row.mode, row.account_id, row.round_no, row.trigger) == ("coach", account_id, 3, "chat")
    assert (row.eval_target, row.test_case_id, row.run_no) == ("snapshot.cash", "fx01#r3#q0", 1)
    assert (row.retrieved_chunks, row.market_codes, row.error) == ([], [], None)
    assert [r.id for r in db.list_eval_turns("S1")] == [row.id]
    assert db.list_eval_turns("S2") == []
    assert db.count_runs("fx01#r3#q0", 1, "S1") == 1


def test_default_question_is_logged(coach_db: None, sent: list[list[dict]]) -> None:
    """pre_trade、round_review 沒有文字時，turns.question 是預設文字。"""
    account_id = _case_a_round3()

    pre = coach.coach_reply("demo-ya", "s", account_id, "pre_trade", "  ", [], pending_orders=PENDING)
    review = coach.coach_reply("demo-ya", "s", account_id, "round_review", "", [])

    assert db.get_turn(pre.turn_id).question == "（試算）"
    assert db.get_turn(pre.turn_id).trigger == "pre_trade"
    assert db.get_turn(review.turn_id).question == "（回合回顧）"
    assert db.get_turn(review.turn_id).trigger == "round_review"


def _raise(error: Exception):
    """回傳一個被呼叫就丟出 error 的假 chat。"""

    def fake_chat(messages: list[dict]) -> LLMResult:
        """模擬 llm_client.chat 失敗。"""
        raise error

    return fake_chat


def test_llm_error_returns_fallback_and_still_logs(coach_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """LLM 失敗時不丟例外，回傳固定訊息、error 有值，一樣寫入 turns。"""
    account_id = _case_a_round3()
    monkeypatch.setattr(coach, "chat", _raise(LLMError("重試 2 次後仍失敗")))

    result = coach.coach_reply("demo-ya", "s", account_id, "chat", "問題", [])

    assert result.text == coach.FALLBACK_TEXT
    assert result.error == "LLMError: 重試 2 次後仍失敗"
    assert result.prompt_version == "coach-s1-v1"
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.error, row.answer, row.mode, row.round_no) == (result.error, coach.FALLBACK_TEXT, "coach", 3)
    assert (row.input_tokens, row.output_tokens) == (None, None)
    assert db.list_eval_turns("S1") == []


def test_quota_error_type_is_kept(coach_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """額度用完時 error 以 QuotaExceededError 開頭，腳本學生可以據此停止。"""
    account_id = _case_a_round3()
    monkeypatch.setattr(coach, "chat", _raise(QuotaExceededError("額度已用完")))

    result = coach.coach_reply("demo-ya", "s", account_id, "round_review", "", [], eval_target="x",
                               system="S1+")

    assert result.error is not None
    assert result.error.startswith("QuotaExceededError")
    row = db.get_turn(result.turn_id)
    assert (row.eval_target, row.system) == ("x", "S1+")


def test_missing_account_does_not_raise(coach_db: None, sent: list[list[dict]]) -> None:
    """帳戶不存在時不呼叫 LLM、不丟例外，error 記錄原因，round_no 為 NULL。"""
    result = coach.coach_reply("demo-ya", "s", 999, "chat", "問題", [])

    assert sent == []
    assert result.error is not None and result.error.startswith("SimError")
    row = db.get_turn(result.turn_id)
    assert row is not None
    assert (row.account_id, row.round_no, row.mode) == (999, None, "coach")


def test_unknown_system_is_error(coach_db: None, sent: list[list[dict]]) -> None:
    """system 不是 S1 或 S1+ 時不呼叫 LLM，error 記錄原因，紀錄以 S1 寫入。"""
    account_id = _case_a_round3()

    result = coach.coach_reply("demo-ya", "s", account_id, "chat", "問題", [], system="S2")

    assert sent == []
    assert result.error is not None and result.error.startswith("ValueError")
    assert db.get_turn(result.turn_id).system == "S1"


# ---------- 實際連線 ----------


@pytest.fixture
def live_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """使用 .env 的真實金鑰，資料庫換成暫存檔並匯入假行情。"""
    _setup_db(monkeypatch, tmp_path)
    yield
    load_config.cache_clear()


@pytest.mark.live
@pytest.mark.parametrize("system", ["S1", "S1+"])
def test_live_coach_three_triggers(live_db: None, system: str) -> None:
    """實際連線：S1 與 S1+ 的三種 trigger 都產生非空回覆並寫入 turns（每個系統消耗 3 次呼叫額度）。"""
    import shared.llm_client as llm_client

    llm_client.get_client.cache_clear()
    account_id = _case_a_round3()
    calls = [
        ("pre_trade", "", PENDING),
        ("round_review", "", None),
        ("chat", "我目前持有哪些標的？現金還有多少？", None),
    ]
    history: list[Turn] = []
    for trigger, message, orders in calls:
        if trigger == "round_review":
            engine.advance_round(account_id)
        result = coach.coach_reply("live-test", f"live-coach-{system}", account_id, trigger, message,
                                   history, pending_orders=orders, system=system)
        print(f"\n[{system} {trigger}] {result.text}\n（tokens：{result.input_tokens}/{result.output_tokens}，"
              f"{result.latency_ms} ms，error：{result.error}）")
        assert result.error is None
        assert result.text.strip()
        assert "<think>" not in result.text
        row = db.get_turn(result.turn_id)
        assert row is not None
        assert (row.mode, row.trigger, row.account_id, row.system) == ("coach", trigger, account_id, system)
        history += [Turn(role="user", content=row.question), Turn(role="assistant", content=result.text)]
