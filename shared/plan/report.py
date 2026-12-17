"""第 3 步「初步分析報告」的程式端（docs/spec/architecture_flow.md 第 8.1 節）。

- 數字全部由 shared/plan/calc 計算；這裡只組出給 AI 的輸入、程式填寫的範本報告，以及研究用的擔心對照。
- 範本報告只描述現況，不給建議（R2）：不寫「應該」「建議」「優先處理」。
- 客戶模式的固定報告（決策 D-169）：exercises/plan/reports/<persona_id>.json，附產生時的指標，和目前不同時不採用。
- 不呼叫 LLM、不碰資料庫。
"""

import json
from pathlib import Path

from shared.config import PROJECT_ROOT
from shared.plan import calc
from shared.plan.models import PRIORITY_LABELS, PlanProfile
from shared.plan.rules import PlanRules

LIGHT_TEXT = {"green": "綠燈", "yellow": "黃燈", "red": "紅燈"}
# 「你最擔心的事」的關鍵字（研究紀錄用的擔心對照；也是舊版第 3 步的關鍵字）
ITEM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "high_interest_debt": ("卡債", "信用卡", "循環", "高利", "利息", "欠款", "負債"),
    "emergency_fund": ("預備金", "緊急", "存款不夠", "存款太少", "沒存款", "急用", "存款只有"),
    "insurance": ("保險", "保障", "醫療險", "意外險", "壽險"),
    "goal_saving": ("儲蓄", "存錢", "目標"),
    "investing": ("投資", "ETF", "股票"),
}
CASHFLOW_KEYWORDS = ("支出", "花太多", "月光", "結餘", "儲蓄率", "收支", "存不了", "存不到")
# 指標 key → 擔心文字中代表這個指標的關鍵字
WORRY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "savings_rate": CASHFLOW_KEYWORDS,
    "emergency_months": ITEM_KEYWORDS["emergency_fund"],
    "debt_service": ("還款", "負債", "欠款", "貸款"),
    "debt_to_asset": ("負債", "欠款", "貸款", "學貸", "房貸"),
    "high_interest_debt": ITEM_KEYWORDS["high_interest_debt"],
    "protection_gap": ITEM_KEYWORDS["insurance"],
    "goals": ITEM_KEYWORDS["goal_saving"],
}
CLIENT_CLOSING = "以上是{name}目前的狀況；想調整你的判斷，可以回第 2 步。"
CLOSING = "以上的資料與重點正確嗎？有不對的地方可以回第 2 步修改，或在下面調整你的排序。"
MONEY_KEYS = {"high_interest_debt"}      # value 是金額的指標（沒有 R 權限時不給 AI）
DISPLAY_HAS_MONEY = {"high_interest_debt", "goals"}   # display 文字含金額的指標（沒有 R 權限時不給 display）


def report_input(profile: PlanProfile, rules: PlanRules, raw: bool) -> dict:
    """給財務分析員的輸入：七項指標、目標、使用者的排序與擔心；沒有 R 時不含金額（決策 D-46）。"""
    s = calc.summarize(profile, rules).data
    metrics = []
    for m in calc.report_metrics(profile, rules):
        item = {k: m[k] for k in ("key", "label", "value", "light", "reference")}
        if not raw and m["key"] in MONEY_KEYS:
            item["value"] = None
            item["has_high_interest_debt"] = bool(m["value"])
        elif not raw and m["key"] not in DISPLAY_HAS_MONEY:
            # 比率與月數不是金額：給算好的顯示文字，避免模型把 6.8（倍）寫成 6.8%（決策 D-52）
            item["display"] = m["display"]
        elif raw:
            item["display"] = m["display"]
            if m["key"] == "savings_rate":
                item["surplus"] = s["surplus"]
            if m["key"] == "goals":
                item["monthly_need"] = s["goal_monthly_need"]
        metrics.append(item)
    goals = [{"name": g.name, "months": g.months, **({"amount": g.amount} if raw else {})} for g in profile.goals]
    return {"metrics": metrics, "goals": goals,
            "ranking": [PRIORITY_LABELS[k] for k in profile.priority_ranking],
            "worries": profile.worries}


