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
from servers.plan_common import CLIENT_PROFILE_REFUSED, REFUSED_PURPOSES
from shared import db
from shared.config import load_config
from shared.plan import capability, flow, service
from shared.plan.models import Allocation, Withdrawal
from shared.schemas import ToolResult
from system2 import plan_prepare
from system2.mcp_client import MCP_PROTOCOL, InProcessCaller, StdioCaller
from tests.fakes import use_temp_config
from tests.plan_helpers import self_xiaochen, xiaochen_at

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
    assert finlit_profile.get_plan_summary(cap=_cap(b, ["D"])).data["surplus"] == 3000
    assert "profile_id" not in InProcessCaller(PLAN_SERVERS).openai_tools(["get_plan_summary"])[0]["function"][
        "parameters"].get("properties", {})


# ---------------------------------------------------------------- 知識問答、投資練習只讀自己的數字（K13）


@pytest.mark.parametrize("mode", ["qa", "coach"])
def test_summary_refuses_client_profile_for_qa_and_coach(mode: str) -> None:
    """role_separation_plan.md 第 3.8 節：憑證 mode 為 qa、coach 且檔案是客戶時拒絕，並寫一筆拒絕的存取紀錄；
    判斷依簽章內的 mode，呼叫端填的 caller 不影響；四位範例客戶都一樣。"""
    for persona in ("plan_xiaochen", "plan_amei", "plan_xiaoya", "plan_zhiming"):
        pid = service.create_profile("persona", persona).profile_id
        token = capability.issue(pid, ["D"], 0, 60, mode=mode)
        for caller in ("coordinator", "agent", "report_writer"):
            result = finlit_profile.get_plan_summary(amount=50000, amount_source="message", brief=True, cap=token,
                                                     caller=caller)
            assert result.status == "failed" and result.error == CLIENT_PROFILE_REFUSED and result.data == {}
        logs = db.list_plan_access(pid)
        assert len(logs) == 3
        assert {(a["tool"], a["level"], a["purpose"]) for a in logs} == {
            ("get_plan_summary", "D", REFUSED_PURPOSES[mode])}
        assert all(a["fields"] == [] for a in logs)
        assert {a["caller"] for a in logs} == {"coordinator", "agent", "report_writer"}


def test_summary_allows_self_profile_for_qa_and_client_for_plan() -> None:
    """自己的數字：qa、coach 照常讀到摘要；客戶的檔案：規劃練習的憑證（教練與輔助 Agent）照常讀得到。"""
    own = self_xiaochen()
    for mode in ("qa", "coach"):
        result = finlit_profile.get_plan_summary(brief=True, cap=capability.issue(own, ["D"], 0, 60, mode=mode),
                                                 caller="coordinator")
        assert result.status == "ok" and "savings_rate" in result.data
    client = service.create_profile("persona", "plan_xiaochen").profile_id
    plan = _cap(client, ["D"], step=3)
    assert finlit_profile.get_plan_summary(cap=plan, caller="agent").data["surplus"] == 8000
    assert finlit_profile.get_plan_summary(cap=plan, caller="report_writer", view="report").status == "ok"
    assert all(a["purpose"] not in REFUSED_PURPOSES.values() for a in db.list_plan_access(client))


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


def test_propose_update_needs_w_and_only_creates_pending() -> None:
    """W：只建立待確認的變更；不存在的項目為 BAD_ARGS；客戶的資料一律不能提出變更。"""
    pid = self_xiaochen()
    token = _cap(pid, ["D", "W"])
    result = finlit_profile.propose_plan_update("debt:卡債:annual_rate", 0.12, "使用者說利率降了", cap=token)
    assert result.status == "ok" and result.data["status"] == "pending"
    assert service.require_profile(pid).debts[0].annual_rate == 0.15
    assert _code(finlit_profile.propose_plan_update("expense:不存在", 1, "測試一下", cap=token)) == "BAD_ARGS"
    client = service.create_profile("persona", "plan_xiaochen").profile_id
    denied = finlit_profile.propose_plan_update("expense:餐飲", 6000, "少吃外食", cap=_cap(client, ["D", "W"]))
    assert _code(denied) == "BAD_ARGS" and service.CLIENT_READ_ONLY in denied.error
    assert not service.pending_changes(client)


