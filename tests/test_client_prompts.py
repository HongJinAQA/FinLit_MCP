"""客戶模式的提示詞（docs/spec/architecture_client.md 第 6、17 節）：檔案與規格原文一致、依模式選用、輸出檢查接受新的寫法。

規格檔只在本機（不在 Git），沒有時略過比對。腳本化 FakeLLM、暫存資料庫；不連網。
"""

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import PROJECT_ROOT, load_config
from shared.plan import calc, capability, flow, report, service
from system2 import plan_answer
from system2.agents import plan_grader, report_writer
from tests.fakes import FakeLLM
from tests.plan_helpers import REASON, rules, two_scenarios, xiaochen_at
from tests.s2_helpers import caller, setup_s2, teardown_s2

SPEC = PROJECT_ROOT / "docs/spec/architecture_client.md"
PLAN_FILES = ["plan_coach_v3", "plan_report_v2", "plan_alt_v4", "plan_tradeoff_v2", "plan_grader_v4"]
SELF_FILES = ["plan_coach_v2", "plan_report_v1", "plan_alt_self_v1", "plan_tradeoff_v1", "plan_grader_v3"]
LIFE_FILES = ["life_coach_v3", "life_review_v3"]          # 另一個里程碑建立，檔案存在時才比對
SPEC6_FILES = ["plan_coach_v3", "plan_report_v2", "plan_alt_v3", "plan_tradeoff_v2", "plan_grader_v4"]   # 第 6 節（v3 保留）
SPEC17_FILES = ["plan_alt_v4", "plan_alt_self_v1"]       # 第 17 節（K9 建立，D-213）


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


