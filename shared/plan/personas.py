"""理財規劃的練習角色（exercises/plan/plan_*.yaml；docs/spec/architecture_plan.md 第 6.2 節）。"""

import random
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from shared.config import PROJECT_ROOT
from shared.plan.client import ClientInfo
from shared.plan.models import PlanProfile

DEFAULT_DIR = "exercises/plan"


class PlanEvent(BaseModel):
    """月份推進時的事件卡；amount 為現金增減（負數為支出），raise 為每月收入的增加。"""

    id: str
    type: Literal["expense_shock", "income_bonus", "raise"]
    amount: int
    text: str
    weight: float = Field(default=1.0, gt=0)


class Persona(BaseModel):
    """一個練習角色。"""

    id: str
    title: str
    summary: str
    learning_goals: list[str] = []
    profile: dict
    event_rate: float = Field(default=0.35, ge=0, le=1)
    events: list[PlanEvent] = []
    client: ClientInfo | None = None      # 客戶背景與要求（docs/spec/architecture_client.md 第 1.1 節）

    def to_profile(self, profile_id: str) -> PlanProfile:
        """以角色的數字建立一份新的理財檔案。"""
        return PlanProfile(profile_id=profile_id, mode="persona", persona_id=self.id, **self.profile)


def personas_dir() -> Path:
    """角色資料夾（config 的 plan.personas_dir；讀不到設定時用 exercises/plan）。"""
    try:
        from shared.config import load_config

        folder = load_config().plan.personas_dir
    except Exception:  # noqa: BLE001 — 測試可以不需要 .env
        folder = DEFAULT_DIR
    return PROJECT_ROOT / folder


@lru_cache(maxsize=16)
def load_persona(persona_id: str) -> Persona:
    """讀取一個角色；persona_id 只接受 plan_ 開頭的英數與底線，找不到時丟出 KeyError。"""
    if not persona_id.startswith("plan_") or not persona_id.replace("_", "").isalnum():
        raise KeyError(f"不合法的角色 id：{persona_id}")
    path = personas_dir() / f"{persona_id}.yaml"
    if not path.is_file():
        raise KeyError(f"找不到角色：{persona_id}")
    persona = Persona(**yaml.safe_load(path.read_text(encoding="utf-8")))
    if persona.id != persona_id:
        raise KeyError(f"角色檔的 id 與檔名不符：{persona.id}")
    return persona


def list_personas() -> list[Persona]:
    """列出所有角色（依 id 排序）。"""
    return [load_persona(p.stem) for p in sorted(personas_dir().glob("plan_*.yaml"))]


def draw_event(persona: Persona | None, profile_id: str, month: int) -> PlanEvent | None:
    """抽本月的事件卡；以 profile_id 與月份為種子，同樣的輸入一定得到同樣的結果。自己的數字模式沒有事件。"""
    if persona is None or not persona.events:
        return None
    rng = random.Random(f"{profile_id}:{month}")
    if rng.random() >= persona.event_rate:
        return None
    return rng.choices(persona.events, weights=[e.weight for e in persona.events], k=1)[0]
