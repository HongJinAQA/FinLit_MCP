"""季度會議摘要員（docs/spec/architecture_client.md 第 13.3–13.5 節）：客戶模式由督導對規劃師、self 模式由教練對本人
寫一段本季摘要並提出 1–2 個問題，不說應該維持或調整。

輸入只有 get_quarter_review 的 brief view（經 MCP，只有 D）與 Coordinator 直接交給的規劃書理由（不經 MCP，D-74、D-183）。
要通過程式檢查（D-196）才採用；不通過時把原因回饋給模型重寫 1 次，仍不通過就用範本（FALLBACK）。
"""

import json

from pydantic import BaseModel, Field, ValidationError

from shared import lexicon, numbers
from shared.life.scoring import FLAG_WORDS
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

QUESTION_MAX = 80
REASON_KEYS = ("goal", "scenario_why", "tradeoff")
TRADEOFF_CHARS = 40          # 範本引用取捨的字數
NO_FLAGS = "沒有落差"
DECIDE_WORDS = ("應該維持", "應該調整", "建議維持", "建議調整", "最好維持", "最好調整", "不用調整", "需要調整", "必須調整",
                "維持比較好", "調整比較好")
FORECAST_WORDS = ("會漲", "會跌", "反彈", "回升", "看好", "看壞")
QUESTION_ENDS = ("？", "?")
TEMPLATE_NOTE = "（AI 暫時無法使用，以下為系統依本季數字整理的摘要）"


class MeetingBrief(BaseModel):
    """季度會議摘要；source 為 llm 或 template。"""

    summary: str = Field(min_length=1, max_length=300)
    questions: list[str] = Field(min_length=1, max_length=2)
    source: str = "llm"
    attempts: int = 0
    failed_checks: list[str] = []


def plan_doc(client: bool) -> str:
    """規劃書的稱呼：客戶模式為「規劃建議書」，self 為「規劃書」。"""
    return "規劃建議書" if client else "規劃書"


def has_reason(reason: dict) -> bool:
    """有沒有可以對照的規劃書理由。"""
    return any(str(reason.get(k) or "").strip() for k in REASON_KEYS)


def must_mention(inp: dict) -> list[str]:
    """摘要一定要提到的落差文字（get_quarter_review 的 flags）。"""
    return [str(f.get("label", "")) for f in inp.get("flags") or [] if isinstance(f, dict)]


def _texts(brief: MeetingBrief) -> list[str]:
    """所有要檢查的文字。"""
    return [brief.summary, *brief.questions]


def count_numbers(brief: MeetingBrief) -> int:
    """摘要與問題中需要查核的數字數（畫面的「數字已查核 n/n」）。"""
    return sum(len(numbers.extract_numbers(text)) for text in _texts(brief))


def check(brief: MeetingBrief, inp: dict, reason: dict, blind_terms: list[str], client: bool) -> list[str]:
    """程式檢查（Audit，第 13.4 節）；回傳不通過的原因，空清單代表通過。"""
    problems: list[str] = []
    if not 1 <= len(brief.questions) <= 2:
        problems.append("questions 要 1 到 2 個")
    for q in brief.questions:
        if not q.strip().endswith(QUESTION_ENDS) or len(q.strip()) > QUESTION_MAX:
            problems.append(f"每個問題要以「？」結尾、{QUESTION_MAX} 字以內：{q}")
    allowed = numbers.numbers_in_data(inp) + numbers.numbers_in_data(reason)
    raw = "cash" in inp                         # 有 R 時工具結果才有金額欄位
    for text in _texts(brief):
        for m in numbers.extract_numbers(text):
            if not any(numbers.matches(m, v, rel_tol=0.01, money_abs=1.0) for v in allowed):
                problems.append(f"數字 {m.raw} 不在資料中")
            elif not raw and (m.unit == "money" or (m.unit == "plain" and abs(m.value) >= 1000 and m.counter is None)):
                problems.append(f"不得寫出金額：{m.raw}")
        decided = [w for w in DECIDE_WORDS if w in text]
        if decided:
            problems.append(f"不要替使用者決定維持或調整：{'、'.join(decided)}")
        if lexicon.find_advice(text):
            problems.append("不得推薦商品、標的或買賣時點")
        forecast = [w for w in FORECAST_WORDS if w in text]
        if forecast:
            problems.append(f"不要預測行情：{'、'.join(forecast)}")
        leaked = [t for t in blind_terms if t and t in text]
        if leaked:
            problems.append(f"不得出現真實代號、名稱或年份：{'、'.join(leaked)}")
    for flag in inp.get("flags") or []:
        words = FLAG_WORDS.get(flag.get("key"), ())     # type: ignore[call-overload]
        if words and not any(w in brief.summary for w in words):
            problems.append(f"summary 要提到落差：{flag.get('label')}")
    if has_reason(reason) and plan_doc(client) not in brief.summary:
        problems.append(f"summary 要用「你在{plan_doc(client)}寫…」對照理由")
    return list(dict.fromkeys(problems))


