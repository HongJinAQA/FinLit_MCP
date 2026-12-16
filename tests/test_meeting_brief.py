"""季度會議摘要員與季度自我檢視（docs/spec/architecture_client.md 第 13 節；假的 LLM、暫存資料庫，不連網）。"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import PROJECT_ROOT, LifeSettings, load_config
from shared.plan import capability
from shared.plan import service as plan_service
from system2 import plan_answer
from tests.s2_helpers import setup_s2, teardown_s2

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
