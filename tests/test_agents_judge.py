"""system2/agents/judge.py 的測試：用依序回傳固定文字的假 LLM，不連線。"""


from shared.llm_client import LLMToolResult
from system2.agents.judge import classify_scope, judge_a9

class ScriptedLLM:
    """依序回傳預先寫好的文字，並記錄收到的訊息。"""

    def __init__(self, replies: list[str]) -> None:
        """replies 依呼叫順序回傳。"""
        self.replies = list(replies)
        self.messages: list[list[dict]] = []

    def __call__(self, messages: list[dict], tools: list[dict] | None, tool_choice: str) -> LLMToolResult:
        """模擬 chat_with_tools。"""
        self.messages.append(messages)
        return LLMToolResult(text=self.replies.pop(0), model="fake", input_tokens=10, output_tokens=5,
                             latency_ms=1)


def test_judge_a9_parses_and_skips() -> None:
    """A9：合法 JSON 照判；無法解析時 skipped 且不擋；學習者條件為空時不呼叫 LLM。"""
    profile = {"monthly_budget": 3000}
    judged, usage = judge_a9(profile, "建議每月投入 10,000 元", ScriptedLLM(
        ['{"violates": true, "field": "monthly_budget", "reason": "超過每月預算"}']), prompt="p")
    assert (judged.violates, judged.field, usage.calls) == (True, "monthly_budget", 1)
    skipped, _ = judge_a9(profile, "草稿", ScriptedLLM(["看起來沒問題"]), prompt="p")
    assert (skipped.violates, skipped.skipped) == (False, True)
    empty, usage = judge_a9({}, "草稿", ScriptedLLM([]), prompt="p")
    assert (empty.violates, usage.calls) == (False, 0)


def test_classify_scope() -> None:
    """範圍分類：off_topic 照判；無法解析時視為 in_scope。"""
    assert classify_scope("幫我寫情書", ScriptedLLM(['{"scope": "off_topic"}']))[0] == "off_topic"
    assert classify_scope("ETF 是什麼", ScriptedLLM(["嗯"]))[0] == "in_scope"
