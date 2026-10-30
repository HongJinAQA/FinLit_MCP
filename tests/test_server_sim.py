"""servers/finlit_sim.py 的測試：計算工具的驗證值與邊界、練習工具與引擎一致、盲測顯示版；不連網。"""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastmcp import Client

import shared.sim.engine as engine
from servers import finlit_sim as sim
from shared import db
from shared.config import load_config
from shared.sim.costs import cost_params
from shared.sim.costs import trade_cost as engine_trade_cost
from shared.sim.history import read_history_csv
from shared.sim.models import Exercise, Order
from system2.mcp_client import MCP_PROTOCOL
from tests.fakes import use_temp_config
from tests.sim_helpers import FIXTURE_DIR, fixture_exercise

EXERCISE = fixture_exercise()
BLIND = fixture_exercise(
    blind=True,
    aliases={"ETF1": "ETF A", "STK1": "股票 B", "BOND1": "債券 C"},
    start_month=None,
    start_month_options=["2024-01"],
)
REAL_WORDS = ("ETF1", "STK1", "BOND1", "IDX1", "2024-", "測試ETF", "測試股票", "測試債券")


@pytest.fixture
def temp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """暫存設定檔與資料庫。"""
    path = use_temp_config(monkeypatch, tmp_path)
    yield path
    load_config.cache_clear()


def _setup(monkeypatch: pytest.MonkeyPatch, exercise: Exercise) -> None:
    """匯入假行情，並讓引擎讀到指定的測試練習。"""
    db.replace_history(*read_history_csv(FIXTURE_DIR))
    monkeypatch.setattr(engine, "load_exercise", lambda exercise_id: exercise)


def _case_a(monkeypatch: pytest.MonkeyPatch, exercise: Exercise = EXERCISE) -> int:
    """架構書 v2 案例 A：回合 1 買 ETF1 500 股、STK1 400 股，前進到回合 2；回傳帳戶 id。"""
    _setup(monkeypatch, exercise)
    account = engine.create_account("demo-ya", exercise.id, start_month="2024-01")
    assert account.id is not None
    assert engine.execute_trades(
        account.id, [Order(code="ETF1", side="buy", shares=500), Order(code="STK1", side="buy", shares=400)]
    ).ok
    engine.advance_round(account.id)
    return account.id


# ---------- 計算工具 ----------


def test_fv_monthly_d7_regression(temp_config: Path) -> None:
    """D7 回歸題：每月月底 5,000、年利率 2%、3 年 → 185,351 元，附中間值。"""
    result = sim.fv_monthly(5000, 0.02, 3)
    assert result.status == "ok" and result.source == "sim:calc" and result.error is None
    assert result.data["fv"] == 185_351
    assert result.data["total_paid"] == 180_000
    assert result.data["interest"] == 5_351
    assert result.data["steps"]["periods"] == 36
    assert result.data["steps"]["monthly_rate"] == pytest.approx(0.02 / 12)
    assert sim.fv_monthly(5000, 0.02, 3, "begin").data["fv"] > 185_351


def test_required_annual_rate_example(temp_config: Path) -> None:
    """主文件 3.2：每月 3,000、10 年存到 100 萬，需要年化約 18.10%。"""
    result = sim.required_annual_rate(3000, 10, 1_000_000)
    assert result.status == "ok"
    assert result.data["annual_rate"] == pytest.approx(0.1810, abs=1e-4)
    assert result.data["steps"] == {"periods": 120, "total_paid": 360_000,
                                    "monthly_rate": pytest.approx(result.data["annual_rate"] / 12),
                                    "timing": "end"}
    check = sim.fv_monthly(3000, result.data["annual_rate"], 10)
    assert check.data["fv"] == pytest.approx(1_000_000, rel=1e-4)


def test_zero_rate_is_total_paid(temp_config: Path) -> None:
    """年報酬 0% 不會除以零：期末金額就是投入總額（邊界值）。"""
    result = sim.fv_monthly(1000, 0.0, 1)
    assert result.status == "ok"
    assert result.data["fv"] == result.data["total_paid"] == 12_000


