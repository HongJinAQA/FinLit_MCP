"""引擎測試共用的假資料：tests/fixtures/history 的行情、架構書 6.1 的成本參數與練習。"""

from pathlib import Path

from shared.sim.history import MarketData
from shared.sim.models import CostParams, Exercise

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "history"

PARAMS = CostParams(
    fee_rate=0.001425, fee_discount=1.0, fee_min=20, tax_rate_stock=0.003, tax_rate_etf=0.001,
    nhi_rate=0.0211, nhi_threshold=20000, annualize_min_months=12,
)


def fixture_market() -> MarketData:
    """讀取 2024-01 至 2024-04 的假行情。"""
    return MarketData.from_csv(FIXTURE_DIR)


def fixture_exercise(**overrides: object) -> Exercise:
    """回傳 4 回合、初始現金 100,000、無定期投入的測試練習；可用參數覆寫欄位。"""
    data: dict[str, object] = {
        "id": "fx01",
        "title": "測試練習",
        "learning_goals": ["測試"],
        "initial_cash": 100_000,
        "monthly_contribution": 0,
        "start_month": "2024-01",
        "rounds": 4,
        "instruments": ["ETF1", "STK1", "BOND1", "CASH"],
        "intro": "測試用",
    }
    data.update(overrides)
    return Exercise(**data)
