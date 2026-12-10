"""取捨草擬員：第 5 步替使用者草擬「這個方案放棄了什麼，或要承擔什麼風險」（docs/spec/architecture_daily.md 第 16.4 節）。

- 輸入不含金額（shared/plan/flow.tradeoff_input），兩個方案的比較與差距由程式先算好。
- 這裡只呼叫 LLM 並解析 JSON；長度、投資建議用語與數字由 shared/plan/flow.check_tradeoff 檢查，
  不通過時改用程式的草稿（決策 D-88）。
"""

import json

from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_tradeoff_v1.md"


def messages(system: str, inp: dict) -> list[dict]:
    """組出訊息：輸入資料放在 <plan_data> 標籤內。"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"<plan_data>\n{wrap_data(json.dumps(inp, ensure_ascii=False))}\n</plan_data>"},
    ]


def draft(inp: dict, llm: LLMFn, prompt: str | None = None) -> tuple[str | None, list[str], LLMUsage]:
    """請 LLM 草擬取捨；回傳（草稿文字或 None, 失敗原因, 用量）。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    result = llm(messages(system, inp), None, "none")
    usage.add(result)
    try:
        text = _json_object(result.text).get("tradeoff")
    except ValueError as exc:
        return None, [f"無法解析：{exc}"], usage
    if not isinstance(text, str) or not text.strip():
        return None, ["沒有 tradeoff 欄位"], usage
    return text.strip(), [], usage
