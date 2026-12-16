"""每日人生的服務（docs/spec/architecture_daily.md 第 9 節；暫存資料庫，不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.life import daily_env, days
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import ChoiceInput, DayAction
from shared.life.models import OrderInput
from shared.plan import calc
from shared.plan import service as plan_service
from shared.plan.models import PlanProfile
from tests.fakes import use_temp_config
from tests.life_v2_helpers import finish_year
from tests.plan_helpers import ready_for_life


@pytest.fixture(autouse=True, params=[1, 2], ids=["v1", "v2"])
def temp_db(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫；每個測試都用規則版本 1（舊存檔）與 2 各跑一次。"""
    use_temp_config(monkeypatch, tmp_path)
    monkeypatch.setattr(daily, "ENGINE_VERSION", request.param)
    plan_service.clear_cache()
    yield
    load_config.cache_clear()


def _started(persona: str = "plan_xiaochen") -> str:
    """規劃書完成並開始每日人生的使用者。"""
    pid = ready_for_life(persona)
    daily.start_daily(pid, "0050")
    return pid


def _play_to_end(pid: str) -> None:
    """快轉並選第一個選項，直到過完全部天數。"""
    finish_year(pid)


def test_start_requires_plan_and_writes_day_zero() -> None:
    """開始：規劃書沒完成時不行；寫入第 0 天、mode 與角色細節；重複呼叫回傳同一份計畫。"""
    early = plan_service.create_profile("persona", "plan_xiaochen").profile_id
    with pytest.raises(life.LifeError, match="選定一個方案"):
        daily.start_daily(early)
    pid = _started()
    run = db.get_life_run(pid)
    assert run["plan"]["mode"] == "daily" and run["plan"]["person"]["occupation"].startswith("行政助理")
    assert daily.is_daily(pid) and not daily.legacy_unfinished(pid)
    view = daily.today(pid)
    assert view.state.day == 0 and view.log is None and view.cash == 50000 and len(view.market) == (8 if view.engine_version == 1 else 3)
    assert daily.start_daily(pid, "0056").dca_code == "0050"


def test_next_day_is_idempotent_and_checks_expected_day() -> None:
    """同一個冪等鍵重送不會多走一天；畫面過時（expected_day 不符）時丟出 VersionConflict。"""
    pid = _started()
    first = daily.next_day(pid, 0, "k1")
    again = daily.next_day(pid, 0, "k1")
    assert first == again and daily.today(pid).state.day == 1
    with pytest.raises(daily.VersionConflict):
        daily.next_day(pid, 0, "other")
    with pytest.raises(daily.VersionConflict):
        daily.next_day(pid, 5, "k5")


def test_choose_and_act_use_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """選擇事件與調整都要帶目前的 version；有待選擇的事件時不能前進，但可以調整（D-113，記在選擇之前）。

    客戶模式（K10 起）不能調整，這裡用改版前的服務（self 模式同樣適用，第 12.8 節）。"""
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)
    pid = _started()
    daily.fast_forward(pid, 0, "ff")
    view = daily.today(pid)
    assert view.state.pending is not None
    with pytest.raises(life.LifeError, match="選擇"):
        daily.next_day(pid, view.state.day, "x")
    daily.act(pid, view.state.day, view.version, DayAction(kind="save", amount=100))
    before = view.goal                     # 版本 2 的第一題可能在發薪日之後，目標儲蓄已有計畫轉入的錢
    view = daily.today(pid)
    assert view.state.pending is not None and view.goal == before + 100
    log = daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[-2]["id"]))
    assert [i.kind for i in log.inputs] == ["action", "choice"]
    assert log.event is not None
    with pytest.raises(daily.VersionConflict):
        daily.act(pid, view.state.day, view.version, DayAction(kind="save", amount=100))
    fresh = daily.today(pid)
    daily.act(pid, fresh.state.day, fresh.version, DayAction(kind="save", amount=1000))
    assert daily.today(pid).goal == fresh.goal + 1000


