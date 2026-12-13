"""第 2 步「對話式蒐集」的程式端（docs/spec/architecture_flow.md 第 7.1 節）。

- 資料蒐集員（system2/agents/intake.py）只負責把對話抽成欄位與追問；這裡負責草稿、合併、數字驗證、
  缺漏項目與模板追問。數字計算只由程式（R1）：抽出的數字必須是使用者說過的，不接受模型換算（決策 D-45）。
- 草稿存在 StepState.intake_draft，使用者在資料確認表按「確認寫入」才會寫進檔案。
- 不呼叫 LLM、不碰資料庫。
"""

import re
from typing import Any

from pydantic import ValidationError

from shared import numbers
from shared.plan import calc
from shared.plan.models import DEBT_KIND_LABELS, PRIORITY_LABELS, PlanProfile

LIST_KEYS = ("incomes", "expenses", "assets", "debts", "goals")
SECTION_LABELS: dict[str, str] = {
    "incomes": "收入", "expenses": "生活支出", "assets": "資產", "debts": "負債", "no_debt": "負債",
    "insurance": "保險", "dependents": "扶養人數", "goals": "目標", "priority_ranking": "優先順序",
    "worries": "擔心的事",
}
INSURANCE_LABELS = {"medical": "醫療險", "accident": "意外險", "life": "壽險"}
# 每一類項目的數值欄位
NUMBER_FIELDS: dict[str, tuple[str, ...]] = {
    "incomes": ("monthly",), "expenses": ("monthly",), "assets": ("value",),
    "debts": ("balance", "annual_rate_percent", "min_payment"), "goals": ("amount", "months"),
}
# 追問的順序與文字（缺漏項目依 calc.MISSING_LABELS 的順序）
QUESTIONS: dict[str, str] = {
    "income": "我們先從收入開始：你每個月實際領到多少錢？有其他收入也可以一起說。",
    "expenses": "接著是每月的生活支出：房租、餐費、交通、通訊娛樂，大概各花多少？",
    "assets": "你現在有多少存款或現金？例如活存、定存。",
    "debts": "你有沒有負債？例如信用卡沒繳清的金額、學貸、車貸，各欠多少、年利率多少、每月要還多少？沒有也告訴我。",
    "insurance": "你有沒有醫療險、意外險、壽險？各有沒有都可以告訴我。",
    "goals": "接下來想存錢做什麼？例如旅遊、進修、買機車，需要多少錢、希望幾個月內存到？",
    # 列出五件事時刻意不照規則檔的順序（不暗示答案；決策 D-36）
    "ranking": "這五件事你會怎麼排先後：為目標儲蓄、還清高利負債、開始投資、存緊急預備金、補足基本保障？"
               "可以直接告訴我，也可以在左邊的表格選。",
    "worries": "最後，關於錢，你現在最擔心的是什麼？",
}
DONE_DRAFT = "資料看起來都齊了，請檢查左邊的資料確認表，沒問題就按「確認寫入」。"
DONE_SAVED = "資料都齊了，可以按左邊的「資料完成，下一步」。"
_WAN_QIAN = re.compile(r"(\d+)\s*萬\s*(\d)\s*千")
_WAN_DIGIT = re.compile(r"(\d+)\s*萬\s*(\d)(?![\d.千百萬]|[,，]\d)")


# ---------------------------------------------------------------- 數字驗證


_CN_YEARS = {"半年": "6個月", "一年半": "18個月", "一年": "1年", "兩年": "2年", "二年": "2年", "三年": "3年",
             "四年": "4年", "五年": "5年"}


def normalize_colloquial(text: str) -> str:
    """口語的「3萬6」「3萬6千」改寫成 36000，「一年」「半年」改寫成阿拉伯數字，讓 numbers.extract_numbers 讀得懂。"""
    for word, digits in _CN_YEARS.items():
        text = text.replace(word, digits)
    text = _WAN_QIAN.sub(lambda m: str(int(m.group(1)) * 10000 + int(m.group(2)) * 1000), text)
    return _WAN_DIGIT.sub(lambda m: str(int(m.group(1)) * 10000 + int(m.group(2)) * 1000), text)


def user_numbers(texts: list[str]) -> list[numbers.NumberMention]:
    """使用者在第 2 步說過的所有數字。"""
    found: list[numbers.NumberMention] = []
    for text in texts:
        found += numbers.extract_numbers(normalize_colloquial(text))
    return found


