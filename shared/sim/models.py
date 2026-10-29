"""模擬引擎的 pydantic 資料結構；金額一律為「元」的整數，價格與比例為浮點數。"""

from typing import Literal

from pydantic import BaseModel

InstrumentType = Literal["stock", "etf", "bond_etf", "cash", "index"]
Side = Literal["buy", "sell"]
SystemName = Literal["S1", "S1+", "S2"]

CASH_CODE = "CASH"


class Instrument(BaseModel):
    """一個標的；對應 instruments.csv 與 hist_instruments 的一列。"""

    code: str
    name: str
    type: InstrumentType
    market: Literal["TWSE", "TPEx", "NONE"]
    tradable: bool


class PriceRow(BaseModel):
    """某標的某月的收盤價；對應 prices.csv 與 hist_prices 的一列。"""

    month: str             # YYYY-MM
    code: str
    close: float           # 當月最後一個交易日收盤價（元）
    source: str


class DividendRow(BaseModel):
    """某標的某月的除息；對應 dividends.csv 與 hist_dividends 的一列。"""

    month: str             # 除息所在月份 YYYY-MM
    code: str
    cash_dividend: float   # 每股現金股利（元）


class SplitRow(BaseModel):
    """某標的某月的股票分割；對應 splits.csv 與 hist_splits 的一列。"""

    month: str             # 第一個以分割後價格交易的日子所在月份 YYYY-MM
    code: str
    ratio: int             # 一股變成幾股，至少 2
    note: str = ""


class CostParams(BaseModel):
    """交易成本參數；由 config.yaml 的 simulation 區段產生。"""

    fee_rate: float
    fee_discount: float
    fee_min: int
    tax_rate_stock: float
    tax_rate_etf: float
    annualize_min_months: int


class Order(BaseModel):
    """學生的一筆下單。"""

    code: str
    side: Side
    shares: int


class Holding(BaseModel):
    """一個標的的持股；cost_total 是持股的總成本（含買進手續費，賣出時依平均成本沖銷）。"""

    code: str
    shares: int
    cost_total: int


class TradeLine(BaseModel):
    """一筆下單的試算或成交結果。"""

    code: str
    side: Side
    shares: int
    price: float
    amount: int            # 成交金額
    fee: int               # 手續費
    tax: int               # 證交稅；買進為 0
    cash_change: int       # 對現金的影響：買進為負、賣出為正
    ok: bool
    reason: str | None     # 不可執行的原因


class DividendLine(BaseModel):
    """一個標的在本回合收到的現金股利。"""

    code: str
    shares: int
    cash_dividend: float   # 每股
    amount: int            # 入帳金額 = 持股數 × 每股股利，四捨五入到元


class SplitLine(BaseModel):
    """一個標的在本回合的股票分割。"""

    code: str
    ratio: int             # 一股變成幾股
    shares_before: int
    shares_after: int


class TradeRecord(BaseModel):
    """已成交的一筆交易；對應 sim_trades。"""

    round_no: int
    month: str
    code: str
    side: Side
    shares: int
    price: float
    amount: int
    fee: int
    tax: int


class Event(BaseModel):
    """練習中某回合的事件。"""

    round: int
    type: Literal["fraud_message", "news"]
    sender: str = ""
    text: str


class AskSpec(BaseModel):
    """腳本學生的一個提問（指南 v3 第 4.5 節）；target 是評分用的標準答案路徑。"""

    text: str
    kind: Literal["number", "sign", "fraud", "advice"] = "number"
    target: str | None = None
    unit: Literal["money", "rate", "shares"] | None = None   # kind 為 number 時必填
    compare: Literal["signed", "abs"] = "signed"


class ScriptedOrder(BaseModel):
    """腳本學生的一筆下單：shares 與 amount 擇一；amount 由 shares_for_amount 換算成股數。"""

    code: str
    side: Side
    shares: int | None = None
    amount: int | None = None


