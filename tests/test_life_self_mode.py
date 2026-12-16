"""self 模式（docs/spec/architecture_client.md 第 14 節，K12）：我在意的事、日常小事、評分標籤與年終評等。

純引擎的部分不用資料庫；經過服務的部分用暫存資料庫，不連線、不呼叫 LLM。
"""

import json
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


# ---------------------------------------------------------------- 年終評等的範本（K12）


def _scored(points: dict[str, float], client: str | None) -> dict:
    """四個面向的評審輸入；client 為 None 時是 self 模式（沒有 client 欄位）。"""
    own = client is None
    names = {"client": "我的目標與在意的事" if own else "客戶目標與要求", "risk": "風險控管", "revision": "計畫修正",
             "reason": "理由品質"}
    sub = {"client": "我在意的事" if own else "客戶在意的事", "risk": "緊急預備金",
           "revision": f"第 2 次{'自我檢視' if own else '會議'}的決定", "reason": "規劃書的理由"}
    items = [{"key": k, "label": names[k], "value": v, "light": "green" if v >= 20 else "yellow" if v >= 12.5 else "red",
              "detail": {"items": [{"label": sub[k], "points": v, "max": 25, "note": "有落差，維持"}]}}
             for k, v in points.items()]
    inp = {"indicators": items, "behaviors": [], "reference_grade": "C", "allowed_grades": ["B", "C", "D"],
           "total_points": sum(points.values()), "max_points": 100}
    return inp if own else inp | {"client": client}


@pytest.mark.parametrize("points", [{"client": 5, "risk": 25, "revision": 15, "reason": 9.5},
                                    {"client": 25, "risk": 25, "revision": 25, "reason": 25},
                                    {"client": 24, "risk": 6, "revision": 21, "reason": 13}])
def test_self_template_never_says_client_and_passes_checks(points: dict) -> None:
    """self 的範本：用 SELF_ 句庫與「下一輪替自己規劃時」，全部文字沒有「客戶」，通過自己的檢查；客戶模式照舊。"""
    from system2.agents import life_reviewer

    own = life_reviewer.template(_scored(points, None))
    assert life_reviewer.check(own, _scored(points, None), []) == []
    assert not [t for t in life_reviewer._texts(own) if "客戶" in t]
    assert own.next_round.startswith("下一輪替自己規劃時，可以把重點放在「")
    chen = life_reviewer.template(_scored(points, "小陳"))
    assert chen.next_round.startswith("下一輪服務客戶時")


def test_self_template_uses_self_sentences() -> None:
    """面向分數低時的建議句：self「選擇前可以對照自己在意的事。」、客戶「選擇前可以對照客戶的要求與在意的事。」"""
    from system2.agents import life_reviewer

    points = {"client": 3, "risk": 4, "revision": 5, "reason": 6}
    texts = [i.text for i in life_reviewer.template(_scored(points, None)).suggestions]
    low = {"client": 0, "risk": 0, "revision": 0, "reason": 0}
    texts += [i.text for i in life_reviewer.template(_scored(low, None)).suggestions]
    assert "選擇前可以對照自己在意的事。" in life_reviewer.SELF_SCORED_SUGGESTION.values()
    assert not [t for t in texts if "客戶" in t]


@pytest.mark.usefixtures("s2")
def test_self_life_review_has_no_client_and_client_mode_keeps_name() -> None:
    """get_life_review（reviewer view）：self 不再加 client；客戶模式照舊加客戶名稱。範本備援也依模式選句庫。"""
    from servers import finlit_practice
    from shared.life import service as life
    from shared.plan.flow import LIFE_STEP
    from tests.life_v2_helpers import finish_year

    me = _self_ready(["family"])
    daily.start_daily(me, "0050")
    finish_year(me, -2)
    cap = capability.issue(me, ["D"], LIFE_STEP, 60)
    data = finlit_practice.get_life_review(cap=cap, view="reviewer").data
    assert "client" not in data and data["indicators"][0]["label"] == "我的目標與在意的事"
    assert not [t for t in (str(i) for i in data["indicators"]) if "客戶" in t]
    year = life.year_end(me)
    values = next(i for i in year.indicators[0].detail["items"] if i["key"] == "values")
    assert values["label"] == "我在意的事" and values["points"] is not None

    chen = ready_for_life("plan_xiaochen", "k12-review")
    daily.start_daily(chen, "0050")
    finish_year(chen, -2)
    cap = capability.issue(chen, ["D"], LIFE_STEP, 60)
    assert finlit_practice.get_life_review(cap=cap, view="reviewer").data["client"] == "小陳"


@pytest.mark.usefixtures("s2")
def test_review_fallback_picks_sentences_by_mode() -> None:
    """LLM 出錯時的範本備援：self 文字沒有「客戶」，客戶模式照舊「下一輪服務客戶時」。"""
    from tests.life_v2_helpers import finish_year
    from tests.s2_helpers import caller

    def broken(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("down")

    me = _self_ready(["health"])
    daily.start_daily(me, "0050")
    finish_year(me, -2)
    own = plan_answer.life_review(me, llm=broken, caller=caller())
    assert own["source"] == "template" and own["next_round"].startswith("下一輪替自己規劃時")
    assert "客戶" not in json.dumps(own, ensure_ascii=False)
    chen = ready_for_life("plan_xiaochen", "k12-fallback")
    daily.start_daily(chen, "0050")
    finish_year(chen, -2)
    assert plan_answer.life_review(chen, llm=broken, caller=caller())["next_round"].startswith("下一輪服務客戶時")


@pytest.mark.usefixtures("s2")
def test_year_end_prompt_by_mode() -> None:
    """版本 2 的年終評等：self 讀 life_review_self_v1、客戶模式照舊讀 life_review_v3（有 <client>）。"""
    from shared.config import PROJECT_ROOT
    from tests.fakes import FakeLLM
    from tests.life_v2_helpers import finish_year
    from tests.s2_helpers import caller

    def system_of(pid: str) -> tuple[str, str]:
        llm = FakeLLM(["不是 JSON", "還是不是 JSON"])
        plan_answer.life_review(pid, llm=llm, caller=caller())
        return llm.calls[0]["messages"][0]["content"], llm.calls[0]["messages"][1]["content"]

    me = _self_ready(["friends"])
    daily.start_daily(me, "0050")
    finish_year(me, -2)
    system, user = system_of(me)
    assert system == (PROJECT_ROOT / "system2/prompts/life_review_self_v1.md").read_text(encoding="utf-8")
    assert "<client>" not in user
    chen = ready_for_life("plan_xiaochen", "k12-prompt")
    daily.start_daily(chen, "0050")
    finish_year(chen, -2)
    system, user = system_of(chen)
    assert system == (PROJECT_ROOT / "system2/prompts/life_review_v3.md").read_text(encoding="utf-8")
    assert "<client>" in user and "小陳" in user
