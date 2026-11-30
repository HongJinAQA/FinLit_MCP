"""交易成本：成交金額、手續費與證交稅；以 Decimal 計算避免浮點誤差。"""

from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from shared.config import load_config
from shared.sim.models import CostParams, InstrumentType, Side


def _dec(value: float | int) -> Decimal:
    """把數字轉成 Decimal；先轉字串，避免 0.001425 這類浮點數帶進誤差。"""
    return Decimal(str(value))


def round_half_up(value: float | Decimal) -> int:
    """四捨五入到整數（0.5 進位），不使用 Python round() 的銀行家捨入。"""
    return int(_dec(value).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def floor_int(value: float | Decimal) -> int:
    """無條件捨去到整數。"""
    return int(_dec(value).quantize(Decimal(1), rounding=ROUND_FLOOR))


def cost_params() -> CostParams:
    """從 config.yaml 的 simulation 區段建立交易成本參數。"""
    sim = load_config().simulation
    return CostParams(
        fee_rate=sim.fee_rate,
        fee_discount=sim.fee_discount,
        fee_min=sim.fee_min,
        tax_rate_stock=sim.tax_rate_stock,
        tax_rate_etf=sim.tax_rate_etf,
        annualize_min_months=sim.annualize_min_months,
    )


def trade_amount(shares: int, price: float) -> int:
    """成交金額 = 股數 × 價格，四捨五入到元。"""
    return round_half_up(_dec(shares) * _dec(price))


def trade_fee(amount: int, params: CostParams) -> int:
    """手續費 = max(floor(成交金額 × 費率 × 折扣), 最低手續費)。"""
    fee = floor_int(_dec(amount) * _dec(params.fee_rate) * _dec(params.fee_discount))
    return max(fee, params.fee_min)


def tax_rate(instrument_type: InstrumentType, params: CostParams) -> float:
    """證交稅率：股票用 tax_rate_stock，ETF 與債券 ETF 用 tax_rate_etf，其他為 0。"""
    if instrument_type == "stock":
        return params.tax_rate_stock
    if instrument_type in ("etf", "bond_etf"):
        return params.tax_rate_etf
    return 0.0


def trade_tax(side: Side, instrument_type: InstrumentType, amount: int, params: CostParams) -> int:
    """證交稅 = floor(成交金額 × 稅率)，只在賣出時收取。"""
    if side != "sell":
        return 0
    return floor_int(_dec(amount) * _dec(tax_rate(instrument_type, params)))


def trade_cost(
    side: Side, instrument_type: InstrumentType, shares: int, price: float, params: CostParams
) -> tuple[int, int, int]:
    """回傳一筆交易的（成交金額, 手續費, 證交稅）。"""
    amount = trade_amount(shares, price)
    return amount, trade_fee(amount, params), trade_tax(side, instrument_type, amount, params)


def shares_for_amount(
    price: float, budget: int, fee_rate: float, fee_discount: float, fee_min: int
) -> int:
    """回傳「成交金額加手續費不超過 budget」的最大股數；買不起任何一股時回傳 0。"""
    params = CostParams(
        fee_rate=fee_rate, fee_discount=fee_discount, fee_min=fee_min,
        tax_rate_stock=0.0, tax_rate_etf=0.0, annualize_min_months=12,
    )
    shares = floor_int(_dec(budget) / _dec(price))
    while shares > 0:
        amount = trade_amount(shares, price)
        if amount + trade_fee(amount, params) <= budget:
            return shares
        shares -= 1
    return 0
