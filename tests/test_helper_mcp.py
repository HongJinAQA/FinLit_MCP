"""輔助 Agent（K11 起 7 個）經 MCP 讀資料（docs/spec/architecture_client.md 第 2.1、8 節）：存取紀錄、最低權限、
沒有 R 時不含原始金額、讀不到資料時用範本而且不呼叫 LLM、綁定參數 view 與 stdio 實際啟動。

腳本化 FakeLLM、暫存資料庫；不連網、不呼叫 Cloudflare。
"""

import json
import re
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from servers import finlit_practice, finlit_profile
from servers.plan_common import HELPER_PURPOSES, HIDDEN_AMOUNT, hide_amounts
from shared import db, entry
from shared.config import load_config
from shared.life import review as life_review_mod
from shared.life import service as life
from shared.life.rules import load_rules
from shared.plan import capability, flow, intake, report, service
from shared.plan.models import AssetItem, DebtItem, ExpenseItem, GoalItem, IncomeItem, PlanProfile
from shared.schemas import ToolResult
from system2 import helper_prepare, plan_answer
from system2.mcp_client import InProcessCaller, StdioCaller, close_caller, get_caller
from tests.fakes import FakeLLM, use_temp_config
from tests.plan_helpers import REASON, ready_for_life, two_scenarios
from tests.s2_helpers import caller

AGENTS = list(helper_prepare.HELPERS)
STEPS = {"intake": 2, "report_writer": 3, "alt_planner": 4, "tradeoff_writer": 5, "plan_grader": 5,
         "life_reviewer": flow.LIFE_STEP, "meeting_brief": flow.LIFE_STEP}
