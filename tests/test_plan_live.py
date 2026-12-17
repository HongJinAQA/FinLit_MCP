"""理財規劃練習室的連線測試（@pytest.mark.live：呼叫 Cloudflare，消耗免費額度）。

執行：.venv\\Scripts\\python.exe -m pytest -m live tests/test_plan_live.py -s
暫存資料庫；知識庫與金鑰沿用正式設定。
環境變數 FINLIT_LIVE_MODEL 有值時改用該模型（決策 D-14、D-19）。
"""

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import lexicon
from shared.config import load_config
from shared.plan import calc, flow, intake, service
from shared.plan.models import Allocation, GoalItem, Withdrawal
from shared.schemas import Turn
from system2 import plan_answer
from system2.mcp_client import InProcessCaller
from tests.fakes import write_config
from tests.plan_helpers import REASON, RANKING, two_scenarios, xiaochen_at

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
def live_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、inprocess transport；金鑰沿用 .env。"""
    overrides: dict = {"paths": {"db": str(tmp_path / "live.db")}, "mcp": {"transport": "inprocess"}}
    if os.environ.get("FINLIT_LIVE_MODEL"):
        # 推理型模型（例如 GLM-4.7-flash）要關閉推理，否則 max_tokens 會全部用在推理上
        overrides["llm"] = {"model": os.environ["FINLIT_LIVE_MODEL"],
                            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    path = write_config(tmp_path / "config.yaml", overrides)
    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(path))
    load_config.cache_clear()
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    load_config.cache_clear()


def test_live_plan_reply_numbers_are_checked() -> None:
    """真實模型：第 3 步的回答通過查核（或降級成列出數字的模板），沒有錯誤。"""
    pid = xiaochen_at(3)
    reply = plan_answer.plan_reply(pid, "live", 3, "chat", "我想每月投資一萬元，可以嗎？", [],
                                   caller=InProcessCaller())
    print("\n--- reply ---\n", reply.text, "\n", reply.audit, reply.checked, reply.numbers, reply.latency_ms)
    assert reply.error is None
    assert reply.audit is not None
    assert reply.checked == reply.numbers
    assert "8,000" in reply.text or "8000" in reply.text or reply.numbers == 0 or reply.fallback


def test_live_grade_reason() -> None:
    """真實模型：評分員 v3 回傳合法的分數（或 None，畫面改用規則評分）。"""
    pid = xiaochen_at(5)
    grade = plan_answer.plan_grade_reason(pid, REASON)
    print("\n--- grade ---\n", grade)
    assert grade is None or {"goal", "numbers", "tradeoff", "feedback"} <= set(grade)


def test_live_plan_stream() -> None:
    """真實模型的逐句查核串流：有逐句事件、最後的回答通過查核（或降級成模板），第一句的時間點記錄下來。"""
    from system2 import plan_stream

    pid = xiaochen_at(3)
    t0 = time.perf_counter()
    first = None
    events = []
    for event in plan_stream.plan_reply_stream(pid, "live", 3, "chat", "我最需要先注意什麼？", [],
                                               caller=InProcessCaller()):
        if event.type == "sentence" and first is None:
            first = time.perf_counter() - t0
        events.append(event)
    reply = events[-1].reply
    print("\n--- stream ---\n", [e.type for e in events], f"first sentence {first}s", reply.text, reply.audit)
    assert events[-1].type == "done" and reply.error is None
    assert reply.checked == reply.numbers


# ---------------------------------------------------------------- 規劃流程修訂：第 2–5 步（docs/spec/architecture_flow.md 第 16 節）

INTAKE_TURNS = [
    "我每個月實領 3萬6，房租 9000、吃飯大概 8000、交通 2500，手機跟娛樂 4000。",
    "活存大概 5 萬。信用卡欠 4 萬，循環利率 15%，每月最少繳 2000；學貸 30 萬，利率 1.75%，每月 2500。",
    "我沒有醫療險、意外險跟壽險，也沒有要養的人。",
    "想一年存 6 萬去日本玩。順序的話：卡債、預備金、旅遊、保險、投資。最擔心卡債的利息越滾越多。",
]


def _complete_like_user(pid: str) -> None:
    """模型漏抽的部分，由「使用者」在確認表補上（以小陳的資料與這段對話的內容補齊）。"""
    profile = service.require_profile(pid)
    base = service.require_profile(xiaochen_at(1))
    update: dict = {}
    for key in ("incomes", "expenses", "assets", "debts"):
        if not getattr(profile, key):
            update[key] = getattr(base, key)
    if None in profile.insurance.model_dump().values():
        update["insurance"] = base.insurance
    if not profile.goals:
        update["goals"] = [GoalItem(name="日本旅遊", amount=60000, months=12)]
    if len(profile.priority_ranking) != 5:
        update["priority_ranking"] = list(RANKING)
    if not profile.worries.strip():
        update["worries"] = "卡債的利息越滾越多"
    if update:
        print("\n--- 使用者在確認表補上 ---\n", list(update))
        service.save_profile(profile.model_copy(update=update))


def test_live_steps_two_to_five() -> None:
    """真實模型走完第 2–5 步：對話蒐集 → 確認寫入 → AI 報告 → 確認 → 兩個方案 → 評分員 v3。

    每一步都沒有錯誤；抽出的數字都是使用者說過的（程式驗證）；報告沒有建議用語（或降級成範本）。
    """
    pid = service.create_profile("self").profile_id
    flow.complete_scope(pid, True)
    history: list[Turn] = []
    applied: list[str] = []
    for message in INTAKE_TURNS:
        reply = plan_answer.plan_intake(pid, "live", message, history)
        print("\n--- intake ---\n", message, "\n→", reply.text, reply.applied, reply.rejected, reply.source,
              reply.failed_checks, reply.latency_ms)
        assert reply.error is None
        applied += reply.applied
        history += [Turn(role="user", content=message), Turn(role="assistant", content=reply.text)]
    draft = flow.load_state(pid)[1].intake_draft
    print("\n--- draft ---\n", draft)
    assert applied, "資料蒐集員一個欄位都沒有抽到"
    service.save_profile(intake.effective(service.require_profile(pid), draft))
    flow.save_intake_draft(pid, {})
    _complete_like_user(pid)
    flow.complete_data(pid)

    report = plan_answer.plan_report(pid)
    print("\n--- report ---\n", report)
    assert report is not None
    texts = [report["overview"], report["ranking_note"], *[i["text"] for i in report["items"]]]
    assert not any(lexicon.find_plan_advice(text) for text in texts)
    flow.confirm_report(pid, True)

    # 第三個方案動用存款（第 18 節），選定它
    two_scenarios(pid)
    surplus = service.summary(service.require_profile(pid)).data["surplus"]
    third = flow.save_scenario(pid, 3, Allocation(emergency=surplus), "動用存款還債", Withdrawal(amount=20000))
    flow.choose_scenario(pid, third["id"])
    coach = plan_answer.plan_reply(pid, "live", 4, "chat", "我動用存款還卡債的話，預備金會怎樣？", [],
                                   caller=InProcessCaller())
    print("\n--- coach step 4 ---\n", coach.text, coach.audit, coach.checked, coach.numbers, coach.fallback)
    assert coach.error is None and coach.checked == coach.numbers
    months = calc.summarize(service.require_profile(pid), service.rules()).data["emergency_months"]
    fields = {**REASON, "scenario_why": f"預備金只能撐 {months:.1f} 個月，所以先處理卡債和預備金"}
    grade = plan_answer.plan_grade_reason(pid, fields)
    print("\n--- grade ---\n", fields, grade)
    state = flow.submit_reason(pid, fields, grade)
    assert 5 in state.completed and state.reason_struct["number_verified"] is True


def test_live_alt_scenario_and_tradeoff_draft() -> None:
    """真實模型（第 16.3、16.4 節）：AI 依資產與負債提出第二個方案、草擬取捨；都要通過程式檢查（不通過時退回程式的版本）。"""
    pid = xiaochen_at(4)
    flow.save_scenario(pid, flow.USER_SLOT, Allocation(debt_extra=4000, emergency=2400, goal=1600), "我的方案")
    alt = plan_answer.plan_alt_scenario(pid)
    items = flow.scenarios(pid)
    print("\n--- alt ---\n", alt, "\n", items[1]["name"], items[1]["allocation"])
    assert alt is not None and "error" not in alt and alt["by"] in ("llm", "rule")
    surplus = service.summary(service.require_profile(pid)).data["surplus"]
    assert items[1]["allocation"].total() == surplus and not items[1]["errors"]
    assert not lexicon.find_advice(alt["note"])
    flow.choose_scenario(pid, items[0]["id"])
    flow.submit_reason(pid, REASON)                 # 取捨草擬員只在送出理由之後執行（K4，D-148）
    draft = plan_answer.plan_tradeoff_draft(pid)
    print("\n--- tradeoff ---\n", draft)
    assert draft is not None and draft["by"] in ("llm", "rule") and draft["text"]
    assert flow.check_tradeoff(draft["text"], flow.tradeoff_input(pid)) == []
