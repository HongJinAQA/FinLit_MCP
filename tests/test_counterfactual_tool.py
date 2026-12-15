"""平行人生的 MCP 工具、允許清單、預先呼叫與 A3（docs/spec/architecture_daily.md 第 17.5、17.6、17.8 節）。

假知識庫、暫存 DB、腳本化 FakeLLM，不連網、不呼叫 Cloudflare。
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from shared import db
from shared.config import load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import FREE_OPTION, ChoiceInput
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import life_prepare, plan_answer
from tests.fakes import FakeLLM
from tests.plan_helpers import ready_for_life
from tests.s2_helpers import caller, setup_s2, teardown_s2


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫與簽章金鑰。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    plan_service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def _cap(pid: str, levels: list[str]) -> str:
    """模擬財務人生那一步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


def _started() -> str:
    """開始每日人生。"""
    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    return pid


def _finish_year(pid: str) -> None:
    """選第一個選項、快轉，過完一年。"""
    while not life.finished(pid):
        view = daily.today(pid)
        if view.state.pending is not None:
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=view.state.pending.options[0]["id"]))
        elif view.state.day >= view.days:
            daily.finish(pid)
        else:
            daily.fast_forward(pid, view.state.day, f"ff-{view.state.day}")


def _ask(pid: str, tries: int = 12) -> tuple[int, str]:
    """找一個改選後年底預備金或儲蓄率會不同的（天, 選項）；優先試朋友借錢，最多試 tries 次（每次重跑約 0.25 秒）。"""
    items = [d for d in daily.choice_days(pid) if d["option_id"] != FREE_OPTION]
    items.sort(key=lambda d: d["title"] != "朋友借錢")
    for item in items[:tries]:
        option = daily.other_options(pid, item["day"])[-1]
        diff = daily.counterfactual_view(pid, item["day"], option["id"], False)["diff"]
        if diff["emergency_months"] or diff["savings_rate"]:
            return item["day"], option["id"]
    raise AssertionError("找不到會改變預備金或儲蓄率的選擇")


def cf_route(pid: str, day: int, option: str):  # noqa: ANN201 — replay.Counterfactual
    """服務算出的平行人生。"""
    return daily.counterfactual(pid, day, option)


def _blind(data: object) -> None:
    """沒有真實代號、名稱與年份。"""
    text = str(data)
    terms, _ = life.load_market().blind_terms()
    assert not [t for t in terms if re.search(rf"(?<![\d.]){re.escape(t)}(?!\d)", text)]


def test_tool_requires_finished_year_and_valid_cap() -> None:
    """還沒過完一年：NOT_FOUND；憑證錯誤：FORBIDDEN。"""
    pid = _started()
    daily.fast_forward(pid, 0, "ff", max_days=3)
    result = finlit_practice.replay_counterfactual(day=1, option_id="x", cap=_cap(pid, ["D"]))
    assert result.status == "failed" and result.error.startswith("NOT_FOUND")
    bad = finlit_practice.replay_counterfactual(day=1, option_id="x", cap="not-a-cap")
    assert bad.error.startswith("FORBIDDEN")


