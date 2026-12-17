"""季度會議摘要員與季度自我檢視（docs/spec/architecture_client.md 第 13 節；假的 LLM、暫存資料庫，不連網）。"""

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from servers.plan_common import HELPER_PURPOSES, HIDDEN_AMOUNT
from shared import db
from shared.config import PROJECT_ROOT, LifeSettings, load_config
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.models import MeetingInput
from shared.plan import capability, flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import helper_prepare, plan_answer
from system2.agents import meeting_brief as agent
from system2.agents.meeting_brief import MeetingBrief
from tests.fakes import FakeLLM
from tests.life_v2_helpers import service_step
from tests.plan_helpers import REASON, finish_data, ready_for_life, self_xiaochen, two_scenarios
from tests.s2_helpers import caller, setup_s2, teardown_s2

AMOUNT = re.compile(r"\d[\d,]*\s*元|(?<![\d.])[1-9]\d{3,}(?![\d.])|\d,\d{3}")
SPEC = PROJECT_ROOT / "docs/spec/architecture_client.md"
CLIENT_PROMPT, SELF_PROMPT = "system2/prompts/meeting_brief_v1.md", "system2/prompts/meeting_brief_self_v1.md"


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


# ---------------------------------------------------------------- 提示詞與設定


@pytest.mark.parametrize("name", ["meeting_brief_v1", "meeting_brief_self_v1", "life_coach_self_v1"])
def test_prompt_files_match_the_spec(name: str) -> None:
    """提示詞檔和規格第 17 節的原文完全相同（規格檔只在本機，沒有時略過；第 18 節的比對樣式）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    spec = SPEC.read_text(encoding="utf-8")
    found = re.search(rf"^### 17\.\d+ system2/prompts/{name}\.md\n```text\n(.*?)^```$", spec, re.S | re.M)
    assert found is not None
    assert (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8") == found.group(1)


def test_config_points_to_meeting_brief_prompts() -> None:
    """config.yaml 與 LifeSettings 的預設值一致：客戶用 meeting_brief_v1、self 用 meeting_brief_self_v1。"""
    cfg, default = load_config().life, LifeSettings()
    assert cfg.meeting_brief_prompt_file == default.meeting_brief_prompt_file == CLIENT_PROMPT
    assert cfg.meeting_brief_self_prompt_file == default.meeting_brief_self_prompt_file == SELF_PROMPT
    assert all((PROJECT_ROOT / f).exists() for f in (CLIENT_PROMPT, SELF_PROMPT))


# ---------------------------------------------------------------- 保存（第 13.6 節）


def test_brief_storage_never_overwrites_and_is_deleted_with_life_data() -> None:
    """同一季只存第一份；delete_life_data（重新開始模擬）與 delete_plan_data 一併刪除。"""
    from shared import db

    db.save_meeting_brief("p1", 1, {"quarter": 1, "summary": "第一份"})
    db.save_meeting_brief("p1", 1, {"quarter": 1, "summary": "第二份"})
    db.save_meeting_brief("p1", 2, {"quarter": 2, "summary": "第二季"})
    db.save_meeting_brief("p2", 1, {"quarter": 1, "summary": "別人的"})
    assert db.get_meeting_brief("p1", 1)["summary"] == "第一份" and db.get_meeting_brief("p1", 3) is None
    assert [b["summary"] for b in db.list_meeting_briefs("p1")] == ["第一份", "第二季"]
    db.delete_life_data("p1")
    assert db.list_meeting_briefs("p1") == [] and db.get_meeting_brief("p2", 1) is not None
    db.delete_plan_data("p2")
    assert db.get_meeting_brief("p2", 1) is None


# ---------------------------------------------------------------- 共用


def _cap(pid: str, levels: list[str]) -> str:
    """模擬財務人生那一步的憑證。"""
    return capability.issue(pid, levels, LIFE_STEP, 60)


def _self_ready() -> str:
    """「用自己的數字」走完第 1–5 步。"""
    pid = self_xiaochen()
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    return pid


def _started(persona: str = "plan_amei", raw: bool = False) -> str:
    """開始新的模擬（固定的一年）；預設拿掉 R。persona 為 "self" 時用自己的數字。"""
    pid = _self_ready() if persona == "self" else ready_for_life(persona, f"brief-{persona}")
    plan_service.set_consent(pid, plan_service.CONSENT_RAW, raw)
    daily.start_daily(pid, "0050")
    return pid


def _to_meeting(pid: str, quarter: int = 1, meeting: MeetingInput | None = None) -> daily.TodayView:
    """走到第 quarter 次會議（同一天的選擇題先完成）。"""
    while True:
        view = daily.today(pid)
        if view.state.meeting == quarter and view.state.pending is None:
            return view
        assert service_step(pid, -2, meeting)


# ---------------------------------------------------------------- get_quarter_review 的 brief view（第 13.1 節）


def test_brief_view_adds_client_and_previous_flags_without_amounts() -> None:
    """brief：客戶模式加 client；previous 每項有落差文字與 prepaid、不含理由；沒有 R 時不含金額；
    存取紀錄的 caller 為 meeting_brief、用途為會議摘要員。"""
    pid = _started("plan_amei")
    _to_meeting(pid, 2, MeetingInput(decision="keep", reason="祕密理由 12,345 元"))
    plain = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"])).data
    data = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), caller="meeting_brief", view="brief").data
    assert "client" not in plain and plain["previous"] == [{"quarter": 1, "decision": "keep", "prepaid": False}]
    assert data["client"] == "阿美" and data["quarter"] == 2
    record = daily.today(pid).state.meetings[0]
    assert data["previous"] == [{"quarter": 1, "decision": "keep", "prepaid": False,
                                 "flags": [daily.meetings.FLAG_LABELS[f] for f in record.flags]}]
    expected = plain.copy()
    for key in ("emergency_months_start", "emergency_months_now"):
        expected[key] = round(plain[key], 1) if plain[key] is not None else None
    assert {k: v for k, v in data.items() if k not in ("client", "previous")} == \
        {k: v for k, v in expected.items() if k != "previous"}
    assert "祕密理由" not in str(data) and not AMOUNT.search(str(data)) and "cash" not in data
    row = db.list_plan_access(pid)[0]
    assert (row["tool"], row["caller"], row["level"], row["purpose"]) == \
        ("get_quarter_review", "meeting_brief", "D", HELPER_PURPOSES["meeting_brief"])


def test_brief_view_in_self_mode_has_no_client() -> None:
    """self 模式的 brief 沒有 client 欄位，也沒有「客戶」字樣。"""
    pid = _started("self")
    _to_meeting(pid, 1)
    data = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), caller="meeting_brief", view="brief").data
    assert "client" not in data and data["previous"] == [] and "客戶" not in str(data)


# ---------------------------------------------------------------- 程式檢查與範本（第 13.4、13.5 節）

INP = {"quarter": 2, "month": 6, "status": "pending", "emergency_months_start": 1.8, "emergency_months_now": 1.4,
       "emergency_target_months": 3.0, "savings_rate_avg": 0.18, "high_interest": "none",
       "requirements": [], "goals": [{"name": "出國旅遊", "progress": 0.2, "expected": 0.5}],
       "flags": [{"key": "emergency_down", "label": "預備金月數減少"}, {"key": "goal_behind", "label": "目標儲蓄落後進度"}],
       "allocation_share": {"emergency": 0.5, "goal": 0.5}, "auto_events": {"count": 9, "top": ["手搖飲"]},
       "previous": [{"quarter": 1, "decision": "keep", "flags": [], "prepaid": False}], "client": "阿美"}
MASKED = {"goal": "出國旅遊，12 個月內存到 （金額見畫面）", "scenario_why": "預備金只能撐 1.8 個月",
          "tradeoff": "出國要延後，萬一有突發支出預備金還是不太夠"}
GOOD = MeetingBrief(summary="這一季預備金從 1.8 個月降到 1.4 個月，目標儲蓄的進度 20%，落後應有的 50%。"
                            "你在規劃建議書寫接受出國延後，這一季的數字和當初的想法一致。",
                    questions=["這一季預備金比上次少，和你當初接受的取捨一樣嗎？"])


def test_check_passes_a_brief_that_follows_the_rules() -> None:
    """數字都在資料或理由中、提到每個落差、對照規劃建議書：通過。"""
    assert agent.check(GOOD, INP, MASKED, ["2330"], client=True) == []


@pytest.mark.parametrize(("change", "expected"), [
    ({"summary": GOOD.summary.replace("1.4 個月", "1.1 個月")}, "數字 1.1 個月 不在資料中"),
    ({"summary": "這一季預備金月數減少。你在規劃建議書寫接受出國延後。"}, "summary 要提到落差：目標儲蓄落後進度"),
    ({"summary": GOOD.summary + "應該調整分配。"}, "不要替使用者決定維持或調整：應該調整"),
    ({"summary": GOOD.summary + "台積電的走勢先不看。"}, "不得出現真實代號、名稱或年份：台積電"),
    ({"summary": GOOD.summary + "股市之後會漲。"}, "不要預測行情：會漲"),
    ({"summary": GOOD.summary.replace("規劃建議書", "計畫")}, "summary 要用「你在規劃建議書寫…」對照理由"),
    ({"questions": ["第一個？", "第二個？", "第三個？"]}, "questions 要 1 到 2 個"),
    ({"questions": ["這一季的數字和你當初想的一樣"]}, "每個問題要以「？」結尾"),
    ({"summary": GOOD.summary + "戶頭還有 52,345 元。"}, "數字 52,345 元 不在資料中"),
])
def test_check_rejects_each_rule(change: dict, expected: str) -> None:
    """數字不在資料中、漏掉落差、替人決定、盲測詞、行情預測、沒有對照規劃書、問題超過 2 個或不是問句：各自不通過。"""
    brief = MeetingBrief.model_construct(**(GOOD.model_dump() | change))
    problems = agent.check(brief, INP, MASKED, ["台積電", "2330"], client=True)
    assert any(p.startswith(expected) for p in problems), problems


def test_check_rejects_amounts_without_r_even_when_in_data() -> None:
    """沒有 R（工具結果沒有 cash）時不得寫出金額；有 R 時金額在資料中就可以。"""
    raw = INP | {"cash": 52345}
    brief = GOOD.model_copy(update={"summary": GOOD.summary + "現金還有 52,345 元。"})
    assert agent.check(brief, raw, MASKED, [], client=True) == []
    assert any(p.startswith("不得寫出金額") or p.startswith("數字")
               for p in agent.check(brief, INP | {"auto_events": {"count": 52345, "top": []}}, MASKED, [], client=True))


def test_self_check_wants_plan_doc_not_client_words() -> None:
    """self 模式要提到「規劃書」；沒有理由時不檢查這一點。"""
    own = GOOD.model_copy(update={"summary": GOOD.summary.replace("規劃建議書", "規劃書")})
    assert agent.check(own, INP, MASKED, [], client=False) == []
    assert agent.check(GOOD.model_copy(update={"summary": "預備金與目標進度都有落差。"}), INP, {}, [], client=True) == []


def test_template_states_data_and_asks_one_question() -> None:
    """範本：預備金、儲蓄率、落差與取捨前 40 字；有落差時以第一個落差提問；通過自己的程式檢查。self 不出現客戶與督導。"""
    client = agent.template(INP, MASKED, client=True)
    assert client.summary.startswith("這一季預備金 1.8 → 1.4 個月（目標 3 個月），平均儲蓄率 18%。")
    assert "這一季的落差：預備金月數減少、目標儲蓄落後進度。" in client.summary
    assert "你在規劃建議書寫的取捨是：「出國要延後" in client.summary
    assert client.questions == ["預備金月數減少，和你當初接受的取捨一樣嗎？"] and client.source == "template"
    assert agent.check(client, INP, MASKED, [], client=True) == []
    own = agent.template(INP | {"flags": [], "savings_rate_avg": None}, MASKED, client=False)
    assert "這一季沒有落差。" in own.summary and "平均儲蓄率 —" in own.summary and "你在規劃書寫的取捨" in own.summary
    assert own.questions == ["這一季的數字和你當初的想法一致嗎？"]
    assert "客戶" not in own.summary + "".join(own.questions) and "督導" not in own.summary + "".join(own.questions)
    assert "取捨" not in agent.template(INP, {}, client=True).summary


def test_retry_once_then_template() -> None:
    """第 1 次不通過、第 2 次通過時採用第 2 次（第 2 次收到不通過的原因）；兩次都不通過時用範本並記下原因。"""
    bad = json.dumps({"summary": "應該調整。", "questions": ["要調整嗎？"]}, ensure_ascii=False)
    good = json.dumps({"summary": GOOD.summary, "questions": GOOD.questions}, ensure_ascii=False)
    llm = FakeLLM([bad, good])
    result, usage = agent.brief(INP, MASKED, llm, [], "系統", client=True)
    assert result.source == "llm" and result.attempts == 2 and llm.count == 2 and usage.calls == 2
    assert "應該調整" in llm.calls[1]["messages"][-1]["content"]
    result, _ = agent.brief(INP, MASKED, FakeLLM(["不是 JSON"]), [], "系統", client=True)
    assert result.source == "template" and result.attempts == 2 and result.failed_checks[0].startswith("輸出不是")
    sent = FakeLLM([good])
    agent.brief(INP, MASKED, sent, [], "系統", client=True)
    user = sent.calls[0]["messages"][1]["content"]
    assert "<quarter_review>" in user and "<plan_reason>" in user and "<must_mention>\n預備金月數減少、目標儲蓄落後進度" in user


# ---------------------------------------------------------------- Coordinator 流程（第 13.2 節）


class _Spy:
    """包住 InProcessCaller，記下每次呼叫（參數、綁定參數與結果）。"""

    def __init__(self) -> None:
        """記下內層的 Caller。"""
        self.inner = caller()
        self.seen: list[tuple[str, dict, dict, object]] = []

    def call(self, tool: str, args: dict, bound: dict):  # noqa: ANN201 — ToolResult
        """呼叫並記錄。"""
        result = self.inner.call(tool, args, bound)
        self.seen.append((tool, args, bound, result))
        return result

    def server_of(self, tool: str) -> str:
        """工具所屬的 Server。"""
        return self.inner.server_of(tool)


def _good_reply(pid: str, client: bool = True) -> str:
    """一定通過程式檢查的回覆：提到每個落差、對照規劃書，沒有數字。"""
    data = finlit_practice.get_quarter_review(cap=_cap(pid, ["D"]), view="brief").data
    labels = "、".join(f["label"] for f in data["flags"]) or "這一季沒有落差"
    doc = "規劃建議書" if client else "規劃書"
    return json.dumps({"summary": f"這一季的重點：{labels}。你在{doc}寫的取捨，可以和這一季的數字對照。",
                       "questions": ["這一季的數字和你當初接受的取捨一樣嗎？"]}, ensure_ascii=False)


def test_generated_once_logged_and_reason_not_sent_to_tools() -> None:
    """第一次產生：一筆 meeting_brief 的存取紀錄（get_quarter_review、D）；理由經遮蔽直接傳給 LLM、不經 MCP 工具（D-74）；
    送給 LLM 的訊息不含原始金額。第二次呼叫不呼叫 LLM，回傳同一份；重新開始模擬後清掉。"""
    pid = _started("plan_amei")
    _to_meeting(pid, 1)
    reply = _good_reply(pid)
    before = len(db.list_plan_access(pid))
    spy, llm = _Spy(), FakeLLM([reply])
    data = plan_answer.meeting_brief(pid, llm=llm, caller=spy)
    assert data is not None and data["source"] == "llm" and data["quarter"] == 1 and llm.count == 1
    assert data["prompt_version"] == "meeting-brief-v1" and data["tool_status"] == "ok" and data["created_at"]
    assert set(data["usage"]) == {"prompt_tokens", "completion_tokens"} and data["elapsed_ms"] >= 0
    rows = db.list_plan_access(pid)[: len(db.list_plan_access(pid)) - before]
    assert [(r["tool"], r["caller"], r["level"]) for r in rows] == [("get_quarter_review", "meeting_brief", "D")]
    assert [(tool, args, bound.get("view"), bound["caller"]) for tool, args, bound, _ in spy.seen] == \
        [("get_quarter_review", {}, "brief", "meeting_brief")]
    assert "出國" not in json.dumps([(a, b) for _, a, b, _ in spy.seen], ensure_ascii=False)
    user = llm.calls[0]["messages"][1]["content"]
    assert llm.calls[0]["messages"][0]["content"] == (PROJECT_ROOT / CLIENT_PROMPT).read_text(encoding="utf-8")
    assert "出國要延後" in user and HIDDEN_AMOUNT in user and "60,000" not in user and not AMOUNT.search(user)
    again = FakeLLM([reply])
    assert plan_answer.meeting_brief(pid, llm=again, caller=spy) == data and again.count == 0
    assert plan_answer.meeting_brief(pid, quarter=1, llm=again, caller=spy) == data and len(spy.seen) == 1
    life.restart(pid)
    assert db.get_meeting_brief(pid, 1) is None


def test_self_uses_self_prompt_and_self_words() -> None:
    """self 模式用 meeting_brief_self_v1；範本不含「客戶」「督導」。"""
    pid = _started("self")
    _to_meeting(pid, 1)
    llm = FakeLLM([_good_reply(pid, client=False)])
    data = plan_answer.meeting_brief(pid, llm=llm, caller=caller())
    assert data["source"] == "llm" and data["prompt_version"] == "meeting-brief-self-v1"
    assert llm.calls[0]["messages"][0]["content"] == (PROJECT_ROOT / SELF_PROMPT).read_text(encoding="utf-8")
    other = _started("self")
    _to_meeting(other, 1)
    fallback = plan_answer.meeting_brief(other, llm=FakeLLM(["不是 JSON"]), caller=caller())
    text = fallback["summary"] + "".join(fallback["questions"])
    assert fallback["source"] == "template" and "客戶" not in text and "督導" not in text and "規劃書" in text


def test_falls_back_to_stored_template_without_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """工具失敗或憑證過期（不呼叫 LLM）、斷路器打開、LLM 出錯：都用範本，範本也存，之後不再呼叫 LLM。"""
    from shared.llm_client import LLMError

    pid = _started("plan_amei")
    _to_meeting(pid, 1)
    monkeypatch.setattr(load_config().plan, "cap_ttl_s", -1)
    llm = FakeLLM([_good_reply(pid)])
    data = plan_answer.meeting_brief(pid, llm=llm, caller=caller())
    assert data["source"] == "template" and data["failed_checks"] == ["無法取得資料"] and llm.count == 0
    assert data["tool_status"] == "failed" and db.get_meeting_brief(pid, 1) == data
    assert plan_answer.meeting_brief(pid, llm=llm, caller=caller()) == data and llm.count == 0
    monkeypatch.setattr(load_config().plan, "cap_ttl_s", 60)

    opened = _started("plan_xiaochen")
    _to_meeting(opened, 1)
    breaker = plan_answer.guards().breaker
    for _ in range(breaker.threshold):
        breaker.failure()
    assert plan_answer.meeting_brief(opened, llm=llm, caller=caller())["failed_checks"] == ["斷路器打開"]
    assert llm.count == 0
    plan_answer.reset_guards()

    broken = _started("plan_xiaoya")
    _to_meeting(broken, 1)
    data = plan_answer.meeting_brief(broken, llm=FakeLLM([LLMError("HTTP 500")]), caller=caller())
    assert data["source"] == "template" and data["failed_checks"] == ["LLMError"]
    assert plan_answer.guards().breaker._failures == 1


def test_only_pending_or_stored_meetings() -> None:
    """還沒到會議、舊規則的模擬：None；已完成而沒有存摘要的會議只讀（None），不產生。"""
    pid = _started("plan_amei")
    llm = FakeLLM(["{}"])
    assert plan_answer.meeting_brief(pid, llm=llm, caller=caller()) is None
    _to_meeting(pid, 2)
    assert plan_answer.meeting_brief(pid, quarter=1, llm=llm, caller=caller()) is None and llm.count == 0
    assert plan_answer.meeting_brief("missing", llm=llm) is None


def test_replay_is_exact_with_stored_briefs() -> None:
    """摘要不是引擎的輸入：有摘要的存檔，照原輸入重跑仍完全一致。"""
    from shared.life import replay
    from shared.life.days import DayLog, DayState

    pid = _started("plan_amei")
    for quarter in (1, 2, 3):
        _to_meeting(pid, quarter)
        assert plan_answer.meeting_brief(pid, llm=FakeLLM(["不是 JSON"]), caller=caller()) is not None
    while service_step(pid, -2):
        pass
    assert [b["quarter"] for b in db.list_meeting_briefs(pid)] == [1, 2, 3]
    ctx, day0, logs, _ = daily.replay_inputs(pid)
    route = replay.replay(ctx, day0, logs)
    rows = db.list_life_days(pid)[1:]
    assert all(DayState(**row["state"]) == s and DayLog(**row["log"]) == lg
               for row, s, lg in zip(rows, route.states, route.logs, strict=True))


# ---------------------------------------------------------------- self：季度自我檢視（第 13.8 節）


def test_self_review_journal_and_coach_note() -> None:
    """self 的流水帳寫「第 n 次季度自我檢視」，第 6 步教練的步驟說明也是自我檢視；客戶模式照舊是季度會議。"""
    own, client = _started("self"), _started("plan_amei")
    for pid in (own, client):
        _to_meeting(pid, 1)
    llm = FakeLLM(["你最在意哪一點？"])
    plan_answer.plan_reply(own, "s1", LIFE_STEP, "chat", "這次要看什麼", [], caller=caller(), llm=llm)
    sent = "\n".join(m["content"] for m in llm.calls[0]["messages"])
    assert "第 1 次季度自我檢視" in sent and "季度會議" not in sent
    for pid, word in ((own, "季度自我檢視"), (client, "季度會議")):
        view = daily.today(pid)
        daily.meet(pid, view.state.day, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
        assert f"第 1 次{word}：維持原計畫" in [line.text for line in daily.today(pid).log.lines]


def test_self_coach_wiring_uses_approved_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """self 版第 6 步教練的接線（D-214）：預設使用核准的 self 版；改設定後只影響版本 2 的 self 模式。"""
    from system2 import life_prepare

    cfg = load_config().life
    assert cfg.self_coach_prompt_file == LifeSettings().self_coach_prompt_file == "system2/prompts/life_coach_self_v1.md"
    own, client = _started("self"), _started("plan_amei")
    assert life_prepare.prompt_version(own) == "life-coach-self-v1"
    monkeypatch.setattr(cfg, "self_coach_prompt_file", "system2/prompts/life_coach_v2.md")
    assert life_prepare.prompt_version(own) == "life-coach-v2"
    assert life_prepare.prompt_version(client) == "life-coach-v4"            # 客戶不受影響
    assert life_prepare.coach_prompt(client, "d", "c", "o") == "c" and life_prepare.coach_prompt(own, "d", "c", "o") == "o"
    assert life_prepare.coach_prompt(own, "d", "c") == "d"


def test_brief_view_over_stdio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """實際啟動 finlit-practice 子行程：view="brief" 的結果含 client 與 previous[*].flags，和行程內相同；
    LLM 送來的 view 無效，存取紀錄由子行程寫入。"""
    from system2.mcp_client import StdioCaller, close_caller, get_caller

    setup_s2(monkeypatch, tmp_path, {"mcp": {"transport": "stdio", "start_timeout_s": 60, "call_timeout_s": 30}})
    close_caller()
    pid = _started("plan_amei")
    _to_meeting(pid, 2)
    try:
        mcp = get_caller()
        assert isinstance(mcp, StdioCaller)
        fetched = helper_prepare.fetch(mcp, "meeting_brief", pid, LIFE_STEP)
        assert fetched is not None
        data = fetched.of("get_quarter_review")
        assert data["client"] == "阿美" and data["previous"][0]["quarter"] == 1 and "flags" in data["previous"][0]
        plain = helper_prepare.fetch(caller(), "meeting_brief", pid, LIFE_STEP)
        assert plain is not None and plain.of("get_quarter_review") == data
        forged = mcp.call("get_quarter_review", {"view": "brief"}, {"cap": _cap(pid, ["D"])})
        assert forged.status == "ok" and "client" not in forged.data
        assert db.list_plan_access(pid)[0]["caller"] == "agent"
        assert any(r["caller"] == "meeting_brief" for r in db.list_plan_access(pid))
    finally:
        close_caller()
