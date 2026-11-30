"""finlit-profile、finlit-plan、finlit-practice 的權限與隱私（docs/spec/architecture_plan.md 第 6.3–6.5 節）。

直接呼叫 Server 的普通函式，以及 stdio 子行程整合；不連網、不呼叫 Cloudflare。
"""

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_plan, finlit_practice, finlit_profile
from servers.common import BOUND_PARAMS
from shared import db
from shared.config import load_config
from shared.plan import capability, flow, service
from shared.schemas import ToolResult
from system2 import plan_prepare
from system2.mcp_client import MCP_PROTOCOL, InProcessCaller, StdioCaller
from tests.fakes import use_temp_config

PLAN_SERVERS = ["finlit-profile", "finlit-plan", "finlit-practice"]
RAW_FIELDS = ("income_total", "living_expenses", "liquid_assets", "asset_total", "debt_total", "net_worth")


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫與簽章金鑰。"""
    use_temp_config(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    yield
    load_config.cache_clear()


def _cap(pid: str, levels: list[str], step: int = 3, ttl: float = 60) -> str:
    """簽發測試用的憑證。"""
    return capability.issue(pid, levels, step, ttl)


def _code(result: ToolResult) -> str | None:
    """錯誤代碼。"""
    return result.error.split(":", 1)[0] if result.error else None


# ---------------------------------------------------------------- 憑證


def test_forged_expired_and_missing_level_are_forbidden() -> None:
    """偽造、過期、等級不足的憑證都回傳 FORBIDDEN；沒有憑證也一樣。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    good = _cap(pid, ["D"])
    payload, signature = good.split(".")
    forged = f"{payload}.{'A' * len(signature)}"
    expired = capability.issue(pid, ["D"], 3, ttl_s=-1)
    for token in (forged, expired, "", "not-a-token"):
        assert _code(finlit_profile.get_plan_summary(cap=token)) == "FORBIDDEN"
    assert _code(finlit_profile.get_plan_raw(["income"], "測試用途", cap=good)) == "FORBIDDEN"
    assert _code(finlit_profile.propose_plan_update("expense:餐飲", 6000, "測試", cap=good)) == "FORBIDDEN"
    assert _code(finlit_practice.get_plan_step(cap=forged)) == "FORBIDDEN"


def test_token_signed_with_another_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """金鑰不同（例如另一個行程簽的）就無效。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    token = _cap(pid, ["D"])
    monkeypatch.setenv(capability.SECRET_ENV, "another-secret")
    assert _code(finlit_profile.get_plan_summary(cap=token)) == "FORBIDDEN"


def test_tool_reads_only_the_profile_in_the_token() -> None:
    """工具沒有 profile_id 參數：拿 A 的憑證只能讀到 A。"""
    a = service.create_profile("persona", "plan_xiaochen").profile_id
    b = service.create_profile("persona", "plan_amei").profile_id
    data = finlit_profile.get_plan_summary(cap=_cap(a, ["D"])).data
    assert data["surplus"] == 8000
    assert finlit_profile.get_plan_summary(cap=_cap(b, ["D"])).data["surplus"] == 1000
    assert "profile_id" not in InProcessCaller(PLAN_SERVERS).openai_tools(["get_plan_summary"])[0]["function"][
        "parameters"].get("properties", {})


# ---------------------------------------------------------------- 隱私分層


def test_derived_only_without_raw_consent() -> None:
    """沒有 R：摘要只有衍生數值，公式不含代入的原始金額；有 R 才有。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    derived = finlit_profile.get_plan_summary(cap=_cap(pid, ["D"])).data
    assert derived["detail_level"] == "derived"
    assert not set(RAW_FIELDS) & set(derived)
    assert all("substituted" not in f for f in derived["formulas"])
    assert "36,000" not in str(derived)
    raw = finlit_profile.get_plan_summary(cap=_cap(pid, ["D", "R"])).data
    assert raw["detail_level"] == "raw" and raw["income_total"] == 36000
    assert any("36,000" in f["substituted"] for f in raw["formulas"])


