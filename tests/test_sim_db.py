"""模擬引擎讀寫資料庫的測試：用暫存資料庫與假行情走完案例 A，確認存回讀出的數字一致。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import shared.sim.engine as engine
import shared.sim.rebalance as rebalance
from shared import db
from shared.config import load_config
from shared.sim.history import read_history_csv
from shared.sim.models import Order
from tests.sim_helpers import FIXTURE_DIR, fixture_exercise


@pytest.fixture
def sim_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """填入假金鑰、把資料庫換成暫存檔、匯入假行情，並讓練習固定為測試練習。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    cfg = cfg.model_copy(
        update={"paths": cfg.paths.model_copy(update={"db": str(tmp_path / "test.db")})}
    )
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    db.replace_history(*read_history_csv(FIXTURE_DIR))
    monkeypatch.setattr(engine, "load_exercise", lambda exercise_id: fixture_exercise())
    monkeypatch.setattr(rebalance, "load_exercise", lambda exercise_id: fixture_exercise())
    yield
    load_config.cache_clear()


def test_case_a_through_database(sim_db: None) -> None:
    """透過資料庫走完案例 A：每回合的市值與成交紀錄存回讀出後一致。"""
    account = engine.create_account("u1", "fx01")
    assert account.id is not None
    result = engine.execute_trades(
        account.id, [Order(code="ETF1", side="buy", shares=500), Order(code="STK1", side="buy", shares=400)]
    )
    assert result.ok
    assert engine.get_account(account.id) == result.account.model_copy(update={"id": account.id})
    assert engine.live_snapshot(account.id).value == 99_901

    engine.advance_round(account.id)
    engine.execute_trades(account.id, [Order(code="STK1", side="sell", shares=400)])
    engine.advance_round(account.id)
    engine.advance_round(account.id)
    last = engine.advance_round(account.id)

    assert [s.value for s in engine.get_snapshots(account.id)] == [99_901, 98_795, 109_795, 107_295]
    assert last.cum_return == pytest.approx(0.07295)
    assert engine.get_account(account.id).status == "finished"
    assert engine.live_snapshot(account.id) == last
    assert [(t.round_no, t.code, t.fee) for t in db.list_sim_trades(account.id)] == [
        (1, "ETF1", 71), (1, "STK1", 28), (2, "STK1", 34)
    ]
    with pytest.raises(engine.SimError):
        engine.advance_round(account.id)


def test_rejected_trade_not_saved(sim_db: None) -> None:
    """不可執行的下單不寫入資料庫。"""
    account = engine.create_account("u1", "fx01")
    result = engine.execute_trades(account.id, [Order(code="ETF1", side="buy", shares=5000)])
    assert not result.ok
    assert db.list_sim_trades(account.id) == []
    assert engine.get_account(account.id).cash == 100_000


def test_preview_and_find_account(sim_db: None) -> None:
    """試算不改變資料庫；find_sim_account 找得到最新帳戶。"""
    account = engine.create_account("u1", "fx01")
    preview = engine.preview_trade(account.id, [Order(code="ETF1", side="buy", shares=500)])
    assert preview.fee_total == 71
    assert engine.get_account(account.id).cash == 100_000
    assert db.find_sim_account("u1", "fx01", "S1") == account.id
    assert db.find_sim_account("u2", "fx01", "S1") is None


def test_preview_rebalance_from_database(sim_db: None) -> None:
    """preview_rebalance 讀出帳戶後試算，不改變帳戶。"""
    account = engine.create_account("u1", "fx01")
    engine.execute_trades(account.id, [Order(code="ETF1", side="buy", shares=500)])
    plan = rebalance.preview_rebalance(account.id, {"ETF1": 0.2, "STK1": 0.3})
    assert {t.code for t in plan.trades} == {"ETF1", "STK1"}
    assert engine.get_account(account.id).holdings["ETF1"].shares == 500