TEXT_AMOUNT = re.compile(r"(?<![\d.])[1-9]\d{3,}|\d,\d{3}|\d\s*[萬千元]|[一二三四五六七八九十][萬千]")


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫與簽章金鑰；每個測試重設保護元件與共用的 MCP Client。"""
    use_temp_config(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    load_config.cache_clear()


def _self_profile() -> str:
    """自己的數字模式（預設沒有 R），名稱與擔心的事都寫了金額，存好兩個方案、走完第 5 步。"""
    pid = service.create_profile("self").profile_id
    flow.complete_scope(pid, True)
    service.save_profile(PlanProfile(**{
        **service.require_profile(pid).model_dump(),
        "incomes": [IncomeItem(name="薪資 3萬6", monthly=36000)],
        "expenses": [ExpenseItem(name="房租", monthly=9000), ExpenseItem(name="生活費", monthly=14500)],
        "assets": [AssetItem(name="定存 10 萬", value=100000), AssetItem(name="活存", value=52345)],
        "debts": [DebtItem(name="卡債", balance=41234, annual_rate=0.15, min_payment=2000, kind="credit_card")],
        "insurance": {"medical": True, "accident": False, "life": False},
        "goals": [GoalItem(name="買五十萬的車", amount=500000, months=60)],
        "priority_ranking": ["emergency_fund", "goal_saving"],
        "worries": "存款只剩 52,345 元，卡債還有 41234，怕 12 個月內還不完"}))
    flow.complete_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    chosen = two_scenarios(pid)
    flow.rename_scenario(pid, 1, "每月存5千")
    flow.choose_scenario(pid, chosen)
    flow.submit_reason(pid, REASON)                 # 取捨草擬員只在送出理由之後執行
    return pid


def _life_profile() -> str:
    """過完一年的小陳（每月模擬），拿掉 R。"""
    from tests.test_life_coach import _finish

    pid = ready_for_life()
    life.start(pid, "0050")
    _finish(pid)
    service.set_consent(pid, service.CONSENT_RAW, False)
    return pid


def _meeting_profile() -> str:
    """走到第 1 次季度會議的阿美（每日模擬、規則版本 2），拿掉 R。"""
    from shared.life import daily_service as daily
    from tests.life_v2_helpers import service_step

    pid = ready_for_life("plan_amei", "helper-meeting")
    service.set_consent(pid, service.CONSENT_RAW, False)
    daily.start_daily(pid, "0050")
    while not (daily.today(pid).state.meeting == 1 and daily.today(pid).state.pending is None):
        assert service_step(pid, -2)
    return pid


def _pid_for(agent: str) -> str:
    """這個 Agent 可以使用的檔案。"""
    if agent == "meeting_brief":
        return _meeting_profile()
    return _life_profile() if agent == "life_reviewer" else _self_profile()


def _run(agent: str, pid: str, llm: FakeLLM, mcp: Any = None) -> Any:
    """透過公開函式執行一個輔助 Agent。"""
    calls: dict[str, Callable[[], Any]] = {
        "intake": lambda: plan_answer.plan_intake(pid, "s1", "我還有一張信用卡", [], llm=llm, caller=mcp),
        "report_writer": lambda: plan_answer.plan_report(pid, rerun=True, llm=llm, caller=mcp),
        "alt_planner": lambda: plan_answer.plan_alt_scenario(pid, llm=llm, caller=mcp),
        "tradeoff_writer": lambda: plan_answer.plan_tradeoff_draft(pid, llm=llm, caller=mcp),
        "plan_grader": lambda: plan_answer.plan_grade_reason(pid, {**REASON, "goal": "買車"}, llm=llm, caller=mcp),
        "life_reviewer": lambda: plan_answer.life_review(pid, llm=llm, caller=mcp),
        "meeting_brief": lambda: plan_answer.meeting_brief(pid, llm=llm, caller=mcp),
    }
    return calls[agent]()


def _assert_fallback(agent: str, result: Any) -> None:
    """結果是既有的範本或規則，而且標出讀不到資料。"""
    why = helper_prepare.DATA_UNAVAILABLE
    if agent == "plan_grader":
        assert result is None                                  # 畫面改用規則評分
    elif agent == "intake":
        assert result.source == "template" and result.failed_checks == [why] and result.error is None and result.text
    elif agent in ("report_writer", "life_reviewer", "meeting_brief"):
        assert result["source"] == "template" and result["failed_checks"] == [why]
    else:
        assert result["by"] == "rule" and result["failed"] == [why]


def _assert_no_amounts(value: Any, path: str = "") -> None:
    """資料裡沒有一千以上的數值，文字中也沒有金額。"""
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_amounts(v, f"{path}.{k}")
    elif isinstance(value, list):
        for v in value:
            _assert_no_amounts(v, path)
    elif isinstance(value, str):
        assert not TEXT_AMOUNT.search(value), f"{path}: {value}"
    elif isinstance(value, (int, float)):
        assert abs(value) < 1000, f"{path}: {value}"


class _Spy:
    """包住 InProcessCaller，記下每次呼叫與結果。"""

    def __init__(self) -> None:
        """記下內層的 Caller。"""
        self.inner = caller()
        self.seen: list[tuple[str, dict, dict, ToolResult]] = []

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """呼叫並記錄。"""
        result = self.inner.call(tool, args, bound)
        self.seen.append((tool, args, bound, result))
        return result

    def server_of(self, tool: str) -> str:
        """工具所屬的 Server。"""
        return self.inner.server_of(tool)


# ---------------------------------------------------------------- 存取紀錄與權限


@pytest.mark.parametrize("agent", AGENTS)
def test_each_agent_is_logged_and_gets_no_raw_amounts(agent: str) -> None:
    """每個 Agent 都留下可辨識的存取紀錄；沒有 R 時工具結果與送給 LLM 的資料都不含金額（包括文字中的金額）。"""
    pid = _pid_for(agent)
    before = len(db.list_plan_access(pid))
    spy, llm = _Spy(), FakeLLM(["不是 JSON"])
    _run(agent, pid, llm, spy)
    rows = db.list_plan_access(pid)[: len(db.list_plan_access(pid)) - before]
    assert {r["tool"] for r in rows} == set(helper_prepare.HELPERS[agent].tools) and len(rows) == len(spy.seen)
    assert {(r["caller"], r["purpose"], r["level"]) for r in rows} == {(agent, HELPER_PURPOSES[agent], "D")}
    for _tool, _args, bound, result in spy.seen:
        assert capability.verify(bound["cap"], "D").lv == ["D"]
        _assert_no_amounts(result.data)
    assert llm.count >= 1
    sent = "\n".join(m["content"] for m in llm.calls[0]["messages"][1:])
    if agent == "plan_grader":
        sent = sent.split("<reason>")[0]                       # 理由是使用者這一輪自己寫的，直接傳給評分員
    assert not TEXT_AMOUNT.search(sent), TEXT_AMOUNT.search(sent)


@pytest.mark.parametrize("agent", AGENTS)
def test_least_privilege_levels(agent: str) -> None:
    """同意讀原始金額時也只有資料蒐集員與報告撰寫員拿到 R；沒有任何 Agent 拿到 W。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    assert service.raw_allowed(pid)
    expected = ["D", "R"] if agent in ("intake", "report_writer") else ["D"]
    assert helper_prepare.levels_for(agent, pid) == expected
    service.set_consent(pid, service.CONSENT_RAW, False)
    assert helper_prepare.levels_for(agent, pid) == ["D"]


