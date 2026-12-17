"""finlit-profile 與 finlit-practice 共用：能力憑證檢查、存取紀錄與隱私分層（docs/spec/architecture_plan.md 第 6.3–6.5 節）。"""

import re
from typing import Any, Literal

from shared import db, numbers
from shared.plan.capability import Capability, CapabilityError, Level, verify
from shared.schemas import HelperName

# 綁定參數 caller 的值：LLM 呼叫為 agent，教練的預先呼叫為 coordinator，其餘為輔助 Agent
PlanCaller = Literal["agent", "coordinator"] | HelperName
# 輔助 Agent 讀取時，存取紀錄的用途（docs/spec/architecture_client.md 第 2.1 節）
HELPER_PURPOSES: dict[str, str] = {
    "intake": "資料蒐集員：確認還缺哪些資料",
    "report_writer": "報告撰寫員：讀取指標",
    "alt_planner": "方案設計員：讀取指標與你的方案",
    "tradeoff_writer": "取捨草擬員：比較兩個方案",
    "plan_grader": "評分員：對照選定的方案",
    "life_reviewer": "年終評等：讀取年終盤點",
    "meeting_brief": "會議摘要員：讀取本季摘要",
}
HIDDEN_AMOUNT = "（金額見畫面）"
# 知識問答與投資練習只連接「用自己的數字」的檔案（docs/design/role_separation_plan.md 第 3.8 節）：
# 憑證的 mode（簽章內，不是 caller 這個字串）為 qa 或 coach、檔案是客戶時，get_plan_summary 回傳這個錯誤
SELF_ONLY_MODES = ("qa", "coach")
CLIENT_PROFILE_REFUSED = "FORBIDDEN: 知識問答與投資練習只讀取用自己的數字建立的規劃檔案，這是範例客戶的檔案"
REFUSED_PURPOSES = {"qa": "知識問答：這是範例客戶的檔案，已拒絕讀取（只連接自己的數字）",
                    "coach": "投資練習：這是範例客戶的檔案，已拒絕讀取（只連接自己的數字）"}
_CN = "一二兩三四五六七八九十幾"
_NOT_MONEY = r"(?:年|%|個月|個百分點|股|歲)"     # 數字後面接這些單位時不是金額
# 文字中的金額：有元／塊或萬／千等倍率（含「3萬6」「三萬」），或四位數以上、沒有其他單位的數字
_AMOUNT = re.compile(
    r"(?:(?:NT\$|\$|新臺幣|新台幣|台幣|臺幣)\s*)?(?:"
    rf"\d[\d,]*(?:\.\d+)?\s*(?:(?:千萬|百萬|十萬|[萬億千百kKwW])"
    rf"(?:\s*\d[\d,]*(?![\d,]*\s*{_NOT_MONEY})\s*千?)?\s*[元塊]?|[元塊])"
    rf"|[{_CN}]+[百千萬億][{_CN}百千萬億零]*\s*[元塊]?|[{_CN}]+元"
    rf"|(?<![\dA-Za-z.,/-])(?:[1-9]\d{{0,2}}(?:,\d{{3}})+|[1-9]\d{{3,}})(?![\d,]*\s*{_NOT_MONEY}|[\d,]*[-/.]?\d)"
    r")")

# 只含衍生數值的摘要欄位（沒有 R 權限時 LLM 只看得到這些）
DERIVED_SUMMARY_FIELDS = (
    "surplus", "savings_rate", "emergency_months", "emergency_gap_min", "emergency_gap_target",
    "debt_service_ratio", "high_interest_count", "high_interest_monthly_interest", "goal_invest_monthly", "lights",
    "debt_to_asset_ratio", "protection_gap", "goal_need_ratio", "invest_check",
)
# brief（知識問答與投資練習）：只留比率、月數、筆數、燈號與清單，不含任何金額（決策 D-133）
BRIEF_SUMMARY_FIELDS = (
    "savings_rate", "emergency_months", "debt_service_ratio", "high_interest_count", "debt_to_asset_ratio",
    "goal_need_ratio", "protection_gap", "lights", "invest_check",
)


def authorize(cap: str, need: Level) -> Capability:
    """驗證憑證；失敗時丟出 CapabilityError（呼叫端轉成 FORBIDDEN）。"""
    return verify(cap, need)


def has_raw(capability: Capability) -> bool:
    """憑證是否含 R（使用者同意讓 AI 讀取原始金額）。"""
    return "R" in capability.lv


def log_access(capability: Capability, tool: str, level: Level, fields: list[str], purpose: str | None,
               caller: str) -> None:
    """寫一筆存取紀錄（使用者在「資料與隱私」頁看得到）；沒有指定用途時用輔助 Agent 的固定用途文字。"""
    db.log_plan_access(capability.pid, tool, level, fields, purpose or HELPER_PURPOSES.get(caller), caller)


def hide_amounts(value: Any) -> Any:
    """把文字中的金額換成「（金額見畫面）」（遞迴處理 dict 與 list 的值）；使用者可能在擔心的事、項目或方案名稱寫金額。"""
    if isinstance(value, str):
        # 全形數字先轉半形再比對（長度不變），只換掉金額那一段，其餘維持原文
        parts, last = [], 0
        for m in _AMOUNT.finditer(numbers.normalize(value)):
            parts += [value[last:m.start()], HIDDEN_AMOUNT]
            last = m.end()
        return "".join([*parts, value[last:]])
    if isinstance(value, dict):
        return {k: hide_amounts(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [hide_amounts(v) for v in value]
    return value


def derived_summary(data: dict) -> dict:
    """摘要只留衍生數值。"""
    return {k: data[k] for k in DERIVED_SUMMARY_FIELDS if k in data}


def brief_summary(data: dict) -> dict:
    """摘要只留不含金額的欄位（brief）。"""
    return {k: data[k] for k in BRIEF_SUMMARY_FIELDS if k in data}


def formulas_view(formulas: list, raw: bool) -> list[dict]:
    """公式：有 R 權限時含代入的數字；沒有時只留名稱、公式與結果。"""
    rows = []
    for f in formulas:
        item = f.model_dump() if hasattr(f, "model_dump") else dict(f)
        if not raw:
            item.pop("substituted", None)
        rows.append(item)
    return rows


__all__ = ["CLIENT_PROFILE_REFUSED", "CapabilityError", "HELPER_PURPOSES", "REFUSED_PURPOSES", "SELF_ONLY_MODES", "PlanCaller", "authorize", "brief_summary", "derived_summary",
           "formulas_view", "has_raw", "hide_amounts", "log_access"]