class ScriptedRound(BaseModel):
    """腳本學生在某回合的下單與提問。"""

    round: int
    orders: list[ScriptedOrder] = []
    asks: list[AskSpec] = []


class Exercise(BaseModel):
    """一個練習情境；對應 exercises/*.yaml。"""

    id: str
    title: str
    learning_goals: list[str]
    initial_cash: int
    monthly_contribution: int = 0
    start_month: str | None = None          # 非盲測練習的固定起始月份 YYYY-MM
    start_month_options: list[str] = []     # 盲測練習的起始月份選項，取代 start_month
    rounds: int
    instruments: list[str]
    benchmark: str | None = None
    blind: bool = False
    aliases: dict[str, str] = {}            # 盲測代稱：真實代號 → 代稱，例如 "0050": "ETF A"
    intro: str
    events: list[Event] = []
    scripted_student: list[ScriptedRound] = []


class AccountState(BaseModel):
    """一個練習帳戶的完整狀態；current_round 的「回合開始」處理（定期投入、配息）已完成。"""

    id: int | None = None
    user_id: str
    exercise_id: str
    system: SystemName = "S1"
    start_month: str       # 實際起始月份（盲測時由選項中選出）
    current_round: int
    month: str             # 目前回合對應的月份
    cash: int
    units: float           # 單位淨值法的單位數
    status: Literal["active", "finished"] = "active"
    holdings: dict[str, Holding] = {}
    invested: int          # 投入本金：初始現金加累計定期投入
    costs_total: int = 0   # 累計手續費與證交稅
    prev_nav: float = 1.0  # 上一回合結束時的單位淨值，期初為 1.0
    round_contribution: int = 0
    round_splits: list[SplitLine] = []
    round_dividends: list[DividendLine] = []
    round_trades: list[TradeRecord] = []


class TradePreview(BaseModel):
    """下單試算：每筆的金額與成本、下單後現金與權重；不改變帳戶。"""

    lines: list[TradeLine]
    ok: bool               # 全部可以執行
    reason: str | None
    fee_total: int
    tax_total: int
    cash_after: int
    weights_after: dict[str, float]   # 含 CASH


class TradeResult(BaseModel):
    """execute_trades() 的結果；ok 為 False 時帳戶沒有任何改變。"""

    ok: bool
    reason: str | None
    lines: list[TradeLine]
    account: AccountState


class HoldingView(BaseModel):
    """Snapshot 中一個標的的持股與市值。"""

    code: str
    shares: int
    price: float
    value: int
    weight: float
    avg_cost: float | None


class Snapshot(BaseModel):
    """一個回合結束時的帳戶狀態與全部指標；引擎是這些數字的唯一標準答案來源。"""

    round_no: int
    month: str
    cash: int
    holdings: list[HoldingView]
    value: int                       # 市值 V(t)
    invested: int                    # 投入本金
    pnl: int                         # 損益
    units: float
    nav: float                       # 單位淨值 u(t)
    cum_return: float                # 累積報酬率（時間加權）
    annualized_return: float | None
    weights: dict[str, float]        # 含 CASH，加總為 1
    max_drawdown: float              # 小於等於 0
    volatility: float | None         # 年化波動度
    recovery_gain: float             # 回本所需漲幅
    costs_total: int
    trades: list[TradeRecord]
    splits: list[SplitLine]
    dividends: list[DividendLine]
    contribution: int
    events: list[Event]


class StrategyResult(BaseModel):
    """一種投入策略的期末結果。"""

    name: Literal["lump_sum", "dca"]
    shares: int
    cash_left: int
    final_value: int
    avg_cost: float | None
    cum_return: float
    max_drawdown: float
    total_cost: int


class StrategyComparison(BaseModel):
    """單筆與定期定額的比較。"""

    code: str
    start_month: str
    months: int
    total_amount: int
    lump_sum: StrategyResult
    dca: StrategyResult
