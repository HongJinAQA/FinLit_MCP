"""第 4、5 步的提出／採用（docs/spec/architecture_client.md 第 11 節，K9）：對照方案不能選、只提出自己的方案、規劃建議書。

暫存資料庫；不連網。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan import flow, service
from tests.fakes import use_temp_config
from tests.plan_helpers import REASON, legacy_choose, two_scenarios, xiaochen_at


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


@pytest.mark.parametrize("own", [False, True])
def test_contrast_plan_cannot_be_chosen(own: bool) -> None:
    """選定方案槽 2（對照方案）丟出 StepError，狀態不變；客戶模式與 self 模式相同。"""
    pid = xiaochen_at(4, own=own)
    two_scenarios(pid)
    contrast = next(s for s in flow.scenarios(pid) if s["slot"] == flow.ALT_SLOT)
    with pytest.raises(flow.StepError, match="對照方案只供比較，不能選定；請提出你自己設計的方案"):
        flow.choose_scenario(pid, contrast["id"])
    state = flow.load_state(pid)[1]
    assert 4 not in state.completed and state.chosen_scenario_id is None


@pytest.mark.parametrize("own", [False, True])
def test_propose_own_completes_step_four(own: bool) -> None:
    """propose_own 選定方案槽 1、完成第 4 步並前進到第 5 步；研究紀錄的 chosen_slot 為 "1"。"""
    pid = xiaochen_at(4, own=own)
    first = two_scenarios(pid)
    state = flow.propose_own(pid)
    assert state.chosen_scenario_id == first and 4 in state.completed and state.step == 5
    assert state.research["scenarios"]["chosen_slot"] == "1"
    assert [s["role"] for s in flow.scenarios(pid)] == ["own", "contrast"]


def test_propose_own_needs_your_plan_and_the_contrast() -> None:
    """沒有方案槽 1 時請先存好；只有自己的方案（對照方案還沒產生）時照原規則要求至少兩個方案。"""
    pid = xiaochen_at(4)
    with pytest.raises(flow.StepError, match="請先存好你自己的方案"):
        flow.propose_own(pid)
    flow.save_scenario(pid, flow.USER_SLOT, flow.default_allocation(service.require_profile(pid)))
    with pytest.raises(flow.StepError, match="至少要存"):
        flow.propose_own(pid)


def test_old_progress_with_slot_two_still_works() -> None:
    """舊進度：方案槽 2 已選定、第 5 步已完成，讀取時不變（分配、理由），也可以直接開始模擬（D-207）。"""
    pid = xiaochen_at(4)
    two_scenarios(pid)
    contrast = next(s for s in flow.scenarios(pid) if s["slot"] == flow.ALT_SLOT)
    legacy_choose(pid, contrast["id"])
    flow.submit_reason(pid, REASON)
    state = flow.load_state(pid)[1]
    assert state.chosen_scenario_id == contrast["id"] and 5 in state.completed
    assert flow.chosen_allocation(pid) == contrast["allocation"]
    assert state.reason_struct["tradeoff"] == REASON["tradeoff"]
    daily.start_daily(pid)
    assert life.started(pid) and flow.chosen_scenario(pid)["slot"] == flow.ALT_SLOT


def test_step_five_title_by_mode() -> None:
    """第 5 步標題：客戶模式「規劃建議書」、self「我的規劃書」；第 2 步不變。"""
    assert flow.step_title(5, True) == "規劃建議書"
    assert flow.step_title(5, False) == "我的規劃書"
    assert flow.step_title(2, True) == "了解客戶" and flow.step_title(4, True) == flow.step_title(4, False)
