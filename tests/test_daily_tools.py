"""每日人生的 MCP 工具與教練銜接（docs/spec/architecture_daily.md 第 11 節；假知識庫、暫存 DB，不連網）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from shared.life import daily_service as daily
from shared.life import days
from shared.life import service as life
from shared.life.days import ChoiceInput
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import plan_answer
from tests.fakes import FakeLLM
from tests.life_v2_helpers import finish_year
from tests.plan_helpers import ready_for_life, self_ready
from tests.s2_helpers import caller, setup_s2, teardown_s2


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫與簽章金鑰。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    plan_service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _cap(pid: str, levels: list[str]) -> str:
    """第 6 步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


def _at_choice(free: bool = False) -> str:
    """開始每日人生並快轉到第一個選擇事件；free 為 True 時先用「自己寫」回答它，再快轉到下一個。"""
    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    daily.fast_forward(pid, 0, "ff")
    if free:
        view = daily.today(pid)
        daily.choose(pid, view.state.day, view.version,
                     ChoiceInput(option_id="free", free_text="我的祕密做法", free_amount=300))
    return pid


def _blind(data: object) -> None:
    """沒有真實代號、名稱與年份。"""
    text = str(data)
    terms, _ = life.load_market().blind_terms()
    assert not [t for t in terms if re.search(rf"(?<![\d.]){re.escape(t)}(?!\d)", text)]


def test_get_life_day_layers_and_free_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """沒有 R：不含金額；自己寫的做法只顯示「自行填寫」；有 R：含現金與當天收支；盲測。

    客戶模式 K10 起不能自己寫：用改版前的服務建立（舊存檔照樣可以讀，第 12.8 節）。"""
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)
    pid = _at_choice(free=True)
    monkeypatch.undo()
    day = daily.today(pid).state.day
    plain = finlit_practice.get_life_day(cap=_cap(pid, ["D"]))
    assert plain.status == "ok"
    data = plain.data
    assert data["day"] == day and data["date"].startswith("第 1 個月") and data["event"]["choice"] == "自行填寫"
    assert "我的祕密做法" not in str(data) and not re.search(r"\d[\d,]*\s*元", str(data))
    assert "cash" not in data and data["emergency_target_months"] == 3
    _blind(data)
    raw = finlit_practice.get_life_day(cap=_cap(pid, ["D", "R"])).data
    assert raw["cash"] == daily.today(pid).cash and "我的祕密做法" not in str(raw)
    assert finlit_practice.get_life_day(day=999, cap=_cap(pid, ["D"])).error.startswith("NOT_FOUND")
    step = finlit_practice.get_plan_step(cap=_cap(pid, ["D"])).data
    assert step["life_day"] == day


def test_get_life_day_pending_and_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    """今天有待選擇的事件時列出選項文字（不含效果）；客戶模式不含「其他（自己寫）」，self 模式有（第 12.1 節）；
    還沒開始每日人生時 NOT_FOUND。"""
    pid = _at_choice()
    data = finlit_practice.get_life_day(cap=_cap(pid, ["D"])).data
    assert "其他（自己寫）" not in data["pending"]["options"] and data["pending"]["options"]
    assert "effects" not in str(data) and "'cost'" not in str(data)
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)
    assert finlit_practice.get_life_day(cap=_cap(pid, ["D"])).data["pending"]["options"][-1] == "其他（自己寫）"
    fresh = ready_for_life("plan_amei")
    assert finlit_practice.get_life_day(cap=_cap(fresh, ["D"])).error.startswith("NOT_FOUND")


def test_coach_prefetches_today_in_daily_mode() -> None:
    """每日人生進行中：教練預先呼叫 get_life_day（不是 get_life_month），說明寫第幾天；工具開放 get_life_day。"""
    pid = _at_choice()
    llm = FakeLLM(["今天這個選擇對現金的影響不大，你最在意的是什麼？"])
    result = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "今天要怎麼選", [], caller=caller(), llm=llm)
    assert result.error is None
    messages = llm.calls[0]["messages"]
    data_zone = messages[1]["content"]
    assert "get_life_day" in data_zone and "get_life_month" not in data_zone
    day = daily.today(pid).state.day
    assert any(f"第 {day} 天" in m["content"] for m in messages if m["role"] == "system")
    assert "get_life_day" in {t["function"]["name"] for t in llm.calls[0]["tools"]}


def test_year_end_chat_fits_answer_sheet() -> None:
    """每日人生過完一年後，聊天（會檢索知識庫）的答案卷不超過預算：不預先呼叫舊的本月狀況（D-111）。"""
    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    finish_year(pid)
    llm = FakeLLM(["這一年你遇到不少選擇，你最想先檢討哪一個？"])
    reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "我這一年的儲蓄率怎麼樣？", [], caller=caller(), llm=llm)
    assert llm.calls and not reply.fallback, reply.text
    zone = llm.calls[0]["messages"][1]["content"]
    assert "get_life_review" in zone and "get_life_month" not in zone
    # 年終後不預先呼叫客戶資料表：它的行為紀錄和年終盤點重複，加上檢索段落會超過預算（D-146）
    assert "get_fact_sheet" not in zone


CRASH_OPTION = "多買一些 ETF A（約 3,000 元）"


