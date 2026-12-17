"""客戶模式第 6 步（docs/spec/architecture_client.md 第 12 節，K10）：客戶來問、規劃師建議；沒有下單與暫停並調整；
付款帳戶自動；定期定額標的寫在客戶資料；季度會議中提前還款；舊存檔照原樣重跑。

暫存資料庫、假知識庫，不連網、不呼叫 LLM。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.life import daily_service as daily
from shared.life import days, meetings, replay, rules, scoring
from shared.life import service as life
from shared.life.days import FREE_OPTION, ChoiceInput, DayAction, DayError, DayState
from shared.life.models import MeetingInput, OrderInput
from shared.plan import capability, flow
from shared.plan import service as plan_service
from shared.plan.models import Allocation
from shared.plan.personas import load_persona
from system2 import plan_answer
from tests.life_v2_helpers import CLIENTS, SELF, build_context, finish_year, service_step
from tests.plan_helpers import REASON, finish_data, ready_for_life, self_xiaochen, two_scenarios
from tests.s2_helpers import setup_s2, teardown_s2

S = rules.load_rules("rules/life_rules_2026_2.yaml").scoring
ALL_KINDS = ["trade", "save", "withdraw", "repay", "set_allocation", "set_meals", "cancel_orders", "set_pay_from",
             "set_dca"]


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


def _self_ready() -> str:
    """「用自己的數字」走完第 1–5 步。"""
    pid = self_xiaochen()
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    return pid


def _at_choice(pid: str) -> daily.TodayView:
    """快轉到第一個選擇事件（第 0 天之後）。"""
    daily.fast_forward(pid, 0, "ff")
    view = daily.today(pid)
    assert view.state.pending is not None
    return view


def _to_meeting(pid: str, quarter: int = 1, index: int = 0) -> daily.TodayView:
    """走到第 quarter 次會議（同一天的選擇題先完成）。"""
    while True:
        view = daily.today(pid)
        if view.state.meeting == quarter and view.state.pending is None:
            return view
        assert service_step(pid, index)


# ---------------------------------------------------------------- 第 12.1–12.3 節：服務的限制


def test_client_cannot_write_own_option_trade_or_adjust() -> None:
    """客戶模式：choose(FREE_OPTION)、act(任一 kind)、set_dca 都丟出 LifeError；待選事件的選項不含「其他（自己寫）」。"""
    pid = ready_for_life()
    daily.start_daily(pid)
    with pytest.raises(life.LifeError, match="客戶自己操作"):
        daily.set_dca(pid, 0, daily.today(pid).version, None)          # 第 0 天
    view = _at_choice(pid)
    assert view.client and FREE_OPTION not in {o["id"] for o in view.state.pending.options}
    assert DayState(**db.latest_life_day(pid)["state"]).pending.options[-1]["id"] == FREE_OPTION   # 存檔不變
    day, version = view.state.day, view.version
    with pytest.raises(life.LifeError, match="只能從選項中選一個建議"):
        daily.choose(pid, day, version, ChoiceInput(option_id=FREE_OPTION, free_text="我自己的做法", free_amount=100))
    code = daily.context(pid).market.codes()[0]
    for kind in ALL_KINDS:
        action = DayAction(kind=kind, amount=100, debt_name="卡債", allocation=Allocation(goal=100), dca_code=code,
                           order=OrderInput(code=code, side="buy", shares=1))
        with pytest.raises(life.LifeError, match="客戶的帳戶由客戶自己操作；計畫只能在季度會議調整"):
            daily.act(pid, day, version, action)
    with pytest.raises(life.LifeError, match="客戶自己操作"):
        daily.set_dca(pid, day, version, code)
    pending = daily.day_view(pid, None, False)["pending"]
    assert "其他（自己寫）" not in pending["options"] and len(pending["options"]) == len(view.state.pending.options)


def test_client_choice_never_asks_for_the_payment_account() -> None:
    """客戶模式的 ChoiceInput.pay_from 一律存成 None（依 DayState.pay_from，第 12.4 節）。"""
    pid = ready_for_life()
    daily.start_daily(pid)
    view = _at_choice(pid)
    option = view.state.pending.options[0]["id"]
    log = daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=option, pay_from="goal"))
    assert log.inputs[-1].choice is not None and log.inputs[-1].choice.pay_from is None
    assert daily.today(pid).state.pay_from == "cash"


@pytest.mark.parametrize("persona", CLIENTS)
def test_clients_start_with_etf_a_and_no_holdings(persona: str) -> None:
    """四位客戶：dca_code 為 0050（ETF A），start_daily 忽略規劃師傳的標的；開始時沒有持股，檔案沒有投資部位。"""
    client = load_persona(persona).client
    assert client is not None and client.dca_code == "0050"
    names = [a.name for a in load_persona(persona).to_profile("x").assets]
    assert not [n for n in names if any(w in n for w in ("股", "ETF", "基金", "投資"))]        # 沒有投資部位
    pid = ready_for_life(persona)
    plan = daily.start_daily(pid, "00878")
    assert plan.dca_code == "0050" and daily.current_dca(pid) == "0050"
    assert daily.context(pid).market.alias("0050") == "ETF A"
    assert daily.today(pid).state.life.holdings == [] and daily.today(pid).market_value == 0


def test_self_mode_keeps_free_text_trading_and_adjusting() -> None:
    """self 模式照舊：可以自己寫、下單、暫停調整、改定期定額；標的參數照用（不存在時拒絕）。"""
    with pytest.raises(life.LifeError, match="標的不存在"):
        daily.start_daily(_self_ready(), "2330")
    pid = _self_ready()
    daily.start_daily(pid, None)
    assert daily.current_dca(pid) is None
    daily.set_dca(pid, 0, daily.today(pid).version, "0050")
    view = _at_choice(pid)
    assert not view.client and view.state.pending.options[-1]["id"] == FREE_OPTION
    daily.act(pid, view.state.day, view.version, DayAction(kind="save", amount=100))
    view = daily.today(pid)
    daily.act(pid, view.state.day, view.version, DayAction(kind="set_pay_from", pay_from="goal"))
    view = daily.today(pid)
    log = daily.choose(pid, view.state.day, view.version,
                       ChoiceInput(option_id=FREE_OPTION, free_text="自己的做法", free_amount=100, pay_from="goal"))
    assert log.event is not None and log.event.free_text == "自己的做法"


# ---------------------------------------------------------------- 第 12.5 節：會議中提前還款（引擎）


def _engine_meeting(persona: str = "plan_xiaochen") -> tuple[days.DayContext, DayState, days.DayLog]:
    """純引擎走到第 1 次會議（選擇題一律選第一個選項）。"""
    ctx = build_context(persona, "prepay")
    assert ctx.profile is not None
    from shared.life import daily_env

    state = days.start(ctx.profile, ctx, daily_env.calibrate_meals(ctx.env, ctx.person, ctx.budget.food))
    while True:
        result = days.open_day(state, ctx)
        state, log = result.state, result.log
        if state.pending is not None:
            state, log = days.resolve_choice(state, log, ChoiceInput(option_id=state.pending.options[0]["id"]), ctx)
        if state.meeting is not None:
            return ctx, state, log


def test_prepay_rules_in_the_engine() -> None:
    """只能還高利負債、不能超過現金或該筆餘額、self 模式拒絕；合法時現金與負債各減少，流水帳寫客戶照建議還款。"""
    ctx, state, log = _engine_meeting()
    keep = {"decision": "keep", "reason": "卡債還沒還完，先提前還一點"}
    high = next(d for d in state.life.debts if d.high_interest)
    low = next(d for d in state.life.debts if not d.high_interest)
    with pytest.raises(DayError, match="只能提前還高利負債"):
        meetings.resolve_meeting(state, log, MeetingInput(**keep, prepay=100, prepay_debt=low.name), ctx)
    with pytest.raises(DayError, match=f"現金只有 {state.life.cash:,} 元"):
        meetings.resolve_meeting(state, log, MeetingInput(**keep, prepay=state.life.cash + 1, prepay_debt=high.name), ctx)
    rich = state.model_copy(deep=True)
    rich.life.cash = high.balance + 50_000
    with pytest.raises(DayError, match=f"「{high.name}」只剩 {high.balance:,} 元"):
        meetings.resolve_meeting(rich, log, MeetingInput(**keep, prepay=high.balance + 1, prepay_debt=high.name), ctx)
    own = ctx.model_copy(update={"client": None})
    with pytest.raises(DayError, match="自我檢視時可以隨時在「存錢與還款」還款"):
        meetings.resolve_meeting(state, log, MeetingInput(**keep, prepay=100, prepay_debt=high.name), own)

    amount = min(1000, state.life.cash)
    before = meetings.quarter_data(state, ctx, state.meeting)
    after, new_log = meetings.resolve_meeting(state, log, MeetingInput(**keep, prepay=amount, prepay_debt=high.name), ctx)
    record = after.meetings[-1]
    assert after.life.cash == state.life.cash - amount and record.prepaid == amount and record.prepay_debt == high.name
    assert next(d for d in after.life.debts if d.name == high.name).balance == high.balance - amount
    assert record.data == before and record.flags == before.flags         # 落差在還款之前判斷
    assert new_log.lines[-1].text == f"第 1 次季度會議：維持原計畫；小陳照你的建議，提前還「{high.name}」{amount:,} 元"
    assert after.allocation == state.allocation


def test_prepay_resolves_debt_flags_and_scores_like_a_helpful_adjustment() -> None:
    """提前還款算處理了「高利負債沒有減少」與「動用循環」；維持＋提前還款處理了落差時，會議子項得 adjust_helped（5 分）。"""
    ctx, state, _ = _engine_meeting()
    data = meetings.quarter_data(state, ctx, state.meeting)
    data = data.model_copy(update={"flags": ["high_interest_left", "revolving", "goal_behind"]})
    same = state.allocation
    assert meetings.resolved_flags(data, ctx, same, same) == []
    assert meetings.resolved_flags(data, ctx, same, same, prepaid=500) == ["high_interest_left", "revolving"]
    record = meetings.MeetingRecord(quarter=1, decision="keep", reason="照計畫走", before=same, after=same,
                                    flags=data.flags, data=data, resolved_flags=["high_interest_left"], prepaid=500)
    assert scoring._meeting_part(record, S).points == S.revision.adjust_helped == 5
    plain = record.model_copy(update={"resolved_flags": [], "prepaid": 0})
    assert scoring._meeting_part(plain, S).points == S.revision.keep_with_gap


def test_old_meeting_records_default_to_no_prepay() -> None:
    """舊紀錄沒有 prepay 欄位時為 0／None（MeetingInput 與 MeetingRecord）。"""
    ctx, state, log = _engine_meeting()
    after, new_log = meetings.resolve_meeting(state, log, MeetingInput(decision="keep", reason="照原本的計畫進行"), ctx)
    raw = after.meetings[-1].model_dump()
    for key in ("prepaid", "prepay_debt"):
        raw.pop(key)
    assert meetings.MeetingRecord(**raw).prepaid == 0 and meetings.MeetingRecord(**raw).prepay_debt is None
    inp = new_log.inputs[-1].meeting.model_dump()
    inp.pop("prepay"), inp.pop("prepay_debt")
    assert MeetingInput(**inp).prepay == 0


# ---------------------------------------------------------------- 第 12.5 節：經過服務，重跑一致


def test_prepay_through_service_replays_exactly_and_shows_in_previous() -> None:
    """客戶模式經過服務在第 1 次會議提前還款：quarter_view 的 previous 標 prepaid；過完一年後照原輸入重跑 exact 為真。"""
    pid = ready_for_life("plan_xiaochen", "prepay-xiaochen")
    daily.start_daily(pid)
    view = _to_meeting(pid)
    high = next(d for d in view.state.life.debts if d.high_interest and d.balance > 0)
    amount = min(1000, view.cash, high.balance)
    with pytest.raises(life.LifeError, match="只能提前還高利負債"):
        daily.meet(pid, view.state.day, view.version,
                   MeetingInput(decision="keep", reason="先維持原計畫", prepay=100, prepay_debt="學貸"))
    daily.meet(pid, view.state.day, view.version,
               MeetingInput(decision="keep", reason="卡債還沒還完，先提前還一點", prepay=amount, prepay_debt=high.name))
    after = daily.today(pid)
    assert after.cash == view.cash - amount and after.state.meetings[0].prepaid == amount
    _to_meeting(pid, 2)
    assert daily.quarter_view(pid)["previous"] == [{"quarter": 1, "decision": "keep", "prepaid": True}]
    finish_year(pid)
    ctx, day0, logs, end = daily.replay_inputs(pid)
    route = replay.replay(ctx, day0, logs)
    assert route.states[-1] == end and not route.notes.skipped
    item = daily.choice_days(pid)[0]
    other = daily.other_options(pid, item["day"])[0]["id"]
    cf = daily.counterfactual(pid, item["day"], other)
    assert cf.exact
    revision = next(i for i in life.year_end(pid).indicators if i.key == "revision")
    parts = {p["key"]: p for p in revision.detail["items"]}
    assert parts["deviation"]["points"] is None and parts["meeting:1"]["max"] == 8.3


# ---------------------------------------------------------------- 第 12.8 節：改版前的客戶存檔


def _strip_new_fields(pid: str) -> None:
    """把存檔改成改版前的格式：拿掉 K10 新增的會議欄位（prepay、prepaid…）。"""
    for row in db.list_life_days(pid):
        state, log = row["state"], row["log"]
        for record in state.get("meetings", []):
            record.pop("prepaid", None)
            record.pop("prepay_debt", None)
        for item in (log or {}).get("inputs", []):
            if item.get("meeting"):
                item["meeting"].pop("prepay", None)
                item["meeting"].pop("prepay_debt", None)
        db.update_life_day(pid, row["day"], row["version"], state, log or {})


def _play_legacy(pid: str) -> None:
    """改版前的玩法：自己寫、下單、調整分配、付款帳戶改成目標儲蓄，直到第 2 次會議之後。"""
    ctx = daily.context(pid)
    did: set[str] = set()
    while daily.today(pid).state.day < 200:
        view = daily.today(pid)
        state = view.state
        if state.pending is not None:
            free = "free" not in did
            choice = (ChoiceInput(option_id=FREE_OPTION, free_text="改版前自己寫的做法", free_amount=200) if free
                      else ChoiceInput(option_id=state.pending.options[0]["id"], pay_from="goal"))
            did.add("free")
            daily.choose(pid, state.day, view.version, choice)
        elif state.meeting is not None:
            daily.meet(pid, state.day, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
        elif "trade" not in did and view.log is not None and view.log.trading:
            daily.act(pid, state.day, view.version,
                      DayAction(kind="trade", order=OrderInput(code=ctx.market.codes()[1], side="buy", shares=2)))
            did.add("trade")
        elif "alloc" not in did and state.day > 20:
            new = state.allocation.model_copy(update={"goal": state.allocation.goal + 500,
                                                      "emergency": max(0, state.allocation.emergency - 500)})
            daily.act(pid, state.day, view.version, DayAction(kind="set_allocation", allocation=new))
            did.add("alloc")
        else:
            daily.next_day(pid, state.day, f"legacy-{state.day}")
    assert did == {"free", "trade", "alloc"}


def test_pre_revamp_client_save_opens_finishes_and_replays_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    """改版前開始的客戶模擬（含自己寫、下單、調整分配）：打開後新的限制生效，照樣跑完；平行人生 exact 為真（第 4.7、12.8 節）。"""
    pid = ready_for_life("plan_amei", "legacy-amei")
    daily.start_daily(pid, "0056")
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)      # 改版前的服務沒有客戶模式的限制
    _play_legacy(pid)
    monkeypatch.undo()
    _strip_new_fields(pid)

    view = daily.today(pid)                                              # 打開舊存檔
    assert view.client and view.state.life.holdings
    with pytest.raises(life.LifeError, match="客戶自己操作"):
        daily.act(pid, view.state.day, view.version, DayAction(kind="save", amount=100))
    finish_year(pid)
    assert life.finished(pid)
    ctx, day0, logs, end = daily.replay_inputs(pid)
    route = replay.replay(ctx, day0, logs)
    assert route.states[-1] == end and not route.notes.skipped and not route.notes.defaults_used
    assert any(i.kind == "action" for log in logs for i in log.inputs)
    assert any(log.event is not None and log.event.option_id == FREE_OPTION for log in logs)
    item = next(d for d in daily.choice_days(pid) if d["option_id"] != FREE_OPTION)
    other = daily.other_options(pid, item["day"])[0]["id"]
    assert daily.counterfactual(pid, item["day"], other).exact
    review = life.year_end(pid)
    parts = {p["key"]: p for i in review.indicators if i.key == "revision" for p in i.detail["items"]}
    assert parts["deviation"]["points"] is None                          # 舊存檔也不計偏離（D-201）


def test_self_mode_engine_context_is_unaffected() -> None:
    """self 模式的引擎環境沒有客戶資料：服務不加限制。"""
    assert build_context(SELF, "x").client is None