def test_fast_forward_stops_at_choice_and_month_rows() -> None:
    """快轉停在選擇事件；跨過月底時同一個交易寫入 life_months；目前帳面改讀最新一天。"""
    pid = _started()
    day = 0
    while day < 40:
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[-2]["id"]))
            continue
        moved = daily.fast_forward(pid, view.state.day, f"ff-{view.state.day}", max_days=31)
        assert moved >= 1
        day = daily.today(pid).state.day
        assert daily.today(pid).state.pending is not None or moved == 31 or day >= 40
    months = life.history(pid)
    closed = daily.today(pid).log.month - 1        # 版本 2 的題目較少，一次可能快轉過兩個月底
    assert closed >= 1 and [m.month for m in months] == list(range(1, closed + 1)) and months[0].income >= 36000
    assert life.current_state(pid) == daily.today(pid).state.life
    assert len(daily.feed(pid, 10)) == 10 and daily.feed(pid, 10)[0].day == day


def test_full_year_finishes_with_review_and_summary() -> None:
    """過完 365 天：12 筆月結、年終盤點、第 6 步完成、這一年的回顧、客戶資料表照常可用。"""
    pid = _started()
    _play_to_end(pid)
    assert life.finished(pid) and len(life.history(pid)) == 12
    review = life.year_end(pid)
    # 版本 1 為五項燈號，版本 2 為四個評分面向與合計
    assert len(review.indicators) == (5 if daily.ENGINE_VERSION == 1 else 4)
    assert (review.total_points is None) == (daily.ENGINE_VERSION == 1)
    assert review.end_sheet.cash == daily.today(pid).cash
    summary = daily.year_summary(pid)
    assert summary["meals_total"] == 365 * 3 and summary["top_events"]
    assert summary["choices"] > 50 if daily.ENGINE_VERSION == 1 else 15 <= summary["choices"] <= 20
    sheet = life.fact_sheet(pid, raw=False)
    assert sheet["month"] == 12 and "emergency_target_months" in sheet
    daily.finish(pid)                                   # 重複呼叫沒有作用
    life.restart(pid)
    assert db.latest_life_day(pid) is None and not life.started(pid)


def test_self_mode_setup_preview() -> None:
    """self 模式：開始頁選的城市與職業決定物價與加班；用餐人數依扶養人數。"""
    env = daily_env.load_env()
    profile = PlanProfile(profile_id="t", dependents=2)
    person = daily.person_from_setup(profile, daily.DailySetup(city="taipei", commute="car", occupation="office"), env)
    assert person.city == "taipei" and not person.overtime and person.eaters == 2 and person.payday == 5
    assert person.occupation == "上班族（不加班）"


def test_quote_uses_today_close() -> None:
    """下單試算用今天的收盤價。"""
    from shared.life.models import OrderInput

    pid = _started()
    daily.fast_forward(pid, 0, "ff", max_days=3)
    q = daily.quote(pid, OrderInput(code="0050", side="buy", shares=10))
    assert q.price == life.load_market().close("0050", daily.today(pid).state.day)


def test_persona_setup_can_be_adjusted() -> None:
    """練習角色的生活條件可以調整（第 16.6 節）：沒有選的沿用角色；改城市或通勤時不顯示角色介紹；職業不變。"""
    pid = ready_for_life()
    base = daily.preview_setup(pid).person
    assert base.city == "new_taipei" and base.intro
    same = daily.preview_setup(pid, daily.DailySetup(city="new_taipei", commute="scooter", festival_bonus=2000)).person
    assert same == base
    moved = daily.preview_setup(pid, daily.DailySetup(city="taipei", commute="mrt", occupation="freelance",
                                                      festival_bonus=0)).person
    assert moved.city == "taipei" and moved.commute == "mrt" and moved.festival_bonus == 0
    assert moved.intro == "" and moved.occupation == base.occupation and moved.payday == base.payday
    daily.start_daily(pid, None, daily.DailySetup(city="taipei"))
    assert daily.today(pid).person.city == "taipei"