def test_get_plan_raw_requires_purpose_and_is_logged() -> None:
    """R：讀取原始明細要寫用途，並留下存取紀錄。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    token = _cap(pid, ["D", "R"])
    assert _code(finlit_profile.get_plan_raw(["income"], "x", cap=token)) == "BAD_ARGS"
    result = finlit_profile.get_plan_raw(["expenses", "debts"], "幫你找出可以刪減的支出", cap=token, caller="agent")
    assert result.status == "ok" and result.data["expenses"][0]["name"] == "房租"
    log = db.list_plan_access(pid)[0]
    assert log["tool"] == "get_plan_raw" and log["level"] == "R" and log["purpose"] == "幫你找出可以刪減的支出"
    assert log["fields"] == ["expenses", "debts"]


def test_month_review_hides_amounts_without_raw() -> None:
    """沒有 R：月份回顧的收入、生活支出只給差異，不給金額。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債")
    flow.submit_ranking(pid, ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"])
    sc = flow.save_scenario(pid, "A", flow.default_allocation(service.require_profile(pid)))
    flow.choose_scenario(pid, sc["id"])
    flow.submit_reason(pid, "先還卡債再存預備金，卡債利率太高，預備金也不夠用。")
    assert _code(finlit_practice.get_month_review(cap=_cap(pid, ["D"]))) == "NOT_FOUND"
    flow.advance_month(pid, 1, "k1")
    derived = finlit_practice.get_month_review(cap=_cap(pid, ["D"])).data
    assert set(derived["variance"]["living"]) == {"diff", "diff_rate"} and "balances" not in derived
    raw = finlit_practice.get_month_review(cap=_cap(pid, ["D", "R"])).data
    assert raw["variance"]["living"]["planned"] == 23500 and "balances" in raw
    step = finlit_practice.get_plan_step(cap=_cap(pid, ["D"])).data
    assert step["month"] == 1 and step["ranking_submitted"] is True
    unlock = finlit_practice.check_unlock(cap=_cap(pid, ["D"])).data
    assert all("current" not in c for c in unlock["conditions"] if c["name"] == "高利負債還清")


def test_propose_update_needs_w_and_only_creates_pending() -> None:
    """W：只建立待確認的變更；不存在的項目為 BAD_ARGS。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    token = _cap(pid, ["D", "W"])
    result = finlit_profile.propose_plan_update("debt:卡債:annual_rate", 0.12, "使用者說利率降了", cap=token)
    assert result.status == "ok" and result.data["status"] == "pending"
    assert service.require_profile(pid).debts[0].annual_rate == 0.15
    assert _code(finlit_profile.propose_plan_update("expense:不存在", 1, "測試一下", cap=token)) == "BAD_ARGS"


def test_consent_change_takes_effect_on_next_turn() -> None:
    """使用者關掉原始金額的同意後，下一輪的憑證就沒有 R，get_plan_raw 也不在允許清單。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    assert "R" in plan_prepare.levels_for(pid, 3)
    service.set_consent(pid, service.CONSENT_RAW, False)
    levels = plan_prepare.levels_for(pid, 3)
    assert levels == ["D", "W"]
    assert "get_plan_raw" not in plan_prepare.allowed_tools(3, False, levels)
    assert "propose_plan_update" not in plan_prepare.allowed_tools(1, False, plan_prepare.levels_for(pid, 1))


def test_allowlist_by_step() -> None:
    """依步驟開放工具：第 4 步送出排序前沒有 get_plan_priorities；第 7 步才有月份回顧。"""
    lv = ["D", "W"]
    assert "get_plan_priorities" not in plan_prepare.allowed_tools(4, False, lv)
    assert "get_plan_priorities" in plan_prepare.allowed_tools(4, True, lv)
    assert "get_month_review" not in plan_prepare.allowed_tools(6, True, lv)
    assert "get_month_review" in plan_prepare.allowed_tools(7, True, lv)
    assert "plan_cashflow" not in plan_prepare.allowed_tools(2, False, lv)


# ---------------------------------------------------------------- finlit-plan（純計算）


def test_plan_calc_tools() -> None:
    """純計算工具：不需要憑證；NO_PAYOFF 為 failed；參數範圍檢查。"""
    assert finlit_plan.plan_cashflow(36000, 23500, 4500).data["surplus"] == 8000
    assert finlit_plan.plan_emergency_fund(50000, 28000).data["months"] == 1.7857
    assert _code(finlit_plan.plan_debt_payoff(100000, 0.15, 1000)) == "NO_PAYOFF"
    assert _code(finlit_plan.plan_debt_payoff(40000, 15, 2000)) == "BAD_ARGS"
    assert _code(finlit_plan.plan_emergency_fund(1, 0)) == "BAD_ARGS"
    assert finlit_plan.plan_variance({"餐飲": 8000}, {"餐飲": 9500}).data["items"]["餐飲"]["diff"] == 1500
    rules = finlit_plan.plan_rules()
    assert rules.data["version"] == "plan-rules-2026.1" and rules.data_date == "2026-01-01"


def test_bound_params_hidden_from_llm() -> None:
    """提供給 LLM 的工具定義不含 cap、caller 等綁定參數。"""
    tools = InProcessCaller(PLAN_SERVERS).openai_tools(
        [fn.__name__ for fn in finlit_profile.TOOLS + finlit_practice.TOOLS + finlit_plan.TOOLS])
    for tool in tools:
        params = tool["function"]["parameters"]
        assert not BOUND_PARAMS & set(params.get("properties", {})), tool["function"]["name"]
        assert not BOUND_PARAMS & set(params.get("required", []))


# ---------------------------------------------------------------- stdio 整合


@pytest.fixture
def stdio(tmp_path: Path) -> Iterator[StdioCaller]:
    """以 stdio 啟動三個 plan Server（子行程經 FINLIT_CONFIG_PATH 讀到暫存資料庫、經環境變數拿到同一把金鑰）。"""
    caller = StdioCaller(PLAN_SERVERS, log_dir=tmp_path / "logs")
    yield caller
    caller.close()


def test_stdio_matches_plain_functions(stdio: StdioCaller) -> None:
    """stdio 子行程的結果與普通函式相同；子行程驗得過 Coordinator 簽的憑證；協定為 2026-07-28。"""
    assert os.environ[capability.SECRET_ENV] == "test-secret"
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    token = _cap(pid, ["D"])
    over_stdio = stdio.call("get_plan_summary", {"cap": "forged"}, {"cap": token, "caller": "coordinator"})
    plain = finlit_profile.get_plan_summary(cap=token, caller="coordinator")
    assert over_stdio.status == "ok"
    assert over_stdio.model_dump(exclude={"retrieved_at"}) == plain.model_dump(exclude={"retrieved_at"})
    assert stdio.call("plan_cashflow", {"monthly_income": 36000, "monthly_living": 23500,
                                        "monthly_debt_payments": 4500}, {}).data["surplus"] == 8000
    expired = capability.issue(pid, ["D"], 3, ttl_s=-1)
    assert _code(stdio.call("get_plan_step", {}, {"cap": expired})) == "FORBIDDEN"
    assert {name: s.protocol_version for name, s in stdio._sessions.items()} == {n: MCP_PROTOCOL for n in PLAN_SERVERS}


def test_stdio_parallel_calls_across_servers(stdio: StdioCaller) -> None:
    """不同 Server 的呼叫可以同時進行（PREPARE 的並行），結果依固定順序編號。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債")
    flow.submit_ranking(pid, ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"])
    t0 = time.perf_counter()
    ctx = plan_prepare.prepare_plan(stdio, pid, 4, "（進入這一步）", "step_opening", _cap(pid, ["D", "W"], 4),
                                    ["D", "W"], 1, tool_timeout_s=10, search_timeout_s=10)
    assert [r.tool for r in ctx.records] == ["get_plan_summary", "get_plan_priorities"]
    assert [r.ref for r in ctx.records] == [1, 2]
    assert all(r.result.status == "ok" for r in ctx.records)
    assert time.perf_counter() - t0 < 10
