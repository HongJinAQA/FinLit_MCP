"""讀取理財規劃的規則檔（docs/spec/architecture_plan.md 第 5.2 節）。"""

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from shared.config import PROJECT_ROOT
from shared.plan.models import PriorityItem

DEFAULT_RULES_FILE = "rules/plan_rules_2026.yaml"


class UnlockRule(BaseModel):
    """解鎖投資練習的條件。"""

    emergency_months: float = 3
    high_interest_debt_cleared: bool = True


class PlanRules(BaseModel):
    """規則檔的內容。"""

    version: str
    effective_date: str
    high_interest_rate: float = Field(gt=0, lt=1)
    emergency_months_min: float = Field(gt=0)
    emergency_months_target: float = Field(gt=0)
    savings_rate_warn: float
    savings_rate_good: float
    debt_service_warn: float
    debt_service_danger: float
    priority_order: list[PriorityItem]
    unlock: UnlockRule = UnlockRule()
    # 規劃流程修訂（docs/spec/architecture_flow.md 第 4.2 節）
    debt_asset_warn: float = Field(default=0.5, gt=0)
    debt_asset_danger: float = Field(default=1.0, gt=0)
    scenario_min: int = Field(default=2, ge=1)
    scenario_max: int = Field(default=3, ge=1)
    scenario_diff_min: float = Field(default=0.10, ge=0, lt=1)
    default_weights: list[float] = [0.5, 0.3, 0.2]
    shock_outflow_months: float = Field(default=1, gt=0)
    shock_month: int = Field(default=6, ge=1)
    illustrative: list[str] = []


def rules_file() -> str:
    """回傳設定中的規則檔路徑；設定讀不到或沒有 plan 區段時用預設值。"""
    try:
        from shared.config import load_config

        plan = load_config().plan
        return plan.rules_file if plan is not None else DEFAULT_RULES_FILE
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        return DEFAULT_RULES_FILE


@lru_cache(maxsize=8)
def load_rules(path: str | None = None) -> PlanRules:
    """讀取並快取規則檔；path 為相對專案根目錄的路徑，省略時讀設定。"""
    file = Path(path or rules_file())
    if not file.is_absolute():
        file = PROJECT_ROOT / file
    return PlanRules(**yaml.safe_load(file.read_text(encoding="utf-8")))
