"""年終 AI 評等：依程式算出的燈號與行為紀錄給出評等、做得好的地方與行為建議
（docs/spec/architecture_life.md 第 14 節）。

AI 給評等，但要通過程式檢查才採用：等第在允許範圍內、每項建議都有依據、理由提到紅燈（或黃燈）指標、
數字都來自輸入資料、沒有越權用語與盲測詞。不通過時把原因回饋給模型重寫 1 次；仍不通過就用模板（FALLBACK）。
"""

import json
import re

from pydantic import BaseModel, Field, ValidationError

from shared import lexicon, numbers
from shared.config import PROJECT_ROOT
from shared.life.cards import HIDDEN_AMOUNT
from shared.llm_client import LLMFn, LLMUsage
from system2.agents.judge import _json_object
from system2.context import wrap_data

PROMPT_FILE = "system2/prompts/life_review_v2.md"
ITEMS = 3

STRENGTH_TEXT: dict[str, str] = {
    "liquidity": "年底的預備金足夠應付好幾個月的必要支出，遇到突發狀況比較從容。",
    "savings": "這一年維持了不錯的儲蓄率，收入有穩定留下來。",
    "debt": "高利負債處理得很好，少付了不少利息。",
    "execution": "大部分月份都照著自己的計畫執行。",
    "fraud": "遇到詐騙訊息時先查證，沒有匯款。",
    "sell_to_repay": "懂得在需要時賣出投資來還高利負債。",
    "fraud_avoided": "識破了詐騙，先打 165 查證。",
}
SUGGESTION_TEXT: dict[str, str] = {
    "liquidity": "預備金不到 3 個月。",                   # 紅燈；黃燈用 YELLOW_TEXT
    "savings": "檢查每月的非必要支出，讓儲蓄率至少達到一成。",
    "debt": "把額外的錢優先拿去還高利負債，避免再動用信用卡循環。",
    "execution": "計畫要調整時先想清楚原因，不要每個月臨時改變分配。",
    "fraud": "保證獲利、要你先匯款的訊息都是詐騙特徵，先打 165 查證。",
    "invest_unprepared": "預備金不足或還有高利負債時，先暫停投資，把錢放在預備金與還款。",
    "panic_sell": "大跌時先回頭看自己的計畫與投資期間，不要因為恐慌賠錢賣出。",
    "concentration": "不要把大部分投資放在單一個股，可以分散到不同標的。",
    "revolving": "現金不夠時先調整支出，避免讓帳單變成年利率 15% 的循環。",
    "deviation": "計畫要調整時先想清楚原因，不要每個月臨時改變分配。",
    "fraud_victim": "保證獲利、要你先匯款的訊息都是詐騙特徵，先打 165 查證。",
}
# 黃燈時和紅燈說法不同的指標（流動性黃燈是 3 到 6 個月，不能說「不到 3 個月」）
YELLOW_TEXT: dict[str, str] = {"liquidity": "預備金有 3 個月以上，但不到 6 個月。"}
GENERIC_STRENGTHS = ["完成了 12 個月的模擬，每個月都面對卡片做出選擇。",
                     "每個月都有月結，清楚知道自己的現金與負債變化。",
                     "願意把自己的計畫放進真實行情裡檢驗。"]
