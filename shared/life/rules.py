"""讀取模擬財務人生的規則檔（docs/spec/architecture_life.md 第 4 節）。"""

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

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
    lights: dict[str, LightRange]
    grades: list[GradeRule]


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
