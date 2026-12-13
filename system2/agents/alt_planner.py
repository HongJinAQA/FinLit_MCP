"""方案設計員：第 4 步依使用者的資產與負債提出第二個方案（docs/spec/architecture_daily.md 第 16.3 節）。

- 輸入不含金額（shared/plan/flow.alt_input）；AI 只給五個用途的百分比、名稱與一兩句說明。
- 這裡只呼叫 LLM 並解析 JSON；比例是否合法、換算後是否可行、和使用者的方案是否有差異，
  由 shared/plan/flow.check_alt 檢查，不通過時改用程式配的方案（決策 D-83、D-84）。
"""

import json

from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_alt_v2.md"


def messages(system: str, inp: dict) -> list[dict]:
    """組出訊息：輸入資料放在 <plan_data> 標籤內。"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"<plan_data>\n{wrap_data(json.dumps(inp, ensure_ascii=False))}\n</plan_data>"},
    ]


def propose(inp: dict, llm: LLMFn, prompt: str | None = None) -> tuple[dict | None, list[str], LLMUsage]:
    """請 LLM 提出第二個方案；回傳（解析後的 JSON 或 None, 失敗原因, 用量）。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    result = llm(messages(system, inp), None, "none")
    usage.add(result)
    try:
        return _json_object(result.text), [], usage
    except ValueError as exc:
        return None, [f"無法解析：{exc}"], usage
