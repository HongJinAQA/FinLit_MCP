"""財務分析員：第 3 步把程式算出的指標寫成白話的初步分析報告（docs/spec/architecture_flow.md 第 8.4 節）。

AI 只描述現況，不給建議（R2）。輸出要通過程式檢查才採用：七個指標各寫一段、數字都在輸入資料中、
沒有規劃建議或投資建議用語、長度上限。不通過時把原因回饋給模型重寫 1 次；仍不通過就用程式的範本報告。
"""

import json

from pydantic import BaseModel, Field, ValidationError

from shared import lexicon, numbers
from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from shared.plan.calc import REPORT_KEYS
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_report_v1.md"
ITEM_MAX = 200
OVERVIEW_MAX = 300


class ReportItem(BaseModel):
    """一項指標的說明。"""

    key: str
    text: str = Field(min_length=1)


class AIReport(BaseModel):
    """AI 報告的格式。"""

    overview: str = Field(min_length=1)
    items: list[ReportItem]
    ranking_note: str = Field(min_length=1)
    closing: str = Field(min_length=1)


def matches_ratio(m: numbers.NumberMention, v: float) -> bool:
    """報告的數字比對：百分比只和比率本身比（680% 對 6.8），不像 numbers.matches 也接受 v ÷ 100。

    numbers.matches 為了 API 以 % 為單位的殖利率，也會把 6.8 當成 6.8%；報告的指標都是比率，
    那樣會讓「負債比 6.8%」（實際是 680%）通過檢查（F5 連線測試發現）。
    """
    if m.unit != "percent":
        return numbers.matches(m, v, rel_tol=0.01, money_abs=1.0)
    return abs(abs(m.value) - abs(v)) <= numbers.tolerance(m, v, 0.01, 1.0)


def _texts(report: AIReport) -> list[str]:
    """所有要檢查的文字。"""
    return [report.overview, report.ranking_note, report.closing, *[i.text for i in report.items]]


def check(report: AIReport, inp: dict) -> list[str]:
    """程式檢查（規格第 8.4 節）；回傳不通過的原因（空清單代表通過）。"""
    problems: list[str] = []
    keys = [i.key for i in report.items]
    if sorted(keys) != sorted(REPORT_KEYS):
        missing = [k for k in REPORT_KEYS if k not in keys]
        extra = [k for k in keys if k not in REPORT_KEYS or keys.count(k) > 1]
        problems.append("items 要剛好涵蓋每個 key 各一次" + (f"；缺少 {'、'.join(missing)}" if missing else "")
                        + (f"；多出或重複 {'、'.join(dict.fromkeys(extra))}" if extra else ""))
    if len(report.overview) > OVERVIEW_MAX:
        problems.append(f"overview 超過 {OVERVIEW_MAX} 字")
    if any(len(t) > ITEM_MAX for t in [report.ranking_note, report.closing, *[i.text for i in report.items]]):
        problems.append(f"每一段不能超過 {ITEM_MAX} 字")
    allowed = numbers.numbers_in_data(inp)
    for text in _texts(report):
        for m in numbers.extract_numbers(text):
            if not any(matches_ratio(m, v) for v in allowed):
                problems.append(f"數字 {m.raw} 不在資料中")
        hits = lexicon.find_plan_advice(text) + lexicon.find_advice(text)
        if hits:
            problems.append(f"只描述現況，不能寫「{hits[0].text}」這類告訴使用者該怎麼做的話")
    return list(dict.fromkeys(problems))


def messages(system: str, inp: dict) -> list[dict]:
    """組出訊息：輸入資料全部放在資料標籤內。"""
    content = "\n".join(f"<{key}>\n{wrap_data(json.dumps(inp[key], ensure_ascii=False))}\n</{key}>"
                        for key in ("metrics", "goals", "ranking", "worries"))
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def write(inp: dict, llm: LLMFn, prompt: str | None = None, max_attempts: int = 2) -> tuple[dict | None, list[str],
                                                                                              LLMUsage]:
    """請 LLM 寫報告並做程式檢查；不通過時回饋重寫，最多 max_attempts 次。

    回傳（通過的報告 dict 或 None, 最後一次不通過的原因, 用量）；None 時由呼叫端改用範本報告。
    LLM 的例外交給呼叫端處理。
    """
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    msgs = messages(system, inp)
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        result = llm(msgs, None, "none")
        usage.add(result)
        try:
            candidate = AIReport.model_validate(_json_object(result.text))
        except (ValueError, ValidationError, TypeError):
            problems = ["輸出不是符合格式的 JSON 物件"]
        else:
            problems = check(candidate, inp)
            if not problems:
                order = {k: i for i, k in enumerate(REPORT_KEYS)}
                data = candidate.model_dump()
                data["items"] = sorted(data["items"], key=lambda i: order[i["key"]])
                return {**data, "source": "llm", "attempts": attempt, "failed_checks": []}, [], usage
        msgs = msgs + [{"role": "assistant", "content": result.text or ""},
                       {"role": "user", "content": "上一版沒有通過檢查，請修正後重新輸出完整的 JSON：\n- "
                                                   + "\n- ".join(problems)}]
    return None, problems, usage