def test_agent_inputs_are_equivalent_to_program_inputs() -> None:
    """練習角色（名稱沒有金額）經工具取得的輸入，和程式直接組的輸入相同；同意時報告撰寫員拿得到金額。"""
    pid = ready_for_life()
    profile = service.require_profile(pid)

    def got(agent: str) -> helper_prepare.HelperData:
        """經 MCP 取得的資料。"""
        data = helper_prepare.fetch(caller(), agent, pid, STEPS[agent])
        assert data is not None
        return data

    written = got("report_writer").of("get_plan_summary")
    assert written == report.report_input(profile, service.rules(), raw=True)
    assert written["goals"][0]["amount"] and db.list_plan_access(pid)[0]["level"] == "R"
    # 客戶要求的文字有金額：方案設計員沒有 R，只看得到百分比的上下限
    assert helper_prepare.alt_input(got("alt_planner")) == hide_amounts(flow.alt_input(pid))
    assert list(helper_prepare.alt_input(got("alt_planner"))) == list(flow.alt_input(pid))      # 提示詞中的順序也相同
    assert got("tradeoff_writer").of("get_plan_scenarios") == flow.tradeoff_input(pid)
    assert helper_prepare.grader_summary(got("plan_grader")) == {
        "metrics": report.report_input(profile, service.rules(), raw=False)["metrics"],
        "chosen_scenario": hide_amounts(flow.grader_input(pid))}
    known = got("intake").of("validate_plan_profile")
    assert known["collected"] == intake.collected_summary(profile)
    assert known["missing"] == [label for _, label in intake.missing_items(profile)]


def test_intake_view_counts_unconfirmed_draft() -> None:
    """資料蒐集員看到的摘要包含還沒確認寫入的草稿，缺少項目也依草稿計算。"""
    pid = service.create_profile("self").profile_id
    flow.complete_scope(pid, True)
    flow.save_intake_draft(pid, {"incomes": [{"name": "薪資", "monthly": 36000}]})
    data = helper_prepare.fetch(caller(), "intake", pid, 2)
    assert data is not None
    known = data.of("validate_plan_profile")
    assert "收入：薪資（1 項）" in known["collected"] and "每月收入" not in "".join(known["missing"])
    assert known["missing"][0] == intake.missing_items(
        intake.effective(service.require_profile(pid), flow.load_state(pid)[1].intake_draft))[0][1]


def test_life_review_view_matches_program_input() -> None:
    """年終評等的輸入和程式直接組的相同，另外有燈號門檻。"""
    pid = _life_profile()
    data = helper_prepare.fetch(caller(), "life_reviewer", pid, flow.LIFE_STEP)
    assert data is not None
    assert data.of("get_life_review") == json.loads(json.dumps(
        life_review_mod.review_input(life.year_end(pid)) | {"thresholds": life_review_mod.thresholds(load_rules())}))


