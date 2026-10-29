"""shared/sim/strategies.py 的測試：單筆與定期定額比較。"""

import pytest

from shared.sim.strategies import compare_with_market
from tests.sim_helpers import PARAMS, fixture_market


def test_compare_strategies_on_fixture() -> None:
    """以假行情比較 ETF1 單筆與 4 個月定期定額 40,000 元。"""
    result = compare_with_market("ETF1", "2024-01", 4, 40_000, fixture_market(), PARAMS)
    lump, dca = result.lump_sum, result.dca
    # 單筆：100 元買 399 股（39,900 + 56 = 39,956），剩 44 元；2024-03 股利 798 元
    assert (lump.shares, lump.total_cost) == (399, 56)
    assert lump.final_value == 399 * 105 + 44 + 798
    # 定期定額每月 10,000 加前月零頭：
    # 99 股@100（9,920，剩 80）、111 股@90（10,010，剩 70）、91 股@110（10,030，剩 40）、
    # 95 股@105（9,995，剩 45）；2024-03 除息時持有 210 股，股利 420 元
    assert dca.shares == 396
    assert dca.total_cost == 20 * 4
    assert dca.cash_left == 45 + 420
    assert dca.avg_cost == pytest.approx(39_955 / 396)
    assert dca.final_value == 396 * 105 + 465
    assert dca.max_drawdown <= 0 and lump.max_drawdown <= 0
