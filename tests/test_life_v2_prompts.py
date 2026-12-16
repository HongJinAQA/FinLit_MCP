"""規則版本 2 的第 6 步教練與年終評等提示詞（docs/spec/architecture_client.md 第 6.6、6.7 節；不連網）。"""

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_practice
from shared import db
from shared.config import PROJECT_ROOT, LifeSettings, LifeV2Settings, load_config
from shared.life import daily_service as daily
from shared.life import rules
from shared.life import service as life
from shared.life.models import MeetingInput
from shared.plan import capability, flow
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import context, life_prepare, plan_answer
from system2.agents import life_reviewer
from tests.fakes import FakeLLM
from tests.life_v2_helpers import finish_year, service_step
from tests.plan_helpers import REASON, finish_data, ready_for_life, self_xiaochen, two_scenarios
from tests.s2_helpers import caller, setup_s2, teardown_s2

SPEC = PROJECT_ROOT / "docs/spec/architecture_client.md"
V2, V3, V4 = "system2/prompts/life_coach_v2.md", "system2/prompts/life_coach_v3.md", "system2/prompts/life_coach_v4.md"
AMOUNT = re.compile(r"\d[\d,]*\s*元")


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


def _finished(pid: str, index: int = -2) -> str:
    """過完一年。"""
    daily.start_daily(pid, "0050")
    finish_year(pid, index)
    return pid


@pytest.mark.parametrize(("section", "name"), [("### 6.6", "life_coach_v3"), ("### 6.7", "life_review_v3"),
                                              ("### 17.6", "life_review_self_v1")])
