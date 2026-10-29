"""system1/verify.py 的測試：貼文原樣轉交 answer()，回傳 VerifyResult（不連線）。"""

import pytest

import system1.verify as verify_module
from shared.schemas import AnswerResult


def test_verify_post_forwards_to_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """貼文加上固定前綴後交給 answer()；claims 為空、tip 為空字串，其他欄位沿用 answer 的結果。"""
    seen: dict = {}

    def fake_answer(user_id, message, history, session_id, test_case_id=None, run_no=None) -> AnswerResult:
        """記下收到的參數並回傳固定結果。"""
        seen.update(user_id=user_id, message=message, history=history, case=test_case_id, run=run_no)
        return AnswerResult(
            text="看起來不錯。", retrieved=[], model="m", prompt_version="s1-v1", input_tokens=1,
            output_tokens=2, latency_ms=3, turn_id=7, error=None, market_codes=[], market_text="",
            market_error=None,
        )

    monkeypatch.setattr(verify_module, "answer", fake_answer)
    result = verify_module.verify_post("u1", "年化 20% 穩穩賺", "s1", "V01", 2)
    assert seen == {"user_id": "u1", "message": "請幫我查證這則貼文：\n年化 20% 穩穩賺", "history": [],
                    "case": "V01", "run": 2}
    assert (result.text, result.claims, result.tip, result.turn_id) == ("看起來不錯。", [], "", 7)
