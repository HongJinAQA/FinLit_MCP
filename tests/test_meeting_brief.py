"""季度會議摘要員與季度自我檢視（docs/spec/architecture_client.md 第 13 節；假的 LLM、暫存資料庫，不連網）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from servers.plan_common import HELPER_PURPOSES, HIDDEN_AMOUNT
from shared import db
from shared.config import PROJECT_ROOT, LifeSettings, load_config
from shared.life import daily_service as daily
from shared.life.models import MeetingInput
from shared.plan import capability, flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import plan_answer
from tests.life_v2_helpers import service_step
from tests.plan_helpers import REASON, finish_data, ready_for_life, self_xiaochen, two_scenarios
from tests.s2_helpers import setup_s2, teardown_s2

AMOUNT = re.compile(r"\d[\d,]*\s*元|(?<![\d.])[1-9]\d{3,}(?![\d.])|\d,\d{3}")
SPEC = PROJECT_ROOT / "docs/spec/architecture_client.md"
CLIENT_PROMPT, SELF_PROMPT = "system2/prompts/meeting_brief_v1.md", "system2/prompts/meeting_brief_self_v1.md"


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


# ---------------------------------------------------------------- 提示詞與設定


@pytest.mark.parametrize("name", ["meeting_brief_v1", "meeting_brief_self_v1"])
def test_prompt_files_match_the_spec(name: str) -> None:
    """提示詞檔和規格第 17 節的原文完全相同（規格檔只在本機，沒有時略過；第 18 節的比對樣式）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    spec = SPEC.read_text(encoding="utf-8")
    found = re.search(rf"^### 17\.\d+ system2/prompts/{name}\.md\n```text\n(.*?)^```$", spec, re.S | re.M)
    assert found is not None
    assert (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8") == found.group(1)


def test_config_points_to_meeting_brief_prompts() -> None:
    """config.yaml 與 LifeSettings 的預設值一致：客戶用 meeting_brief_v1、self 用 meeting_brief_self_v1。"""
    cfg, default = load_config().life, LifeSettings()
    assert cfg.meeting_brief_prompt_file == default.meeting_brief_prompt_file == CLIENT_PROMPT
    assert cfg.meeting_brief_self_prompt_file == default.meeting_brief_self_prompt_file == SELF_PROMPT
    assert all((PROJECT_ROOT / f).exists() for f in (CLIENT_PROMPT, SELF_PROMPT))


# ---------------------------------------------------------------- 保存（第 13.6 節）


def test_brief_storage_never_overwrites_and_is_deleted_with_life_data() -> None:
    """同一季只存第一份；delete_life_data（重新開始模擬）與 delete_plan_data 一併刪除。"""
    from shared import db

    db.save_meeting_brief("p1", 1, {"quarter": 1, "summary": "第一份"})
    db.save_meeting_brief("p1", 1, {"quarter": 1, "summary": "第二份"})
    db.save_meeting_brief("p1", 2, {"quarter": 2, "summary": "第二季"})
    db.save_meeting_brief("p2", 1, {"quarter": 1, "summary": "別人的"})
    assert db.get_meeting_brief("p1", 1)["summary"] == "第一份" and db.get_meeting_brief("p1", 3) is None
    assert [b["summary"] for b in db.list_meeting_briefs("p1")] == ["第一份", "第二季"]
    db.delete_life_data("p1")
    assert db.list_meeting_briefs("p1") == [] and db.get_meeting_brief("p2", 1) is not None
    db.delete_plan_data("p2")
    assert db.get_meeting_brief("p2", 1) is None


# ---------------------------------------------------------------- 共用


def _cap(pid: str, levels: list[str]) -> str:
    """模擬財務人生那一步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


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


def _started(persona: str = "plan_amei", raw: bool = False) -> str:
    """開始新的模擬（固定的一年）；預設拿掉 R。persona 為 "self" 時用自己的數字。"""
    pid = _self_ready() if persona == "self" else ready_for_life(persona, f"brief-{persona}")
    plan_service.set_consent(pid, plan_service.CONSENT_RAW, raw)
    daily.start_daily(pid, "0050")
    return pid


def _to_meeting(pid: str, quarter: int = 1, meeting: MeetingInput | None = None) -> daily.TodayView:
    """走到第 quarter 次會議（同一天的選擇題先完成）。"""
    while True:
        view = daily.today(pid)
        if view.state.meeting == quarter and view.state.pending is None:
            return view
        assert service_step(pid, -2, meeting)


# ---------------------------------------------------------------- get_quarter_review 的 brief view（第 13.1 節）


def test_brief_view_adds_client_and_previous_flags_without_amounts() -> None:
    """brief：客戶模式加 client；previous 每項有落差文字與 prepaid、不含理由；沒有 R 時不含金額；
    存取紀錄的 caller 為 meeting_brief、用途為會議摘要員。"""
    pid = _started("plan_amei")
    _to_meeting(pid, 2, MeetingInput(decision="keep", reason="祕密理由 12,345 元"))
    plain = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"])).data
    data = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), caller="meeting_brief", view="brief").data
    assert "client" not in plain and plain["previous"] == [{"quarter": 1, "decision": "keep"}]
    assert data["client"] == "阿美" and data["quarter"] == 2
    record = daily.today(pid).state.meetings[0]
    assert data["previous"] == [{"quarter": 1, "decision": "keep", "prepaid": False,
                                 "flags": [daily.meetings.FLAG_LABELS[f] for f in record.flags]}]
    assert {k: v for k, v in data.items() if k not in ("client", "previous")} == \
        {k: v for k, v in plain.items() if k != "previous"}
    assert "祕密理由" not in str(data) and not AMOUNT.search(str(data)) and "cash" not in data
    row = db.list_plan_access(pid)[0]
    assert (row["tool"], row["caller"], row["level"], row["purpose"]) == \
        ("get_quarter_review", "meeting_brief", "D", HELPER_PURPOSES["meeting_brief"])


def test_brief_view_in_self_mode_has_no_client() -> None:
    """self 模式的 brief 沒有 client 欄位，也沒有「客戶」字樣。"""
    pid = _started("self")
    _to_meeting(pid, 1)
    data = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), caller="meeting_brief", view="brief").data
    assert "client" not in data and data["previous"] == [] and "客戶" not in str(data)
