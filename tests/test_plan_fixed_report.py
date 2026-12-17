"""客戶模式第 3 步的固定報告與「自己的數字填成和客戶一樣」的一致性（決策 D-169）。

用 FakeLLM 與暫存資料庫，不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.plan import calc, flow, report, service
from shared.plan.models import PlanProfile
from shared.plan.personas import list_personas, load_persona
from system2 import plan_answer
from system2.agents import report_writer
from tests.fakes import FakeLLM, use_temp_config

CLIENTS = [p.id for p in list_personas() if p.client is not None]


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫；每個測試重設快取與斷路器。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    load_config.cache_clear()


def own_copy(persona_id: str) -> PlanProfile:
    """把客戶的數字照抄成一份「自己的數字」檔案（稱呼回到預設的「你」）。"""
    data = {k: v for k, v in load_persona(persona_id).profile.items() if k != "display_name"}
    return PlanProfile(profile_id=f"own_{persona_id}", mode="self", **data)


def test_every_client_has_a_fixed_report() -> None:
    """四位客戶都有固定報告：指標和目前算出的相同、七項都有說明，並通過財務分析員的程式檢查（數字都在資料中、沒有建議用語）。"""
    assert len(CLIENTS) == 4
    rules = service.rules()
    for pid in CLIENTS:
        profile = load_persona(pid).to_profile(f"t_{pid}")
        saved = json.loads(report.fixed_report_path(pid).read_text(encoding="utf-8"))
        assert saved["persona_id"] == pid and saved["rule_version"] == rules.version
        assert saved["metrics"] == report.metrics_snapshot(profile, rules), f"{pid} 的固定報告過期，請重跑 scripts/build_client_reports.py"
        rep = report.fixed_report(profile, rules)
        assert rep is not None and rep["source"] == "fixed"
        assert [i["key"] for i in rep["items"]] == list(calc.REPORT_KEYS)
        ai = report_writer.AIReport(overview=rep["overview"], items=rep["items"], ranking_note="-", closing="-")
        assert report_writer.check(ai, report.client_report_input(profile, rules)) == [], pid


def test_fixed_report_is_not_used_when_metrics_differ_or_for_own_numbers(monkeypatch: pytest.MonkeyPatch,
                                                                         tmp_path: Path) -> None:
    """指標和固定報告不同（規則或資料改了）、沒有檔案、自己的數字時都不採用固定報告。"""
    rules = service.rules()
    profile = load_persona("plan_xiaochen").to_profile("t")
    assert report.fixed_report(profile, rules) is not None
    changed = profile.model_copy(update={"dependents": 1})          # 多了扶養人口：保障缺口含壽險
    assert report.fixed_report(changed, rules) is None
    assert report.fixed_report(own_copy("plan_xiaochen"), rules) is None
    monkeypatch.setattr(report, "PROJECT_ROOT", tmp_path)
    assert report.fixed_report(profile, rules) is None


def test_client_report_never_calls_llm() -> None:
    """客戶模式的第 3 步用固定報告：不呼叫 LLM，重新產生也一樣；ranking_note 依目前的判斷由程式填寫。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.save_judgment(pid, ["goal_saving"], ["emergency_months", "goals"])
    flow.complete_data(pid)
    llm = FakeLLM(["{}"])
    for rerun in (False, True):
        rep = plan_answer.plan_report(pid, rerun=rerun, llm=llm)
        assert rep is not None and rep["source"] == "fixed"
    assert llm.calls == []
    assert "預備金可撐月數、目標所需" in rep["ranking_note"]
    assert flow.current_report(pid)["source"] == "fixed"


def test_own_numbers_same_as_client_give_same_metrics() -> None:
    """自己的數字填成和客戶完全一樣時：七項指標（數值、燈號、參考）、計算式與範本報告都相同，只有稱呼不同。

    AI 寫的說明每次寫法不同，不比文字；數字由 report_writer 的程式檢查把關。
    """
    rules = service.rules()
    for pid in CLIENTS:
        client = load_persona(pid).to_profile(f"t_{pid}")
        own = own_copy(pid)
        assert calc.report_metrics(own, rules) == calc.report_metrics(client, rules), pid
        assert calc.summarize(own, rules).data == calc.summarize(client, rules).data, pid
        client_items = report.template_items(client, rules)
        own_items = [{**i, "text": i["text"].replace(own.owner, client.owner)} for i in report.template_items(own, rules)]
        assert own_items == client_items, pid
        assert report.metrics_snapshot(own, rules) == report.metrics_snapshot(client, rules)
