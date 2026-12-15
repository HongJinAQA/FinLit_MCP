"""模擬財務人生的卡片、資料表與服務（docs/spec/architecture_life.md 第 8、10、11 節；暫存資料庫，不連網）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.life import cards
from shared.life import service as life
from shared.life.models import CardChoice, MonthDecisions, OrderInput
from shared.plan import flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from tests.fakes import use_temp_config
from tests.plan_helpers import ready_for_life, write_profile

DECK = cards.load_deck("exercises/life/cards.yaml")


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    plan_service.clear_cache()
    yield
    load_config.cache_clear()


def _choice(pid: str, month: int) -> CardChoice:
    """本月卡片的選擇：決策卡選第一個選項。"""
    preview = life.preview(pid)
    assert preview.month == month
    option = preview.card.options[0]["id"] if preview.card.kind == "decision" else None
    return CardChoice(card_id=preview.card.id, option_id=option)


def _play(pid: str, months: int) -> None:
    """照計畫月結 months 個月（決策卡都選第一個選項）。"""
    for n in range(1, months + 1):
        life.advance(pid, n, f"idem-{n}", MonthDecisions(card=_choice(pid, n)))


# ---------------------------------------------------------------- 卡片


def test_schedule_pins_market_cards_and_avoids_repeats() -> None:
    """市場卡固定在第 3、6 個月；同一類別在一輪中不重複；同一位使用者重抽結果相同。"""
    for pid in ("a", "b", "c", "d"):
        ids = [cards.draw(DECK, pid, n).id for n in range(1, 13)]
        assert ids[2] == "hot_stock" and ids[5] == "crash_news"
        assert len(set(ids)) == 12
        assert ids == [cards.draw(DECK, pid, n).id for n in range(1, 13)]


def test_amount_scaling_and_expression_whitelist() -> None:
    """金額依收入或生活支出縮放到百元；表示式只接受白名單格式。"""
    bonus = DECK.get("bonus_split")
    assert cards.scaled_amount(bonus, 36000, 23500) == 54000
    assert cards.scaled_amount(DECK.get("wedding"), 36000, 23500) == 5900
    assert cards.evaluate("-amount*0.25", 23500) == -5875
    assert cards.evaluate("+amount", 100) == 100
    assert cards.evaluate("+1200", 0) == 1200
    for bad in ("__import__('os')", "amount**2", "-amount*x"):
        with pytest.raises(ValueError):
            cards.evaluate(bad, 100)


def test_card_effects_and_insurance() -> None:
    """決策卡要有選項；住院卡有醫療保障時只自付 10%；詐騙卡記錄結果。"""
    hospital = DECK.get("hospital")
    assert cards.effect(hospital, None, 28800, insured=False).cash == -28800
    assert cards.effect(hospital, None, 28800, insured=True).cash == -2880
    fraud = DECK.get("fake_invest_group")
    assert cards.effect(fraud, "verify", 18000, False).fraud == "avoided"
    with pytest.raises(ValueError):
        cards.effect(fraud, None, 18000, False)
    phone = cards.effect(DECK.get("phone_broken"), "installment", 23500, False)
    assert phone.debt is not None and phone.debt.principal == 23500 and phone.debt.months == 12


def test_card_view_hides_effects_and_uses_aliases() -> None:
    """畫面與工具用的卡片不含效果；熱門股卡用代稱與上個月的真實漲跌。"""
    market = life.load_market()
    view = cards.view(DECK.get("hot_stock"), 18000, market, 3)
    text = view.model_dump_json()
    assert "effects" not in text and "over_plan" not in text
    assert "股票 C" in view.text and "+34.4%" in view.text
    assert "2618" not in text and "長榮" not in text


# ---------------------------------------------------------------- 服務


def test_start_requires_step_six_and_locks_plan() -> None:
    """第 6 步完成才能開始；開始後計畫鎖定，第 5、6 步不能再修改；重複開始回傳同一份計畫。"""
    pid = plan_service.create_profile("persona", "plan_xiaochen").profile_id
    with pytest.raises(life.LifeError):
        life.start(pid)
    pid = ready_for_life()
    plan = life.start(pid, "0050")
    assert plan.dca_code == "0050"
    assert life.start(pid, None).dca_code == "0050"
    assert flow.life_locked(pid)
    with pytest.raises(flow.StepError):
        flow.submit_reason(pid, "想要改一下理由，這段文字超過二十個字的長度。")


def test_preview_and_idempotent_advance() -> None:
    """預覽顯示第 1 個月；同一個 idem_key 重送不會重複月結；不同 idem_key 或過時的月份丟出 VersionConflict。"""
    pid = ready_for_life()
    life.start(pid)
    preview = life.preview(pid)
    assert preview.month == 1 and preview.state.cash == 50000
    assert {r.alias for r in preview.market} >= {"ETF A", "股票 D"}
    choice = _choice(pid, 1)
    first = life.advance(pid, 1, "k1", MonthDecisions(card=choice))
    again = life.advance(pid, 1, "k1", MonthDecisions(card=choice))
    assert first.model_dump() == again.model_dump()
    assert len(db.list_life_months(pid)) == 1
    with pytest.raises(db.VersionConflict):
        life.advance(pid, 1, "other", MonthDecisions(card=choice))
    with pytest.raises(db.VersionConflict):
        life.advance(pid, 3, "k3", MonthDecisions(card=choice))


def test_decision_card_requires_choice() -> None:
    """決策卡沒有選擇時不能月結。"""
    pid = ready_for_life()
    life.start(pid)
    preview = life.preview(pid)
    if preview.card.kind == "decision":
        with pytest.raises(life.LifeError):
            life.advance(pid, 1, "k1", MonthDecisions(card=CardChoice(card_id=preview.card.id)))


def test_twelve_months_year_end_restart_and_delete() -> None:
    """走完 12 個月：第 7 步完成、產生年終盤點；重新開始後可以再玩；刪除全部資料會清掉模擬紀錄。"""
    pid = ready_for_life()
    life.start(pid, "0050")
    _play(pid, 12)
    assert life.finished(pid)
    _, state = flow.load_state(pid)
    assert LIFE_STEP in state.completed
    review = life.year_end(pid)
    assert len(review.indicators) == 5 and review.reference_grade in review.allowed_grades
    assert db.get_life_review(pid) is not None
    with pytest.raises(life.LifeError):
        life.preview(pid)
    life.restart(pid)
    assert not life.started(pid)
    _, state = flow.load_state(pid)
    assert LIFE_STEP not in state.completed and not flow.life_locked(pid)
    life.start(pid)
    _play(pid, 1)
    plan_service.delete_all(pid)
    assert db.get_life_run(pid) is None and not db.list_life_months(pid)


def test_preview_orders_does_not_change_state() -> None:
    """下單試算不改變帳面。"""
    pid = ready_for_life()
    life.start(pid)
    results = life.preview_orders(pid, [OrderInput(code="0050", side="buy", shares=10)])
    assert results[0].ok and results[0].cash_change < 0
    assert life.preview(pid).state.cash == 50000


def test_profile_snapshot_is_used_during_simulation() -> None:
    """模擬中以開始時的檔案快照計算，之後修改檔案不影響本輪。"""
    pid = ready_for_life()
    life.start(pid)
    profile = plan_service.require_profile(pid)
    changed = profile.model_copy(update={"incomes": [profile.incomes[0].model_copy(update={"monthly": 99999})]})
    write_profile(changed)
    assert life.preview(pid).income == 36000