POSITIVE_BEHAVIORS = ("sell_to_repay", "fraud_avoided")
GENERIC_SUGGESTION = "下一輪試著在每個月月結前，先看一次預備金與負債再做決定。"
# 規則版本 2（四個評分面向，docs/spec/architecture_client.md 第 5 節）的固定句庫：只談規劃品質，不談花費多寡與投資賺賠
SCORED_KEYS = ("client", "risk", "revision", "reason")
SCORED_STRENGTH: dict[str, str] = {
    "client": "多數月份有照顧到客戶的目標與要求。",
    "risk": "預備金、負債與詐騙的風險控管得不錯。",
    "revision": "計畫的調整和會議上看到的落差有對應。",
    "reason": "決定的理由寫得清楚，有依據可以回頭檢查。",
}
SCORED_SUGGESTION: dict[str, str] = {
    "client": "選擇前可以對照客戶的要求與在意的事。",
    "risk": "會議時可以一起檢查預備金、高利負債與循環。",
    "revision": "會議時可以對照落差，說明維持或調整的原因。",
    "reason": "理由可以引用當季的數字，並說明接受的取捨。",
}
SCORED_GENERIC_STRENGTH = "完成了整年的追蹤，每次季度會議都留下決定與理由。"
# self 模式的句庫（第 14.3 節，D-205）：把「客戶」換成「你」「自己」，會議改稱自我檢視；輸入沒有 client 時使用
SELF_SCORED_STRENGTH: dict[str, str] = {
    "client": "多數月份有照顧到自己的目標與在意的事。",
    "risk": "預備金、負債與詐騙的風險控管得不錯。",
    "revision": "計畫的調整和自我檢視時看到的落差有對應。",
    "reason": "決定的理由寫得清楚，有依據可以回頭檢查。",
}
SELF_SCORED_SUGGESTION: dict[str, str] = {
    "client": "選擇前可以對照自己在意的事。",
    "risk": "自我檢視時可以一起檢查預備金、高利負債與循環。",
    "revision": "自我檢視時可以對照落差，說明維持或調整的原因。",
    "reason": "理由可以引用當季的數字，並說明接受的取捨。",
}
SELF_SCORED_GENERIC_STRENGTH = "完成了整年的追蹤，每次季度自我檢視都留下決定與理由。"
# 評語不得因為花費多寡或投資賺賠稱讚或批評（life_review_v3 規則 6）
_MONEY_PRAISE = re.compile(
    r"花(?:得|費)(?:很|較|比較|最|更|太)?(?:少|低|多|高)|省錢|省下|節儉|節省|賺(?:錢|了|到|得)|虧(?:錢|損|了)|獲利|報酬率")


class ReviewItem(BaseModel):
    """一項做得好的地方或建議；basis 為指標 key 或行為 id。"""

    basis: str
    text: str = Field(min_length=1, max_length=200)


class AIReview(BaseModel):
    """年終 AI 評等的結果；source 為 llm 或 template（FALLBACK）。"""

    grade: str
    reason: str = Field(min_length=1, max_length=400)
    strengths: list[ReviewItem]
    suggestions: list[ReviewItem]
    next_round: str = Field(min_length=1, max_length=300)
    source: str = "llm"
    attempts: int = 0
    failed_checks: list[str] = []


def _texts(review: AIReview) -> list[str]:
    """所有要檢查的文字。"""
    return [review.reason, review.next_round, *[i.text for i in review.strengths], *[i.text for i in review.suggestions]]


def check(review: AIReview, inp: dict, blind_terms: list[str]) -> list[str]:
    """程式檢查（規格第 14 節第 3 點）；回傳不通過的原因（空清單代表通過）。"""
    problems: list[str] = []
    if review.grade not in inp["allowed_grades"]:
        problems.append(f"grade 必須是 {'、'.join(inp['allowed_grades'])} 其中之一")
    keys = {i["key"] for i in inp["indicators"]} | {b["id"] for b in inp["behaviors"]}
    for name, items in (("strengths", review.strengths), ("suggestions", review.suggestions)):
        if len(items) != ITEMS:
            problems.append(f"{name} 要剛好 {ITEMS} 項")
        bad = [i.basis for i in items if i.basis not in keys]
        if bad:
            problems.append(f"{name} 的 basis 不存在：{'、'.join(bad)}")
    red_keys = {i["key"] for i in inp["indicators"] if i["light"] == "red"}
    wrong = [i.basis for i in review.strengths if i.basis in red_keys]
    if wrong:
        problems.append(f"strengths 不能以紅燈指標為依據：{'、'.join(wrong)}")
    missing = [label for label in must_mention(inp) if label not in review.reason]
    if missing:
        problems.append(f"reason 要提到：{'、'.join(missing)}")
    allowed = numbers.numbers_in_data(inp)
    for text in _texts(review):
        for m in numbers.extract_numbers(text):
            if not any(numbers.matches(m, v, rel_tol=0.01, money_abs=1.0) for v in allowed):
                problems.append(f"數字 {m.raw} 不在資料中")
        if lexicon.find_advice(text):
            problems.append("不得推薦商品、標的或買賣時點")
        if _scored(inp) and _MONEY_PRAISE.search(text):
            problems.append("不要因為花費多寡或投資賺賠稱讚或批評")
        leaked = [t for t in blind_terms if t and t in text]
        if leaked:
            problems.append(f"不得出現真實代號、名稱或年份：{'、'.join(leaked)}")
    return list(dict.fromkeys(problems))


def _scored(inp: dict) -> bool:
    """是不是規則版本 2 的四個評分面向。"""
    return any(i["key"] in SCORED_KEYS for i in inp["indicators"])