def _at_crash(persona: str = "plan_amei") -> str:
    """停在「股市大跌」的選擇題（直接放進今天的狀態）。"""
    pid = ready_for_life(persona)
    daily.start_daily(pid, "0050")
    daily.fast_forward(pid, 0, "ff")
    ctx = daily.context(pid)
    state, log, version = daily._latest(pid)
    assert log is not None
    event = next(e for e in ctx.env.random_events if any(o.buy and o.buy_amount == 3000 for o in e.options))
    state.pending = days._pending_from_options("random", event.id, event.title, event.text, event.options, ctx)
    daily._update(pid, state.day, version, state, log)
    return pid


def test_after_options_match_the_real_choice() -> None:
    """各選項的試算和實際作答的結果相同，且試算不改變帳面；沒有 R 時不含金額。"""
    pid = _at_crash()
    before = daily.today(pid)
    plain = finlit_practice.get_life_day(cap=_cap(pid, ["D"])).data
    raw = finlit_practice.get_life_day(cap=_cap(pid, ["D", "R"])).data
    assert daily.today(pid).state == before.state
    assert not re.search(r"\d[\d,]*\s*元", str(plain["after_options"]))
    assert all(set(row) == {"option", "emergency_months", "emergency_months_change"} for row in plain["after_options"])
    assert [row["option"] for row in raw["after_options"]] == raw["pending"]["options"]
    _blind(raw["after_options"])
    row = next(r for r in raw["after_options"] if r["option"].startswith("多買"))
    option = next(o for o in before.state.pending.options if o["label"].startswith("多買"))
    daily.choose(pid, before.state.day, before.version, ChoiceInput(option_id=option["id"]))
    after = daily.today(pid)
    assert (row["cash"], row["goal"], row["emergency_months"]) == (
        after.state.life.cash, after.state.life.goal, after.emergency_months)
    assert row["cash_change"] == row["cash"] - before.state.life.cash < 0


def test_preview_skips_fraud_cards_free_text_and_chance() -> None:
    """詐騙卡與「其他（自己寫）」不試算；帶機率的選項不含機率結果。"""
    pid = _at_crash()
    ctx = daily.context(pid)
    state, log, _ = daily._latest(pid)
    assert log is not None and days.preview_choice(state, log, days.FREE_OPTION, ctx) is None
    card = next(c for c in ctx.deck.cards if c.category == "fraud")
    fraud = state.model_copy(deep=True)
    fraud.pending = days.PendingChoice(source="card", id=card.id, title=card.title, text="", amount=5000,
                                       options=[{"id": o.id, "label": o.label} for o in card.options])
    assert all(days.preview_choice(fraud, log, o.id, ctx) is None for o in card.options)
    event, option = next((e, o) for e in ctx.env.random_events for o in e.options
                         if o.chance and (o.chance_cost or o.chance_income))
    risky = state.model_copy(deep=True)
    risky.pending = days._pending_from_options("random", event.id, event.title, event.text, event.options, ctx)
    sure = option.model_copy(update={"chance": 1.0})
    event.options[event.options.index(option)] = sure
    try:
        shown = days.preview_choice(risky, log, option.id, ctx)
        real, _ = days.resolve_choice(risky, log, ChoiceInput(option_id=option.id), ctx)
    finally:
        event.options[event.options.index(sure)] = option
    assert shown is not None and (shown.life.cash, shown.life.debts) != (real.life.cash, real.life.debts)


def _feedback(pid: str, drafts: list) -> tuple[plan_answer.PlanReply, FakeLLM]:
    """按「請督導看看我的建議」。"""
    llm = FakeLLM(drafts)
    reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "step_feedback",
                                   f"第 1 個月阿美問我「股市大跌」，我打算建議：{CRASH_OPTION}", [], caller=caller(), llm=llm)
    return reply, llm


def test_supervisor_can_restate_advice_but_not_invent_numbers() -> None:
    """2026-12-17 的實際案例：重述「你建議多買 ETF A」＋引擎試算的月數會通過；對不上的月數仍被擋；AI 自己推薦仍被擋。"""
    pid = _at_crash()
    data = finlit_practice.get_life_day(cap=_cap(pid, ["D", "R"])).data
    now = data["emergency_months"]
    after = next(r for r in data["after_options"] if r["option"].startswith("多買"))["emergency_months"]
    text = "你建議多買 ETF A 會動用現金，預備金月數從 {a:.2f} 降到約 {b:.2f}。你打算怎麼跟她說明這個風險？"
    good = text.format(a=now, b=after)
    reply, llm = _feedback(pid, [good])
    assert not reply.fallback and "你建議多買 ETF A" in reply.text, reply.text
    assert any("after_options" in m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")
    wrong, _ = _feedback(pid, [text.format(a=now, b=7.77)] * 3)
    assert wrong.fallback
    pushed, _ = _feedback(pid, ["我建議多買 ETF A。你覺得呢？"] * 3)
    assert pushed.fallback


def test_restated_advice_is_not_allowed_in_self_mode() -> None:
    """self 模式沒有客戶，重述規則不開啟。"""
    pid = self_ready()
    daily.start_daily(pid, "0050")
    daily.fast_forward(pid, 0, "ff")
    reply, _ = _feedback(pid, ["你建議多買 ETF A，你覺得呢？"] * 3)
    assert reply.fallback