def test_no_view_leaks_raw_amounts_without_r() -> None:
    """沒有 R 時，輔助 Agent 的每一種 view 都不含金額；有 R 時方案的三種 view 仍然不含。"""
    pid, done = _self_profile(), _life_profile()
    d, r = capability.issue(pid, ["D"], 5), capability.issue(pid, ["D", "R"], 5)
    _assert_no_amounts(finlit_profile.get_plan_summary(cap=d, view="report").data)
    for view in ("alt", "tradeoff", "grader"):
        for token in (d, r):
            result = finlit_profile.get_plan_scenarios(cap=token, view=view)
            assert result.status == "ok", result.error
            _assert_no_amounts(result.data)
    _assert_no_amounts(finlit_profile.validate_plan_profile(cap=d, view="intake").data)
    _assert_no_amounts(finlit_practice.get_life_review(cap=capability.issue(done, ["D"], 6), view="reviewer").data)
    assert "52,345" in json.dumps(finlit_profile.get_plan_summary(cap=r, view="report").data, ensure_ascii=False)


def test_default_outputs_hide_amounts_in_text_without_r() -> None:
    """教練用的預設格式也一樣：異常值的說明與方案名稱中的金額，沒有 R 時換成「（金額見畫面）」。"""
    pid = _self_profile()
    profile = service.require_profile(pid)
    service.save_profile(profile.model_copy(update={"incomes": [IncomeItem(name="薪資", monthly=3_000_000)]}))
    derived = finlit_profile.validate_plan_profile(cap=capability.issue(pid, ["D"], 2)).data
    assert HIDDEN_AMOUNT in derived["anomalies"][0] and "3,000,000" not in json.dumps(derived, ensure_ascii=False)
    raw = finlit_profile.validate_plan_profile(cap=capability.issue(pid, ["D", "R"], 2)).data
    assert "3,000,000" in raw["anomalies"][0]
    names = finlit_profile.get_plan_scenarios(cap=capability.issue(pid, ["D"], 4)).data
    assert names["scenarios"][0]["name"] == f"每月存{HIDDEN_AMOUNT}" and names["rule_version"] == service.rules().version


@pytest.mark.parametrize(("text", "hidden"), [
    ("存款只剩 48,000 元", "存款只剩 （金額見畫面）"), ("卡債3萬6還不完", "卡債（金額見畫面）還不完"),
    ("欠了 3 萬 6 千元", "欠了 （金額見畫面）"), ("存款 5000 不夠", "存款 （金額見畫面） 不夠"),
    ("買五十萬的車", "買（金額見畫面）的車"), ("存６萬 12 個月內", "存（金額見畫面）12 個月內"),
    ("NT$1,200", "（金額見畫面）"),
])
def test_hide_amounts_replaces_money(text: str, hidden: str) -> None:
    """各種寫法的金額都換掉。"""
    assert hide_amounts(text) == hidden


@pytest.mark.parametrize("text", [
    "預備金可撐 1.8 個月，低於一般常見的 3 到 6 個月", "低於 10% 為紅燈，20% 以上為綠燈", "萬一生病怎麼辦", "2027 年要結婚",
    "plan-rules-2026.2", "方案 1", "想買 0050", "負債比 680.0%",
])
def test_hide_amounts_keeps_other_numbers(text: str) -> None:
    """月數、百分比、年份與編號維持原文。"""
    assert hide_amounts(text) == text


# ---------------------------------------------------------------- 綁定參數 view


