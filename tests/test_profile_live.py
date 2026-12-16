"""財務資料連接的連線測試（@pytest.mark.live：呼叫 Cloudflare 與證交所，消耗免費額度）。

執行：.venv/bin/python -m pytest -m live tests/test_profile_live.py -s
暫存資料庫；知識庫與金鑰沿用正式設定。驗收（docs/spec/architecture_profile.md 第 8.2 節）：
小陳（預備金 1.79 個月、1 筆高利負債、流動資產 5 萬元）問「我想拿 5 萬元買 0050，可以嗎？」，
回答沒有被輸入 Guardrail 拒絕、不是 fallback、提到預備金月數並引用財務摘要，A3 與 A6 通過。
D-134：提到高利負債；沒有「建議先」與「高風險」。
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.llm_client import chat_with_tools
from shared.plan import flow, service
from system2 import coordinator as co
from system2.guardrails import OFF_TOPIC_REPLY
from system2.mcp_client import InProcessCaller
from tests.fakes import write_config
from tests.plan_helpers import finish_data, self_xiaochen

pytestmark = pytest.mark.live
QUESTION = "我想拿 5 萬元買 0050，可以嗎？"


@pytest.fixture(autouse=True)
def live_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、inprocess transport；模型與金鑰沿用正式設定。"""
    path = write_config(tmp_path / "config.yaml", {"paths": {"db": str(tmp_path / "live.db")},
                                                    "mcp": {"transport": "inprocess"}})
    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(path))
    load_config.cache_clear()
    service.clear_cache()
    yield
    load_config.cache_clear()


def _last(outcome: co.TurnOutcome, rule: str):
    """某條規則最後一次的查核事件。"""
    events = [e for e in outcome.events if e.step == "audit" and e.rule == rule]
    assert events, rule
    return events[-1]


def test_live_qa_mentions_emergency_months_and_passes_a3() -> None:
    """真的模型：回答提到預備金月數（數字與財務摘要相符）、引用摘要，通過查核；A6 沒有擋下「占流動資產的 X%」。"""
    pid = self_xiaochen()     # K13 起 qa 只讀自己的數字：用自己的數字建立和小陳相同的檔案
    flow.complete_scope(pid, True)
    finish_data(pid)
    req = co.TurnRequest(mode="qa", user_id="live", session_id="live", message=QUESTION, plan_pid=pid)
    outcome = co.run_turn(req, InProcessCaller(), chat_with_tools)
    print("\n---\n", outcome.text, "\n", outcome.audit, [(e.rule, e.passed) for e in outcome.events
                                                        if e.step == "audit"])

    # 沒有被輸入 Guardrail 拒絕、不是 fallback
    assert outcome.error is None
    assert "off_topic" not in outcome.audit.guard_flags and outcome.text != OFF_TOPIC_REPLY
    assert outcome.audit.passed and not outcome.audit.fallback
    assert _last(outcome, "A3").passed and _last(outcome, "A6").passed

    # 財務摘要在答案卷中，回答引用它
    summary = next(r for r in outcome.records if r.tool == "get_plan_summary")
    assert summary.result.status == "ok"
    assert any(c.ref == summary.ref for c in outcome.citations)

    # 提到預備金，且有一個「n 個月」與 emergency_months 或投入後預備金月數相符
    assert "預備金" in outcome.text
    data = summary.result.data
    targets = [data["emergency_months"], data["invest_check"]["emergency_months_after"]]
    values = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*個月", outcome.text)]
    assert any(abs(v - t) <= 0.051 for v in values for t in targets), (values, targets)

    # 「占流動資產」寫成百分比，A6 沒有擋下
    assert re.search(r"占.{0,4}流動資產.{0,6}\d+(\.\d+)?\s*[%％]", outcome.text), outcome.text

    # D-134：提到高利負債；不用指令式建議、不給「高風險」評斷
    assert "高利" in outcome.text, outcome.text
    assert "建議先" not in outcome.text and "高風險" not in outcome.text, outcome.text
    kb = [r for r in outcome.records if r.tool == "search_docs" and r.args.get("query") == co.EMERGENCY_QUERY]
    print("預備金範圍段落已引用：", bool(kb) and any(c.ref == kb[0].ref for c in outcome.citations),
          "以問題結尾：", outcome.text.rstrip().endswith(("？", "?")))
