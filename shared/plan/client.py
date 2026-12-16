"""客戶資料與客戶要求的檢查（docs/spec/architecture_client.md 第 1 節）。

全部是純函式：不呼叫 LLM、不讀寫資料庫。方案階段（第 4 步）與執行階段（模擬財務人生）共用同一份要求定義；
檢查結果只說「符合」或「不符合」，不排名。
"""

from typing import Literal, Protocol

from pydantic import BaseModel, Field, model_validator

from shared.plan.models import MAX_MONEY, Allocation, PlanProfile, Withdrawal

ClientTag = Literal["family", "friends", "health", "growth", "fun", "stability"]
VALUE_LABELS: dict[str, str] = {
    "family": "家人", "friends": "朋友", "health": "健康", "growth": "學習與工作", "fun": "生活樂趣",
    "stability": "生活穩定",
}
RequirementKind = Literal["monthly_reserve", "min_cash", "slot_min", "slot_max", "goal_deadline"]
Slot = Literal["emergency", "goal", "invest"]
GOAL_TOLERANCE = 0.95            # 目標進度的容許誤差（第 1.2 節）


class Requirement(BaseModel):
    """客戶的一項要求（第 1.2 節）；全部可以由程式檢查。"""

    id: str
    kind: RequirementKind
    text: str = Field(min_length=2, max_length=60)
    amount: int = Field(default=0, ge=0, le=MAX_MONEY)
    slot: Slot | None = None      # slot_min、slot_max
    goal: str | None = None       # goal_deadline 的目標名稱
    tag: ClientTag | None = None  # monthly_reserve 的用途標籤

    @model_validator(mode="after")
    def _check_fields(self) -> "Requirement":
        """依種類檢查必要的欄位。"""
        if self.kind in ("slot_min", "slot_max") and self.slot is None:
            raise ValueError(f"{self.id} 需要 slot")
        if self.kind == "goal_deadline" and not self.goal:
            raise ValueError(f"{self.id} 需要 goal")
        if self.kind in ("monthly_reserve", "min_cash", "slot_min") and self.amount <= 0:
            raise ValueError(f"{self.id} 的 amount 必須大於 0")
        return self


class ClientInfo(BaseModel):
    """一位客戶的背景、在意的事與要求（exercises/plan/plan_*.yaml 的 client 區塊）。"""

    background: str = Field(min_length=1, max_length=120)
    opening: str = Field(default="", max_length=60)
    values: list[ClientTag] = Field(default=[], max_length=3)
    spending: Literal["frugal", "middle"] = "middle"
    dca_code: str | None = None   # 定期定額標的的真實代號（畫面與工具一律用代稱；architecture_client.md 第 12.2 節）
    requirements: list[Requirement] = Field(min_length=2, max_length=2)


class MonthRecord(Protocol):
    """執行階段檢查需要的月結欄位（shared/life/models.MonthLog 符合這個形狀）。"""

    month: int
    cash_end: int
    goal_end: int
    reserve_paid: int
    allocation_used: Allocation


def client_for(profile: PlanProfile) -> ClientInfo | None:
    """這份檔案的客戶資料；self 模式或找不到角色時為 None。"""
    if profile.mode != "persona" or profile.persona_id is None:
        return None
    from shared.plan.personas import load_persona

    try:
        return load_persona(profile.persona_id).client
    except KeyError:
        return None


def fact_view(client: ClientInfo, profile: PlanProfile) -> dict:
    """客戶資料表的 client 區塊（docs/spec/architecture_client.md 第 2.2 節）：背景、在意的事、要求與目標的期限。

    文字保留原本的金額；給沒有原始金額權限的呼叫者之前，由 MCP Server 換成「（金額見畫面）」。
    """
    return {"name": profile.display_name, "background": client.background,
            "values": [VALUE_LABELS[v] for v in client.values],
            "requirements": [{"id": r.id, "text": r.text} for r in client.requirements],
            "goals": [{"name": g.name, "months": g.months} for g in profile.goals]}


# 每月保留的錢花在哪裡（畫面用，依 monthly_reserve 的 tag）
RESERVE_USES: dict[str, str] = {
    "family": "陪家人", "friends": "和朋友聚會", "health": "照顧健康", "growth": "學習與工作", "fun": "生活樂趣",
    "stability": "生活開銷",
}


