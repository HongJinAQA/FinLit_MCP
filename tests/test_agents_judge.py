"""system2/agents/claim_extractor.py 與 judge.py 的測試：用依序回傳固定文字的假 LLM，不連線。"""

import json

from shared.llm_client import LLMToolResult
from system2.agents.claim_extractor import extract, locate, split_sentences
from system2.agents.judge import classify_scope, judge_a9

POST = "跟著老師定期定額，每月 3,000，年化 20%，10 年穩穩存到百萬！"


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


GOOD = json.dumps({"claims": [
    {"id": 1, "span": "年化 20%", "claim": "這個方法年化報酬 20%", "kind": "return_rate", "calc": None},
    {"id": 2, "span": "每月 3,000，年化 20%，10 年穩穩存到百萬", "claim": "每月 3,000 元 10 年可達 100 萬元",
     "kind": "calculation",
     "calc": {"tool": "required_annual_rate", "args": {"payment": 3000, "months": 120, "target": 1000000},
              "claimed_value": 1000000}},
    {"id": 3, "span": "穩穩", "claim": "暗示保證獲利", "kind": "guarantee", "calc": None},
    {"id": 4, "span": "老師保證不會虧", "claim": "不存在的片段", "kind": "guarantee", "calc": None},
]}, ensure_ascii=False)


def test_extract_valid_json_drops_unknown_span() -> None:
    """合法 JSON 會被採用；不在貼文中的 span 丟棄並重新編號；貼文包在 <user_post>。"""
    llm = ScriptedLLM([GOOD])
    extraction, usage = extract(POST, llm, prompt="p")
    assert [c.span for c in extraction.claims] == ["年化 20%", "每月 3,000，年化 20%，10 年穩穩存到百萬", "穩穩"]
    assert [c.id for c in extraction.claims] == [1, 2, 3]
    assert extraction.claims[1].calc.tool == "required_annual_rate"
    assert (usage.calls, extraction.fallback) == (1, False)
    assert "<user_post>" in llm.messages[0][1]["content"]


def test_extract_retries_once_then_succeeds() -> None:
    """第一次格式錯誤時重試 1 次，並告知格式不符。"""
    llm = ScriptedLLM(["好的，以下是說法：……", "```json\n" + GOOD + "\n```"])
    extraction, usage = extract(POST, llm, prompt="p")
    assert usage.calls == 2
    assert len(extraction.claims) == 3
    assert "不符合格式" in llm.messages[1][-1]["content"]


def test_extract_falls_back_to_sentence_split() -> None:
    """兩次都失敗時退回程式切句。"""
    extraction, usage = extract(POST, ScriptedLLM(["不是 JSON", "還是不是"]), prompt="p")
    assert usage.calls == 2
    assert extraction.fallback
    assert [c.kind for c in extraction.claims] == ["other"]


def test_locate_ignores_whitespace() -> None:
    """span 與原文只有空白差異時仍找得到位置。"""
    start, end = locate(POST, "每月3,000，年化20%")
    assert POST[start:end] == "每月 3,000，年化 20%"
    assert locate(POST, "完全不存在") is None


def test_split_sentences_limit() -> None:
    """切句最多 6 句。"""
    assert len(split_sentences("一。二。三。四。五。六。七。").claims) == 6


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