def said(value: Any, mentions: list[numbers.NumberMention], months: bool = False) -> bool:
    """數值是否等於使用者說過的某個數字；0 一律允許；months 為 True 時「n 年」也可以換成 n × 12。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if number == 0:
        return True
    for m in mentions:
        if numbers.matches(m, number, rel_tol=0.001, money_abs=1.0):
            return True
        if months and m.unit == "years" and abs(m.value * 12 - number) < 1e-6:
            return True
    return False


def said_rate(value: Any, mentions: list[numbers.NumberMention]) -> bool:
    """年利率（百分比數字，15% 寫 15）是否是使用者說的：「15%」只對得到 15，不接受 0.15（那是 0.15%）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if number == 0:
        return True
    for m in mentions:
        if m.unit == "percent" and abs(m.value * 100 - number) <= max(0.001 * number, 0.005):
            return True
        if m.unit != "percent" and abs(m.value - number) <= max(0.001 * number, 0.005):
            return True
    return False


def _item_name(item: dict) -> str:
    """清單項目的名稱（最多 20 字）。"""
    return str(item.get("name") or "").strip()[:20]


def verify_numbers(updates: dict, user_texts: list[str]) -> tuple[dict, list[str]]:
    """只保留數字都是使用者說過的欄位；回傳（通過的 updates, 被丟棄的欄位說明）。

    清單項目只要有一個數值不通過就整項丟棄（沒有提到的數值可以留空，之後再補）；結構不合法的欄位也丟棄。
    """
    if not isinstance(updates, dict):
        return {}, []
    mentions = user_numbers(user_texts)
    accepted: dict = {}
    rejected: list[str] = []
    for key in LIST_KEYS:
        items = updates.get(key)
        if not isinstance(items, list):
            continue
        kept = []
        for item in items:
            if not isinstance(item, dict) or not _item_name(item):
                continue
            ok = all((said_rate(item[f], mentions) if f == "annual_rate_percent"
                      else said(item[f], mentions, months=(key == "goals" and f == "months")))
                     for f in NUMBER_FIELDS[key] if item.get(f) is not None)
            if ok:
                kept.append(item)
            else:
                rejected.append(f"{SECTION_LABELS[key]}「{_item_name(item)}」")
        if kept:
            accepted[key] = kept
    if isinstance(updates.get("no_debt"), bool):
        accepted["no_debt"] = updates["no_debt"]
    ins = updates.get("insurance")
    if isinstance(ins, dict):
        clean = {k: v for k, v in ins.items() if k in INSURANCE_LABELS and isinstance(v, bool)}
        if clean:
            accepted["insurance"] = clean
    if "dependents" in updates:
        if said(updates["dependents"], mentions) and str(updates["dependents"]).isdigit():
            accepted["dependents"] = int(updates["dependents"])
        else:
            rejected.append("扶養人數")
    ranking = updates.get("priority_ranking")
    if isinstance(ranking, list) and ranking:
        keys = [str(k) for k in ranking]
        if all(k in PRIORITY_LABELS for k in keys) and len(set(keys)) == len(keys):
            accepted["priority_ranking"] = keys
        else:
            rejected.append("優先順序（項目不能重複）")
    worries = updates.get("worries")
    if isinstance(worries, str) and worries.strip():
        accepted["worries"] = worries.strip()[:300]
    return accepted, rejected


# ---------------------------------------------------------------- 草稿


def _to_model_item(key: str, item: dict) -> dict:
    """把 updates 的項目轉成 PlanProfile 的格式（年利率百分比 → 小數）；只放有提到的欄位。"""
    out: dict = {"name": _item_name(item)}
    fields = {"incomes": ("monthly",), "expenses": ("monthly",), "assets": ("value",),
              "debts": ("balance", "min_payment"), "goals": ("amount", "months")}[key]
    for f in fields:
        if item.get(f) is not None:
            out[f] = int(float(item[f]))
    if key == "debts" and item.get("annual_rate_percent") is not None:
        out["annual_rate"] = round(float(item["annual_rate_percent"]) / 100, 6)
    if key == "debts" and item.get("kind") in DEBT_KIND_LABELS:
        out["kind"] = item["kind"]
    if key == "expenses" and isinstance(item.get("essential"), bool):
        out["essential"] = item["essential"]
    if key == "assets" and isinstance(item.get("liquid"), bool):
        out["liquid"] = item["liquid"]
    return out


# 草稿項目缺少的數值，在資料確認表上先顯示為預設值，讓使用者自己補
_DEFAULTS: dict[str, dict] = {
    "incomes": {"monthly": 0}, "expenses": {"monthly": 0, "essential": True}, "assets": {"value": 0, "liquid": True},
    "debts": {"balance": 0, "annual_rate": 0.0, "min_payment": 0, "kind": "other"}, "goals": {"amount": 1, "months": 12},
}


def _upsert(items: list[dict], new: list[dict]) -> list[dict]:
    """依 name 取代或新增。"""
    result = [dict(i) for i in items]
    for item in new:
        idx = next((i for i, old in enumerate(result) if old.get("name") == item["name"]), None)
        if idx is None:
            result.append(item)
        else:
            result[idx] = {**result[idx], **item}
    return result


