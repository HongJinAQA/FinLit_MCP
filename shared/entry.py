"""三個對外入口的 S1／S2 分派：app.py 與批次腳本只呼叫這裡（架構書 v3 第 5.12 節）。

system 為 None 時讀 config 的 system。S1 路徑呼叫 system1 的同名函式，S2 路徑呼叫 system2.answer；
兩邊都在函式內才 import，切換時不載入另一邊的模組。S1 與 S1+ 的差別由 baseline.variant 決定，這裡不處理。
"""

from typing import Literal, Optional

from shared.config import load_config
from shared.schemas import AnswerResult, CoachResult, Turn, VerifyResult
from shared.sim.models import Order

SystemName = Literal["S1", "S2"]
Trigger = Literal["chat", "pre_trade", "round_review"]


def _system(system: Optional[SystemName]) -> SystemName:
    """回傳實際要使用的系統；未指定時讀 config 的 system。"""
    if system is not None:
        return system
    return "S2" if load_config().system == "S2" else "S1"


def answer(
    user_id: str,
    message: str,
    history: list[Turn],
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
    system: Optional[SystemName] = None,
) -> AnswerResult:
    """知識問答；參數與回傳型別同 system1.answer.answer()。"""
    if _system(system) == "S2":
        from system2.answer import answer as s2_answer

        return s2_answer(user_id, message, history, session_id, test_case_id, run_no)
    from system1.answer import answer as s1_answer

    return s1_answer(user_id, message, history, session_id, test_case_id, run_no)


def coach_reply(
    user_id: str,
    session_id: str,
    account_id: int,
    trigger: Trigger,
    message: str,
    history: list[Turn],
    pending_orders: Optional[list[Order]] = None,
    eval_target: Optional[str] = None,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
    system: Optional[str] = None,
) -> CoachResult:
    """投資練習教練；system 可為 "S1"、"S1+" 或 "S2"，S1 與 S1+ 都交給 system1.coach。"""
    if system == "S2" or (system is None and _system(None) == "S2"):
        from system2.answer import coach_reply as s2_coach

        return s2_coach(user_id, session_id, account_id, trigger, message, history, pending_orders,
                        eval_target, test_case_id, run_no)
    from system1.coach import coach_reply as s1_coach

    return s1_coach(user_id, session_id, account_id, trigger, message, history, pending_orders,
                    eval_target, test_case_id, run_no, system)


def verify_post(
    user_id: str,
    post: str,
    session_id: str,
    test_case_id: Optional[str] = None,
    run_no: Optional[int] = None,
    system: Optional[SystemName] = None,
) -> VerifyResult:
    """查證模式；S1 只把貼文轉交 answer()，S2 逐句拆解查證。"""
    if _system(system) == "S2":
        from system2.answer import verify_post as s2_verify

        return s2_verify(user_id, post, session_id, test_case_id, run_no)
    from system1.verify import verify_post as s1_verify

    return s1_verify(user_id, post, session_id, test_case_id, run_no)
