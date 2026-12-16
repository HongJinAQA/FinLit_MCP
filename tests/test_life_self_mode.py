"""self 模式（docs/spec/architecture_client.md 第 14 節，K12）：我在意的事、日常小事、評分標籤與年終評等。

純引擎的部分不用資料庫；經過服務的部分用暫存資料庫，不連線、不呼叫 LLM。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import tests.life_v2_helpers as helpers
from shared import db
from shared.life import daily_env, replay, season
from shared.life import daily_service as daily
from shared.life.days import DayContext, DayLog, DayState
from shared.plan import capability, flow
from shared.plan import service as plan_service
from system2 import plan_answer
from tests.life_v2_helpers import SELF, build_context, service_step, simulate_year
from tests.plan_helpers import REASON, finish_data, ready_for_life, self_xiaochen, two_scenarios
from tests.s2_helpers import setup_s2, teardown_s2


def _old_auto_option(ctx: DayContext, event: daily_env.RandomEvent, cash: int) -> daily_env.EventOption:
    """改版前 self 的自動選項（對照用）：底線 0、沒有在意的事、取花費中間；現金不足時取花費最低。"""
    def cost(option: daily_env.EventOption) -> int:
        return daily_env.option_cost(ctx.env, option, ctx.person, ctx.engine.income)

    options = season.auto_candidates(event)
    affordable = [o for o in options if cash - cost(o) >= 0]
    if not affordable:
        return min(options, key=cost)
    return sorted(affordable, key=cost)[(len(affordable) - 1) // 2]


def _with_values(monkeypatch: pytest.MonkeyPatch, values: list[str]) -> None:
    """讓 simulate_year 建立的 self 環境帶著「我在意的事」（檔案快照與 DayContext 都設定）。"""
    original = helpers.build_context

    def build(persona: str, seed: int | str, *args, **kwargs) -> DayContext:  # noqa: ANN002, ANN003
        ctx = original(persona, seed, *args, **kwargs)
        if ctx.client is None:
            ctx = ctx.model_copy(update={"values": values, "profile": ctx.profile.model_copy(update={"values": values})})
        return ctx

    monkeypatch.setattr(helpers, "build_context", build)


def _auto_events(ctx: DayContext) -> list[daily_env.RandomEvent]:
    """會自動處理的事件。"""
    return [e for e in ctx.env.random_events if e.auto]


def test_self_values_pick_tagged_auto_options() -> None:
    """self 勾 family 時，有 family 選項的自動事件挑 family 選項（例如新年拜拜、颱風）。"""
    plain = build_context(SELF, 1)
    family = plain.model_copy(update={"values": ["family"]})
    picked = 0
    for event in _auto_events(plain):
        if any("family" in o.tags for o in season.auto_candidates(event)):
            assert "family" in season.auto_option(family, event, 50_000).tags, event.id
            picked += 1
    assert picked >= 3
    typhoon = next(e for e in plain.env.random_events if e.id == "typhoon")
    assert season.auto_option(plain, typhoon, 50_000).id == "share"
    assert season.auto_option(family, typhoon, 50_000).id == "stock"


@pytest.mark.parametrize("cash", [0, 300, 5_000, 50_000])
def test_self_without_values_matches_old_behavior(cash: int) -> None:
    """沒有勾時和改版前完全相同：每個自動事件、各種現金下的選項都一樣。"""
    ctx = build_context(SELF, 3)
    for event in _auto_events(ctx):
        assert season.auto_option(ctx, event, cash).id == _old_auto_option(ctx, event, cash).id, event.id


def test_self_year_without_values_uses_old_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一個種子跑一年（沒有勾）：每一次自動選項都和改版前的規則相同。"""
    made: list[bool] = []
    original = season.auto_option

    def spy(ctx: DayContext, event: daily_env.RandomEvent, cash: int) -> daily_env.EventOption:
        option = original(ctx, event, cash)
        made.append(option.id == _old_auto_option(ctx, event, cash).id)
        return option

    monkeypatch.setattr(season, "auto_option", spy)
    simulate_year(SELF, 5, "cheapest")
    assert made and all(made)


def test_self_log_says_your_habit_and_client_log_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """流水帳：self 的自動事件以「照你的習慣：」開頭（{事件}，{選項}）；客戶模式照舊「{事件}：小陳…」。"""
    _with_values(monkeypatch, ["family"])
    me = simulate_year(SELF, 2, "cheapest")
    auto_titles = {e.title for e in _auto_events(me.ctx)}
    lines = [line.text for log in me.logs for line in log.lines if line.kind == "event"]
    habit = [t for t in lines if t.startswith("照你的習慣：")]
    assert habit and all("，" in t for t in habit)
    assert not [t for t in lines if any(t.startswith(f"{title}：") for title in auto_titles)]
    chen = simulate_year("plan_xiaochen", 2, "cheapest")
    chen_lines = [line.text for log in chen.logs for line in log.lines if line.kind == "event"]
    assert not [t for t in chen_lines if t.startswith("照你的習慣")]
    assert any(t.split("：", 1)[0] in auto_titles and t.split("：", 1)[1].startswith("小陳") for t in chen_lines)


# ---------------------------------------------------------------- 經過服務與資料庫


@pytest.fixture
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫與簽章金鑰。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    plan_service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _self_ready(values: list[str] | None = None) -> str:
    """「用自己的數字」走完第 1–5 步；values 為第 2 步勾的「我在意的事」。"""
    pid = self_xiaochen()
    if values is not None:
        plan_service.save_profile(plan_service.require_profile(pid).model_copy(update={"values": values}))
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    return pid


@pytest.mark.usefixtures("s2")
def test_start_daily_snapshots_values_and_old_saves_default_to_empty() -> None:
    """開始模擬時把 values 快照進 plan_json；之後改檔案不影響；沒有這個欄位的舊 self 存檔為空清單、可以重跑一致。"""
    pid = _self_ready(["family", "health"])
    daily.start_daily(pid, "0050")
    assert db.get_life_run(pid)["plan"]["values"] == ["family", "health"]
    plan_service.save_profile(plan_service.require_profile(pid).model_copy(update={"values": ["fun"]}))
    assert daily.context(pid).values == ["family", "health"]
    chen = ready_for_life("plan_xiaochen", "k12-chen")
    daily.start_daily(chen, "0050")
    assert db.get_life_run(chen)["plan"]["values"] == [] and daily.context(chen).client.values

    old = _self_ready()
    daily.start_daily(old, "0050")
    for _ in range(40):
        service_step(old, -2)
    plan = db.get_life_run(old)["plan"]                     # 改版前的存檔：plan_json 與檔案快照都沒有 values
    plan.pop("values")
    plan["profile"].pop("values")
    ctx = daily._context_for(old, plan)
    assert ctx.values == [] and ctx.profile.values == []
    _, day0, logs, _ = daily.replay_inputs(old)
    route = replay.replay(ctx, day0, logs)
    rows = db.list_life_days(old)[1:-1]                      # 最後一天還有待選的題目，重跑會用預設選項
    assert len(rows) > 300
    for row, state, log in zip(rows, route.states, route.logs):
        assert DayState(**row["state"]) == state and DayLog(**row["log"]) == log, row["day"]
