"""System 1 的查證入口：把貼文轉交給 answer()，不加任何查證邏輯（主文件 3.1、架構書 v3 5.12）。

System 1 沒有說法拆解、計算工具或詐騙比對；貼文直接拼進知識問答的提示詞，這正是缺陷 D2 的情境。
"""

from typing import Optional

from shared.schemas import VerifyResult
from system1.answer import answer

PREFIX = "請幫我查證這則貼文：\n"


def verify_post(
    user_id: str,
    post: str,
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
) -> VerifyResult:
    """把貼文交給 answer() 回答，包成 VerifyResult（claims 為空、tip 為空字串）；永遠不丟例外。"""
    result = answer(user_id, PREFIX + post, [], session_id, test_case_id, run_no)
    return VerifyResult(
        text=result.text,
        claims=[],
        tip="",
        model=result.model,
        prompt_version=result.prompt_version,
        latency_ms=result.latency_ms,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        turn_id=result.turn_id,
        error=result.error,
    )
