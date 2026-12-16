"""規則版本 2 經過服務、資料庫、MCP 工具與教練（docs/spec/architecture_client.md 第 2.5、2.6、4 節；
假知識庫、暫存資料庫，不連網、不呼叫 LLM）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from shared import db
from shared.life import daily_service as daily
from shared.life import replay
from shared.life import service as life
from shared.life.days import FREE_OPTION, ChoiceInput, DayAction, DayContext, DayLog, DayState
from shared.life.models import MeetingInput, OrderInput
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from shared.plan.models import Allocation
from system2 import life_prepare, plan_answer
from tests.fakes import FakeLLM
from tests.life_v2_helpers import CLIENTS, finish_year, service_step
from tests.plan_helpers import ready_for_life
from tests.s2_helpers import caller, setup_s2, teardown_s2

SECRET = "因為我的祕密考量想多存一點"
AMOUNT = re.compile(r"\d[\d,]*\s*元")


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
    """模擬財務人生那一步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


def _started(persona: str = "plan_xiaochen") -> str:
    """開始新的模擬。"""
    pid = ready_for_life(persona, f"fixed-{persona}")     # 固定的一年：每次執行的事件都相同
    daily.start_daily(pid, "0050")
    return pid


def _to_meeting(pid: str, quarter: int = 1, index: int = -2) -> daily.TodayView:
    """走到第 quarter 次會議（同一天的選擇題先完成）；選擇題選第 index 個選項。"""
    while True:
        view = daily.today(pid)
        if view.state.meeting == quarter and view.state.pending is None:
            return view
        assert service_step(pid, index)