def _months_sentence(value: float | None, rules: PlanRules) -> str:
    """預備金月數與常見範圍的比較（只描述，不建議）。"""
    if value is None:
        return "目前沒有每月支出（生活支出＋最低還款）的資料，無法計算預備金可撐幾個月。"
    lo, hi = rules.emergency_months_min, rules.emergency_months_target
    if value < lo:
        where = f"低於一般常見的 {lo:g} 到 {hi:g} 個月"
    elif value < hi:
        where = f"落在一般常見的 {lo:g} 到 {hi:g} 個月之間"
    else:
        where = f"達到一般常見的 {hi:g} 個月以上"
    return f"預備金可撐 {value:.1f} 個月，{where}。"


def template_items(profile: PlanProfile, rules: PlanRules) -> list[dict]:
    """範本報告的七段說明：由程式依指標填入固定句型（數字與畫面相同）；客戶模式以客戶的名字稱呼。"""
    owner = profile.owner
    s = calc.summarize(profile, rules).data
    by_key = {m["key"]: m for m in calc.report_metrics(profile, rules)}

    def light(key: str) -> str:
        return LIGHT_TEXT[by_key[key]["light"]]

    texts: dict[str, str] = {}
    texts["savings_rate"] = (f"{owner}的每月結餘是 {calc.fmt(s['surplus'])} 元，結餘率 {calc.pct(s['savings_rate'])}，"
                             f"落在{light('savings_rate')}（{by_key['savings_rate']['reference']}）。")
    texts["emergency_months"] = _months_sentence(s["emergency_months"], rules)
    texts["debt_service"] = (f"每月最低還款佔收入 {calc.pct(s['debt_service_ratio'])}，落在{light('debt_service')}"
                             f"（{by_key['debt_service']['reference']}）。")
    if s["debt_to_asset_ratio"] is None:
        texts["debt_to_asset"] = (f"{owner}沒有列出資產，負債比無法計算。" if s["debt_total"]
                                  else f"{owner}沒有負債，也沒有列出資產。")
    elif s["debt_total"] == 0:
        texts["debt_to_asset"] = f"{owner}沒有負債，負債比是 0.0%。"
    else:
        texts["debt_to_asset"] = (f"負債比是 {calc.pct(s['debt_to_asset_ratio'])}，落在{light('debt_to_asset')}"
                                  f"（{by_key['debt_to_asset']['reference']}）。")
    rate = f"{rules.high_interest_rate * 100:g}%"
    if s["high_interest_count"]:
        texts["high_interest_debt"] = (f"有 {s['high_interest_count']} 筆年利率 {rate} 以上的負債，"
                                       f"每月利息約 {calc.fmt(s['high_interest_monthly_interest'])} 元。")
    else:
        texts["high_interest_debt"] = f"沒有年利率 {rate} 以上的高利負債。"
    gap = s["protection_gap"]
    texts["protection_gap"] = (f"目前沒有{'、'.join(gap)}，保障缺口落在{light('protection_gap')}。" if gap
                               else "醫療險與意外險都已具備，沒有保障缺口。")
    if not profile.goals:
        texts["goals"] = f"{owner}還沒有設定目標。"
    else:
        names = "、".join(f"「{g.name}」" for g in profile.goals)
        need = f"{owner}的目標{names}每月需要 {calc.fmt(s['goal_monthly_need'])} 元"
        ratio = s["goal_need_ratio"]
        texts["goals"] = need + (f"，佔每月結餘 {calc.pct(ratio)}。" if ratio is not None else "，但每月結餘不是正數。")
    return [{"key": key, "text": texts[key]} for key in calc.REPORT_KEYS]


def ranking_note(profile: PlanProfile) -> str:
    """把使用者的擔心與排序並列描述（不判斷對錯）。"""
    parts = []
    if profile.worries.strip():
        lead = f"你判斷{profile.owner}有問題的項目是" if profile.is_client else "你最擔心的是"
        parts.append(f"{lead}「{profile.worries.strip()}」")
    if profile.priority_ranking:
        parts.append(f"你排的第一件事是「{PRIORITY_LABELS[profile.priority_ranking[0]]}」")
    if not parts:
        return "你還沒有選出有問題的項目與優先順序。" if profile.is_client else "你還沒有寫下擔心的事與優先順序。"
    return "；".join(parts) + "。上面的指標可以對照著看。"


