"""規則版本 2 的難度（K6）：認真的規劃師很少需要動用循環，亂花錢仍然會出問題；題數與會議次數不變。

這裡用較少的種子；30 個種子的結果見 docs/design/s2_decisions.md。執行時間約十幾秒。
"""

import pytest

from shared.life import cards
from tests.life_v2_helpers import CLIENTS, YearRun, adjust_when_flagged, build_context, simulate_year

SEEDS = range(10)


def _revolved(run: YearRun) -> bool:
    """這一年是否動用過信用卡循環。"""
    return any(m.revolving_added > 0 for m in run.months)


@pytest.mark.parametrize("persona", CLIENTS)
def test_sensible_planner_rarely_revolves(persona: str) -> None:
    """付得起時顧客戶在意的事、有落差時調整：動用循環的年份不超過一成；題數 15–20、會議 3 次。"""
    runs = [simulate_year(persona, seed, "balanced", adjust_when_flagged) for seed in SEEDS]
    assert sum(_revolved(r) for r in runs) <= len(runs) * 0.1
    assert all(15 <= r.choices <= 20 and len(r.meetings) == 3 for r in runs)


def test_shocks_still_hurt_and_lavish_play_fails() -> None:
    """一律選最貴的：底子薄的客戶多數年份動用循環；意外仍會讓現金變少。"""
    for persona in ("plan_amei", "plan_xiaoya"):
        runs = [simulate_year(persona, seed, "expensive") for seed in range(4)]
        assert sum(_revolved(r) for r in runs) >= 3
    runs = [simulate_year("plan_amei", seed, "balanced", adjust_when_flagged) for seed in range(4)]
    assert all(min(m.cash_end for m in r.months[3:]) < r.months[0].cash_end for r in runs)


def test_cards_fit_every_client() -> None:
    """卡片對學生與不開車的客戶都說得通：沒有代步工具大修；一次性的意外不超過一個月的收入。"""
    for persona in CLIENTS:
        ctx = build_context(persona, 0)
        for card in ctx.deck.cards:
            assert "代步" not in card.title + card.text and "機車" not in card.text
            if card.kind == "event" and card.amount.base != "fixed":
                effect = cards.effect(card, None, cards.scaled_amount(card, ctx.engine.income, ctx.engine.living), False)
                assert -effect.cash <= ctx.engine.income * 0.25