def test_consent_change_takes_effect_on_next_turn() -> None:
    """使用者關掉原始金額的同意後，下一輪的憑證就沒有 R，get_plan_raw 也不在允許清單。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    assert "R" in plan_prepare.levels_for(pid, 4)
    service.set_consent(pid, service.CONSENT_RAW, False)
    levels = plan_prepare.levels_for(pid, 4)
    assert levels == ["D", "W"]
    assert "get_plan_raw" not in plan_prepare.allowed_tools(4, levels)
    assert "get_plan_raw" not in plan_prepare.allowed_tools(4, levels, client=True)
    assert "propose_plan_update" not in plan_prepare.allowed_tools(1, plan_prepare.levels_for(pid, 1))
    assert "W" not in plan_prepare.levels_for(pid, 2)          # 第 2 步由資料蒐集員處理


def test_withdrawal_tools_hide_amounts_without_raw() -> None:
    """try_allocation 可帶動用存款；沒有 R 時，動用金額與錯誤訊息中的存款、負債合計都不給（決策 D-65）。"""
    pid = xiaochen_at(4)
    d, r = _cap(pid, ["D"], 4), _cap(pid, ["D", "R"], 4)
    done = finlit_profile.try_allocation(debt_extra=8000, withdraw_amount=30000, cap=d)
    assert done.data["coverage_after"] == 0.7143 and done.data["withdraw_use"] == "debt_extra"
    assert "withdrawal" not in done.data
    hidden = finlit_profile.try_allocation(debt_extra=8000, withdraw_amount=60000, cap=d)
    assert _code(hidden) == "BAD_ARGS" and "50,000" not in hidden.error
    shown = finlit_profile.try_allocation(debt_extra=8000, withdraw_amount=60000, cap=r)
    assert "最多只能動用 50,000 元" in shown.error
    assert _code(finlit_profile.try_allocation(withdraw_amount=1, withdraw_use="insurance", cap=d)) == "BAD_ARGS"

    flow.save_scenario(pid, 1, Allocation(debt_extra=8000), withdrawal=Withdrawal(amount=31000))
    item = finlit_profile.get_plan_scenarios(cap=d).data["scenarios"][0]
    assert item["has_withdrawal"] and item["target_months"] == 3 and item["hints"]
    assert "emergency_min_month" not in item and "withdraw_amount" not in item
    assert "31000" not in str(item) and "31,000" not in str(item)
    assert finlit_profile.get_plan_scenarios(cap=r).data["scenarios"][0]["withdraw_amount"] == 31000


def test_allowlist_by_step() -> None:
    """依步驟開放工具（architecture_flow.md 第 11.2 節）：第 3 步有計算工具、第 4 步起有 try_allocation；
    get_plan_priorities 已移除；模擬財務人生才有月份工具。"""
    lv = ["D", "W"]
    assert "plan_cashflow" not in plan_prepare.allowed_tools(2, lv)
    assert "plan_cashflow" in plan_prepare.allowed_tools(3, lv) and "try_allocation" not in plan_prepare.allowed_tools(3, lv)
    assert "try_allocation" in plan_prepare.allowed_tools(4, lv) and "try_allocation" in plan_prepare.allowed_tools(5, lv)
    assert not any("get_plan_priorities" in plan_prepare.allowed_tools(s, lv) for s in range(1, 7))
    assert "get_plan_priorities" not in {fn.__name__ for fn in finlit_profile.TOOLS}
    assert "get_life_month" not in plan_prepare.allowed_tools(5, lv)
    assert "get_life_month" in plan_prepare.allowed_tools(flow.LIFE_STEP, lv)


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
    assert rules.data["version"] == "plan-rules-2026.2" and rules.data_date == "2026-01-01"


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


def test_stdio_refuses_client_profile_for_qa(stdio: StdioCaller) -> None:
    """stdio 子行程同樣依憑證的 mode 拒絕客戶檔案（K13），自己的數字照常；拒絕紀錄寫進同一個資料庫。"""
    client = service.create_profile("persona", "plan_amei").profile_id
    refused = stdio.call("get_plan_summary", {"brief": True},
                         {"cap": capability.issue(client, ["D"], 0, 60, mode="qa"), "caller": "coordinator"})
    assert refused.status == "failed" and refused.error == CLIENT_PROFILE_REFUSED
    assert db.list_plan_access(client)[0]["purpose"] == REFUSED_PURPOSES["qa"]
    own = self_xiaochen()
    allowed = stdio.call("get_plan_summary", {"brief": True},
                         {"cap": capability.issue(own, ["D"], 0, 60, mode="coach"), "caller": "coordinator"})
    assert allowed.status == "ok" and "savings_rate" in allowed.data


def test_stdio_parallel_calls_across_servers(stdio: StdioCaller) -> None:
    """不同 Server 的呼叫可以同時進行（PREPARE 的並行），結果依固定順序編號。"""
    pid = xiaochen_at(5)
    t0 = time.perf_counter()
    ctx = plan_prepare.prepare_plan(stdio, pid, 5, "（進入這一步）", "step_opening", _cap(pid, ["D", "W"], 5),
                                    ["D", "W"], 1, tool_timeout_s=10, search_timeout_s=10)
    assert [r.tool for r in ctx.records] == ["get_plan_summary", "get_plan_scenarios", "try_allocation"]
    assert [r.ref for r in ctx.records] == [1, 2, 3]
    assert all(r.result.status == "ok" for r in ctx.records)
    assert time.perf_counter() - t0 < 10