def _item_rows(indicators: list[dict]) -> list[tuple[float, str, str]]:
    """每個有計分的子項：（得分比例, 面向 key, 「子項得幾分：說明」），依面向的順序。"""
    return [(i["points"] / i["max"], d["key"], f"{i['label'].replace(f' {HIDDEN_AMOUNT}', '…')}得 {i['points']:g} 分（滿分 {i['max']:g} 分）：{i['note']}。")
            for d in indicators for i in d["detail"].get("items", []) if i.get("points") is not None and i.get("max")]


def _scored_template(inp: dict) -> AIReview:
    """規則版本 2 的 FALLBACK：得分比例最高與最低的子項，文字只陳述分數與發生了什麼。

    輸入有 client（客戶模式）時用客戶的句庫；沒有時（self 模式）用 SELF_ 句庫，文字不出現「客戶」。
    """
    indicators = inp["indicators"]
    own = "client" not in inp
    strength_text = SELF_SCORED_STRENGTH if own else SCORED_STRENGTH
    suggestion_text = SELF_SCORED_SUGGESTION if own else SCORED_SUGGESTION
    by_light = {light: [i["label"] for i in indicators if i["light"] == light] for light in ("red", "yellow")}
    parts = [f"{name}的面向是{'、'.join(by_light[light])}" for light, name in (("red", "紅燈"), ("yellow", "黃燈"))
             if by_light[light]]
    total = f"合計 {inp['total_points']:g} 分（滿分 {inp['max_points']:g} 分），" if inp.get("total_points") is not None else ""
    reason = f"{total}參考等第是 {inp['reference_grade']}。" + ("；".join(parts) + "。" if parts else "每個面向都是綠燈。")
    red = {i["key"] for i in indicators if i["light"] == "red"}
    rows = _item_rows(indicators)
    strengths = [ReviewItem(basis=key, text=text) for rate, key, text in sorted(rows, key=lambda r: -r[0])
                 if key not in red and rate >= 0.8][:ITEMS]
    strengths += [ReviewItem(basis=i["key"], text=strength_text[i["key"]]) for i in indicators if i["light"] == "green"]
    calm = next((i["key"] for i in indicators if i["key"] not in red), indicators[0]["key"])
    strengths += [ReviewItem(basis=calm, text=SELF_SCORED_GENERIC_STRENGTH if own else SCORED_GENERIC_STRENGTH)] * ITEMS
    low = sorted((r for r in rows if r[0] < 0.8), key=lambda r: r[0])
    suggestions = [ReviewItem(basis=key, text=text) for _, key, text in low][:ITEMS]
    weakest = sorted(indicators, key=lambda i: i["value"])
    suggestions += [ReviewItem(basis=i["key"], text=suggestion_text[i["key"]]) for i in weakest]
    focus = weakest[0]["label"]
    next_round = (f"下一輪替自己規劃時，可以把重點放在「{focus}」，看看分數會不會改變。" if own
                  else f"下一輪服務客戶時，可以把重點放在「{focus}」，看看分數會不會改變。")
    return AIReview(grade=inp["reference_grade"], reason=reason, strengths=strengths[:ITEMS],
                    suggestions=suggestions[:ITEMS], source="template", next_round=next_round)


