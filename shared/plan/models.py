"""理財規劃練習室的資料結構（docs/spec/architecture_plan.md 第 5.1、5.3 節）。

金額一律為整數元；利率為小數（15% 存成 0.15）。
"""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

MAX_MONEY = 100_000_000          # 單一項目金額上限（1 億）
DebtKind = Literal["credit_card", "student_loan", "mortgage", "car", "personal", "other"]
PriorityItem = Literal["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"]
PriorityStatus = Literal["urgent", "needed", "later", "ok", "na"]
Light = Literal["green", "yellow", "red"]
# 在意的事的 6 個標籤（客戶的 ClientInfo.values 與 self 的 PlanProfile.values 共用；畫面文字見 client.VALUE_LABELS）
ClientTag = Literal["family", "friends", "health", "growth", "fun", "stability"]

PRIORITY_LABELS: dict[str, str] = {
    "high_interest_debt": "還清高利負債",
    "emergency_fund": "存緊急預備金",
    "insurance": "補足基本保障",
    "goal_saving": "為目標儲蓄",
    "investing": "開始投資",
}
DEBT_KIND_LABELS: dict[str, str] = {
    "credit_card": "信用卡", "student_loan": "學貸", "mortgage": "房貸", "car": "車貸",
    "personal": "信貸", "other": "其他",
}


class IncomeItem(BaseModel):
    """一項每月收入。"""

    name: str = Field(min_length=1, max_length=20)
    monthly: int = Field(ge=0, le=MAX_MONEY)


class ExpenseItem(BaseModel):
    """一項每月生活支出（不含負債的最低還款）。"""

    name: str = Field(min_length=1, max_length=20)
    monthly: int = Field(ge=0, le=MAX_MONEY)
    essential: bool = True


class AssetItem(BaseModel):
    """一項資產；liquid 為 true 代表可以隨時動用且本金不波動（活存、現金）。"""

    name: str = Field(min_length=1, max_length=20)
    value: int = Field(ge=0, le=MAX_MONEY)
    liquid: bool = True


class DebtItem(BaseModel):
    """一筆負債。"""

    name: str = Field(min_length=1, max_length=20)
    balance: int = Field(ge=0, le=MAX_MONEY)
    annual_rate: float = Field(ge=0, le=1)
    min_payment: int = Field(ge=0, le=MAX_MONEY)
    kind: DebtKind = "other"


class Insurance(BaseModel):
    """基本保障；None 代表還沒回答。"""

    medical: bool | None = None
    accident: bool | None = None
    life: bool | None = None


class GoalItem(BaseModel):
    """使用者的一個目標：金額與希望幾個月內達成（docs/spec/architecture_flow.md 第 5.1 節）。"""

    name: str = Field(min_length=1, max_length=20)
    amount: int = Field(ge=1, le=MAX_MONEY)
    months: int = Field(ge=1, le=120)


class PlanProfile(BaseModel):
    """一位使用者的理財檔案；version 用於樂觀鎖。

    goals、priority_ranking、worries 是第 2 步一併蒐集的質化資料（規劃流程修訂）。
    """

    profile_id: str
    mode: Literal["persona", "self"] = "self"
    persona_id: str | None = None
    display_name: str = "你"
    age: int | None = Field(default=None, ge=15, le=100)
    dependents: int = Field(default=0, ge=0, le=20)
    incomes: list[IncomeItem] = []
    expenses: list[ExpenseItem] = []
    assets: list[AssetItem] = []
    debts: list[DebtItem] = []
    no_debt_confirmed: bool = False
    insurance: Insurance = Insurance()
    goal_invest_monthly: int = Field(default=0, ge=0, le=MAX_MONEY)
    goals: list[GoalItem] = Field(default=[], max_length=3)
    priority_ranking: list[PriorityItem] = []
    worries: str = Field(default="", max_length=300)
    # 我在意的事（self 模式，0–3 個、選填、不算完整度；客戶模式忽略，以 client.values 為準，D-203）
    values: list[ClientTag] = Field(default=[], max_length=3)
    version: int = 0

    @property
    def is_client(self) -> bool:
        """是否為客戶（練習角色）：玩家是規劃師，客戶的數字與目標唯讀（docs/spec/architecture_client.md 第 1.4 節）。"""
        return self.mode == "persona"

    @property
    def owner(self) -> str:
        """這份資料是誰的（畫面與範本文字用）：客戶的名字，或「你」（用自己的數字時）。"""
        return self.display_name if self.is_client else "你"

    @model_validator(mode="after")
    def _check_ranking(self) -> "PlanProfile":
        """排序可以只排一部分（試玩回饋：不要求排完），但同一個項目不能重複。"""
        if len(set(self.priority_ranking)) != len(self.priority_ranking):
            raise ValueError("優先順序的項目不能重複")
        return self


class Allocation(BaseModel):
    """每月結餘的分配（方案試算）；各項為每月金額。"""

    debt_extra: int = Field(default=0, ge=0, le=MAX_MONEY)
    emergency: int = Field(default=0, ge=0, le=MAX_MONEY)
    insurance: int = Field(default=0, ge=0, le=MAX_MONEY)
    goal: int = Field(default=0, ge=0, le=MAX_MONEY)
    invest: int = Field(default=0, ge=0, le=MAX_MONEY)

    def total(self) -> int:
        """分配的合計。"""
        return self.debt_extra + self.emergency + self.insurance + self.goal + self.invest


WithdrawUse = Literal["debt_extra", "goal", "invest"]
WITHDRAW_USE_LABELS: dict[str, str] = {"debt_extra": "額外還債", "goal": "目標儲蓄", "invest": "投資"}


class Withdrawal(BaseModel):
    """現有存款的一次性動用（docs/spec/architecture_flow.md 第 18.3 節）；amount 為 0 代表沒有動用。

    在試算第 1 個月月初從流動存款（含預備金）扣出，用途為額外還債、目標儲蓄或投資（決策 D-55、D-56）。
    """

    amount: int = Field(default=0, ge=0, le=MAX_MONEY)
    use: WithdrawUse = "debt_extra"

    def by_use(self) -> dict[str, int]:
        """依用途分開的動用金額（比較方案差異用）。"""
        return {key: (self.amount if key == self.use else 0) for key in WITHDRAW_USE_LABELS}


ALLOCATION_LABELS: dict[str, str] = {
    "debt_extra": "額外還債", "emergency": "預備金", "insurance": "保費", "goal": "目標儲蓄", "invest": "投資",
}
# 排序項目 ↔ 分配用途（一一對應；決策 D-36）
PRIORITY_SLOTS: dict[str, str] = {
    "high_interest_debt": "debt_extra", "emergency_fund": "emergency", "insurance": "insurance",
    "goal_saving": "goal", "investing": "invest",
}


class FormulaStep(BaseModel):
    """一個數字的計算式，給畫面上的 ⓘ 與 Audit 使用。"""

    name: str
    formula: str
    substituted: str
    value: float


class CalcResult(BaseModel):
    """計算函式的共同回傳格式；calc_id 由輸入決定，可當快取鍵。"""

    calc_id: str
    kind: str
    rule_version: str
    data: dict
    formulas: list[FormulaStep] = []