def test_prompt_files_match_the_spec(section: str, name: str) -> None:
    """提示詞檔和規格第 6、17 節的原文完全相同（規格檔只在本機，沒有時略過）。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    text = SPEC.read_text(encoding="utf-8")
    body = text[text.index(section):].split("```text\n", 1)[1].split("```", 1)[0]
    assert (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8") == body


def test_life_coach_v4_matches_section_17() -> None:
    """life_coach_v4 和規格第 17.3 節的原文完全相同（K10；規格檔只在本機，沒有時略過）；v3 保留。"""
    if not SPEC.exists():
        pytest.skip("本機沒有規格檔")
    # 第 17.3 節標題和原文之間有一行「和 v3 的差別」，所以容許中間有說明行（第 18 節的樣式沒有這一行）
    found = re.search(r"^### 17\.\d+ system2/prompts/life_coach_v4\.md\n(?:[^\n]*\n)*?```text\n(.*?)^```$",
                      SPEC.read_text(encoding="utf-8"), re.S | re.M)
    assert found is not None and (PROJECT_ROOT / V4).read_text(encoding="utf-8") == found.group(1)
    assert (PROJECT_ROOT / V3).exists()


def test_config_points_to_version_four() -> None:
    """設定檔與預設值一致：客戶用 life_coach_v4（K10，第 12.7 節）、版本 2 年終用 life_review_v3，其他維持 v2。"""
    from system2.coordinator import TurnSettings

    cfg = load_config().life
    assert cfg.coach_prompt_file == V2 and cfg.client_coach_prompt_file == V4 == LifeSettings().client_coach_prompt_file
    assert TurnSettings().life_client_prompt_file == V4 == TurnSettings.from_config().life_client_prompt_file
    assert cfg.review_prompt_file.endswith("life_review_v2.md")
    assert cfg.v2.review_prompt_file == LifeV2Settings().review_prompt_file == "system2/prompts/life_review_v3.md"
    assert (cfg.v2.review_self_prompt_file == LifeV2Settings().review_self_prompt_file
            == "system2/prompts/life_review_self_v1.md")
    assert (PROJECT_ROOT / cfg.v2.review_self_prompt_file).exists() and (PROJECT_ROOT / cfg.v2.review_prompt_file).exists()


def _system_prompt(pid: str) -> str:
    """第 6 步聊天時送給 LLM 的系統提示詞。"""
    llm = FakeLLM(["你最在意哪一點？"])
    plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "接下來要注意什麼", [], caller=caller(), llm=llm)
    return llm.calls[0]["messages"][0]["content"]


def test_step_six_prompt_and_recorded_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """客戶（還沒開始、版本 2）用 v4；self 用專屬 v1，舊存檔用 v2；turns 記實際使用的提示詞。"""
    old, new = ((PROJECT_ROOT / f).read_text(encoding="utf-8") for f in (V2, V4))
    client, own = ready_for_life(), _self_ready()
    assert _system_prompt(client).startswith(new[:200]) and life_prepare.prompt_version(client) == "life-coach-v4"
    daily.start_daily(client, "0050")
    daily.start_daily(own, "0050")
    assert _system_prompt(client).startswith(new[:200]) and _system_prompt(own).startswith((PROJECT_ROOT / load_config().life.self_coach_prompt_file).read_text(encoding="utf-8")[:200])
    assert {t.prompt_version for t in db.list_plan_turns(client)} == {"life-coach-v4"}
    assert {t.prompt_version for t in db.list_plan_turns(own)} == {"life-coach-self-v1"}
    monkeypatch.setattr(daily, "ENGINE_VERSION", 1)
    legacy = ready_for_life()
    daily.start_daily(legacy, "0050")
    assert _system_prompt(legacy).startswith(old[:200]) and life_prepare.prompt_version(legacy) == "life-coach-v2"


def _sheet_tokens(llm: FakeLLM) -> int:
    """答案卷的大小（和 Coordinator 的預算同一種算法）。"""
    return context.estimate_tokens(llm.calls[0]["messages"][1]["content"])


def test_year_end_tools_and_coach_fit_the_budget() -> None:
    """年終盤點與平行人生：四個面向、沒有 R 時不含金額、沒有盲測詞；教練的答案卷（含 R）不超過預算。"""
    pid = _finished(ready_for_life("plan_amei", "budget-amei"))
    terms, _ = life.load_market().blind_terms()
    review = life.year_end(pid)
    assert review.total_points == pytest.approx(sum(i.value for i in review.indicators), abs=0.01)

    data = finlit_practice.get_life_review(cap=_cap(pid, ["D"])).data
    assert [i["key"] for i in data["indicators"]] == ["client", "risk", "revision", "reason"]
    assert data["total_points"] == review.total_points and "client" not in data and not AMOUNT.search(str(data))
    assert "（金額見畫面）" in str(data) and "2,000 元" in str(finlit_practice.get_life_review(cap=_cap(pid, ["D", "R"])).data)
    seen = finlit_practice.get_life_review(cap=_cap(pid, ["D"]), view="reviewer").data
    assert seen["client"] == "阿美" and "≥ 20 分為綠燈" in seen["thresholds"]["lights"] and not AMOUNT.search(str(seen))

    item = daily.choice_days(pid)[1]
    option = daily.other_options(pid, item["day"])[0]["id"]
    cf = daily.counterfactual(pid, item["day"], option)
    assert cf.exact and cf.original.indicators == review.indicators and cf.original.total_points == review.total_points
    assert set(cf.diff["points"]) == {"client", "risk", "revision", "reason", "total"} and cf.diff["points"]["reason"] == 0
    assert cf.diff["points"]["total"] == round(cf.alternative.total_points - cf.original.total_points, 1)
    view = finlit_practice.replay_counterfactual(day=item["day"], option_id=option, cap=_cap(pid, ["D"])).data
    names = [r["item"] for r in view["compare"]]
    assert names[:2] == ["預備金月數", "平均儲蓄率"] and names[-1] == "合計分數" and "風險控管的分數" in names
    assert sum(n.startswith("符合要求「") for n in names) == 2 and view["diff"]["points"] == cf.diff["points"]
    assert not AMOUNT.search(str(view)) and not [t for t in terms if t in str(view) + str(data) + str(seen)]

    limit = load_config().context.budget_answer_sheet
    for raw in (False, True):
        plan_service.set_consent(pid, plan_service.CONSENT_RAW, raw)
        for trigger, extra in (("chat", {}), ("counterfactual", {"counterfactual": {"day": item["day"], "option_id": option}})):
            llm = FakeLLM(["你最想先檢討哪一個決定？"])
            reply = plan_answer.plan_reply(pid, "s1", LIFE_STEP, trigger, "我這一年的預備金怎麼樣？", [], caller=caller(),
                                           llm=llm, **extra)
            assert llm.calls and not reply.fallback, reply.text
            assert _sheet_tokens(llm) < limit * 0.95, (trigger, raw, _sheet_tokens(llm))
            zone = llm.calls[0]["messages"][1]["content"]
            assert ("get_life_review" if trigger == "chat" else "replay_counterfactual") in zone


# ---------------------------------------------------------------- 年終評等


def _good(inp: dict) -> dict:
    """依輸入寫出會通過檢查的評等。"""
    ok = [i["key"] for i in inp["indicators"] if i["light"] != "red"] or ["fraud_avoided"]
    item = {"basis": ok[0], "text": "季度會議的理由有提到客戶的要求。"}
    return {"grade": inp["reference_grade"], "reason": "這一年要注意" + "、".join(life_reviewer.must_mention(inp)) + "。",
            "strengths": [item] * 3, "suggestions": [{"basis": "revision", "text": "第 2 次會議有落差時維持原計畫。"}] * 3,
            "next_round": "下一輪可以在會議前先對照客戶的要求。"}


def test_year_end_review_uses_self_prompt_for_self_without_client() -> None:
    """self 模式的版本 2：用 life_review_self_v1、沒有 <client>（K12 起不再加「本人」）；年度進行中的總結也能算。"""
    pid = _self_ready()
    daily.start_daily(pid, "0050")
    assert daily.summary(pid).indicators == [] and daily.summary(pid).total_points is None
    while not life.history(pid):
        service_step(pid, -2)
    mid = daily.summary(pid)
    assert mid.reference_grade and mid.max_points == 100 and len(mid.indicators) == 4
    finish_year(pid, -2)
    review = life.year_end(pid)
    parts = {i["key"]: i for i in review.indicators[0].detail["items"]}
    assert "requirements" not in parts and parts["values"]["points"] is None and parts["goal"]["max"] == 25
    inp = finlit_practice.get_life_review(cap=_cap(pid, ["D"]), view="reviewer").data
    llm = FakeLLM([json.dumps(_good(inp), ensure_ascii=False)])
    result = plan_answer.life_review(pid, llm=llm, caller=caller())
    assert result["source"] == "llm" and result["grade"] == review.reference_grade, result["failed_checks"]
    system, user = (m["content"] for m in llm.calls[0]["messages"][:2])
    assert system == (PROJECT_ROOT / "system2/prompts/life_review_self_v1.md").read_text(encoding="utf-8")
    assert "<client>" not in user and "本人" not in user and "我的目標與在意的事" in user and not AMOUNT.search(user)
    assert "client" not in inp


def _scored_input(points: dict[str, float]) -> dict:
    """四個面向的評審輸入。"""
    rows = {"client": ("客戶目標與要求", "目標進度"), "risk": ("風險控管", "緊急預備金"), "revision": ("計畫修正", "第 2 次會議的決定"),
            "reason": ("理由品質", "規劃書的理由")}
    items = [{"key": k, "label": rows[k][0], "value": v, "light": "green" if v >= 20 else "yellow" if v >= 12.5 else "red",
              "detail": {"items": [{"label": rows[k][1], "points": v, "max": 25, "note": "有落差，維持"},
                                   {"label": "不適用", "points": None, "max": None, "note": "沒有資料"}]}}
             for k, v in points.items()]
    return {"indicators": items, "behaviors": [{"id": "revolving", "label": "現金不足，動用信用卡循環", "month": 6}],
            "reference_grade": "C", "allowed_grades": ["B", "C", "D"], "total_points": sum(points.values()),
            "max_points": 100, "client": "阿美"}


@pytest.mark.parametrize("points", [{"client": 24, "risk": 10, "revision": 15, "reason": 9.5},
                                    {"client": 25, "risk": 25, "revision": 25, "reason": 25},
                                    {"client": 5, "risk": 6, "revision": 21, "reason": 13}])
def test_scored_template_passes_its_own_checks(points: dict) -> None:
    """版本 2 的範本：提到紅燈面向、依據存在、數字來自輸入、不談花費多寡與投資賺賠。"""
    inp = _scored_input(points)
    result = life_reviewer.template(inp)
    assert life_reviewer.check(result, inp, ["2022"]) == []
    assert result.source == "template" and "每個月都面對卡片做出選擇" not in str(result)


@pytest.mark.parametrize("text", ["這一年花得很少，值得肯定。", "投資賺了不少。", "省下很多錢。", "獲利表現不錯。"])
def test_scored_review_rejects_praise_for_low_spending_or_profit(text: str) -> None:
    """版本 2 的評語不得因為花費多寡或投資賺賠稱讚；版本 1 的檢查不變。"""
    inp = _scored_input({"client": 24, "risk": 10, "revision": 15, "reason": 9.5})
    good = life_reviewer.template(inp)
    bad = good.model_copy(update={"next_round": text})
    assert "不要因為花費多寡或投資賺賠稱讚或批評" in life_reviewer.check(bad, inp, [])


def test_thresholds_follow_the_run_version() -> None:
    """門檻說明依規則版本：版本 2 為配分，版本 1 為五項燈號。"""
    from shared.life import review

    new = review.thresholds(rules.load_rules("rules/life_rules_2026_2.yaml"))
    old = review.thresholds(rules.load_rules("rules/life_rules_2026.yaml"))
    assert "A ≥ 85" in new["grades"] and "liquidity" not in new and "liquidity" in old and "client" not in old
