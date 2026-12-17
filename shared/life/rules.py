"""讀取模擬財務人生的規則檔（docs/spec/architecture_life.md 第 4 節）。"""

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator

from shared.config import PROJECT_ROOT

DEFAULT_RULES_FILE = "rules/life_rules_2026.yaml"


class LightRange(BaseModel):
    """燈號門檻：「越高越好」的指標用 green_from／yellow_from，「越少越好」的用 green_max／yellow_max。"""

    green_from: float | None = None
    yellow_from: float | None = None
    green_max: float | None = None
    yellow_max: float | None = None


class GradeRule(BaseModel):
    """參考等第：紅燈數與黃燈數都不超過上限時符合。"""

    grade: str
    max_red: int
    max_yellow: int


class PointGrade(BaseModel):
    """參考等第（版本 2）：合計（滿分 100）至少幾分。"""

    grade: str
    min_points: float


class ChangeStep(BaseModel):
    """預備金比年初至少多幾個月得幾分。"""

    min_change: float
    points: float


class MonthStep(BaseModel):
    """偏離計畫最多幾個月得幾分。"""

    max_months: int
    points: float


class ClientPoints(BaseModel):
    """面向「客戶目標與要求」的配分。"""

    requirement_points: float
    goal_due_points: float
    goal_plan_points: float
    values_points: float


class RiskPoints(BaseModel):
    """面向「風險控管」的配分。"""

    emergency_points: float
    emergency_steps: list[ChangeStep]
    high_interest_points: float
    revolving_points: float
    revolving_penalty: float
    fraud_points: float


class RevisionPoints(BaseModel):
    """面向「計畫修正」的配分。"""

    meeting_points: float
    keep_no_gap: float
    adjust_no_gap: float
    adjust_helped: float
    adjust_other: float
    keep_explained: float
    keep_with_gap: float
    deviation_points: float
    deviation_steps: list[MonthStep]


class ReasonPoints(BaseModel):
    """面向「理由品質」的配分。"""

    plan_points: float
    plan_grade_max: float = Field(gt=0)
    length_points: float
    min_length: int
    mention_points: float
    number_points: float
    number_tolerance: float

    @property
    def meeting_points(self) -> float:
        """每次會議理由的滿分。"""
        return self.length_points + self.mention_points + self.number_points


class ScoringRules(BaseModel):
    """規則版本 2 的四個評分面向（docs/spec/architecture_client.md 第 5 節）；版本 1 的規則檔沒有。"""

    dimension_points: float = Field(gt=0)
    light_green_from: float
    light_yellow_from: float
    grades: list[PointGrade]
    client: ClientPoints
    risk: RiskPoints
    revision: RevisionPoints
    reason: ReasonPoints


class LifeRules(BaseModel):
    """規則檔的內容。"""

    version: str
    effective_date: str
    months: int = Field(gt=0, le=24)
    revolving_rate: float = Field(gt=0, lt=1)
    revolving_min_payment_rate: float = Field(gt=0, lt=1)
    revolving_min_payment_floor: int = Field(ge=0)
    insurance_min_premium: int = Field(ge=0)
    bond_etf_tax_rate: float = Field(ge=0, lt=1)
    panic_drop_instrument: float = Field(lt=0)
    panic_drop_market: float = Field(lt=0)
    concentration_share: float = Field(gt=0, le=1)
    concentration_min_value: int = Field(ge=0)
    deviation_rate: float = Field(ge=0)
    deviation_floor: int = Field(ge=0)
    use_deviation_rate: float | None = Field(default=None, ge=0)   # 有值時每一種用途也要比較（版本 2）
    use_deviation_floor: int = Field(default=0, ge=0)
    lights: dict[str, LightRange] = {}
    grades: list[GradeRule] = []
    scoring: ScoringRules | None = None                            # 版本 2 的四個評分面向；有值時不用 lights 與 grades

    @model_validator(mode="after")
    def _check_judgement(self) -> "LifeRules":
        """燈號與等第的規則二選一：scoring，或 lights 加 grades。"""
        if self.scoring is None and not (self.lights and self.grades):
            raise ValueError("規則檔需要 scoring，或 lights 與 grades")
        return self


def rules_file() -> str:
    """設定中的規則檔路徑；設定讀不到時用預設值。"""
    try:
        from shared.config import load_config

        return load_config().life.rules_file
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        return DEFAULT_RULES_FILE


@lru_cache(maxsize=8)
def load_rules(path: str | None = None) -> LifeRules:
    """讀取並快取規則檔；path 為相對專案根目錄的路徑，省略時讀設定。格式錯誤時丟出 ValueError。"""
    file = Path(path or rules_file())
    if not file.is_absolute():
        file = PROJECT_ROOT / file
    try:
        return LifeRules(**yaml.safe_load(file.read_text(encoding="utf-8")))
    except (OSError, TypeError) as exc:
        raise ValueError(f"規則檔讀取失敗：{file}：{exc}") from exc
