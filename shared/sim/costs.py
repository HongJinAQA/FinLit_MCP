"""交易成本：成交金額、手續費、證交稅與二代健保補充保費；以 Decimal 計算避免浮點誤差。"""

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
        nhi_rate=sim.nhi_rate,
        nhi_threshold=sim.nhi_threshold,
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


def nhi_premium(gross_dividend: int, params: CostParams) -> int:
    """二代健保補充保費：單筆股利達門檻時為 round(股利 × 費率)，否則為 0。"""
    if gross_dividend < params.nhi_threshold:
        return 0
    return round_half_up(_dec(gross_dividend) * _dec(params.nhi_rate))