def _adjusted(pid: str) -> MeetingInput:
    """可行、而且和目前不同的調整。"""
    limit = daily.meeting_limit(pid)
    current = daily.today(pid).state.allocation
    new = Allocation(goal=limit // 2, emergency=limit // 4)
    return MeetingInput(decision="adjust", reason=SECRET, allocation=new if new != current else Allocation(goal=limit // 3))


def _replayed(pid: str) -> tuple[DayContext, DayState, list[DayLog], DayState, replay.Route]:
    """以原本的輸入重跑。"""
    ctx, day0, logs, end = daily.replay_inputs(pid)
    return ctx, day0, logs, end, replay.replay(ctx, day0, logs)


def test_new_run_stores_version_and_client() -> None:
    """新的模擬存規則版本 2 與客戶要求的快照；行情、卡片、規則檔都用版本 2；盲測詞仍涵蓋全部個股。"""
    pid = _started("plan_amei")
    plan = db.get_life_run(pid)["plan"]
    assert plan["engine_version"] == 2 and plan["client"]["requirements"][0]["id"] == "friends_budget"
    ctx = daily.context(pid)
    assert ctx.version == 2 and ctx.client is not None and len(ctx.market.codes()) == 3
    assert life.rules_for(pid).version == "life-rules-2026.2" and life.market_for(pid).codes() == ctx.market.codes()
    assert daily.today(pid).engine_version == 2
    assert {"2330", "2022"} <= set(life.load_market().blind_terms()[0])
    other = ready_for_life()
    daily.start_daily(other, "2330")          # 客戶模式忽略標的參數，一律用客戶資料的 ETF A（第 12.2 節）
    assert daily.current_dca(other) == "0050"


def test_meeting_stops_time_and_works_in_any_order() -> None:
    """快轉與自動前進停在會議；第 90 天同時有卡片題與會議，先做哪個都可以；兩個都完成才能前進；會議要帶目前的 version。"""
    pid = _started()
    while daily.today(pid).state.day < 90:
        service_step(pid, -2)
    view = daily.today(pid)
    assert view.state.meeting == 1 and view.state.pending is not None and view.state.pending.id == "hot_etf"
    for text in ("選擇",):
        with pytest.raises(life.LifeError, match=text):
            daily.next_day(pid, 90, "x")
    daily.meet(pid, 90, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
    with pytest.raises(daily.VersionConflict):
        daily.meet(pid, 90, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
    view = daily.today(pid)
    assert view.state.meeting is None and view.state.pending is not None
    log = daily.choose(pid, 90, view.version, ChoiceInput(option_id="skip"))
    assert [i.kind for i in log.inputs] == ["meeting", "choice"]
    _to_meeting(pid, 2)
    with pytest.raises(life.LifeError, match="季度會議"):
        daily.next_day(pid, 181, "x")
    with pytest.raises(life.LifeError, match="還沒過完"):
        daily.finish(pid)
    finish_year(pid)
    *_, end, route = _replayed(pid)
    assert route.states[-1] == end


def _play_mixed_year(pid: str) -> None:
    """過完一年：輪流選不同選項、偶爾自己寫、下單、存錢；會議先調整、再維持、再調整。

    客戶模式在 K10 起不能自己寫、下單與存錢；呼叫者用 legacy_service 模擬改版前的服務（第 12.8 節）。"""
    ctx = daily.context(pid)
    count = 0
    while not life.finished(pid):
        view = daily.today(pid)
        state = view.state
        if state.meeting is not None and (state.pending is None or state.day % 2):
            answer = _adjusted(pid) if state.meeting != 2 else MeetingInput(decision="keep", reason="照原本的計畫進行")
            daily.meet(pid, state.day, view.version, answer)
        elif state.pending is not None:
            options = [o["id"] for o in state.pending.options if o["id"] != FREE_OPTION]
            count += 1
            if count % 6 == 5:
                choice = ChoiceInput(option_id=FREE_OPTION, free_text="自己的做法", free_amount=200)
            else:
                choice = ChoiceInput(option_id=options[count % len(options)], pay_from="goal" if count % 5 == 2 else None)
            daily.choose(pid, state.day, view.version, choice)
        elif state.day in (5, 120, 260) and view.log.trading and not view.log.inputs:
            daily.act(pid, state.day, view.version,
                      DayAction(kind="trade", order=OrderInput(code=ctx.market.codes()[0], side="buy", shares=2)))
        elif state.day == 200 and not view.log.inputs and view.cash > 500:
            daily.act(pid, state.day, view.version, DayAction(kind="save", amount=300))
        elif daily.next_day(pid, state.day, f"d-{state.day}") is None:
            return


@pytest.fixture
def legacy_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """改版前（K10 以前）的服務：客戶模式也可以自己寫、下單與暫停調整（限制只在 daily_service，D-198）。"""
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)
    yield
    monkeypatch.undo()


@pytest.mark.parametrize("persona", CLIENTS)
def test_replaying_original_inputs_is_exact(persona: str, legacy_service: None) -> None:
    """改版前的客戶存檔：四位客戶過完一年（含兩次調整的會議、下單、自己寫）；照原輸入重跑的每一天都和存檔相同，exact 為真。"""
    pid = _started(persona)
    _play_mixed_year(pid)
    ctx, day0, logs, end, route = _replayed(pid)
    assert not route.notes.defaults_used and not route.notes.skipped
    rows = db.list_life_days(pid)[1:]
    for row, state, log in zip(rows, route.states, route.logs, strict=True):
        assert DayState(**row["state"]) == state and DayLog(**row["log"]) == log, row["day"]
    assert [m.decision for m in end.meetings] == ["adjust", "keep", "adjust"]
    assert 15 <= end.stats.choices <= 20
    assert [m.model_dump() for m in life.history(pid)] == [m.model_dump() for m in route.months]
    item = next(d for d in daily.choice_days(pid) if d["option_id"] != FREE_OPTION)
    other = daily.other_options(pid, item["day"])[0]["id"]
    cf = daily.counterfactual(pid, item["day"], other)
    assert cf.exact and cf.legacy_days == 0


def test_year_end_summary_and_what_if_days() -> None:
    """過完一年：年終盤點用版本 2 的規則與 3 檔標的；自動事件列在回顧與流水帳，但不算選擇，也不在「如果當初」的清單。"""
    pid = _started("plan_amei")
    finish_year(pid, -2)
    review = life.year_end(pid)
    assert review.rule_version == "life-rules-2026.2" and len(review.reveal) == 3
    assert [i.key for i in review.indicators] == ["client", "risk", "revision", "reason"] and review.max_points == 100
    summary = daily.year_summary(pid)
    items = daily.choice_days(pid)
    assert summary["choices"] == len(items) and 15 <= len(items) <= 20 and summary["auto_events"] > 10
    auto = daily.today(pid).state.stats.auto_events
    env = daily.context(pid).env
    titles = {e.title for e in env.random_events if e.id in auto}
    assert titles and not titles & {i["title"] for i in items}
    day = next(r["day"] for r in db.list_life_days(pid, 1) if any(
        ln["text"].startswith(tuple(f"{t}：阿美" for t in titles)) for ln in r["log"]["lines"]))
    view = daily.day_view(pid, day, False)
    assert "event" not in view or view["event"]["title"] not in titles
    assert any("：阿美" in line for line in view["lines"]) and not AMOUNT.search(str(view["lines"]))
    assert daily.summary(pid).choices == len(items)
    sheet = life.fact_sheet(pid, False)
    assert sheet["month"] == 12 and sheet["dca_alias"] == "ETF A"
    life.month_view(pid, 3, False)


def test_infeasible_meeting_becomes_keep_in_replay() -> None:
    """平行人生：改選之後結餘變少，原本的調整不可行時改為維持，記在 skipped。"""
    pid = _started()
    _to_meeting(pid, 1)
    view = daily.today(pid)
    daily.meet(pid, 90, view.version, MeetingInput(decision="adjust", reason="把結餘全部分配掉",
                                                   allocation=Allocation(goal=daily.meeting_limit(pid))))
    finish_year(pid, -2)
    ctx, day0, logs, _ = daily.replay_inputs(pid)
    poorer = day0.model_copy(deep=True)
    poorer.life.living_delta = 1000
    route = replay.replay(ctx, poorer, logs)
    skipped = [s for s in route.notes.skipped if s.kind == "meeting"]
    assert len(skipped) == 1 and skipped[0].day == 90 and "超過目前每月結餘" in skipped[0].reason
    assert route.states[-1].meetings[0].decision == "keep" and len(route.states[-1].meetings) == 3


# ---------------------------------------------------------------- get_quarter_review


def test_quarter_review_not_found_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """還沒開始、還沒到會議、沒有這一季、舊規則的模擬：NOT_FOUND；憑證錯誤：FORBIDDEN。"""
    def error(pid: str, **args: int) -> str:
        return finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), **args).error

    assert error(ready_for_life()).startswith("NOT_FOUND")
    pid = _started()
    daily.fast_forward(pid, 0, "ff", max_days=3)
    assert error(pid).startswith("NOT_FOUND") and error(pid, quarter=1).startswith("NOT_FOUND")
    _to_meeting(pid)
    for quarter in (0, 2, 4):
        assert error(pid, quarter=quarter).startswith("NOT_FOUND")
    assert finlit_practice.get_quarter_review(cap="bad").error.startswith("FORBIDDEN")
    monkeypatch.setattr(daily, "ENGINE_VERSION", 1)
    old = _started("plan_xiaoya")
    assert daily.today(old).engine_version == 1
    while daily.today(old).state.day < 92:
        service_step(old, -2)
    assert error(old).startswith("NOT_FOUND")


@pytest.mark.parametrize("persona", CLIENTS)
def test_quarter_review_layers(persona: str) -> None:
    """沒有 R：沒有任何金額（含要求文字）；有 R：另加現金、目標、負債與分配；理由不放進結果；完成後仍是會議當時的數據；
    寫入存取紀錄。"""
    pid = _started(persona)
    view = _to_meeting(pid)
    plain = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]))
    assert plain.status == "ok"
    data = plain.data
    assert set(data) == {"quarter", "month", "status", "emergency_months_start", "emergency_months_now",
                         "emergency_target_months", "savings_rate_avg", "high_interest", "requirements", "goals", "flags",
                         "allocation_share", "auto_events", "previous"}
    assert data["quarter"] == 1 and data["month"] == 3 and data["status"] == "pending" and data["previous"] == []
    assert all(r["months"] == 3 for r in data["requirements"]) and len(data["requirements"]) == 2
    assert not AMOUNT.search(str(data)) and not re.search(r"(?<![\d.])\d{4,}", str(data))
    raw = finlit_practice.get_quarter_review(cap=_cap(pid, ["D", "R"])).data
    assert raw["cash"] == view.cash and raw["allocation"] == view.state.allocation.model_dump()
    assert {"cash", "goal", "debt_total", "allocation"} == set(raw) - set(data)
    assert "市值" not in str(raw) and "profit" not in str(raw)

    daily.meet(pid, view.state.day, view.version, _adjusted(pid))
    later = daily.today(pid)
    with pytest.raises(life.LifeError, match="客戶自己操作"):          # 客戶模式沒有暫停調整（第 12.3 節）
        daily.act(pid, later.state.day, later.version, DayAction(kind="save", amount=100))
    done = finlit_practice.get_quarter_review(cap=_cap(pid, ["D", "R"])).data
    assert done["status"] == "done" and done["decision"] == "adjust"
    assert {k: v for k, v in done.items() if k not in ("status", "decision")} == {
        k: v for k, v in raw.items() if k != "status"}
    assert "祕密" not in str(done) and "祕密" not in str(finlit_practice.get_life_day(cap=_cap(pid, ["D", "R"])).data)
    _to_meeting(pid, 2)
    second = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"])).data
    assert second["quarter"] == 2 and second["previous"] == [{"quarter": 1, "decision": "adjust", "prepaid": False}]
    assert second["emergency_months_start"] == data["emergency_months_now"]
    assert finlit_practice.get_quarter_review(quarter=1, cap=_cap(pid, ["D"])).data["status"] == "done"
    rows = [r for r in db.list_plan_access(pid, 50) if r["tool"] == "get_quarter_review"]
    assert {r["level"] for r in rows} == {"D", "R"}