def test_tool_layers_blind_terms_and_access_log() -> None:
    """沒有 R：沒有金額、選項文字去掉金額；有 R：有淨值差額；盲測詞不出現；寫入存取紀錄；參數錯誤時 BAD_ARGS。"""
    pid = _started()
    _finish_year(pid)
    day, option = _ask(pid)
    plain = finlit_practice.replay_counterfactual(day=day, option_id=option, cap=_cap(pid, ["D"]))
    assert plain.status == "ok"
    data = plain.data
    assert list(data)[:7] == ["day", "date", "event", "original_choice", "new_choice", "compare", "diff"]
    savings = next(row for row in data["compare"] if row["item"] == "平均儲蓄率")
    assert savings["difference"] == round(savings["alternative"] - savings["original"], 1)
    assert savings["original"] == round(next(i.value for i in cf_route(pid, day, option).original.indicators
                                             if i.key == "savings") * 100, 1)
    assert "net_worth" not in data["diff"] and "net_worth" not in data["original"]
    assert not re.search(r"\d[\d,]*\s*元", str(data))
    assert isinstance(data["diverged_days"], int) and data["exact"] is True and data["legacy_days"] == 0
    cf = daily.counterfactual(pid, day, option)
    assert data["diverged_days"] == len(cf.diverged_days)
    assert data["first_diverged_day"] == (min(cf.diverged_days) if cf.diverged_days else None)
    _blind(data)
    raw = finlit_practice.replay_counterfactual(day=day, option_id=option, cap=_cap(pid, ["D", "R"])).data
    assert raw["diff"]["net_worth"] == cf.diff["net_worth"] and "net_worth" in raw["original"]
    _blind(raw)
    assert any(row["tool"] == "replay_counterfactual" for row in db.list_plan_access(pid, 50))
    original = daily.choice_days(pid)[0]
    same = finlit_practice.replay_counterfactual(day=original["day"], option_id=original["option_id"],
                                                 cap=_cap(pid, ["D"]))
    assert same.error.startswith("BAD_ARGS")


def test_allowlist_and_prefetch() -> None:
    """年終前沒有 replay_counterfactual；年終後有；trigger counterfactual 時預先呼叫並放進答案卷。"""
    pid = _started()
    assert "replay_counterfactual" not in life_prepare.allowed_tools(["D"], finished=False)
    _finish_year(pid)
    assert "replay_counterfactual" in life_prepare.allowed_tools(["D"], finished=True)
    day, option = _ask(pid)
    ctx = life_prepare.prepare_life(caller(), pid, "如果當初", "counterfactual", _cap(pid, ["D"]), ["D"], 1, 10, 10,
                                    3, {"day": day, "option_id": option})
    tools = [r.tool for r in ctx.records]
    assert tools[0] == "get_fact_sheet"
    assert tools[-1] == "replay_counterfactual" and ctx.records[-1].result.status == "ok"
    assert any(n.startswith("觸發方式：counterfactual") and f"第 {day} 天" in n for n in ctx.notes)
    chat = life_prepare.prepare_life(caller(), pid, "如果當初", "chat", _cap(pid, ["D"]), ["D"], 1, 10, 10, 3, None)
    chat_tools = [r.tool for r in chat.records]
    assert "replay_counterfactual" not in chat_tools
    # 年終後的聊天不預先呼叫客戶資料表（D-146）；降級時改列年終燈號，不含金額
    assert "get_fact_sheet" not in chat_tools and "get_life_review" in chat_tools
    text = life_prepare.fallback_text(chat.records)
    assert text is not None and text.startswith("我暫時無法產生說明，以下是系統算出的年終燈號：")
    assert any(word in text for word in ("綠燈", "黃燈", "紅燈")) and "元" not in text


def test_allowlist_off_by_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """life.counterfactual_tool: false 時不開放、也不預先呼叫（展示腳本的 A、A′ 組）。"""
    setup_s2(monkeypatch, tmp_path, {"life": {"counterfactual_tool": False}})
    load_config.cache_clear()
    pid = _started()
    _finish_year(pid)
    assert "replay_counterfactual" not in life_prepare.allowed_tools(["D"], finished=True)
    day, option = _ask(pid)
    ctx = life_prepare.prepare_life(caller(), pid, "如果當初", "counterfactual", _cap(pid, ["D"]), ["D"], 1, 10, 10,
                                    3, {"day": day, "option_id": option})
    assert "replay_counterfactual" not in [r.tool for r in ctx.records]


def _ref_of(llm: FakeLLM, tool: str) -> int:
    """答案卷中某個工具結果的編號。"""
    zone = llm.calls[0]["messages"][1]["content"]
    match = re.search(rf'ref="(\d+)" tool="{tool}"', zone)
    assert match, zone[:500]
    return int(match.group(1))