def merge(draft: dict, accepted: dict) -> dict:
    """把通過驗證的 updates 合併進草稿（草稿的格式與 PlanProfile 相同）。"""
    result = {k: (list(v) if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v)) for k, v in draft.items()}
    for key in LIST_KEYS:
        if key in accepted:
            result[key] = _upsert(result.get(key, []), [_to_model_item(key, i) for i in accepted[key]])
    if "no_debt" in accepted:
        result["no_debt_confirmed"] = accepted["no_debt"]
    if "insurance" in accepted:
        result["insurance"] = {**result.get("insurance", {}), **accepted["insurance"]}
    for key in ("dependents", "priority_ranking", "worries"):
        if key in accepted:
            result[key] = accepted[key]
    return result


def effective(profile: PlanProfile, draft: dict) -> PlanProfile:
    """把草稿套到檔案上（資料確認表的預設值與缺漏判斷用）；不合法的草稿項目略過。"""
    data = profile.model_dump()
    for key in LIST_KEYS:
        if draft.get(key):
            data[key] = [{**_DEFAULTS[key], **i} for i in _upsert(data[key], draft[key])]
    data["goals"] = data["goals"][:3]
    if "no_debt_confirmed" in draft:
        data["no_debt_confirmed"] = bool(draft["no_debt_confirmed"])
    if draft.get("insurance"):
        data["insurance"] = {**data["insurance"], **draft["insurance"]}
    for key in ("dependents", "priority_ranking", "worries"):
        if key in draft:
            data[key] = draft[key]
    try:
        return PlanProfile(**data)
    except ValidationError:
        # 有一項不合法時，逐類套用，略過出錯的那一類
        result = profile
        for key in [*LIST_KEYS, "no_debt_confirmed", "insurance", "dependents", "priority_ranking", "worries"]:
            try:
                result = PlanProfile(**{**result.model_dump(), key: data[key]})
            except ValidationError:
                continue
        return result


def draft_sections(draft: dict) -> list[str]:
    """草稿中有哪些類別（給畫面標示「AI 整理，尚未確認」）。"""
    keys = [k for k in draft if draft[k] not in (None, [], {}, "")]
    return list(dict.fromkeys(SECTION_LABELS.get("no_debt" if k == "no_debt_confirmed" else k, k) for k in keys))


# ---------------------------------------------------------------- 缺漏與追問


def missing_items(profile: PlanProfile) -> list[tuple[str, str]]:
    """還缺的項目（key, 說明），依固定順序（calc.MISSING_LABELS）。"""
    data = calc.validate_profile(profile, _rules()).data
    return [(k, calc.MISSING_LABELS[k]) for k in data["missing_keys"]]


def template_question(missing: list[tuple[str, str]], has_draft: bool) -> str:
    """不呼叫 LLM 的追問：缺漏的第一項；都齊了時請使用者確認寫入或前往下一步。"""
    if not missing:
        return DONE_DRAFT if has_draft else DONE_SAVED
    return QUESTIONS[missing[0][0]]


def collected_summary(profile: PlanProfile) -> str:
    """給資料蒐集員的已蒐集項目：每一類的名稱與數量，不含金額（決策 D-42）。"""
    parts = []
    for key in LIST_KEYS:
        items = getattr(profile, key)
        names = "、".join(i.name for i in items)
        parts.append(f"{SECTION_LABELS[key]}：{names}（{len(items)} 項）" if items else f"{SECTION_LABELS[key]}：未填")
    if profile.no_debt_confirmed:
        parts.append("負債：使用者表示沒有負債")
    answered = [INSURANCE_LABELS[k] for k in INSURANCE_LABELS if getattr(profile.insurance, k) is not None]
    parts.append("保險：已回答" + "、".join(answered) if answered else "保險：未回答")
    parts.append(f"優先順序：已排 {len(profile.priority_ranking)} 項（可以不排完）" if profile.priority_ranking
                 else "優先順序：未排（可以不排）")
    parts.append("擔心的事：已填" if profile.worries.strip() else "擔心的事：未填")
    return "；".join(parts)


def opening(profile: PlanProfile) -> str:
    """第 2 步右側對話的第一則訊息（程式產生，不呼叫 LLM）。"""
    question = template_question(missing_items(profile), False)
    if profile.mode == "persona":
        return (f"這是{profile.display_name}的資料：收入、支出、負債與目標已經填在左邊的資料確認表。"
                f"請你站在{profile.display_name}的角度回答我。" + question)
    return ("嗨，我是資料蒐集員。我們用聊天的方式整理你的財務資料，你說的內容會先整理到左邊的資料確認表，"
            "你確認後才會寫入。" + question)


def _rules():
    """目前的規則（延後載入，避免循環匯入）。"""
    from shared.plan import service

    return service.rules()
