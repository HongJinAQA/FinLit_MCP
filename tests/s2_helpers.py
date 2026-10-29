"""Coordinator 與 system2/answer.py 測試共用的設定：暫存設定（暫存 DB、離線市場資料、假知識庫）、
InProcessCaller 與練習帳戶。全部不連網、不呼叫 Cloudflare。
"""

from pathlib import Path

import pytest

import shared.sim.engine as engine
from servers import finlit_knowledge as kb
from shared import db
from shared.sim.history import read_history_csv
from shared.sim.models import Exercise
from system2.mcp_client import InProcessCaller
from tests.fakes import MARKET_FIXTURE_DIR, FakeRetriever, chunk, use_temp_config
from tests.sim_helpers import FIXTURE_DIR, fixture_exercise

DEPOSIT = chunk(
    "deposit-insurance-01#1",
    "## 保額\n存款保險的最高保額為每一存款人在同一家要保機構新臺幣 300 萬元。外幣存款也在保障範圍內。",
    distance=0.20, title="存款保險的保障範圍", version_date="2026-09-01", unit="E",
)
COMPOUND = chunk(
    "compound-interest-01#1",
    "## 複利\n定期定額的本利和可以用年金終值公式計算，按月複利時月利率為年利率除以 12。",
    distance=0.15, title="複利與定期定額", version_date="2026-08-01", unit="D",
)
BLIND_EXERCISE = fixture_exercise(
    blind=True,
    aliases={"ETF1": "ETF A", "STK1": "股票 B", "BOND1": "債券 C"},
    start_month=None,
    start_month_options=["2024-01"],
)

_caller: InProcessCaller | None = None


def setup_s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, overrides: dict | None = None) -> None:
    """暫存設定：暫存 DB、市場離線資料、inprocess transport、相關性門檻；裝上假知識庫。"""
    base: dict = {
        "knowledge": {"relevance_max_distance": 0.35, "claim_overlap_min": 0.2},
        "market2": {"offline_fixture_dir": str(MARKET_FIXTURE_DIR)},
        "mcp": {"transport": "inprocess"},
    }
    for key, value in (overrides or {}).items():
        base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
    use_temp_config(monkeypatch, tmp_path, base)
    kb.set_backend(FakeRetriever([DEPOSIT, COMPOUND]))


def teardown_s2() -> None:
    """恢復預設檢索器與設定快取。"""
    from shared.config import load_config

    kb.set_backend(None)
    load_config.cache_clear()


def caller() -> InProcessCaller:
    """行程內共用的 InProcessCaller（工具定義與設定無關，工具執行時才讀設定）。"""
    global _caller
    if _caller is None:
        _caller = InProcessCaller()
    return _caller


def make_account(monkeypatch: pytest.MonkeyPatch, exercise: Exercise | None = None, user_id: str = "u1") -> int:
    """匯入假行情、讓引擎讀到測試練習，建立 S2 練習帳戶（回合 1）；回傳帳戶 id。"""
    exercise = exercise or fixture_exercise()
    db.replace_history(*read_history_csv(FIXTURE_DIR))
    monkeypatch.setattr(engine, "load_exercise", lambda exercise_id: exercise)
    account = engine.create_account(user_id, exercise.id, system="S2", start_month="2024-01")
    assert account.id is not None
    return account.id