def test_advance_skips_quiet_days() -> None:
    """自動前進一步（D-94）：帶過平淡的日子，停在有事的日子或選擇事件；不跳過時只走一天；依金額換算股數。"""
    pid = _started()
    ctx = daily.context(pid)
    assert daily.advance(pid, 0, "a0", skip_quiet=False) == 1
    for _ in range(15):
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[-2]["id"]))
            continue
        before = view.state.day
        moved = daily.advance(pid, before, f"a{before}", skip_quiet=True)
        after = daily.today(pid)
        assert 1 <= moved <= daily._settings().quiet_max_days and after.state.day == before + moved
        last = daily.feed(pid, 1)[0]
        assert moved == daily._settings().quiet_max_days or days.is_notable(last, after.state, ctx)
        for log in daily.feed(pid, moved)[1:]:
            assert not days.is_notable(log, after.state.model_copy(update={"pending": None}), ctx)
    shares = daily.shares_for_amount(pid, "0050", "buy", 5000)
    assert shares > 0 and daily.quote(pid, OrderInput(code="0050", side="buy", shares=shares)).cash_change >= -5000
    held = daily.today(pid).state.life
    empty = next(code for code in ("2330", "2609", "2618", "2303", "00679B") if held.shares(code) == 0)
    assert daily.shares_for_amount(pid, empty, "sell", 5000) == 0


def test_summary_matches_days_and_holdings(monkeypatch: pytest.MonkeyPatch) -> None:
    """隨時的總結（第 18.3 節）：收入、支出是每天紀錄的合計；淨資產與今天一致；投資報酬 = 市值 − 成本；
    第一個月過完之前沒有暫定燈號，之後有五項燈號與暫定等第。下單用改版前的服務（客戶模式 K10 起不能下單）。"""
    monkeypatch.setattr(daily, "client_mode", lambda _ctx: False)
    pid = _started()
    daily.next_day(pid, 0, "d0")
    s = daily.summary(pid)
    assert s.day == 1 and s.months_closed == 0 and s.indicators == [] and s.reference_grade is None
    assert s.invest_rate is None and s.holdings == []
    while daily.today(pid).state.day < 45:
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[-2]["id"]))
            continue
        if view.log.trading and not view.state.life.holdings:
            daily.act(pid, view.state.day, view.version,
                      DayAction(kind="trade", order=OrderInput(code="0050", side="buy", shares=20)))
        daily.next_day(pid, view.state.day, f"d{view.state.day}")
    view = daily.today(pid)
    s = daily.summary(pid)
    logs = [db.list_life_days(pid, d, d)[0]["log"] for d in range(1, view.state.day + 1)]
    assert s.income_total == sum(log["income"] for log in logs) > 0
    assert s.spending_total == sum(log["spending"] for log in logs) > 0
    assert s.net_worth == view.net_worth and s.start_net_worth == 50000 - sum(
        d["balance"] for d in db.list_life_days(pid, 0, 0)[0]["state"]["life"]["debts"])
    # 版本 2 還沒開過會議：會議的子項不計，只看規劃書的理由評分；客戶模式不計偏離，「計畫修正」整個不列入（第 12.6 節）
    assert s.months_closed == 1 and len(s.indicators) == (5 if daily.ENGINE_VERSION == 1 else 3) and s.reference_grade
    assert s.max_points == (None if daily.ENGINE_VERSION == 1 else 75)
    held = [r for r in view.market if r.shares]
    assert held
    for r in held:
        assert r.profit == r.value - r.cost and r.profit_rate == calc.ratio(r.profit / r.cost)
    assert s.invest_profit == sum(r.profit for r in held) and s.market_value == view.market_value
