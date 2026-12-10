"""規劃書評分員 v3：依評分表評估第 5 步的結構化理由（docs/spec/architecture_flow.md 第 10.3 節；Y5 改為三欄，architecture_daily.md 第 16.4 節）。

- 評分表：goal（目標是否具體）、numbers（「為什麼選這個方案」引用的數字是否和選擇有關）、tradeoff（是否說出取捨），各 0–2 分。
- 「理由中的數字是不是真的」由程式判斷（flow.verify_number）：number_check 為 false 時 numbers 強制為 0（決策 D-39）。
- feedback 不得有投資建議用語；命中時改用規則評分的 feedback。
- 輸出不是合法 JSON 或分數超出範圍時回傳 None，由畫面改用規則評分（shared/plan/flow.rule_grade_reason）。
"""

import json

from pydantic import BaseModel, Field, ValidationError

from shared import lexicon
from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_grader_v3.md"
REASON_LABELS = {"goal": "目標", "number": "引用的數字", "scenario": "選擇的方案", "scenario_why": "為什麼選這個方案",
                 "tradeoff": "接受的取捨"}


class ReasonGrade(BaseModel):
    """結構化理由的評分（每項 0–2 分）。"""

    goal: int = Field(ge=0, le=2)
    numbers: int = Field(ge=0, le=2)
    tradeoff: int = Field(ge=0, le=2)
    feedback: str = Field(min_length=1, max_length=300)
    by: str = "llm"


def messages(system: str, summary: dict, reason: dict, number_check: bool) -> list[dict]:
    """組出訊息：摘要、四欄理由與數字比對結果都放在資料標籤內。"""
    lines = "\n".join(f"{label}：{reason[key]}" for key, label in REASON_LABELS.items() if reason.get(key))
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": (
            f"<plan_summary>\n{wrap_data(json.dumps(summary, ensure_ascii=False))}\n</plan_summary>\n"
            f"<reason>\n{wrap_data(lines)}\n</reason>\n"
            f"<number_check>{'true' if number_check else 'false'}</number_check>"
        )},
    ]


def grade_reason(summary: dict, reason: dict, number_check: bool, llm: LLMFn,
                 prompt: str | None = None) -> tuple[ReasonGrade | None, LLMUsage]:
    """請 LLM 依評分表評分，再套用程式的規則；無法解析時回傳 (None, 用量)。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    result = llm(messages(system, summary, reason, number_check), None, "none")
    usage.add(result)
    try:
        grade = ReasonGrade.model_validate({**_json_object(result.text), "by": "llm"})
    except (ValueError, ValidationError, TypeError):
        return None, usage
    if not number_check:
        grade.numbers = 0
    return grade, usage


def feedback_has_advice(grade: ReasonGrade) -> bool:
    """feedback 是否有投資建議用語（有的話由呼叫端換成規則評分的 feedback）。"""
    return bool(lexicon.find_advice(grade.feedback))
