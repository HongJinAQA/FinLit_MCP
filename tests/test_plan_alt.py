"""第二輪試玩回饋（docs/spec/architecture_daily.md 第 16.1–16.4 節）：計算式結果、千分位、AI 的第二個方案與取捨草稿。

腳本化 FakeLLM、暫存資料庫；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.numbers import group_digits
from shared.plan import calc, flow, service
from shared.plan.models import Allocation
from system2 import plan_answer
from tests.fakes import FakeLLM
from tests.plan_helpers import REASON, rules, xiaochen_at, xiaochen_full
from tests.s2_helpers import setup_s2, teardown_s2
from ui.widgets import parse_money

USER = Allocation(debt_extra=4000, emergency=2400, goal=1600)    # 小陳的結餘 8,000 元：50%／30%／20%


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫；每個測試重設保護元件。"""
    setup_s2(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _proposal(shares: dict, name: str = "預備金優先", note: str = "和你的方案相比，預備金多放 30%，額外還債少放 30%。") -> str:
    """方案設計員的 JSON 輸出。"""
    full = {k: 0 for k in Allocation.model_fields} | shares
    return json.dumps({"name": name, "shares": full, "note": note}, ensure_ascii=False)


def _with_user(pid: str) -> None:
    """存好「我的方案」。"""
    flow.save_scenario(pid, flow.USER_SLOT, USER, "我的方案")


# ---------------------------------------------------------------- 計算式與千分位


def test_formula_result_units() -> None:
    """計算式的結果：金額加「元」與千分位、比率為百分比、預備金為月數；除以 0 時為「無法計算」。"""
    formulas = {f.name: f for f in calc.summarize(xiaochen_full(), rules()).formulas}
    assert calc.formula_result(formulas["每月結餘"]) == "8,000 元"
    assert calc.formula_result(formulas["儲蓄率"]) == "22.2%"
    assert calc.formula_result(formulas["預備金月數"]) == "1.8 個月"
    assert calc.formula_result(formulas["負債比"]) == "680.0%"
    empty = calc.emergency_fund(1000, 0, rules()).formulas[0]
    assert calc.formula_result(empty) == "無法計算"


def test_group_digits_and_parse_money() -> None:
    """AI 文字補千分位：小數、已有逗號與年份不改；金額輸入接受逗號、空白與「元」。"""
    assert group_digits("每月結餘 12000 元，累計 1234567") == "每月結餘 12,000 元，累計 1,234,567"
    assert group_digits("已有 12,000 元、1.2345 倍、123 元") == "已有 12,000 元、1.2345 倍、123 元"
    assert group_digits("2022 年揭曉，2026年") == "2022 年揭曉，2026年"
    assert parse_money("12,000 元") == 12000 and parse_money("") == 0 and parse_money("一千") is None
    assert parse_money("1.5") is None


# ---------------------------------------------------------------- 程式配的第二個方案


def test_shares_round_trip_and_alt_allocation() -> None:
    """比例 ↔ 金額（100 元為單位，差額給比例最大的用途）；程式配的方案可行且和使用者的方案有差異。"""
    assert calc.allocation_shares(USER, 8000) == {"debt_extra": 50, "emergency": 30, "insurance": 0, "goal": 20,
                                                  "invest": 0}
    assert calc.allocation_from_shares({"emergency": 33, "debt_extra": 67}, 8000) == Allocation(debt_extra=5400,
                                                                                                 emergency=2600)
    small = calc.allocation_from_shares({"emergency": 50, "goal": 25, "invest": 25}, 150)
    assert small.total() == 150 and min(small.model_dump().values()) >= 0
    profile, r = xiaochen_full(), rules()
    name, alt = calc.alt_allocation(profile, r, USER)
    assert alt.total() == 8000 and not calc.validate_allocation(profile, alt, r)
    assert calc.scenario_distinct(alt, USER, 8000, r) and name == "一般順序"
    note = calc.shares_note(alt, USER, 8000)
    assert note.startswith("和你的方案相比，每月") and "%" in note
    no_debt = profile.model_copy(update={"debts": [], "no_debt_confirmed": True})
    _, alt2 = calc.alt_allocation(no_debt, r, Allocation(emergency=4000, goal=4000))
    assert alt2.debt_extra == 0


# ---------------------------------------------------------------- AI 的方案


def test_check_alt_rejects_bad_proposals() -> None:
    """合計不是 100、不適用的用途、和你的方案沒有差異時不採用分配；說明有比例以外的數字時只換說明。"""
    pid = xiaochen_at(4)
    profile = service.require_profile(pid)
    ok, name, note, failed = flow.check_alt(profile, USER, json.loads(_proposal({"emergency": 60, "goal": 20,
                                                                                 "invest": 20})))
    assert ok == Allocation(emergency=4800, goal=1600, invest=1600) and name == "預備金優先" and failed == []
    assert flow.check_alt(profile, USER, {"shares": {"emergency": 100}})[3] == ["比例格式不對"]
    bad_sum = json.loads(_proposal({"emergency": 60, "goal": 20}))
    assert flow.check_alt(profile, USER, bad_sum)[3] == ["比例合計 80，不是 100"]
    three = Allocation(emergency=4000, goal=2400, invest=1600)
    same = json.loads(_proposal({"emergency": 50, "goal": 30, "invest": 20}))
    assert flow.check_alt(profile, three, same)[3] == ["和你的方案沒有差異"]
    assert flow.unmet_needs(profile, 3) == ["emergency"]           # 額外還債不再是第 4 步的用途（D-139）
    debt = json.loads(_proposal({"debt_extra": 20, "emergency": 60, "goal": 20}))
    assert flow.check_alt(profile, USER, debt)[3] == ["用了不適用的用途"]
    assert flow.check_alt(profile, USER, json.loads(_proposal({"insurance": 20, "invest": 80})))[3] == ["用了不適用的用途"]
    ignore = json.loads(_proposal({"goal": 20, "invest": 80}))
    assert flow.check_alt(profile, USER, ignore)[3] == ["沒有依資產與負債配置"]
    assert flow.check_alt(profile, USER, json.loads(_proposal({"emergency": 20, "invest": 80})))[3] == []
    no_debt = profile.model_copy(update={"debts": [], "no_debt_confirmed": True})
    assert flow.check_alt(no_debt, Allocation(emergency=4000, goal=4000),
                          json.loads(_proposal({"debt_extra": 50, "invest": 50})))[3] == ["用了不適用的用途"]
    money_note = json.loads(_proposal({"emergency": 60, "goal": 20, "invest": 20}, note="每月多存 3,600 元到預備金"))
    ok, _, note, failed = flow.check_alt(profile, USER, money_note)
    assert ok is not None and failed == ["說明有比例以外的數字"] and "3,600" not in note


def test_plan_alt_scenario_with_llm_and_fallback() -> None:
    """AI 的方案存在方案槽 2；輸出不合法或 LLM 出錯時用程式配的方案；重新提出有次數上限，你的方案改過就重算。"""
    pid = xiaochen_at(4)
    assert plan_answer.plan_alt_scenario(pid, llm=FakeLLM([])) == {"error": "請先存好你的方案"}
    _with_user(pid)
    assert flow.alt_needed(pid)
    llm = FakeLLM([_proposal({"emergency": 60, "goal": 20, "invest": 20})])
    alt = plan_answer.plan_alt_scenario(pid, llm=llm)
    assert alt["by"] == "llm" and alt["runs"] == 1 and not flow.alt_needed(pid)
    content = llm.calls[0]["messages"][1]["content"]
    assert "方案設計員" in llm.calls[0]["messages"][0]["content"] and '"min_diff_pct": 10' in content
    assert "8000" not in content and "4000" not in content                       # 不含金額
    items = flow.scenarios(pid)
    assert items[1]["name"] == "預備金優先" and items[1]["source"] == "llm" and items[1]["allocation"].emergency == 4800
    alt = plan_answer.plan_alt_scenario(pid, llm=FakeLLM(["不是 JSON"]))
    assert alt["by"] == "rule" and alt["runs"] == 2 and alt["failed"][0].startswith("無法解析")
    alt = plan_answer.plan_alt_scenario(pid, llm=FakeLLM([RuntimeError("LLMError")]))
    assert alt["by"] == "rule" and alt["runs"] == 3 and flow.alt_reruns_left(pid) == 1    # 第一次＋重新提出 3 次
    flow.save_scenario(pid, flow.USER_SLOT, Allocation(debt_extra=6000, emergency=2000), "我的方案")
    assert flow.alt_needed(pid)
    alt = plan_answer.plan_alt_scenario(pid, llm=FakeLLM([_proposal({"emergency": 70, "goal": 30})]))
    assert alt["runs"] == 1 and flow.alt_reruns_left(pid) == 3
    with pytest.raises(flow.StepError, match="對照方案只供比較"):
        flow.choose_scenario(pid, flow.scenarios(pid)[1]["id"])          # 對照方案不能選（第 11 節）
    chosen = flow.propose_own(pid)
    assert 4 in chosen.completed and chosen.research["scenarios"]["chosen_slot"] == flow.USER_SLOT


# ---------------------------------------------------------------- 取捨草稿


def test_tradeoff_input_template_and_check() -> None:
    """取捨草擬的輸入不含金額，附上程式算好的差距；範本寫出比較晚的項目；檢查擋下輸入以外的數字與建議用語。"""
    pid = xiaochen_at(4)
    _with_user(pid)
    flow.save_alt_scenario(pid, None)
    flow.choose_scenario(pid, flow.user_scenario(pid)["id"])
    with pytest.raises(flow.StepError, match="送出你的理由"):
        flow.tradeoff_input(pid)                                                  # 送出前不提供
    flow.submit_reason(pid, REASON)
    inp = flow.tradeoff_input(pid)
    assert inp["chosen"]["name"] == "我的方案" and inp["other"]["name"] == "一般順序"
    assert all("allocation" not in s for s in (inp["chosen"], inp["other"]))
    assert all("difference" in c for c in inp["comparisons"]) and not any("chosen_later_by" in c for c in inp["comparisons"])
    assert all(c.get(k, 1) > 0 for c in inp["comparisons"] for k in ("later_months", "earlier_months"))
    text = flow.template_tradeoff(inp)
    assert text and len(text) <= flow.TRADEOFF_MAX and flow.check_tradeoff(text, inp) == []
    assert flow.check_tradeoff("我放棄了 99 個月的時間", inp) == ["有輸入以外的數字"]
    assert flow.check_tradeoff("建議你買 2330", inp) == ["有投資建議用語"]
    assert flow.check_tradeoff("", inp) == ["長度不對"]


def test_plan_tradeoff_draft_llm_and_fallback() -> None:
    """AI 的對照：送出理由之後才產生；通過檢查就採用，有輸入以外的數字時用範本；改了你的方案再提出時舊的失效。"""
    pid = xiaochen_at(4)
    _with_user(pid)
    flow.save_alt_scenario(pid, None)
    flow.choose_scenario(pid, flow.user_scenario(pid)["id"])
    llm = FakeLLM([])
    assert plan_answer.plan_tradeoff_draft(pid, llm=llm) is None and llm.count == 0    # 送出前不呼叫 AI
    with pytest.raises(flow.StepError):
        flow.save_tradeoff_draft(pid, None)
    assert flow.submit_reason(pid, REASON).research["reason"]["tradeoff_from_ai"] is False
    draft = plan_answer.plan_tradeoff_draft(pid, llm=FakeLLM([json.dumps(
        {"tradeoff": "我選先還債，預備金比較慢才補到目標，萬一有突發支出要先動用目標儲蓄。"}, ensure_ascii=False)]))
    assert draft["by"] == "llm" and flow.current_tradeoff_draft(pid) == draft
    bad = plan_answer.plan_tradeoff_draft(pid, llm=FakeLLM([json.dumps({"tradeoff": "我會晚 77 個月"})]))
    assert bad["by"] == "rule" and bad["failed"] == ["有輸入以外的數字"]
    flow.save_scenario(pid, flow.USER_SLOT, Allocation(debt_extra=6000, emergency=2000), "我的方案")
    flow.save_alt_scenario(pid, None)
    state = flow.propose_own(pid)
    assert flow.current_tradeoff_draft(pid) is None and 5 not in state.completed          # 改了方案要重新送出理由
    flow.submit_reason(pid, REASON)
    text = plan_answer.plan_tradeoff_draft(pid, llm=FakeLLM([]))["text"]
    state = flow.submit_reason(pid, {**REASON, "tradeoff": text})                         # 看過對照後照抄會留下紀錄
    assert flow.current_tradeoff_draft(pid)["text"] == text
    assert state.research["reason"]["tradeoff_from_ai"] is True
