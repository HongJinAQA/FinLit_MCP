"""stdio 整合測試（架構書 v3 第 8.2 節）：以子行程啟動四個 MCP Server，不連網、不呼叫 Cloudflare。

子行程經由 FINLIT_CONFIG_PATH 讀到暫存設定：暫存 SQLite、暫存練習資料夾、market2.offline_fixture_dir 指向
tests/fixtures/market。finlit-knowledge 只檢查 list_tools（呼叫工具需要 embedding）。
"""

import os
import re
import signal
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

import shared.sim.engine as engine
from servers import finlit_learner, finlit_market, finlit_sim
from servers.common import BOUND_PARAMS
from shared import db
from shared.config import load_config
from shared.schemas import ToolResult
from shared.sim.history import read_history_csv
from shared.sim.models import Order
from system2.mcp_client import ALL_SERVERS, MCP_PROTOCOL, InProcessCaller, StdioCaller
from tests.fakes import MARKET_FIXTURE_DIR, use_temp_config
from tests.sim_helpers import FIXTURE_DIR, fixture_exercise


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    """暫存設定、資料庫（含假行情與案例 A 的帳戶）與練習資料夾；回傳 {account_id, log_dir}。"""
    tmp = tmp_path_factory.mktemp("mcp_stdio")
    exercises = tmp / "exercises"
    exercises.mkdir()
    exercise = fixture_exercise()
    (exercises / "fx01.yaml").write_text(
        yaml.safe_dump(exercise.model_dump(mode="json"), allow_unicode=True), encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        use_temp_config(mp, tmp, {
            "simulation": {"exercises_dir": str(exercises)},
            "market2": {"offline_fixture_dir": str(MARKET_FIXTURE_DIR)},
            "mcp": {"transport": "stdio", "start_timeout_s": 60, "call_timeout_s": 30},
        })
        db.replace_history(*read_history_csv(FIXTURE_DIR))
        account = engine.create_account("demo-ya", "fx01", start_month="2024-01")
        assert account.id is not None
        assert engine.execute_trades(account.id, [Order(code="ETF1", side="buy", shares=500)]).ok
        engine.advance_round(account.id)
        yield {"account_id": account.id, "log_dir": tmp / "logs"}
        load_config.cache_clear()


@pytest.fixture(scope="module")
def caller(env: dict) -> Iterator[StdioCaller]:
    """以 stdio 啟動四個 Server（整個模組共用一組子行程）。"""
    stdio = StdioCaller(ALL_SERVERS, log_dir=env["log_dir"])
    yield stdio
    stdio.close()


def _same(a: ToolResult, b: ToolResult) -> bool:
    """比較兩個 ToolResult（retrieved_at 除外）。"""
    return a.model_dump(exclude={"retrieved_at"}) == b.model_dump(exclude={"retrieved_at"})


def test_tool_names_unique_and_complete(caller: StdioCaller) -> None:
    """四個 Server 的工具名稱不重複，且與 InProcessCaller 相同；finlit-knowledge 有三個工具。"""
    names = caller.tool_names()
    assert len(names) == len(set(names))
    assert sorted(names) == sorted(InProcessCaller().tool_names())
    assert {caller.server_of(n) for n in ("search_docs", "get_chunk", "check_claim")} == {"finlit-knowledge"}
    assert "execute_trades" not in names and "advance_round" not in names


def test_stdio_uses_protocol_2026_07_28(caller: StdioCaller) -> None:
    """四個 Server 子行程都以 2026-07-28 修訂版連線（不退回 initialize 握手）。"""
    assert {name: session.protocol_version for name, session in caller._sessions.items()} == {
        name: MCP_PROTOCOL for name in ALL_SERVERS}


def test_openai_tools_hide_bound_params(caller: StdioCaller) -> None:
    """提供給 LLM 的定義不含 user_id、account_id、caller，也不含只限 Coordinator 的工具；與 InProcessCaller 相同。"""
    names = caller.tool_names()
    tools = caller.openai_tools(names)
    listed = {t["function"]["name"] for t in tools}
    assert "compare_strategies" not in listed and "log_attempt" not in listed
    for tool in tools:
        params = tool["function"]["parameters"]
        assert not BOUND_PARAMS & set(params.get("properties", {})), tool["function"]["name"]
        assert not BOUND_PARAMS & set(params.get("required", []))
        assert tool["type"] == "function" and tool["function"]["description"]
    assert tools == InProcessCaller().openai_tools(names)
    with pytest.raises(KeyError):
        caller.openai_tools(["no_such_tool"])


def test_sim_over_stdio_matches_plain_function(caller: StdioCaller, env: dict) -> None:
    """finlit-sim：計算工具與綁定 account_id 的 get_account 結果和普通函式相同。"""
    via = caller.call("fv_monthly", {"payment": 5000, "annual_rate": 0.02, "years": 3}, {})
    assert via.data["fv"] == 185_351
    assert _same(via, finlit_sim.fv_monthly(5000, 0.02, 3))

    bound = {"user_id": "demo-ya", "account_id": env["account_id"]}
    account = caller.call("get_account", {"account_id": 9999}, bound)   # LLM 送來的 account_id 被覆寫
    assert account.status == "ok", account.error
    assert _same(account, finlit_sim.get_account(env["account_id"]))
    assert account.data["holdings"][0]["code"] == "ETF1"

    bad = caller.call("fv_monthly", {"payment": "abc", "annual_rate": 0.02, "years": 3}, {})
    assert bad.status == "failed" and bad.error.startswith("BAD_ARGS")


def test_market_over_stdio_is_snapshot(caller: StdioCaller) -> None:
    """finlit-market：離線資料夾模式回傳 snapshot，與普通函式相同，沒有連網。"""
    via = caller.call("get_quote", {"code": "2330"}, {})
    assert via.status == "snapshot"
    assert _same(via, finlit_market.get_quote("2330"))
    assert caller.call("get_valuation", {"code": "0050"}, {}).error.startswith("NOT_COVERED")


def test_learner_over_stdio_uses_temp_db(caller: StdioCaller) -> None:
    """finlit-learner：子行程寫入暫存資料庫，本行程讀得到；綁定的 user_id 不可被覆寫。"""
    bound = {"user_id": "stdio-user"}
    written = caller.call("update_profile", {"field": "horizon_months", "value": 48, "user_id": "x"}, bound)
    assert written.status == "ok", written.error
    assert db.get_profile("stdio-user") == {"horizon_months": 48}
    assert db.get_profile("x") == {}
    assert _same(caller.call("get_profile", {}, bound), finlit_learner.get_profile("stdio-user"))


def test_resource_and_prompt_over_stdio(caller: StdioCaller) -> None:
    """Resources 與 Prompts 經 stdio：讀 sim://rules/costs 與 market://quote、取得 coach_review；錯誤不丟例外也不中斷連線。"""
    listing = caller.list_resources()
    assert listing.errors == []
    assert {"kb://index", "sim://rules/costs", "learner://fields", "market://quote/{code}"} <= {
        i.uri for i in listing.items}

    costs = caller.read_resource("sim://rules/costs")
    assert costs.error is None and costs.server == "finlit-sim"
    assert costs.data["data"]["fee_min"] == load_config().simulation.fee_min
    quote = caller.read_resource("market://quote/2330")
    assert quote.data["status"] == "snapshot"
    assert quote.data["data"] == finlit_market.get_quote("2330").data
    assert caller.read_resource("sim://nothing").error.startswith("NOT_FOUND")

    rendered = caller.get_prompt("coach_review", {"round_no": 4})
    assert rendered.error is None and rendered.server == "finlit-sim"
    assert "第 4 個月" in rendered.messages[0]["text"] and "coach_review v1" in rendered.messages[0]["text"]
    assert caller.get_prompt("coach_review", {"round_no": 0}).error.startswith("BAD_ARGS")
    # 協定錯誤之後同一個連線仍可呼叫工具
    assert caller.call("recovery_gain", {"drawdown": -0.5}, {}).data["gain"] == pytest.approx(1.0)


def test_unknown_tool(caller: StdioCaller) -> None:
    """未知工具回傳 UNKNOWN_TOOL，不丟例外。"""
    assert caller.call("execute_trades", {}, {}).error.startswith("UNKNOWN_TOOL")


def _pids(log_file: Path) -> list[int]:
    """從 Server 的 stderr 紀錄讀出每次啟動的 pid。"""
    return [int(p) for p in re.findall(r"start pid=(\d+)", log_file.read_text(encoding="utf-8", errors="replace"))]


def test_killed_server_returns_mcp_error_then_restarts(caller: StdioCaller, env: dict) -> None:
    """Server 被終止後，下一次呼叫回傳 MCP_ERROR，再下一次自動重新啟動並成功。"""
    log_file = env["log_dir"] / "finlit-sim.log"
    first_pid = _pids(log_file)[-1]
    os.kill(first_pid, signal.SIGTERM)
    time.sleep(1)

    after_kill = caller.call("recovery_gain", {"drawdown": -0.2}, {})
    assert after_kill.status == "failed" and after_kill.error.startswith("MCP_ERROR"), after_kill.error
    restarted = caller.call("recovery_gain", {"drawdown": -0.2}, {})
    assert restarted.status == "ok" and restarted.data["gain"] == pytest.approx(0.25)
    assert _pids(log_file)[-1] != first_pid
