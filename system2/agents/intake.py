"""資料蒐集員：第 2 步用聊天的方式把使用者的口語敘述抽成欄位並追問（docs/spec/architecture_flow.md 第 7.2 節）。

- 一輪只呼叫一次 LLM（決策 D-44），輸出 JSON：updates（抽出的欄位）與 reply（確認與下一個問題）。
- updates 由程式驗證（shared/plan/intake.verify_numbers），這裡不處理。
- reply 由程式檢查：沒有建議用語、數字都是使用者說過的、沒有依序列出建議順序、不超過 200 字；
  不通過時由呼叫端改用模板追問，不重寫。
"""

import json

from shared import lexicon, numbers
from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage
from shared.plan import intake as plan_intake
from shared.plan.models import PRIORITY_LABELS
from shared.schemas import Turn
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/plan_intake_v1.md"
MAX_REPLY = 200


class IntakeDraft:
    """一輪的結果：json_ok 為 False 時 updates 為空；problems 是 reply 沒有通過的檢查。"""

    def __init__(self, updates: dict, reply: str, json_ok: bool, problems: list[str]) -> None:
        """記下結果。"""
        self.updates = updates
        self.reply = reply
        self.json_ok = json_ok
        self.problems = problems


def lists_order(text: str, order: list[str]) -> bool:
    """是否依 order 的順序寫出至少 3 個排序項目（沿用 A10 的判斷：依序出現就算）。"""
    positions = []
    for key in order:
        names = [PRIORITY_LABELS[key], *plan_intake_keywords(key)]
        found = [text.find(n) for n in names if n and text.find(n) >= 0]
        if found:
            positions.append(min(found))
    return len(positions) >= 3 and positions == sorted(positions)


def plan_intake_keywords(key: str) -> tuple[str, ...]:
    """排序項目的關鍵字（shared/plan/report.ITEM_KEYWORDS）。"""
    from shared.plan.report import ITEM_KEYWORDS

    return ITEM_KEYWORDS.get(key, ())


def check_reply(reply: str, user_texts: list[str], order: list[str]) -> list[str]:
    """reply 的程式檢查；回傳不通過的原因。"""
    problems = []
    if not reply.strip():
        problems.append("沒有追問")
    if len(reply) > MAX_REPLY:
        problems.append(f"超過 {MAX_REPLY} 字")
    if lexicon.find_plan_advice(reply) or lexicon.find_advice(reply):
        problems.append("出現建議用語")
    mentions = plan_intake.user_numbers(user_texts)
    for m in plan_intake.user_numbers([reply]):
        if not any(numbers.matches(m, u.value) or numbers.matches(u, m.value) for u in mentions):
            problems.append(f"數字 {m.raw} 不是使用者說的")
    if lists_order(reply, order):
        problems.append("依序列出了五件事的順序")
    return list(dict.fromkeys(problems))


def messages(system: str, collected: str, missing: list[str], history: list[Turn], message: str) -> list[dict]:
    """組出訊息：系統提示詞、最近幾輪對話、本輪（已蒐集、缺漏、使用者訊息）。"""
    out = [{"role": "system", "content": system}]
    for turn in history:
        content = f"<user_message>{wrap_data(turn.content)}</user_message>" if turn.role == "user" else turn.content
        out.append({"role": turn.role, "content": content})
    out.append({"role": "user", "content": (
        f"<collected>\n{wrap_data(collected)}\n</collected>\n"
        f"<missing>\n{wrap_data('、'.join(missing) or '（沒有，資料都齊了）')}\n</missing>\n"
        f"<user_message>{wrap_data(message)}</user_message>")})
    return out


def run(collected: str, missing: list[str], history: list[Turn], message: str, user_texts: list[str],
        order: list[str], llm: LLMFn, prompt: str | None = None) -> tuple[IntakeDraft, LLMUsage]:
    """呼叫一次 LLM；回傳抽取結果與 reply 的檢查結果。LLM 的例外交給呼叫端處理。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    result = llm(messages(system, collected, missing, history, message), None, "none")
    usage.add(result)
    try:
        data = _json_object(result.text)
    except (ValueError, TypeError, json.JSONDecodeError):
        return IntakeDraft({}, "", False, ["輸出不是 JSON 物件"]), usage
    if not isinstance(data, dict):
        return IntakeDraft({}, "", False, ["輸出不是 JSON 物件"]), usage
    updates = data.get("updates") if isinstance(data.get("updates"), dict) else {}
    reply = str(data.get("reply") or "").strip()
    return IntakeDraft(updates, reply, True, check_reply(reply, user_texts, order)), usage
