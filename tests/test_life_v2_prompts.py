"""規則版本 2 的第 6 步教練與年終評等提示詞（docs/spec/architecture_client.md 第 6.6、6.7 節；不連網）。"""

import json

import pytest

from shared import db
from shared.config import PROJECT_ROOT, LifeSettings, LifeV2Settings, load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import life_prepare, plan_answer
from system2.agents import life_reviewer
from tests.fakes import FakeLLM
from tests.life_v2_helpers import finish_year

SPEC = PROJECT_ROOT / "docs/spec/architecture_client.md"
V2, V3 = "system2/prompts/life_coach_v2.md", "system2/prompts/life_coach_v3.md"


@pytest.mark.parametrize(("section", "name"), [("### 6.6", "life_coach_v3"), ("### 6.7", "life_review_v3")])
def test_prompt_files_match_the_spec(section: str, name: str) -> None:
    """提示詞檔和規格第 6 節的原文完全相同（規格檔只在本機，沒有時略過）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    text = SPEC.read_text(encoding="utf-8")
    body = text[text.index(section):].split("```text\n", 1)[1].split("```", 1)[0]
    assert (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8") == body


def test_config_points_to_version_three() -> None:
    """設定檔與預設值一致：客戶用 life_coach_v3、版本 2 年終用 life_review_v3，其他維持 v2。"""
    cfg = load_config().life
    assert cfg.coach_prompt_file == V2 and cfg.client_coach_prompt_file == V3 == LifeSettings().client_coach_prompt_file
    assert cfg.review_prompt_file.endswith("life_review_v2.md")
    assert cfg.v2.review_prompt_file == LifeV2Settings().review_prompt_file == "system2/prompts/life_review_v3.md"
