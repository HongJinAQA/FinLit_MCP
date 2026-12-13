"""第四輪試玩回饋（2026-12-13，決策 D-134–D-142）：排序可以不排完、第 4 步只有三個用途、第 5 步隱藏、
模擬中設定定期定額、新角色小雅、進度條；暫存資料庫，不呼叫 LLM。"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from shared.config import load_config
from shared.life import daily_env, days
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import ChoiceInput, DayAction
from shared.plan import calc, flow, service
from shared.plan.models import Allocation, PlanProfile
from shared.plan.personas import list_personas, load_persona
from tests.fakes import use_temp_config
from tests.plan_helpers import ready_for_life, rules, xiaochen_at, xiaochen_full
from ui import widgets
from ui.plan_page import RANK_BLANK, ranking_from_values, ranking_options


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


# ---------------------------------------------------------------- 排序（D-134）


def test_ranking_can_be_partial_but_not_duplicated() -> None:
    """排序可以只排一部分或不排；同一項不能重複；不算進完整度。"""
    base = xiaochen_full()
    partial = PlanProfile(**{**base.model_dump(), "priority_ranking": ["emergency_fund", "investing"]})
    assert partial.priority_ranking == ["emergency_fund", "investing"]
    with pytest.raises(ValidationError):
        PlanProfile(**{**base.model_dump(), "priority_ranking": ["investing", "investing"]})
    empty = base.model_copy(update={"priority_ranking": []})
    result = calc.validate_profile(empty, rules()).data
    assert result["completeness"] == 1.0 and "ranking" not in result["checks"]


def test_ranking_options_drop_items_picked_elsewhere() -> None:
    """排序選單：其他位置選過的項目不再出現，自己選的保留；空白不算選了。"""
    values = ["investing", RANK_BLANK, "emergency_fund", RANK_BLANK, RANK_BLANK]
    second = ranking_options(1, values)
    assert second[0] == RANK_BLANK and "investing" not in second and "emergency_fund" not in second
    assert len(second) == 1 + 3
    assert "investing" in ranking_options(0, values)
    assert ranking_from_values(values) == ["investing", "emergency_fund"]


def test_default_allocation_without_or_with_partial_ranking() -> None:
    """起點：沒有排序時平均分給三個用途；只排一部分時排到的在前、依 default_weights 分配。"""
    r = rules()
    none = xiaochen_full().model_copy(update={"priority_ranking": []})
    surplus = calc.summarize(none, r).data["surplus"]
    even = calc.default_allocation(none, r)
    assert even.total() == surplus and even.debt_extra == 0 and even.insurance == 0
    assert max(even.emergency, even.goal, even.invest) - min(even.emergency, even.goal, even.invest) <= 2
    partial = none.model_copy(update={"priority_ranking": ["investing"]})
    alloc = calc.default_allocation(partial, r)
    assert alloc.total() == surplus and alloc.invest > alloc.emergency > alloc.goal
    only_debt = none.model_copy(update={"priority_ranking": ["high_interest_debt"]})
    assert calc.default_allocation(only_debt, r).total() == surplus     # 排到的都不適用時也不會出錯


# ---------------------------------------------------------------- 三個用途（D-136）


def test_only_three_slots_and_alt_rejects_debt_extra() -> None:
    """第 4 步只有預備金、目標儲蓄、投資；AI 方案用到額外還債或保費時不採用（改用程式配的方案）。"""
    profile = xiaochen_full()
    assert calc.applicable_slots(profile) == {"emergency", "goal", "invest"}
    user = calc.default_allocation(profile, rules())
    proposal = {"name": "還債優先", "note": "多放 50% 到額外還債。",
                "shares": {"debt_extra": 50, "emergency": 50, "insurance": 0, "goal": 0, "invest": 0}}
    allocation, _, _, failed = flow.check_alt(profile, user, proposal)
    assert allocation is None and failed == ["用了不適用的用途"]
    assert "debt_extra" not in flow.unmet_needs(profile, 3)
    picked = calc.alt_allocation(profile, rules(), user)
    assert picked is not None and picked[1].debt_extra == 0 and picked[1].insurance == 0


# ---------------------------------------------------------------- 第 5 步隱藏（D-137）


def test_display_numbers_skip_hidden_step() -> None:
    """畫面編號：第 5 步隱藏，模擬財務人生顯示為第 5 步；停在第 5 步時依是否完成往前或往後。"""
    assert flow.VISIBLE_STEPS == (1, 2, 3, 4, 6)
    assert [flow.display_no(n) for n in flow.VISIBLE_STEPS] == [1, 2, 3, 4, 5]
    assert flow.visible_step(5, [1, 2, 3, 4]) == 4 and flow.visible_step(5, [1, 2, 3, 4, 5]) == 6
    assert flow.visible_step(3, []) == 3


def test_choosing_a_scenario_completes_the_hidden_step() -> None:
    """選定方案就完成第 4、5 步並停在第 4 步（看取捨卡片），可以直接開始模擬；取消選定後兩步都改回未完成。"""
    from tests.plan_helpers import two_scenarios

    pid = xiaochen_at(4)
    first = two_scenarios(pid)
    state = flow.choose_scenario(pid, first)
    assert {4, 5} <= set(state.completed) and state.step == 4 and state.max_step == flow.LIFE_STEP
    assert state.research["reason"]["skipped"] is True
    assert flow.finish_plan(pid).completed == state.completed       # 已完成時不變
    daily.start_daily(pid)                                          # 不必寫規劃書就能開始
    assert life.started(pid)


def test_finish_plan_upgrades_old_progress() -> None:
    """舊進度：改版前選定了方案、還沒寫規劃書（第 5 步未完成）→ finish_plan 補完；沒選定方案時不行。"""
    from tests.plan_helpers import two_scenarios

    pid = xiaochen_at(4)
    with pytest.raises(flow.StepError, match="選定"):
        flow.finish_plan(pid)
    flow.choose_scenario(pid, two_scenarios(pid))
    version, state = flow.load_state(pid)
    state.completed = [1, 2, 3, 4]
    flow._save(pid, version, state)
    with pytest.raises(life.LifeError, match="選定一個方案"):
        daily.start_daily(pid)
    assert 5 in flow.finish_plan(pid).completed


# ---------------------------------------------------------------- 定期定額放進模擬中（D-139）


def test_set_dca_on_day_zero_then_buys_on_payday() -> None:
    """開始時不設定定期定額；第 0 天設定後，發薪後第一個交易日用投資金額買進。"""
    pid = ready_for_life()
    daily.start_daily(pid)
    assert daily.current_dca(pid) is None
    view = daily.today(pid)
    daily.set_dca(pid, 0, view.version, "0050")
    assert daily.current_dca(pid) == "0050"
    for _ in range(40):
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version,
                         ChoiceInput(option_id=view.state.pending.options[0]["id"]))
            continue
        if view.state.life.shares("0050"):
            break
        daily.next_day(pid, view.state.day, f"d-{view.state.day}")
    assert daily.today(pid).state.life.shares("0050") > 0
    with pytest.raises(life.LifeError):
        view = daily.today(pid)
        daily.set_dca(pid, view.state.day, view.version, "NOPE")


def test_set_dca_mid_simulation_is_recorded_for_replay() -> None:
    """模擬中改定期定額記成當天的調整（set_dca），平行人生重跑時照樣套用；不設定時這一期不買。"""
    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    view = daily.today(pid)
    daily.next_day(pid, 0, "d-0")
    view = daily.today(pid)
    log = daily.act(pid, view.state.day, view.version, DayAction(kind="set_dca", dca_code="00878"))
    assert log.inputs[-1].action.kind == "set_dca" and "定期定額改為" in log.actions[-1].text
    assert daily.current_dca(pid) == "00878"
    view = daily.today(pid)
    daily.set_dca(pid, view.state.day, view.version, None)
    assert daily.current_dca(pid) is None and daily.today(pid).state.dca_pending is False
    ctx, day0, logs, stored_end = daily.replay_inputs(pid)
    from shared.life import replay

    route = replay.replay(ctx, day0, logs)
    assert days.dca_code(route.states[-1], ctx) is None


def test_legacy_state_keeps_plan_dca() -> None:
    """舊紀錄（沒有 dca_set）沿用開始時計畫的定期定額標的。"""
    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    state = daily.today(pid).state
    assert state.dca_set is False and days.dca_code(state, daily.context(pid)) == "0050"


# ---------------------------------------------------------------- 新角色小雅（D-140）


def test_xiaoya_persona_and_daily_details() -> None:
    """小雅（大三、打工）：檔案合法、有每日人生的角色細節，從開始走到模擬。"""
    assert "plan_xiaoya" in [p.id for p in list_personas()]
    persona = load_persona("plan_xiaoya")
    assert persona.title == "小雅｜大三、打工"
    profile = persona.to_profile("t-xiaoya")
    s = calc.summarize(profile, rules()).data
    assert s["surplus"] == 3000 and s["high_interest_count"] == 0
    assert calc.validate_profile(profile, rules()).data["anomalies"] == []
    person = daily_env.load_people("exercises/life/people.yaml")["plan_xiaoya"]
    assert person.city == "tainan" and person.occupation.startswith("大學生")
    pid = ready_for_life("plan_xiaoya")
    daily.start_daily(pid)
    assert daily.today(pid).person.occupation.startswith("大學生")


# ---------------------------------------------------------------- 進度條（D-141）


def test_progress_value_and_stage() -> None:
    """進度依經過時間逼近 95%，不會在完成前到 100%；步驟說明依進度依序出現。"""
    assert widgets.progress_value(0, 8) == 0
    assert 0.55 < widgets.progress_value(8, 8) < 0.65
    assert widgets.progress_value(1000, 8) <= 0.95
    stages = ["a", "b", "c"]
    assert widgets.progress_stage(0.0, stages) == "a"
    assert widgets.progress_stage(0.5, stages) == "b"
    assert widgets.progress_stage(0.95, stages) == "c"


def test_info_card_escapes_html_and_dollar() -> None:
    """報告卡片：文字先跳脫 HTML，$ 換成實體字元（避免被當成 LaTeX）。"""
    html = widgets.info_card_html("<b>標題</b>", "花了 $100 和 $200", value="1,000 元", tone="red")
    assert "&lt;b&gt;" in html and "$" not in html and "fl-card red" in html


def test_allocation_model_still_accepts_old_slots() -> None:
    """舊方案（含額外還債與保費）仍然可以讀取與計算，只是第 4 步不再提供這兩個用途。"""
    old = Allocation(debt_extra=1000, emergency=500)
    assert old.total() == 1500
