"""逐句查核串流、並行與逾時、保護元件與預先產生（docs/spec/architecture_plan.md 第 8 節）。

FakeStream / FakeLLM + InProcessCaller；不連網、不呼叫 Cloudflare。
"""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.llm_client import LLMError, ThinkFilter
from shared.plan import capability, flow, service
from shared.plan.resilience import CircuitBreaker, RateLimiter, TTLCache, TurnGate
from shared.schemas import ToolResult
from system2 import plan_answer, plan_prepare, plan_stream
from tests.fakes import FakeLLM
from tests.plan_helpers import xiaochen_at
from tests.s2_helpers import caller, setup_s2, teardown_s2

GOOD = "你的每月結餘是 8,000 元 [1]，儲蓄率約 22.2% [1]。你覺得哪一筆負債最需要先處理？"


class FakeStream:
    """假的串流 LLM：依序吐出腳本的片段；元素為 Exception 時丟出。"""

    def __init__(self, pieces: list) -> None:
        """記下腳本。"""
        self.pieces = pieces
        self.calls = 0
        self.consumed = 0

    def __call__(self, messages: list[dict]) -> Iterator[str]:
        """逐段回傳。"""
        self.calls += 1
        for piece in self.pieces:
            if isinstance(piece, Exception):
                raise piece
            self.consumed += 1
            yield piece


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定與假知識庫；每個測試重設保護元件。"""
    setup_s2(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


def run_stream(pid: str, step: int, message: str, stream: FakeStream, llm: FakeLLM) -> list:
    """執行串流並收集所有事件。"""
    return list(plan_stream.plan_reply_stream(pid, "s1", step, "chat", message, [], caller=caller(), llm=llm,
                                              stream=stream))


# ---------------------------------------------------------------- 串流


def test_stream_emits_checked_sentences_then_done() -> None:
    """每一句查核通過就輸出；最後的 done 帶完整回答，不需要重寫。"""
    pid = xiaochen_at(3)
    stream = FakeStream(["你的每月結餘是 ", "8,000 元 [1]", "，儲蓄率約 22.2% [1]。", "你覺得哪一筆負債", "最需要先處理？"])
    llm = FakeLLM([GOOD])
    events = run_stream(pid, 3, "我的狀況怎麼樣", stream, llm)
    assert [e.type for e in events] == ["sentence", "sentence", "done"]
    assert events[0].text.endswith("。")
    reply = events[-1].reply
    assert ("get_plan_summary", "finlit-profile", "ok") in {(t.tool, t.server, t.status) for t in reply.tools}
    assert reply.error is None and reply.audit.passed and reply.audit.retries == 0
    assert llm.count == 0 and stream.calls == 1
    assert (reply.checked, reply.numbers) == (2, 2)


def test_stream_stops_at_bad_sentence_and_rewrites() -> None:
    """第二句的數字錯：停止串流（不輸出錯的句子），顯示「正在修正數字…」，重寫後以通過查核的全文取代。"""
    pid = xiaochen_at(3)
    stream = FakeStream(["你的每月結餘是 8,000 元 [1]。", "儲蓄率約 25% [1]。", "這一句不會被讀到。"])
    llm = FakeLLM([GOOD])
    events = run_stream(pid, 3, "我的狀況怎麼樣", stream, llm)
    assert [e.type for e in events] == ["sentence", "status", "done"]
    assert "25%" not in "".join(e.text for e in events if e.type == "sentence")
    assert events[1].text == plan_stream.STATUS_FIXING
    assert stream.consumed == 2
    reply = events[-1].reply
    assert reply.audit.passed and reply.audit.retries == 1 and "22.2%" in reply.text
    retry_call = llm.calls[0]["messages"]
    assert retry_call[-2]["content"].startswith("你的每月結餘是 8,000 元 [1]。儲蓄率約 25%")


def test_stream_shows_order_text_since_ranking_is_users_own() -> None:
    """排序由使用者自己決定（決策 D-36）：A10 不再擋下依序列出五件事的句子。"""
    pid = xiaochen_at(3)
    stream = FakeStream(["我們一起想想看。", "有人會先還清高利負債，再存緊急預備金，然後補足基本保障。"])
    events = run_stream(pid, 3, "大家都怎麼排", stream, FakeLLM([]))
    shown = "".join(e.text for e in events if e.type == "sentence")
    assert "高利負債" in shown and events[-1].reply.audit.retries == 0


def test_messages_needing_tools_skip_streaming() -> None:
    """有數字或試算字樣的訊息走一般流程（可以呼叫工具），不串流。"""
    pid = xiaochen_at(3)
    stream = FakeStream(["不應該被呼叫。"])
    events = run_stream(pid, 3, "如果我每月多還 2,000 元呢？", stream, FakeLLM([GOOD]))
    assert any(t.tool == "get_plan_summary" for t in events[-1].reply.tools)      # 不串流的回覆也列出工具
    assert stream.calls == 0 and [e.type for e in events] == ["done"]
    assert plan_stream.needs_tools("假如收入變少") and not plan_stream.needs_tools("我的狀況怎麼樣")


def test_stream_error_falls_back_to_normal_draft() -> None:
    """串流一開始就出錯：改用非串流的草稿。"""
    pid = xiaochen_at(3)
    events = run_stream(pid, 3, "我的狀況怎麼樣", FakeStream([LLMError("斷線")]), FakeLLM([GOOD]))
    reply = events[-1].reply
    assert reply.error is None and reply.audit.passed and "8,000" in reply.text


def test_stream_off_topic_does_not_call_llm() -> None:
    """離題：不呼叫 LLM，也不串流。"""
    pid = xiaochen_at(3)
    stream = FakeStream([GOOD])
    llm = FakeLLM([GOOD])
    events = run_stream(pid, 3, "幫我寫一首詩", stream, llm)
    assert stream.calls == 0 and llm.count == 0 and events[-1].reply.error is None
    assert events[-1].reply.tools == []


def test_think_filter_removes_thinking_across_chunks() -> None:
    """串流時移除分散在多段的 <think>…</think>；不是思考區塊的角括號保留。"""
    f = ThinkFilter()
    assert "".join(f.feed(p) for p in ["<thi", "nk>想一想</th", "ink>\n\n你好", "。"]) + f.flush() == "你好。"
    f = ThinkFilter()
    assert "".join(f.feed(p) for p in ["<b>", "粗體"]) + f.flush() == "<b>粗體"


# ---------------------------------------------------------------- 並行與逾時


class SlowCaller:
    """包住 InProcessCaller；search_docs 故意變慢，用來測試時間預算。"""

    def __init__(self, delay: float) -> None:
        """delay 為 search_docs 的延遲秒數。"""
        self.inner = caller()
        self.delay = delay

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """search_docs 先睡一下再呼叫。"""
        if tool == "search_docs":
            time.sleep(self.delay)
        return self.inner.call(tool, args, bound)

    def __getattr__(self, name: str):
        """其他方法交給 InProcessCaller。"""
        return getattr(self.inner, name)


def test_prepare_skips_slow_search_within_budget() -> None:
    """知識檢索超過時間預算時略過，不阻塞回答；其他結果照常編號，並提醒 LLM 不要猜。"""
    pid = xiaochen_at(3)
    cap = capability.issue(pid, ["D", "R", "W"], 3)
    t0 = time.perf_counter()
    ctx = plan_prepare.prepare_plan(SlowCaller(1.5), pid, 3, "我的狀況怎麼樣", "chat", cap, ["D", "R", "W"], 1,
                                    tool_timeout_s=2.0, search_timeout_s=0.2)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.2
    assert ctx.skipped == ["search_docs"]
    assert [r.tool for r in ctx.records] == ["get_plan_summary"] and ctx.records[0].ref == 1
    assert any("暫時無法取得" in n for n in ctx.notes)


def test_prepare_runs_tools_concurrently() -> None:
    """預先呼叫是並行的：每個工具各慢 0.3 秒，總時間遠小於相加。"""
    pid = xiaochen_at(5)

    class Slow(SlowCaller):
        def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
            """每個工具都慢 0.3 秒。"""
            time.sleep(0.3)
            return self.inner.call(tool, args, bound)

    cap = capability.issue(pid, ["D", "W"], 5)
    # 基準：不加延遲的時間（機器忙時本身就可能要 0.4 秒，不能用固定門檻）
    t0 = time.perf_counter()
    plan_prepare.prepare_plan(SlowCaller(0), pid, 5, "（進入這一步）", "step_opening", cap, ["D", "W"], 1,
                              tool_timeout_s=5, search_timeout_s=5)
    base = time.perf_counter() - t0
    t0 = time.perf_counter()
    ctx = plan_prepare.prepare_plan(Slow(0), pid, 5, "（進入這一步）", "step_opening", cap, ["D", "W"], 1,
                                    tool_timeout_s=5, search_timeout_s=5)
    assert len(ctx.records) == 3      # 摘要、方案比較、選定方案的試算
    # 並行時只多約 0.3 秒；依序執行至少多 0.9 秒。門檻放在 0.75：機器忙時並行也曾多到 0.64 秒（0.6 會偶爾失敗）
    assert time.perf_counter() - t0 < base + 0.75


# ---------------------------------------------------------------- 保護元件


class Clock:
    """可以手動前進的時鐘。"""

    def __init__(self) -> None:
        """從 0 開始。"""
        self.now = 0.0

    def __call__(self) -> float:
        """目前時間。"""
        return self.now


def test_ttl_cache_expires_and_evicts() -> None:
    """過期的項目讀不到；超過上限時淘汰最久沒用的。"""
    clock = Clock()
    cache = TTLCache(maxsize=2, ttl_s=10, clock=clock)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1
    cache.put("c", 3)
    assert cache.get("b") is None and cache.get("a") == 1
    clock.now = 11
    assert cache.get("a") is None
    assert cache.get_or_compute("d", lambda: 4) == 4 and cache.get("d") == 4


def test_circuit_breaker_opens_and_half_opens() -> None:
    """連續失敗達門檻就斷路；冷卻後放行一次試探，成功就恢復。"""
    clock = Clock()
    breaker = CircuitBreaker(threshold=2, cooldown_s=30, clock=clock)
    breaker.failure()
    assert breaker.allow()
    breaker.failure()
    assert not breaker.allow() and breaker.is_open
    clock.now = 31
    assert breaker.allow()
    breaker.failure()
    assert not breaker.allow()
    clock.now = 62
    assert breaker.allow()
    breaker.success()
    assert breaker.allow() and not breaker.is_open


def test_rate_limiter_sliding_window() -> None:
    """每個鍵在視窗內最多 limit 次；視窗過了就恢復。"""
    clock = Clock()
    limiter = RateLimiter(limit=2, window_s=60, clock=clock)
    assert limiter.allow("p") and limiter.allow("p") and not limiter.allow("p")
    assert limiter.allow("q")
    clock.now = 61
    assert limiter.allow("p")


def test_turn_gate_marks_older_turn_superseded() -> None:
    """同一個 profile 開始新的一輪後，舊的一輪不是最新的。"""
    gate = TurnGate()
    first = gate.begin("p")
    second = gate.begin("p")
    assert not gate.is_latest("p", first) and gate.is_latest("p", second)


# ---------------------------------------------------------------- 預先產生開場評語


def test_prefetch_opening_is_cached_once() -> None:
    """進入步驟時在背景產生開場評語；取出一次後移除；檔案改版後不使用舊的快取。"""
    pid = xiaochen_at(3)
    llm = FakeLLM(["這一步要看你的財務健檢結果，你覺得哪個燈號最需要注意？"])
    thread = plan_answer.prefetch_opening(pid, 3, caller=caller(), llm=llm)
    assert thread is not None
    thread.join(timeout=10)
    assert plan_answer.prefetch_opening(pid, 3, caller=caller(), llm=llm) is None   # 已有快取，不重複
    reply = plan_answer.cached_opening(pid, 3)
    assert reply is not None and reply.text.startswith("這一步")
    assert plan_answer.cached_opening(pid, 3) is None
    assert llm.count == 1