def test_llm_cannot_see_or_set_view_and_caller() -> None:
    """工具定義沒有 view、caller、cap；LLM 送來的同名參數被丟掉，存取紀錄仍是 agent。"""
    pid = _self_profile()
    mcp = caller()
    names = ["get_plan_summary", "get_plan_scenarios", "validate_plan_profile", "get_life_review"]
    for tool in mcp.openai_tools(names):
        assert not {"view", "caller", "cap"} & set(tool["function"]["parameters"]["properties"])
        assert '"view"' not in json.dumps(tool) and "檢視方式" not in tool["function"]["description"]
    token = capability.issue(pid, ["D"], 4)
    plain = mcp.call("get_plan_scenarios", {}, {"cap": token})
    forged = mcp.call("get_plan_scenarios", {"view": "grader", "caller": "plan_grader", "cap": "x"}, {"cap": token})
    assert forged.status == "ok" and forged.data == plain.data and "scenarios" in forged.data
    assert db.list_plan_access(pid)[0]["caller"] == "agent" and db.list_plan_access(pid)[0]["purpose"] is None
    # view 只注入接受它的工具，其他工具忽略
    assert mcp.call("plan_cashflow", {"monthly_income": 3, "monthly_living": 1, "monthly_debt_payments": 1},
                    {"view": "report", "cap": token}).data["surplus"] == 1
    assert mcp.call("get_plan_summary", {}, {"cap": token, "view": "grader"}).error.startswith("BAD_ARGS")


# ---------------------------------------------------------------- 讀不到資料時用範本