@pytest.mark.parametrize(
    "call",
    [
        lambda: sim.fv_monthly(-5000, 0.02, 3),            # 負數金額
        lambda: sim.fv_monthly(5000, 0.02, 0),             # 期間 0
        lambda: sim.fv_monthly(5000, 0.02, 1.05),          # 不是整數月
        lambda: sim.fv_monthly(5000, 5.0, 3),              # 年報酬超出範圍
        lambda: sim.fv_monthly("abc", 0.02, 3),            # 型別錯誤
        lambda: sim.fv_monthly(5000, 0.02, 3, extra=1),    # 多出參數
        lambda: sim.required_annual_rate(3000, 0, 1_000_000),
        lambda: sim.annualized_return(100, 120, 0),
        lambda: sim.annualized_return(0, 120, 12),
        lambda: sim.recovery_gain(-1),
        lambda: sim.recovery_gain(0.1),
        lambda: sim.trade_cost("buy", 100.0, 0, "stock"),  # 股數 0
        lambda: sim.trade_cost("buy", -1.0, 10, "stock"),
        lambda: sim.trade_cost("hold", 100.0, 10, "stock"),
    ],
)
def test_bad_args_return_failed(temp_config: Path, call) -> None:
    """不合法的參數回傳 failed（BAD_ARGS），不丟例外。"""
    result = call()
    assert result.status == "failed"
    assert result.error is not None and result.error.startswith("BAD_ARGS")
    assert result.data == {}


def test_required_rate_without_solution(temp_config: Path) -> None:
    """年報酬 100% 也達不到的目標回傳 NO_SOLUTION。"""
    result = sim.required_annual_rate(100, 1, 100_000_000)
    assert result.status == "failed" and result.error.startswith("NO_SOLUTION")


def test_annualized_and_recovery(temp_config: Path) -> None:
    """24 個月由 100 到 121：累積 21%、年化 10%；跌 20% 需漲 25% 才回本。"""
    result = sim.annualized_return(100, 121, 24)
    assert result.data["cum_return"] == pytest.approx(0.21)
    assert result.data["annualized"] == pytest.approx(0.10)
    assert sim.recovery_gain(-0.2).data["gain"] == pytest.approx(0.25)


@pytest.mark.parametrize(
    ("side", "price", "shares", "itype"),
    [("buy", 100.0, 1000, "stock"), ("sell", 100.0, 1000, "stock"), ("sell", 35.27, 333, "etf"),
     ("buy", 12.5, 1, "bond_etf"), ("sell", 95.0, 200, "bond_etf")],
)
def test_trade_cost_matches_engine(temp_config: Path, side: str, price: float, shares: int, itype: str) -> None:
    """trade_cost 的金額、手續費、證交稅與 shared/sim/costs.py 相同；現金影響買進為負、賣出為正。"""
    result = sim.trade_cost(side, price, shares, itype)
    amount, fee, tax = engine_trade_cost(side, itype, shares, price, cost_params())
    assert (result.data["amount"], result.data["fee"], result.data["tax"]) == (amount, fee, tax)
    expected_cash = amount - fee - tax if side == "sell" else -(amount + fee)
    assert result.data["cash_change"] == expected_cash


# ---------- 練習工具 ----------