# ---------------------------------------------------------------- 教練


@pytest.mark.parametrize("persona", CLIENTS)
@pytest.mark.parametrize("also_choice", [False, True])
def test_meeting_coach_prefetch_fits_budget(persona: str, also_choice: bool) -> None:
    """會議待處理時預先呼叫客戶資料表與當季摘要、說明正在開會，聊天（會檢索知識庫）的答案卷不超過預算、不降級；
    同一天還有選擇題時多帶今天的狀況，也不超過預算。會議到期前沒有 get_quarter_review，到期後一直開放。"""
    pid = _started(persona)
    levels = ["D", "R"]
    early = life_prepare.prepare_life(caller(), pid, "", "opening", _cap(pid, levels), levels, 1, 10, 10)
    assert "get_quarter_review" not in early.allowed_tools
    _to_meeting(pid, 3, 0)      # 最後一次會議、都選第一個（較貴的）選項：行為紀錄與落差最多，答案卷最長
    if also_choice:            # 補一個待選擇的題目（實際上只有第 3 個月的卡片會和會議同一天）
        row = db.latest_life_day(pid)
        state = DayState(**row["state"])
        state.pending = daily.days.PendingChoice(source="random", id="trip_plan", title="連假旅遊", text="下個月有連假。" * 8,
                                                 options=[{"id": str(i), "label": "國內兩天一夜的行程" * 2} for i in range(5)])
        db.update_life_day(pid, row["day"], row["version"], state.model_dump(), row["log"])
    llm = FakeLLM(["這一季客戶的要求有些落差，你打算維持還是調整，理由是什麼？"])
    reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "這次會議我該先看哪個指標？", [], caller=caller(), llm=llm)
    assert llm.calls and not reply.fallback, reply.text
    zone = llm.calls[0]["messages"][1]["content"]
    assert zone.index("get_fact_sheet") < zone.index("get_quarter_review")
    assert ("get_life_day" in zone) is also_choice and "search_docs" in zone
    notes = "\n".join(m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")
    assert "第 3 次季度會議" in notes and "不要說應該維持或應該調整" in notes
    assert "get_quarter_review" in {t["function"]["name"] for t in llm.calls[0]["tools"]}


def test_after_meeting_tool_stays_open_but_is_not_prefetched() -> None:
    """會議完成後：恢復預先呼叫今天的狀況，get_quarter_review 仍在允許清單；年終後也可以查。"""
    pid = _started()
    _to_meeting(pid)
    service_step(pid)
    ctx = life_prepare.prepare_life(caller(), pid, "", "opening", _cap(pid, ["D"]), ["D"], 1, 10, 10)
    assert [r.tool for r in ctx.records] == ["get_fact_sheet", "get_life_day"]
    assert "get_quarter_review" in ctx.allowed_tools and "propose_plan_update" not in ctx.allowed_tools