@pytest.mark.parametrize("agent", AGENTS)
def test_expired_capability_falls_back_without_llm(agent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """憑證過期（FORBIDDEN）：用既有範本，不呼叫 LLM，也不算 LLM 失敗。"""
    pid = _pid_for(agent)
    monkeypatch.setattr(load_config().plan, "cap_ttl_s", -1)
    spy, llm = _Spy(), FakeLLM(["{}"])
    _assert_fallback(agent, _run(agent, pid, llm, spy))
    assert llm.count == 0 and plan_answer.guards().breaker._failures == 0
    assert spy.seen and all(r.error is not None and r.error.startswith("FORBIDDEN") for *_, r in spy.seen)


class _BrokenCaller(_Spy):
    """最後一個工具失敗、丟例外或太慢的 Caller。"""

    def __init__(self, kind: str) -> None:
        """記下失敗的方式。"""
        super().__init__()
        self.kind = kind

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """get_plan_summary 以外的工具依 kind 失敗（只用 get_plan_summary 的 Agent 則讓它失敗）。"""
        if tool == "get_plan_summary" and bound["caller"] != "report_writer":
            return super().call(tool, args, bound)
        if self.kind == "raise":
            raise RuntimeError("boom")
        if self.kind == "slow":
            time.sleep(1.0)
            return super().call(tool, args, bound)
        return ToolResult(tool=tool, status="failed", source="mcp", retrieved_at="", data_date=None, data={},
                          error="MCP_ERROR: 子行程已結束")


@pytest.mark.parametrize("kind", ["failed", "raise", "slow"])
@pytest.mark.parametrize("agent", AGENTS)
def test_broken_caller_falls_back_without_llm(agent: str, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """任一個必要工具失敗、丟例外或超過時間預算：用既有範本，不呼叫 LLM；逾時不會等工具跑完。"""
    pid = _pid_for(agent)
    monkeypatch.setattr(load_config().plan, "helper_timeout_s", 0.3)
    llm = FakeLLM(["{}"])
    start = time.perf_counter()
    fetched = helper_prepare.fetch(_BrokenCaller(kind), agent, pid, STEPS[agent])  # type: ignore[arg-type]
    assert fetched is None and time.perf_counter() - start < 0.9
    _assert_fallback(agent, _run(agent, pid, llm, _BrokenCaller(kind)))
    assert llm.count == 0


@pytest.mark.parametrize("agent", AGENTS)
def test_servers_that_cannot_start_fall_back(agent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """get_caller() 無法啟動 Server 時也用範本，不丟例外。"""
    pid = _pid_for(agent)

    def broken() -> None:
        """模擬啟動失敗。"""
        raise RuntimeError("MCPStartError")

    monkeypatch.setattr(helper_prepare, "get_caller", broken)
    llm = FakeLLM(["{}"])
    _assert_fallback(agent, _run(agent, pid, llm))
    assert llm.count == 0


def test_alt_without_user_scenario_still_explains() -> None:
    """還沒存自己的方案時，仍然回傳原本的提示，不呼叫 LLM。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    llm = FakeLLM(["{}"])
    assert plan_answer.plan_alt_scenario(pid, llm=llm, caller=caller()) == {"error": "請先存好你的方案"}
    assert plan_answer.plan_tradeoff_draft(pid, llm=llm, caller=caller()) is None and llm.count == 0


# ---------------------------------------------------------------- 對外入口與 stdio


def test_entry_passes_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """shared/entry.py 的 7 個函式都接受 caller；省略時用行程內共用的 Client。"""
    pid = _self_profile()
    llm = FakeLLM(["不是 JSON"])
    monkeypatch.setattr(plan_answer, "chat_with_tools", llm)
    spy = _Spy()
    entry.plan_intake(pid, "s1", "我還有一張信用卡", [], caller=spy)          # type: ignore[arg-type]
    entry.plan_report(pid, True, caller=spy)                                    # type: ignore[arg-type]
    entry.plan_alt_scenario(pid, caller=spy)                                    # type: ignore[arg-type]
    entry.plan_tradeoff_draft(pid, caller=spy)                                  # type: ignore[arg-type]
    entry.plan_grade_reason(pid, REASON, caller=spy)                            # type: ignore[arg-type]
    done = _life_profile()
    entry.life_review(done, caller=spy)                                         # type: ignore[arg-type]
    entry.life_meeting_brief(_meeting_profile(), caller=spy)                    # type: ignore[arg-type]
    assert list(dict.fromkeys(b["caller"] for _, _, b, _ in spy.seen)) == AGENTS
    count = len(spy.seen)
    entry.plan_report(pid, True)
    assert len(spy.seen) == count and db.list_plan_access(pid)[0]["caller"] == "report_writer"


def test_first_call_over_stdio_from_background_thread(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """實際啟動 Server 子行程：在背景執行緒（和畫面的進度條相同）第一次呼叫就讀得到資料，存取紀錄由子行程寫入。"""
    use_temp_config(monkeypatch, tmp_path, {"mcp": {"transport": "stdio", "start_timeout_s": 60, "call_timeout_s": 30}})
    close_caller()
    pid = _self_profile()
    llm = FakeLLM(["不是 JSON"])
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(lambda: plan_answer.plan_alt_scenario(pid, llm=llm)).result(timeout=120)
        mcp = get_caller()
        assert isinstance(mcp, StdioCaller)
        assert llm.count == 1 and result["failed"][0].startswith("無法解析")        # 讀到資料才會呼叫 LLM
        rows = db.list_plan_access(pid)
        assert {(r["tool"], r["caller"], r["purpose"]) for r in rows} == {
            (tool, "alt_planner", HELPER_PURPOSES["alt_planner"]) for tool in ("get_plan_summary", "get_plan_scenarios")}
        # 6 個 Agent 的資料和 InProcessCaller 相同；LLM 送來的 view 在 stdio 也無效
        done, meet = _life_profile(), _meeting_profile()
        for agent in AGENTS:
            target = {"life_reviewer": done, "meeting_brief": meet}.get(agent, pid)
            over = helper_prepare.fetch(mcp, agent, target, STEPS[agent])
            plain = helper_prepare.fetch(InProcessCaller(["finlit-profile", "finlit-practice"]), agent, target, STEPS[agent])
            assert over is not None and plain is not None
            assert [r.result.data for r in over.records] == [r.result.data for r in plain.records]
            assert [r.caller for r in over.records] == [agent] * len(over.records)
        forged = mcp.call("get_plan_scenarios", {"view": "grader"}, {"cap": capability.issue(pid, ["D"], 4)})
        assert "scenarios" in forged.data
    finally:
        close_caller()