def test_account_tools_match_engine(temp_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """案例 A：get_account、get_snapshot、preview_trade 的數字與引擎一致；非盲測時保留真實代號與年月。"""
    account_id = _case_a(monkeypatch)
    state = engine.get_account(account_id)

    account = sim.get_account(account_id)
    assert account.status == "ok" and account.source == "sim:engine"
    assert account.data["cash"] == state.cash
    assert account.data["round_no"] == 2 and account.data["month"] == "2024-02"
    assert {h["code"]: h["shares"] for h in account.data["holdings"]} == {"ETF1": 500, "STK1": 400}
    assert "user_id" not in account.data

    snapshot = sim.get_snapshot(account_id)
    expected = engine.get_snapshots(account_id)[-1]
    assert snapshot.data["round_no"] == 1 and snapshot.data["live"] is False
    assert (snapshot.data["value"], snapshot.data["nav"], snapshot.data["costs_total"]) == (
        expected.value, expected.nav, expected.costs_total)
    live = sim.get_snapshot(account_id, live=True)
    assert live.data["live"] is True and live.data["value"] == engine.live_snapshot(account_id).value

    orders = [Order(code="STK1", side="sell", shares=400)]
    preview = sim.preview_trade(account_id, [o.model_dump() for o in orders])
    expected_preview = engine.preview_trade(account_id, orders)
    assert preview.status == "ok"
    assert (preview.data["fee_total"], preview.data["tax_total"], preview.data["cash_after"]) == (
        expected_preview.fee_total, expected_preview.tax_total, expected_preview.cash_after)
    assert engine.get_account(account_id).cash == state.cash   # 試算不改變帳戶


def test_account_errors_are_failed(temp_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """帳戶不存在、回合未結束回傳 NOT_FOUND；不合法的下單由引擎回報為 ok=False。"""
    account_id = _case_a(monkeypatch)
    assert sim.get_account(9999).error.startswith("NOT_FOUND")
    assert sim.get_snapshot(account_id, round_no=3).error.startswith("NOT_FOUND")
    zero = sim.preview_trade(account_id, [{"code": "ETF1", "side": "buy", "shares": 0}])
    assert zero.status == "ok" and zero.data["ok"] is False
    assert sim.preview_trade(account_id, [{"code": "ETF1", "side": "buy"}]).error.startswith("BAD_ARGS")


def test_compare_strategies_uses_exercise_period(temp_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """compare_strategies 以練習的起始月份、回合數與初始資金比較；與 shared/sim/strategies 相同。"""
    from shared.sim.strategies import compare_strategies

    account_id = _case_a(monkeypatch)
    result = sim.compare_strategies(account_id)
    expected = compare_strategies("ETF1", "2024-01", 4, 100_000)
    assert result.status == "ok"
    assert result.data["lump_sum"]["final_value"] == expected.lump_sum.final_value
    assert result.data["dca"]["final_value"] == expected.dca.final_value


def test_blind_display_hides_real_codes_and_months(temp_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """盲測：練習工具的 data 不含真實代號、名稱與年月，改用代稱與「第 n 個月」；數字與引擎相同。"""
    account_id = _case_a(monkeypatch, BLIND)
    results = [
        sim.get_account(account_id),
        sim.get_snapshot(account_id),
        sim.get_snapshot(account_id, live=True),
        # 用代稱下單也可以；IDX1 不在練習清單，不可執行原因中的代號也要換掉
        sim.preview_trade(account_id, [{"code": "股票 B", "side": "sell", "shares": 100},
                                       {"code": "IDX1", "side": "buy", "shares": 1}]),
        sim.compare_strategies(account_id),
    ]
    for result in results:
        assert result.status == "ok", result.error
        text = json.dumps(result.data, ensure_ascii=False)
        for word in REAL_WORDS:
            assert word not in text, (result.tool, word)
    assert results[0].data["month"] == "第 2 個月"
    assert "start_month" not in results[0].data
    assert {h["code"] for h in results[0].data["holdings"]} == {"ETF A", "股票 B"}
    assert results[1].data["month"] == "第 1 個月"
    preview = results[3].data
    assert preview["lines"][0]["code"] == "股票 B" and preview["lines"][0]["ok"] is True
    assert "未命名標的" in (preview["lines"][1]["reason"] or "")
    expected = engine.preview_trade(account_id, [Order(code="STK1", side="sell", shares=100)])
    assert preview["lines"][0]["fee"] == expected.lines[0].fee


def test_tool_list_has_no_state_changing_tools(temp_config: Path) -> None:
    """工具清單不含 execute_trades、advance_round、create_account；FastMCP 註冊的工具與 TOOLS 相同。"""
    names = [fn.__name__ for fn in sim.TOOLS]
    for forbidden in ("execute_trades", "advance_round", "create_account"):
        assert forbidden not in names

    async def listed() -> list[str]:
        """以 in-memory Client 列出工具名稱。"""
        async with Client(sim.build_server(), mode=MCP_PROTOCOL) as client:
            return [tool.name for tool in await client.list_tools()]

    assert sorted(asyncio.run(listed())) == sorted(names)


def test_mcp_layer_returns_same_result(temp_config: Path) -> None:
    """MCP 包裝層（in-memory）回傳的 structured_content 與普通函式的 model_dump 相同（retrieved_at 除外）。"""

    async def called() -> dict:
        """以 in-memory Client 呼叫 fv_monthly。"""
        async with Client(sim.build_server(), mode=MCP_PROTOCOL) as client:
            result = await client.call_tool("fv_monthly", {"payment": 5000, "annual_rate": 0.02, "years": 3})
            return result.structured_content

    via_mcp = asyncio.run(called())
    direct = sim.fv_monthly(5000, 0.02, 3).model_dump(mode="json")
    via_mcp.pop("retrieved_at")
    direct.pop("retrieved_at")
    assert via_mcp == direct