def _prompt(name: str) -> str:
    """提示詞檔的內容。"""
    return (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", SPEC6_FILES + LIFE_FILES)
def test_prompt_files_match_the_spec(name: str) -> None:
    """提示詞檔和第 6 節的原文逐字相同（CLAUDE.md 開發規則第 12 條）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    if name in LIFE_FILES and not (PROJECT_ROOT / f"system2/prompts/{name}.md").exists():
        pytest.skip("提示詞檔還沒有建立")
    found = re.search(rf"^### 6\.\d+ system2/prompts/{name}\.md\n```text\n(.*?)^```$", SPEC.read_text(encoding="utf-8"),
                      re.S | re.M)
    assert found is not None and _prompt(name) == found.group(1)


@pytest.mark.parametrize("name", SPEC17_FILES)
def test_new_prompt_files_match_section_17(name: str) -> None:
    """K9 的方案設計員提示詞和第 17.1、17.2 節原文逐字相同（第 18 節的比對樣式）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    found = re.search(rf"^### 17\.\d+ system2/prompts/{name}\.md\n```text\n(.*?)^```$", SPEC.read_text(encoding="utf-8"),
                      re.S | re.M)
    assert found is not None and _prompt(name) == found.group(1)


def test_alt_prompts_call_it_a_contrast() -> None:
    """不需要規格檔：兩份新提示詞都說明對照方案不是推薦、不是候選；舊檔 v2、v3 保留。"""
    for name in SPEC17_FILES:
        text = _prompt(name)
        assert "對照方案" in text and "不是推薦" in text and "候選方案" in text and text.endswith("/no_think\n")
    assert all((PROJECT_ROOT / f"system2/prompts/plan_alt_v{n}.md").exists() for n in (1, 2, 3))


def test_config_points_to_existing_prompt_files() -> None:
    """config 的 client_prompts 五個檔案都存在，版本和自己的數字不同；self 的方案設計員用 plan_alt_self_v1。"""
    plan = load_config().plan
    assert plan.alt_prompt_file == "system2/prompts/plan_alt_self_v1.md"
    files = plan.client_prompts.model_dump()
    assert files.pop("version") == "plan-v4" != plan.prompt_version
    assert sorted(Path(f).stem for f in files.values()) == sorted(PLAN_FILES)
    assert all((PROJECT_ROOT / f).exists() for f in files.values())


def _system(llm: FakeLLM) -> str:
    """送給 LLM 的系統提示詞。"""
    return llm.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize(("own", "names", "version"), [
    (False, PLAN_FILES, "plan-v4"),
    (True, SELF_FILES, "plan-v2"),
])
def test_prompts_follow_the_profile_mode(own: bool, names: list[str], version: str) -> None:
    """五個 Agent 在呼叫當下依模式選提示詞；turns 記下實際使用的版本，模擬財務人生沿用原本的版本。

    客戶模式的第 3 步用固定報告、不呼叫 LLM（決策 D-169）；plan_report_v2 只給 scripts/build_client_reports.py 使用。
    """
    pid = xiaochen_at(4, own=own)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    coach, rep, alt, tradeoff, grader = (_prompt(n) for n in names)
    llms = [FakeLLM(["不是 JSON"] * 2) for _ in range(4)]
    plan_answer.plan_report(pid, rerun=True, llm=llms[0], caller=caller())
    plan_answer.plan_alt_scenario(pid, llm=llms[1], caller=caller())
    plan_answer.plan_tradeoff_draft(pid, llm=llms[2], caller=caller())
    plan_answer.plan_grade_reason(pid, REASON, llm=llms[3], caller=caller())
    if own:
        assert _system(llms[0]) == rep
    else:
        assert llms[0].calls == [] and rep == _prompt("plan_report_v2")
    assert [_system(llm) for llm in llms[1:]] == [alt, tradeoff, grader]
    talk = FakeLLM(["你想先看哪一個數字？"])
    plan_answer.plan_reply(pid, "s", 5, "step_opening", "", [], caller=caller(), llm=talk)
    assert _system(talk) == coach and db.list_plan_turns(pid)[0].prompt_version == version
    assert plan_answer._prompt_version(pid, flow.LIFE_STEP) == "plan-v2"


def test_report_check_accepts_client_wording() -> None:
    """報告的檢查接受 plan_report_v2 的寫法：稱規劃師為「你」、資料的主人為「客戶」；<worries> 是他判斷的最大風險。"""
    profile = service.require_profile(xiaochen_at(3))
    inp = report.report_input(profile, rules(), raw=False)
    assert inp["worries"] == calc.REPORT_LABELS["high_interest_debt"]
    by_key = {m["key"]: m.get("display", "") for m in inp["metrics"]}
    items = [{"key": k, "text": f"客戶的{calc.REPORT_LABELS[k]}是 {v}，可以和你的判斷對照。" if v
              else f"客戶的{calc.REPORT_LABELS[k]}亮紅燈。"} for k, v in by_key.items()]
    text = json.dumps({
        "overview": "客戶的結餘率是 22.2%，落在綠燈；預備金可撐 1.8 個月，低於一般常見的 3 到 6 個月。", "items": items,
        "ranking_note": "你判斷的最大風險是高利負債；目前客戶有一筆年利率較高的負債。",
        "closing": "這些重點和你自己的判斷有沒有落差？"}, ensure_ascii=False)
    result, problems, _ = report_writer.write(inp, FakeLLM([text]), _prompt("plan_report_v2"))
    assert result is not None and result["source"] == "llm", problems
    for bad in ("你應該先把預備金存到 3 個月。", "建議客戶先還清卡債，再考慮投資。"):
        draft = report_writer.AIReport.model_validate(json.loads(text) | {"closing": bad})
        assert report_writer.check(draft, inp), bad
    content = report_writer.messages("", inp)[1]["content"]
    assert all(f"<{tag}>" in content for tag in ("metrics", "goals", "ranking", "worries"))


def test_tradeoff_check_accepts_third_person() -> None:
    """取捨對照員 v2 以「這個方案」為主詞、描述客戶承擔的風險，檢查會通過；沒有 AI 時的範本也不用第一人稱。"""
    pid = xiaochen_at(6)
    inp = flow.tradeoff_input(pid)
    shock = next(c for c in inp["comparisons"] if "chosen" in c)
    text = f"這個方案讓客戶較晚達成目標；萬一遇到突發支出，客戶的預備金約剩 {shock['chosen']:.1f} 個月。"
    draft = plan_answer.plan_tradeoff_draft(pid, llm=FakeLLM([json.dumps({"tradeoff": text}, ensure_ascii=False)]),
                                            caller=caller())
    assert draft["by"] == "llm" and draft["failed"] == [] and draft["text"] == text
    for required in (False, True):
        template = flow.template_tradeoff({**inp, "risk_note_required": required}, client=True)
        assert "我" not in template and "客戶" in template and flow.check_tradeoff(template, inp) == []


def test_grader_wrapper_matches_the_prompt() -> None:
    """評分員 v4 說的四個欄位（目標、選擇的方案、為什麼選這個方案、接受的取捨）與標籤都在訊息裡。"""
    pid = xiaochen_at(6)
    llm = FakeLLM([json.dumps({"goal": 2, "numbers": 2, "tradeoff": 1, "feedback": "可以再說明客戶遇到突發支出時怎麼辦。"})])
    grade = plan_answer.plan_grade_reason(pid, REASON, llm=llm, caller=caller())
    assert grade["by"] == "llm" and grade["feedback"].startswith("可以再說明客戶")
    content = llm.calls[0]["messages"][1]["content"]
    for part in ("<plan_summary>", "<reason>", "<number_check>true", "目標：", "選擇的方案：方案 1", "為什麼選這個方案：", "接受的取捨："):
        assert part in content
    assert '"requirements"' in content and "1,000" not in content.split("<reason>")[0]
    assert plan_grader.PROMPT_FILE.endswith("plan_grader_v3.md")        # 讀不到設定時的預設檔不變


@pytest.mark.parametrize("answer", [
    "這個方案符合客戶「戶頭至少要留」的要求，但不符合每月投入的要求 [2]。你打算怎麼和小陳說明這個落差？",
    "我已經把投資改成每月 2,600 元提出變更，要在畫面上按「確認」才會生效。你會從哪一個用途減少？",
    "小陳的預備金可撐 1.8 個月 [1]。對照他想開始投資的要求，你會怎麼安排兩者的先後？",
])
def test_audit_accepts_supervisor_wording(answer: str) -> None:
    """督導的寫法（符合／不符合、請規劃師確認變更、用提問引導）通過查核（含 A6、A10），不會改用範本。"""
    pid = xiaochen_at(5)
    reply = plan_answer.plan_reply(pid, "s", 5, "chat", "我想把投資改成 2,600 元", [], caller=caller(),
                                   llm=FakeLLM([answer] * 4))
    assert not reply.fallback and reply.error is None, reply.text
    assert "小陳" in reply.text or "客戶" in reply.text or "確認" in reply.text
