"""規劃書評分員：依評分表評估使用者在第 6 步寫下的理由（docs/spec/architecture_plan.md 第 7.1、7.5 節）。

輸出不是合法 JSON 或分數超出範圍時回傳 None，由畫面改用規則評分（shared/plan/flow.rule_grade_reason）。
"""

import json

from pydantic import BaseModel, Field, ValidationError

from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_grader_v1.md"


class ReasonGrade(BaseModel):
    """理由的評分（每項 0–2 分）。"""

    priority: int = Field(ge=0, le=2)
    numbers: int = Field(ge=0, le=2)
    tradeoff: int = Field(ge=0, le=2)
    feedback: str = Field(min_length=1, max_length=300)
    by: str = "llm"


def grade_reason(summary: dict, reason: str, llm: LLMFn, prompt: str | None = None) -> tuple[ReasonGrade | None, LLMUsage]:
    """請 LLM 依評分表評分；無法解析時回傳 (None, 用量)。summary 只放衍生數值與建議順序。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": (
            f"<plan_summary>\n{wrap_data(json.dumps(summary, ensure_ascii=False))}\n</plan_summary>\n"
            f"<reason>\n{wrap_data(reason)}\n</reason>"
        )},
    ]
    result = llm(messages, None, "none")
    usage.add(result)
    try:
        return ReasonGrade.model_validate({**_json_object(result.text), "by": "llm"}), usage
    except (ValueError, ValidationError):
        return None, usage