def reserve_use(client: ClientInfo | None) -> str:
    """每月保留的錢要花在哪裡，例如「和朋友聚會」；沒有這種要求時為空字串。"""
    found = requirement(client, "monthly_reserve")
    return RESERVE_USES.get(str(found.tag), "客戶要求的用途") if found else ""


def share_limits(client: ClientInfo | None, base: int) -> list[dict]:
    """給方案設計員的要求：文字，slot_min、slot_max 另加用途與佔可分配金額（base）的百分比上下限。

    百分比往符合要求的方向取整數（下限進位、上限捨去）。
    """
    if client is None:
        return []
    items = []
    for r in client.requirements:
        item: dict = {"text": r.text}
        if base > 0 and r.kind == "slot_min":
            item |= {"slot": r.slot, "min_pct": min(100, -(-r.amount * 100 // base))}
        elif base > 0 and r.kind == "slot_max":
            item |= {"slot": r.slot, "max_pct": min(100, r.amount * 100 // base)}
        items.append(item)
    return items


def requirement(client: ClientInfo | None, kind: RequirementKind) -> Requirement | None:
    """某一種要求；沒有時為 None。"""
    return next((r for r in client.requirements if r.kind == kind), None) if client else None


def reserve_amount(client: ClientInfo | None) -> int:
    """每月要從結餘保留、實際會花掉的金額（monthly_reserve）；沒有時為 0。"""
    found = requirement(client, "monthly_reserve")
    return found.amount if found else 0


def cash_floor(client: ClientInfo | None) -> int:
    """客戶要求戶頭至少留多少現金（min_cash）；沒有時為 0。"""
    found = requirement(client, "min_cash")
    return found.amount if found else 0


def plan_checks(client: ClientInfo | None, profile: PlanProfile, surplus: int, allocation: Allocation,
                withdrawal: Withdrawal | None = None, goals: list[dict] | None = None) -> list[dict]:
    """方案階段：每項要求是否符合（第 1.2 節）。goals 為 scenario_metrics 的目標清單（goal_deadline 使用）。"""
    if client is None:
        return []
    used = withdrawal.amount if withdrawal is not None else 0
    liquid = sum(a.value for a in profile.assets if a.liquid)
    results = []
    for r in client.requirements:
        if r.kind == "monthly_reserve":
            met = surplus - allocation.total() >= r.amount
        elif r.kind == "min_cash":
            met = liquid - used >= r.amount
        elif r.kind == "goal_deadline":
            met = any(g["name"] == r.goal and bool(g.get("within_deadline")) for g in goals or [])
        else:
            value = getattr(allocation, str(r.slot))
            met = value >= r.amount if r.kind == "slot_min" else value <= r.amount
        results.append({"id": r.id, "text": r.text, "met": met})
    return results


def _goal_due(profile: PlanProfile, name: str | None, month: int) -> float:
    """第 month 個月底，這個目標應有的金額（依期限平均累積）。"""
    goal = next((g for g in profile.goals if g.name == name), None)
    return 0.0 if goal is None else goal.amount * min(1.0, month / goal.months)


def month_met(r: Requirement, profile: PlanProfile, log: MonthRecord) -> bool:
    """執行階段：某個月是否符合一項要求。"""
    if r.kind == "monthly_reserve":
        return log.reserve_paid >= r.amount
    if r.kind == "min_cash":
        return log.cash_end >= r.amount
    if r.kind == "goal_deadline":
        return log.goal_end >= _goal_due(profile, r.goal, log.month) * GOAL_TOLERANCE
    value = getattr(log.allocation_used, str(r.slot))
    return value >= r.amount if r.kind == "slot_min" else value <= r.amount


def life_checks(client: ClientInfo | None, profile: PlanProfile, logs: list) -> list[dict]:
    """執行階段：每項要求符合的月數；met 為全部月份都符合（goal_deadline 看最後一個月）。"""
    if client is None:
        return []
    results = []
    for r in client.requirements:
        flags = [month_met(r, profile, log) for log in logs]
        met = bool(flags) and (flags[-1] if r.kind == "goal_deadline" else all(flags))
        results.append({"id": r.id, "text": r.text, "met": met, "months_met": sum(flags), "months": len(flags)})
    return results
