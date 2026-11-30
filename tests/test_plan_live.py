"""理財規劃教練的連線測試（@pytest.mark.live：呼叫 Cloudflare，消耗免費額度）。

執行：.venv\\Scripts\\python.exe -m pytest -m live tests/test_plan_live.py -s
暫存資料庫；知識庫與金鑰沿用正式設定。
環境變數 FINLIT_LIVE_MODEL 有值時改用該模型（config 的 Qwen3-30B 已於 2026-11 被 Cloudflare 停用，見決策 D-14）。
"""

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.plan import flow, service
from system2 import plan_answer
from system2.mcp_client import InProcessCaller
from tests.fakes import write_config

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


def _xiaochen_step3() -> str:
    """小陳走到第 3 步。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債")
    return pid


def test_live_plan_reply_numbers_are_checked() -> None:
    """真實 Qwen3：第 3 步的回答通過查核（或降級成列出數字的模板），沒有錯誤。"""
    pid = _xiaochen_step3()
    reply = plan_answer.plan_reply(pid, "live", 3, "chat", "我想每月投資一萬元，可以嗎？", [],
                                   caller=InProcessCaller())
    print("\n--- reply ---\n", reply.text, "\n", reply.audit, reply.checked, reply.numbers, reply.latency_ms)
    assert reply.error is None
    assert reply.audit is not None
    assert reply.checked == reply.numbers
    assert "8,000" in reply.text or "8000" in reply.text or reply.numbers == 0 or reply.fallback


def test_live_grade_reason() -> None:
    """真實 Qwen3：理由評分回傳合法的分數（或 None，畫面改用規則評分）。"""
    pid = _xiaochen_step3()
    grade = plan_answer.plan_grade_reason(pid, "先還卡債，因為利率 15% 很高；之後把預備金存到 3 個月，避免突發支出又刷卡。")
    print("\n--- grade ---\n", grade)
    assert grade is None or {"priority", "numbers", "tradeoff", "feedback"} <= set(grade)


def test_live_plan_stream() -> None:
    """真實模型的逐句查核串流：有逐句事件、最後的回答通過查核（或降級成模板），第一句的時間點記錄下來。"""
    from system2 import plan_stream

    pid = _xiaochen_step3()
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