def test_a3_passes_with_tool_numbers_and_blocks_made_up_numbers() -> None:
    """有工具結果時，照工具的差額回答通過 A3；捏造的差額被 A3 擋下（展示腳本的單元版）。"""
    pid = _started()
    _finish_year(pid)
    day, option = _ask(pid)
    diff = daily.counterfactual_view(pid, day, option, False)["diff"]
    if diff["emergency_months"]:
        claim, fake = f"年底預備金相差 {abs(diff['emergency_months']):g} 個月", "年底預備金相差 7.3 個月"
    else:
        claim, fake = f"平均儲蓄率相差 {abs(diff['savings_rate']) * 100:.2f}%", "平均儲蓄率相差 7.3%"
    probe = FakeLLM(["好的。"])
    plan_answer.plan_reply(pid, "s0", LIFE_STEP, "counterfactual", "如果當初", [], caller=caller(), llm=probe,
                           counterfactual={"day": day, "option_id": option})
    ref = _ref_of(probe, "replay_counterfactual")
    good = FakeLLM([f"兩條路線用的是同一段行情，改選之後{claim} [{ref}]。你覺得這個差距重要嗎？"])
    reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "counterfactual", "如果當初", [], caller=caller(), llm=good,
                                   counterfactual={"day": day, "option_id": option})
    assert reply.audit is not None and "A3" not in reply.audit.failed_rules and not reply.fallback, reply.audit
    # 多放幾個罕見的數字：A3 允許「兩個工具數字四則運算」得到的值，單一個一位小數偶爾會碰巧對上；
    # 只要有一個對不上就會被擋下，四個同時碰巧對上的機率可以忽略
    made_up = (f"改選之後{fake}，平均儲蓄率相差 83.19%，淨值多了 123,457,891 元，"
               "全年利息少了 98,761 元。你覺得呢？")
    bad = FakeLLM([made_up] * 5)
    blocked = plan_answer.plan_reply(pid, "s2", LIFE_STEP, "chat", "如果當初改選會差多少？", [], caller=caller(),
                                     llm=bad)
    assert blocked.audit is not None and "A3" in blocked.audit.failed_rules


class _SlowCaller:
    """每次呼叫睡 0.3 秒的假工具呼叫器（測試預先呼叫的時間預算）。"""

    def call(self, tool: str, args: dict, bound: dict):  # noqa: ANN201 — ToolResult
        """睡一下再回傳成功。"""
        import time

        from shared.schemas import ToolResult

        time.sleep(0.3)
        return ToolResult(tool=tool, status="ok", source="sim:engine", retrieved_at="2026-12-12T10:00:00+08:00",
                          data_date=None, data={}, error=None)

    def server_of(self, tool: str) -> str:
        """假的 Server 名稱。"""
        return "finlit-practice"


def test_replay_prefetch_has_own_budget() -> None:
    """D-117：replay_counterfactual 重跑兩條一年的路線，預先呼叫時用 life.counterfactual_timeout_s，
    不受一般工具 2 秒預算的限制；沒有個別預算時逾時略過。"""
    from system2.plan_prepare import PlanContext, run_specs

    specs = [("replay_counterfactual", {"day": 1, "option_id": "a"}, True)]
    skipped = PlanContext(step=LIFE_STEP, allowed_tools=[])
    run_specs(_SlowCaller(), specs, {}, skipped, 1, tool_timeout_s=0.05, search_timeout_s=0.05, top_k=3)
    assert skipped.skipped == ["replay_counterfactual"] and not skipped.records
    kept = PlanContext(step=LIFE_STEP, allowed_tools=[])
    run_specs(_SlowCaller(), specs, {}, kept, 1, tool_timeout_s=0.05, search_timeout_s=0.05, top_k=3,
              budgets={"replay_counterfactual": 2.0})
    assert [r.tool for r in kept.records] == ["replay_counterfactual"] and kept.records[0].ref == 1
    assert life_prepare.counterfactual_timeout() == 10.0
