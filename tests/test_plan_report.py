"""第 3 步的 AI 初步分析報告（docs/spec/architecture_flow.md 第 8 節）：數字可追溯、只描述現況、不通過時用範本。

腳本化 FakeLLM、暫存資料庫；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.llm_client import LLMError
from shared.plan import calc, flow, report, service
from system2 import plan_answer
from system2.agents import report_writer
from tests.fakes import FakeLLM, use_temp_config
from tests.plan_helpers import xiaochen_at, xiaochen_full


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫；每個測試重設斷路器。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    load_config.cache_clear()


TEXTS = {
    "savings_rate": "你的結餘率是 22.2%，落在綠燈。",
    "emergency_months": "預備金可撐 1.8 個月，低於一般常見的 3 到 6 個月。",
    "debt_service": "每月最低還款佔收入 12.5%。",
    "debt_to_asset": "負債比是 680.0%，高於 100% 的紅燈門檻（示意）。",
    "high_interest_debt": "有年利率 10% 以上的高利負債。",
    "protection_gap": "目前沒有醫療險與意外險。",
    "goals": "你的目標每月所需佔結餘 62.5%。",
}


def _ai(texts: dict | None = None, overview: str = "這份報告整理你目前的財務狀況。",
        note: str = "你最擔心卡債的利息；你排的第一件事是還清高利負債。") -> str:
    """一份格式正確的 AI 報告。"""
    items = [{"key": k, "text": v} for k, v in (texts or TEXTS).items()]
    return json.dumps({"overview": overview, "items": items, "ranking_note": note,
                       "closing": "以上的資料與重點正確嗎？"}, ensure_ascii=False)


def _input(raw: bool = True) -> dict:
    """小陳（含目標、排序與擔心）的報告輸入。"""
    return report.report_input(xiaochen_full(), service.rules(), raw)


def test_template_report_numbers_are_traceable() -> None:
    """範本報告的每個數字都在輸入資料中，也沒有建議用語（程式檢查通過）。"""
    template = report.template_report(xiaochen_full(), service.rules())
    candidate = report_writer.AIReport.model_validate(template)
    assert report_writer.check(candidate, _input(raw=True)) == []
    assert "8,000" in template["items"][0]["text"] and "5,000" in template["items"][-1]["text"]


def test_input_without_raw_has_no_amounts() -> None:
    """沒有 R 時輸入沒有金額：高利負債只說有沒有，結餘與目標所需的金額不給。"""
    text = json.dumps(_input(raw=False), ensure_ascii=False)
    assert "8000" not in text and "500" not in text.replace("0.5", "") and "60000" not in text
    high = next(m for m in _input(raw=False)["metrics"] if m["key"] == "high_interest_debt")
    assert high["value"] is None and high["has_high_interest_debt"] is True
    assert "8000" in json.dumps(_input(raw=True))
    by = {m["key"]: m for m in _input(raw=False)["metrics"]}
    assert by["debt_to_asset"]["display"] == "680.0%" and "display" not in by["goals"]


def test_good_ai_report_passes() -> None:
    """格式正確、數字可追溯、只描述現況的報告一版通過，items 依固定順序排列。"""
    shuffled = dict(reversed(list(TEXTS.items())))
    data, problems, usage = report_writer.write(_input(), FakeLLM([_ai(shuffled)]))
    assert problems == [] and data["source"] == "llm" and data["attempts"] == 1 and usage.calls == 1
    assert [i["key"] for i in data["items"]] == list(calc.REPORT_KEYS)


def test_advice_is_rewritten_then_falls_back() -> None:
    """「你應該先存預備金」被退回重寫；第二版正確就採用；兩版都不通過時回傳 None（改用範本）。"""
    bad = _ai({**TEXTS, "emergency_months": "預備金只有 1.8 個月，你應該先把預備金存到 3 個月。"})
    data, _, usage = report_writer.write(_input(), FakeLLM([bad, _ai()]))
    assert data is not None and data["attempts"] == 2 and usage.calls == 2
    llm = FakeLLM([bad, bad])
    data, problems, _ = report_writer.write(_input(), llm)
    assert data is None and any("該怎麼做" in p for p in problems)
    assert "上一版沒有通過檢查" in llm.calls[1]["messages"][-1]["content"]


def test_invented_numbers_and_missing_keys_are_blocked() -> None:
    """捏造的數字與缺少的指標都會被擋下。"""
    inp = _input()
    invented = report_writer.AIReport.model_validate(json.loads(_ai({**TEXTS, "savings_rate": "結餘率是 35%。"})))
    assert any("35%" in p for p in report_writer.check(invented, inp))
    # 負債比 6.8 倍寫成 6.8% 是錯的（F5 連線測試中模型真的這樣寫）；680% 才對
    wrong_pct = report_writer.AIReport.model_validate(json.loads(_ai({**TEXTS, "debt_to_asset": "負債比是 6.8%。"})))
    assert any("6.8%" in p for p in report_writer.check(wrong_pct, inp))
    right_pct = report_writer.AIReport.model_validate(json.loads(_ai({**TEXTS, "debt_to_asset": "負債比是 680%。"})))
    assert report_writer.check(right_pct, inp) == []
    partial = report_writer.AIReport.model_validate(json.loads(_ai({"savings_rate": TEXTS["savings_rate"]})))
    assert any("缺少" in p for p in report_writer.check(partial, inp))
    assert report_writer.write(inp, FakeLLM(["不是 JSON", "還是不是"]))[0] is None


def test_plan_report_saves_and_reuses_until_profile_changes() -> None:
    """入口（自己的數字；客戶用固定報告，見 tests/test_plan_fixed_report.py）：產生一次後重新整理不重跑；
    檔案改變後過期重新產生；重跑有上限。"""
    pid = xiaochen_at(3, own=True)
    llm = FakeLLM([_ai()] * 10)
    first = plan_answer.plan_report(pid, llm=llm)
    assert first["source"] == "llm" and first["runs"] == 1 and llm.count == 1
    assert plan_answer.plan_report(pid, llm=llm) == first and llm.count == 1
    for runs in (2, 3, 4):
        assert plan_answer.plan_report(pid, rerun=True, llm=llm)["runs"] == runs
    assert plan_answer.plan_report(pid, rerun=True, llm=llm)["runs"] == 4 and llm.count == 4
    profile = service.require_profile(pid)
    service.save_profile(profile.model_copy(update={"worries": "怕失業"}))
    assert plan_answer.plan_report(pid, llm=llm)["runs"] == 1 and llm.count == 5


def test_plan_report_uses_template_when_llm_fails() -> None:
    """LLM 出錯或斷路器打開時用範本報告，不丟例外（自己的數字）。"""
    pid = xiaochen_at(3, own=True)
    data = plan_answer.plan_report(pid, llm=FakeLLM([LLMError("boom")]))
    assert data["source"] == "template" and data["failed_checks"] == ["LLMError"]
    plan_answer.guards().breaker.threshold = 1
    plan_answer.guards().breaker.failure()
    data = plan_answer.plan_report(pid, rerun=True, llm=FakeLLM([_ai()]))
    assert data["source"] == "template" and data["failed_checks"] == ["斷路器打開"]


def test_confirm_after_ai_report_records_worry_research() -> None:
    """AI 報告之後確認：寫入擔心對照（自覺問題 vs. 指標顯示的問題）。"""
    pid = xiaochen_at(3, own=True)
    plan_answer.plan_report(pid, llm=FakeLLM([_ai()]))
    state = flow.confirm_report(pid, True)
    worry = state.research["worry"]
    assert worry["text"] == "卡債利息太高，預備金也不夠"
    assert {"high_interest_debt", "emergency_months"} <= set(worry["overlap"])
    assert worry["priority_order_items"][0] == "high_interest_debt"