def _months(value: float | None) -> str:
    """月數（小數一位）；沒有資料時為「—」。"""
    return "—" if value is None else f"{value:.1f}"


def template(inp: dict, reason: dict, client: bool) -> MeetingBrief:
    """FALLBACK（第 13.5 節）：只陳述資料，不提問以外的建議；不呼叫 LLM。"""
    target = inp.get("emergency_target_months")
    rate = inp.get("savings_rate_avg")
    parts = [f"這一季預備金 {_months(inp.get('emergency_months_start'))} → {_months(inp.get('emergency_months_now'))} 個月"
             f"（目標 {'—' if target is None else f'{target:g}'} 個月），平均儲蓄率 {'—' if rate is None else f'{rate * 100:.0f}%'}。"]
    labels = must_mention(inp)
    parts.append(f"這一季的落差：{'、'.join(labels)}。" if labels else "這一季沒有落差。")
    tradeoff = str(reason.get("tradeoff") or "").strip()
    if tradeoff:
        parts.append(f"你在{plan_doc(client)}寫的取捨是：「{tradeoff[:TRADEOFF_CHARS]}」。")
    question = f"{labels[0]}，和你當初接受的取捨一樣嗎？" if labels else "這一季的數字和你當初的想法一致嗎？"
    return MeetingBrief(summary="".join(parts)[:300], questions=[question], source="template")


def _messages(system: str, inp: dict, reason: dict) -> list[dict]:
    """系統區為提示詞；使用者區的資料都包在資料標籤內。"""
    labels = must_mention(inp)
    content = (f"<quarter_review>\n{wrap_data(json.dumps(inp, ensure_ascii=False))}\n</quarter_review>\n"
               f"<plan_reason>\n{wrap_data(json.dumps(reason, ensure_ascii=False))}\n</plan_reason>\n"
               f"<must_mention>\n{wrap_data('、'.join(labels) or NO_FLAGS)}\n</must_mention>")
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def brief(inp: dict, reason: dict, llm: LLMFn, blind_terms: list[str], prompt: str,
          client: bool, max_attempts: int = 2) -> tuple[MeetingBrief, LLMUsage]:
    """請 LLM 寫摘要並做程式檢查；不通過時回饋重寫，最多 max_attempts 次；仍不通過時回傳範本。"""
    usage = LLMUsage()
    messages = _messages(prompt, inp, reason)
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        result = llm(messages, None, "none")
        usage.add(result)
        try:
            candidate = MeetingBrief.model_validate({**_json_object(result.text or ""), "source": "llm", "attempts": attempt,
                                                     "failed_checks": []})
        except (ValueError, ValidationError, TypeError):
            problems = ["輸出不是符合格式的 JSON 物件（summary 300 字以內、questions 1 到 2 個）"]
        else:
            problems = check(candidate, inp, reason, blind_terms, client)
            if not problems:
                return candidate, usage
        messages = messages + [{"role": "assistant", "content": result.text or ""},
                               {"role": "user", "content": "上一版沒有通過檢查，請修正後重新輸出完整的 JSON：\n- "
                                                           + "\n- ".join(problems)}]
    fallback = template(inp, reason, client)
    fallback.attempts = max_attempts
    fallback.failed_checks = problems
    return fallback, usage
