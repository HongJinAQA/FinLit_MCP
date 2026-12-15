"""每日人生的 MCP 工具與教練銜接（docs/spec/architecture_daily.md 第 11 節；假知識庫、暫存 DB，不連網）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import ChoiceInput
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import plan_answer
from tests.fakes import FakeLLM
from tests.plan_helpers import ready_for_life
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


def test_get_life_day_layers_and_free_text() -> None:
    """沒有 R：不含金額；自己寫的做法只顯示「自行填寫」；有 R：含現金與當天收支；盲測。"""
    pid = _at_choice(free=True)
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


def test_get_life_day_pending_and_not_started() -> None:
    """今天有待選擇的事件時列出選項文字（不含效果）；還沒開始每日人生時 NOT_FOUND。"""
    pid = _at_choice()
    data = finlit_practice.get_life_day(cap=_cap(pid, ["D"])).data
    assert data["pending"]["options"][-1] == "其他（自己寫）" and "effects" not in str(data) and "'cost'" not in str(data)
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
    while not life.finished(pid):
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[0]["id"]))
        elif view.state.day >= view.days:
            daily.finish(pid)
        else:
            daily.fast_forward(pid, view.state.day, f"ff-{view.state.day}")
    llm = FakeLLM(["這一年你遇到不少選擇，你最想先檢討哪一個？"])
    reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "我這一年的儲蓄率怎麼樣？", [], caller=caller(), llm=llm)
    assert llm.calls and not reply.fallback, reply.text
    zone = llm.calls[0]["messages"][1]["content"]
    assert "get_life_review" in zone and "get_life_month" not in zone
    # 年終後不預先呼叫客戶資料表：它的行為紀錄和年終盤點重複，加上檢索段落會超過預算（D-146）
    assert "get_fact_sheet" not in zone
