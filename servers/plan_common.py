"""finlit-profile 與 finlit-practice 共用：能力憑證檢查、存取紀錄與隱私分層（docs/spec/architecture_plan.md 第 6.3–6.5 節）。"""

from shared import db
from shared.plan.capability import Capability, CapabilityError, Level, verify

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
    """寫一筆存取紀錄（使用者在「資料與隱私」頁看得到）。"""
    db.log_plan_access(capability.pid, tool, level, fields, purpose, caller)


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


__all__ = ["CapabilityError", "authorize", "brief_summary", "derived_summary", "formulas_view", "has_raw", "log_access"]