def template_report(profile: PlanProfile, rules: PlanRules) -> dict:
    """範本報告（AI 無法使用或沒有通過檢查時使用；F1 的畫面也直接使用）。"""
    metrics = calc.report_metrics(profile, rules)
    lights = [m["light"] for m in metrics if m["light"]]
    overview = (f"這份報告整理了{profile.owner}的 {len(metrics)} 項指標：{lights.count('red')} 項紅燈、"
                f"{lights.count('yellow')} 項黃燈、{lights.count('green')} 項綠燈。報告只描述現況，怎麼安排由你決定。")
    return {"source": "template", "overview": overview, "items": template_items(profile, rules),
            "ranking_note": ranking_note(profile),
            "closing": CLIENT_CLOSING.format(name=profile.owner) if profile.is_client else CLOSING, "failed_checks": []}


def worry_match(profile: PlanProfile, rules: PlanRules, risks: list[str] | None = None) -> dict:
    """研究紀錄「自覺問題 vs. 實際問題」（第 13 節）：擔心文字比對到的指標、紅黃燈指標與兩者的交集。

    risks 有值（規劃師在第 2 步選的有問題的項目，決策 D-168）時直接用它，不比對文字。
    """
    text = profile.worries.strip()
    metrics = calc.report_metrics(profile, rules)
    worry_items = list(risks) if risks else [key for key, words in WORRY_KEYWORDS.items() if any(w in text for w in words)]
    actual = [m["key"] for m in metrics if m["light"] in ("red", "yellow")]
    pri = calc.priority_check(profile, rules).data["items"]
    return {"text": text, "worry_items": worry_items, "actual_items": actual,
            "overlap": [k for k in worry_items if k in actual],
            "priority_order_items": [k for k in rules.priority_order if pri[k]["status"] == "urgent"]}


# ---------------------------------------------------------------- 客戶模式的固定報告（決策 D-169）

FIXED_DIR = "exercises/plan/reports"
FIXED_FIELDS = ("key", "display", "light")      # 固定報告附上的指標欄位；讀取時逐項比對


def fixed_report_path(persona_id: str) -> Path:
    """一位客戶的固定報告檔路徑。"""
    return PROJECT_ROOT / FIXED_DIR / f"{persona_id}.json"


def metrics_snapshot(profile: PlanProfile, rules: PlanRules) -> list[dict]:
    """固定報告要附上的指標（key、display、light）：用來確認報告和目前的數字一致。"""
    return [{k: m[k] for k in FIXED_FIELDS} for m in calc.report_metrics(profile, rules)]


def client_report_input(profile: PlanProfile, rules: PlanRules) -> dict:
    """產生固定報告用的輸入：含金額（客戶是虛構的），排序與判斷給空值，報告才不會依賴玩家的選擇。"""
    return {**report_input(profile, rules, raw=True), "ranking": [], "worries": ""}


def build_fixed_report(profile: PlanProfile, rules: PlanRules, data: dict) -> dict:
    """把 AI（或範本）的報告整理成固定報告檔的內容：附上客戶、規則版本與產生時的指標。"""
    return {"persona_id": profile.persona_id, "rule_version": rules.version,
            "generated_by": data.get("source", "template"), "overview": data["overview"], "items": data["items"],
            "metrics": metrics_snapshot(profile, rules)}


def fixed_report(profile: PlanProfile, rules: PlanRules) -> dict | None:
    """客戶的固定報告；不是客戶、沒有檔案、讀不到或指標和目前不同時回傳 None。

    回傳的格式和其他報告相同（source 為 fixed）；ranking_note 與 closing 由程式依目前的檔案填寫。
    """
    if not profile.is_client or not profile.persona_id:
        return None
    try:
        saved = json.loads(fixed_report_path(profile.persona_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get("metrics") != metrics_snapshot(profile, rules):
        return None
    texts = {i.get("key"): i.get("text") for i in saved.get("items", []) if isinstance(i, dict)}
    if any(not texts.get(k) for k in calc.REPORT_KEYS) or not saved.get("overview"):
        return None
    return {"source": "fixed", "generated_by": saved.get("generated_by", ""), "overview": saved["overview"],
            "items": [{"key": k, "text": texts[k]} for k in calc.REPORT_KEYS],
            "ranking_note": ranking_note(profile), "closing": CLIENT_CLOSING.format(name=profile.owner),
            "failed_checks": []}
