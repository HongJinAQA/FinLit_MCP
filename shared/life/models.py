"""模擬財務人生的資料結構（docs/spec/architecture_life.md 第 5 節）。

金額一律為整數元；利率為小數（15% 存成 0.15）。
"""

from typing import Literal

from pydantic import BaseModel, Field

from shared.plan.models import Allocation, DebtKind, Withdrawal

LifeDebtKind = DebtKind | Literal["revolving", "installment"]
Side = Literal["buy", "sell"]


class LifePlan(BaseModel):
    """計畫 v1：第 4 步選定的分配與現有存款的一次性動用；dca_code 為定期定額標的（None 代表投資金額留在現金）。

    withdrawal 的額外還債與目標儲蓄在起始帳面處理，投資在第 1 個月和定期定額一起買進（決策 D-63）。
    舊的模擬資料沒有 withdrawal，預設沒有動用。
    emergency_target_months 是第 4 步使用者設定的預備金目標月數，開始時鎖定；
    舊資料為 None，行為偵測改用規則檔的參考下界（決策 D-68）。
    """

    allocation: Allocation
    dca_code: str | None = None
    withdrawal: Withdrawal = Withdrawal()
    emergency_target_months: float | None = None


class Holding(BaseModel):
    """一檔持股；cost_total 為買進成本（含手續費），賣出時依比例扣除。"""

    code: str
    shares: int = Field(ge=0)
    cost_total: int = Field(ge=0)


class LifeDebt(BaseModel):
    """模擬中的一筆負債。"""

    name: str
    balance: int = Field(ge=0)
    annual_rate: float = Field(ge=0, le=1)
    min_payment: int = Field(ge=0)
    kind: LifeDebtKind = "other"
    high_interest: bool = False


class LifeState(BaseModel):
    """月結後的帳面；month 為 0 時是起始狀態。"""

    month: int = Field(default=0, ge=0)
    cash: int = 0
    goal: int = 0
    other_assets: int = 0
    debts: list[LifeDebt] = []
    holdings: list[Holding] = []
    living_delta: int = 0           # 卡片造成的持續性生活支出增減（例如訂閱、保費）
    insured: bool = False
    cum_interest: int = 0
    cum_dividends: int = 0
    realized_pl: int = 0            # 已實現損益（賣出淨額 − 賣出部分的成本）

    def shares(self, code: str) -> int:
        """某標的的持股數。"""
        return next((h.shares for h in self.holdings if h.code == code), 0)

    @property
    def debt_total(self) -> int:
        """負債餘額合計。"""
        return sum(d.balance for d in self.debts)

    @property
    def high_interest_left(self) -> int:
        """高利負債（含循環）的餘額合計。"""
        return sum(d.balance for d in self.debts if d.high_interest and d.balance > 0)


class CardChoice(BaseModel):
    """使用者對本月卡片的選擇；事件卡的 option_id 為 None。"""

    card_id: str
    option_id: str | None = None


class OrderInput(BaseModel):
    """一筆下單：以第 n 個月的收盤價成交。"""

    code: str
    side: Side
    shares: int = Field(gt=0)


class Repayment(BaseModel):
    """從現金額外還款給某一筆負債。"""

    debt_name: str
    amount: int = Field(gt=0)


class MonthDecisions(BaseModel):
    """一個月的全部決定；allocation 為 None 代表照計畫 v1。"""

    card: CardChoice | None = None
    allocation: Allocation | None = None
    orders: list[OrderInput] = []
    repayments: list[Repayment] = []


class NewDebt(BaseModel):
    """卡片造成的新負債（分期）：本息平均攤還。"""

    name: str
    principal: int = Field(gt=0)
    annual_rate: float = Field(ge=0, le=1)
    months: int = Field(gt=0, le=120)


class CardEffect(BaseModel):
    """卡片選項換算後的效果（金額已縮放）；由 shared/life/cards.py 產生。"""

    cash: int = 0                   # 一次性收支，負數為支出
    income: int = 0                 # 本月收入增減
    living_delta: int = 0           # 之後每月生活支出的增減（本月起）
    debt: NewDebt | None = None
    insure: bool = False
    order_code: str | None = None   # 例如熱門股卡「跟著買」：轉成本月的買單
    order_amount: int = 0
    fraud: Literal["avoided", "victim"] | None = None
    over_plan: bool = False

    @property
    def spending(self) -> int:
        """本月的一次性支出（正數），算儲蓄率時視為消費。"""
        return -self.cash if self.cash < 0 else 0