def template(inp: dict) -> AIReview:
    """FALLBACK：參考等第 + 依燈號與行為從固定句庫選出的評語。"""
    if _scored(inp):
        return _scored_template(inp)
    indicators = inp["indicators"]
    red = [i for i in indicators if i["light"] == "red"]
    yellow = [i for i in indicators if i["light"] == "yellow"]
    parts = []
    if red:
        parts.append("紅燈的指標是" + "、".join(i["label"] for i in red))
    if yellow:
        parts.append("黃燈的指標是" + "、".join(i["label"] for i in yellow))
    reason = (f"依燈號的參考等第是 {inp['reference_grade']}。" + ("；".join(parts) + "。" if parts else "五項指標都是綠燈。"))
    strengths = [ReviewItem(basis=i["key"], text=STRENGTH_TEXT[i["key"]])
                 for i in indicators if i["light"] == "green" and i["key"] in STRENGTH_TEXT]
    for b in inp["behaviors"]:
        if b["id"] in STRENGTH_TEXT and b["id"] not in {s.basis for s in strengths}:
            strengths.append(ReviewItem(basis=b["id"], text=STRENGTH_TEXT[b["id"]]))
    suggestions = [ReviewItem(basis=i["key"], text=SUGGESTION_TEXT[i["key"]]) for i in red]
    suggestions += [ReviewItem(basis=i["key"], text=YELLOW_TEXT.get(i["key"], SUGGESTION_TEXT[i["key"]])) for i in yellow]
    for b in inp["behaviors"]:
        if b["id"] in SUGGESTION_TEXT and b["id"] not in {s.basis for s in suggestions}:
            suggestions.append(ReviewItem(basis=b["id"], text=SUGGESTION_TEXT[b["id"]]))
    calm_key = next((i["key"] for i in indicators if i["light"] != "red"), indicators[0]["key"])
    for text in GENERIC_STRENGTHS:
        if len(strengths) >= ITEMS:
            break
        strengths.append(ReviewItem(basis=calm_key, text=text))
    while len(suggestions) < ITEMS:
        suggestions.append(ReviewItem(basis=indicators[0]["key"], text=GENERIC_SUGGESTION))
    focus = (red + yellow)[0]["label"] if red + yellow else "投資分散"
    return AIReview(grade=inp["reference_grade"], reason=reason, strengths=strengths[:ITEMS],
                    suggestions=suggestions[:ITEMS], next_round=f"下一輪試著把計畫的重點放在「{focus}」，看看燈號會不會改善。",
                    source="template")


def _messages(system: str, inp: dict) -> list[dict]:
    """評審的訊息：輸入資料全部放在資料標籤內。"""
    content = "\n".join(f"<{key}>\n{wrap_data(json.dumps(inp[key], ensure_ascii=False))}\n</{key}>"
                        for key in ("indicators", "behaviors", "reference_grade", "allowed_grades"))
    if "client" in inp:                        # 規則版本 2 的客戶模式：客戶的稱呼（self 模式沒有這一欄，D-205）
        content = f"<client>\n{wrap_data(str(inp['client']))}\n</client>\n" + content
    if "thresholds" in inp:
        content += f"\n<thresholds>\n{wrap_data(json.dumps(inp['thresholds'], ensure_ascii=False))}\n</thresholds>"
    content += f"\n<must_mention>\n{wrap_data('、'.join(must_mention(inp)))}\n</must_mention>"
    content += f"\n<strength_candidates>\n{wrap_data('、'.join(strength_candidates(inp)))}\n</strength_candidates>"
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def strength_candidates(inp: dict) -> list[str]:
    """strengths 可以用的依據：不是紅燈的指標 key 與正面的行為 id（可以重複使用）。"""
    keys = [i["key"] for i in inp["indicators"] if i["light"] != "red"]
    return keys + [b["id"] for b in inp["behaviors"] if b["id"] in POSITIVE_BEHAVIORS and b["id"] not in keys]


def must_mention(inp: dict) -> list[str]:
    """reason 必須提到的指標名稱：所有紅燈；沒有紅燈時為所有黃燈（規則 3，程式檢查同一份清單）。"""
    red = [i["label"] for i in inp["indicators"] if i["light"] == "red"]
    return red or [i["label"] for i in inp["indicators"] if i["light"] == "yellow"]


def review(inp: dict, llm: LLMFn, blind_terms: list[str], prompt: str | None = None,
           max_attempts: int = 2) -> tuple[AIReview, LLMUsage]:
    """請 LLM 評等並做程式檢查；不通過時回饋重寫，最多 max_attempts 次；仍不通過時回傳模板。"""
    usage = LLMUsage()
    system = prompt if prompt is not None else (PROJECT_ROOT / PROMPT_FILE).read_text(encoding="utf-8")
    messages = _messages(system, inp)
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        result = llm(messages, None, "none")
        usage.add(result)
        try:
            candidate = AIReview.model_validate({**_json_object(result.text), "source": "llm", "attempts": attempt})
        except (ValueError, ValidationError, TypeError):
            problems = ["輸出不是符合格式的 JSON 物件"]
        else:
            problems = check(candidate, inp, blind_terms)
            if not problems:
                return candidate, usage
        messages = messages + [{"role": "assistant", "content": result.text or ""},
                               {"role": "user", "content": "上一版沒有通過檢查，請修正後重新輸出完整的 JSON：\n- "
                                                           + "\n- ".join(problems)}]
    fallback = template(inp)
    fallback.attempts = max_attempts
    fallback.failed_checks = problems
    return fallback, usage
