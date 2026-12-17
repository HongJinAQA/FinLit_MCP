"""客戶模式的教練：客戶資料表、允許清單、預先呼叫與說明（docs/spec/architecture_client.md 第 2.2、2.6 節）。

暫存資料庫、腳本化 FakeLLM；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_profile
from servers.plan_common import HIDDEN_AMOUNT
from shared.plan import capability, flow, service
from shared.plan.models import Allocation
from shared.plan.personas import list_personas
from system2 import plan_answer, plan_prepare
from tests.fakes import FakeLLM
from tests.plan_helpers import client_at_step4, finish_data, two_scenarios, xiaochen_at
from tests.s2_helpers import caller, setup_s2, teardown_s2

CLIENTS = ["plan_xiaochen", "plan_amei", "plan_xiaoya", "plan_zhiming"]
INDICATORS = {"savings_rate", "emergency_months", "debt_ratio", "has_high_interest_debt", "asset_mix",
              "debt_service_ratio", "net_worth"}


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、假知識庫與簽章金鑰；每個測試重設速率限制與斷路器。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _sheet(pid: str, levels: list[str], step: int = 3) -> dict:
    """以指定的權限與步驟讀取客戶資料表。"""
    result = finlit_profile.get_fact_sheet(cap=capability.issue(pid, levels, step))
    assert result.status == "ok", result.error
    return result.data


# ---------------------------------------------------------------- 客戶資料表


def test_fact_sheet_has_client_block_and_hides_amounts_without_raw() -> None:
    """客戶的背景、在意的事、要求與目標；沒有 R 時文字中的金額換成「（金額見畫面）」，月數與年齡保留。"""
    pid = service.create_profile("persona", "plan_amei").profile_id
    raw = _sheet(pid, ["D", "R"])["client"]
    assert raw["name"] == "阿美" and raw["values"] == ["朋友", "生活樂趣"]
    assert raw["requirements"][0] == {"id": "friends_budget", "text": "每月保留 2,000 元和朋友聚會"}
    assert raw["goals"] == [{"name": "進修課程", "months": 6}] and "20,000 元" in raw["background"]
    hidden = _sheet(pid, ["D"])["client"]
    assert hidden["requirements"][0]["text"] == f"每月保留 {HIDDEN_AMOUNT}和朋友聚會"
    assert hidden["goals"] == raw["goals"] and hidden["values"] == raw["values"]
    for persona in list_personas():
        text = json.dumps(_sheet(service.create_profile("persona", persona.id).profile_id, ["D"]), ensure_ascii=False)
        assert not any(f"{r.amount:,}" in text for r in persona.client.requirements if r.amount), persona.id
        assert ",000" not in text and HIDDEN_AMOUNT in text, persona.id
    xiaoya = _sheet(service.create_profile("persona", "plan_xiaoya").profile_id, ["D"])["client"]
    assert xiaoya["requirements"][0]["text"].startswith("12 個月內")


def test_fact_sheet_without_client_block_in_self_mode() -> None:
    """自己的數字沒有 client 欄位，內容和以前一樣。"""
    data = _sheet(xiaochen_at(3, own=True), ["D", "R"])
    assert "client" not in data and INDICATORS <= set(data)


def test_fact_sheet_has_no_indicators_before_the_planner_judges() -> None:
    """客戶模式第 1、2 步的憑證讀不到指標（含有 R 時）；第 3 步起才有。自己的數字不受影響。"""
    pid = xiaochen_at(2)
    for step in (1, 2):
        assert not INDICATORS & set(_sheet(pid, ["D"], step))
        raw = _sheet(pid, ["D", "R"], step)
        assert not INDICATORS & set(raw) and raw["monthly_income"] == 36000 and "client" in raw
    assert INDICATORS <= set(_sheet(pid, ["D", "R"], 3))
    assert INDICATORS <= set(_sheet(xiaochen_at(2, own=True), ["D", "R"], 2))


# ---------------------------------------------------------------- 允許清單、預先呼叫與說明


def _ask(pid: str, step: int, trigger: str, message: str, answers: list) -> tuple[plan_answer.PlanReply, FakeLLM]:
    """請教練回答；回傳回覆與腳本化的 LLM（可檢查送出的內容）。"""
    llm = FakeLLM(answers)
    return plan_answer.plan_reply(pid, "s1", step, trigger, message, [],
                                  caller=caller(), llm=llm), llm


def test_levels_and_tools_for_clients() -> None:
    """客戶模式：W 只在第 4、5 步；第 1、2 步沒有財務摘要與計算工具；自己的數字維持原樣。"""
    pid, own = xiaochen_at(3), xiaochen_at(3, own=True)
    assert ["W" in plan_prepare.levels_for(pid, s) for s in range(1, 7)] == [False, False, False, True, True, False]
    assert ["W" in plan_prepare.levels_for(own, s) for s in range(1, 7)] == [False, False, True, True, True, False]
    for step in (1, 2):
        assert set(plan_prepare.allowed_tools(step, ["D"], client=True)) == {
            "validate_plan_profile", "get_fact_sheet", "search_docs"}
    assert set(plan_prepare.allowed_tools(3, ["D", "R"], client=True)) == {
        "get_fact_sheet", "search_docs", *plan_prepare.CALC_TOOLS, "get_plan_raw"}
    for step in (4, 5):
        assert set(plan_prepare.allowed_tools(step, ["D", "W"], client=True)) == {
            "get_fact_sheet", "search_docs", "propose_plan_update", *plan_prepare.CALC_TOOLS,
            *plan_prepare.SCENARIO_TOOLS}
    assert plan_prepare.allowed_tools(2, ["D"]) == ["validate_plan_profile", "search_docs"]


@pytest.mark.parametrize("persona", CLIENTS)
def test_steps_one_to_three_prefetch_and_fit_budget(persona: str) -> None:
    """四位客戶第 1–3 步的聊天（含知識檢索與原始金額）：預先呼叫符合第 2.6 節，答案卷不超過預算、不降級；
    說明寫清楚使用者是規劃師。第 2 步的內容沒有系統指標。"""
    pid = service.create_profile("persona", persona).profile_id
    name = service.require_profile(pid).display_name
    flow.complete_scope(pid, True)
    expected = {1: ["get_fact_sheet", "validate_plan_profile", "search_docs"],
                2: ["get_fact_sheet", "validate_plan_profile", "search_docs"], 3: ["get_plan_summary", "search_docs"]}
    for step, tools in expected.items():
        if step == 3:
            finish_data(pid)
        reply, llm = _ask(pid, step, "chat", "緊急預備金要怎麼看？", ["你會先看客戶資料中的哪一項，為什麼？"])
        assert llm.calls and not reply.fallback, (step, reply.text)
        assert [t.tool for t in reply.tools] == tools
        system = "\n".join(m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")
        assert f"正在替客戶{name}做規劃" in system and "{name}" not in system
        if step <= 2:
            zone = llm.calls[0]["messages"][1]["content"]
            assert "get_plan_summary" not in zone and not [k for k in INDICATORS if f'"{k}"' in zone]
            assert "get_plan_summary" not in {t["function"]["name"] for t in llm.calls[0]["tools"]}


def test_self_mode_prefetch_and_notes_are_unchanged() -> None:
    """自己的數字：第 2 步仍預先呼叫財務摘要，說明沿用原本的文字。"""
    pid = xiaochen_at(2, own=True)
    reply, llm = _ask(pid, 2, "step_opening", "", ["這一步要整理你的收支，你想先從哪一項開始？"])
    assert [t.tool for t in reply.tools] == ["get_plan_summary", "validate_plan_profile"]
    system = "\n".join(m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")
    assert plan_prepare.STEP_NOTES[2] in system and "規劃師，正在替客戶" not in system
    assert "propose_plan_update" in plan_prepare.allowed_tools(3, plan_prepare.levels_for(pid, 3))


def test_step_two_fallback_does_not_reveal_indicators() -> None:
    """客戶模式第 2 步改用範本回答時，也沒有財務摘要可以列出。"""
    pid = xiaochen_at(2)
    reply, _ = _ask(pid, 2, "chat", "他的狀況怎麼樣？", ["他的每月結餘是 9,000 元，儲蓄率約 25%。"])
    assert reply.fallback and not any(ch.isdigit() for ch in reply.text)


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("persona", CLIENTS)
def test_steps_four_and_five_fit_budget_with_requirements(persona: str, count: int) -> None:
    """四位客戶第 4、5 步的聊天（兩個方案，或舊進度的三個；原始金額與知識檢索）：答案卷含客戶要求、不超過預算、不降級；
    開放的工具有 propose_plan_update。"""
    pid = client_at_step4(persona)
    chosen = two_scenarios(pid)
    if count == 3:
        flow.save_scenario(pid, 3, Allocation(goal=service.summary(service.require_profile(pid)).data["surplus"]), "目標優先")
    flow.choose_scenario(pid, chosen)
    tried = ["try_allocation"] if count == 2 else []              # 三個方案時不預先試算，避免超過答案卷的預算
    expected = {4: ["get_plan_summary", "get_plan_scenarios", "search_docs"],
                5: ["get_plan_summary", "get_plan_scenarios", *tried, "search_docs"]}
    for step, tools in expected.items():
        reply, llm = _ask(pid, step, "chat", "緊急預備金要怎麼看？", ["你會先對照客戶的哪一項要求，為什麼？"])
        assert llm.calls and not reply.fallback, (step, reply.text)
        assert [t.tool for t in reply.tools] == tools
        zone = llm.calls[0]["messages"][1]["content"]
        assert zone.count('"met"') == 2 * (count + (len(tried) if step == 5 else 0))
        assert "debt_extra" not in zone                           # 已不使用的用途不放進答案卷
        assert "propose_plan_update" in {t["function"]["name"] for t in llm.calls[0]["tools"]}