class TradeResult(BaseModel):
    """一筆下單的成交結果（試算或實際成交）。"""

    code: str
    side: Side
    shares: int
    price: float
    amount: int = 0
    fee: int = 0
    tax: int = 0
    cash_change: int = 0
    ok: bool = True
    reason: str | None = None
    source: Literal["dca", "user", "card"] = "user"


class RepaymentResult(BaseModel):
    """一筆額外還款的結果。"""

    debt_name: str
    requested: int
    paid: int


class BehaviorEvent(BaseModel):
    """行為紀錄（docs/spec/architecture_life.md 第 7 節）；detail 不含金額以外的個資。"""

    id: str
    month: int
    detail: dict = {}


class MonthLog(BaseModel):
    """一個月的明細（畫面、工具與年終盤點共用）。"""

    month: int
    market_month: str
    income: int
    living: int
    card_cash: int = 0
    card_spending: int = 0
    premium: int = 0
    interest: int = 0
    debt_paid: int = 0
    goal_in: int = 0
    dividends: int = 0
    trades: list[TradeResult] = []
    repayments: list[RepaymentResult] = []
    revolving_added: int = 0
    allocation_used: Allocation
    deviated: bool = False
    behaviors: list[BehaviorEvent] = []
    cash_end: int = 0
    goal_end: int = 0             # 月底的目標儲蓄（每日人生；客戶要求檢查用）
    reserve_paid: int = 0         # 當月實際花掉的每月聚會支出（規則版本 2）
    emergency_months: float | None = None
    market_value: int = 0
    debt_total: int = 0
    net_worth: int = 0
    high_interest_left: int = 0
    savings_rate: float | None = None


class MonthResult(BaseModel):
    """engine.step 的回傳：月結後的帳面與這個月的明細。"""

    state: LifeState
    log: MonthLog


# ---------------------------------------------------------------- 季度會議（docs/spec/architecture_client.md 第 4.5 節）


class MonthMark(BaseModel):
    """一個月的重點（規則版本 2 存在 DayState.marks，季度會議與客戶要求檢查用；完整明細在 MonthLog）。"""

    month: int
    cash_end: int
    goal_end: int
    reserve_paid: int
    allocation_used: Allocation
    revolving_added: int = 0
    high_interest_left: int = 0
    emergency_months: float | None = None
    savings_rate: float | None = None
    auto: dict[str, int] = {}     # 當月的自動事件：事件 id → 次數


HighInterest = Literal["none", "cleared", "reduced", "not_reduced"]
FlagKey = Literal["requirement_unmet", "emergency_down", "goal_behind", "revolving", "high_interest_left"]


class QuarterData(BaseModel):
    """季度會議的當季數據（含金額；給工具時由 daily_service.quarter_view 依權限遮蔽）。不含投資漲跌。"""

    quarter: int
    month: int
    emergency_months_start: float | None    # 上次會議時（第一次為開始時）
    emergency_months_now: float | None
    emergency_target_months: float
    savings_rate_avg: float | None
    high_interest: HighInterest
    high_interest_left: int
    requirements: list[dict]                # life_checks 的結果（只看這一季的月份）
    goals: list[dict]                       # [{"name", "progress", "expected"}]
    flags: list[FlagKey]
    auto_count: int
    auto_top: list[str]                     # 次數最多的自動事件標題
    cash: int
    goal: int
    debt_total: int
    surplus: int                            # 目前每月結餘：調整後的分配合計上限
    allocation: Allocation                  # 會議開始時的每月分配


class MeetingInput(BaseModel):
    """規劃師在季度會議的決定；adjust 時 allocation 為之後每月的新分配。長度與可行性由引擎檢查（DayError）。"""

    decision: Literal["keep", "adjust"]
    allocation: Allocation | None = None
    reason: str = ""
    prepay: int = Field(default=0, ge=0)    # 客戶模式：建議客戶從現金提前還高利負債的金額（architecture_client.md 第 12.5 節）
    prepay_debt: str | None = None          # 提前還款的負債名稱


class MeetingRecord(BaseModel):
    """一次季度會議的結果。reason 只存在資料庫，不送進工具（D-74）。

    flags 為會議時的落差；resolved_flags 為其中「這次調整有增加相關用途」或提前還款處理了的落差（其他情況為空）；
    data 保存當季數據，之後查看與評分不必重算。
    """

    quarter: int
    decision: Literal["keep", "adjust"]
    reason: str
    before: Allocation
    after: Allocation
    flags: list[FlagKey]
    resolved_flags: list[FlagKey] = []
    data: QuarterData
    prepaid: int = 0                        # 會議中提前還款的金額；舊紀錄沒有時為 0（第 12.5 節）
    prepay_debt: str | None = None
