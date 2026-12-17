"""兩個對外入口的 S1／S2 分派：app.py 與批次腳本只呼叫這裡（架構書 v3 第 5.12 節）。

system 為 None 時讀 config 的 system。S1 路徑呼叫 system1 的同名函式，S2 路徑呼叫 system2.answer；
兩邊都在函式內才 import，切換時不載入另一邊的模組。
"""

from typing import TYPE_CHECKING, Literal, Optional

from shared.config import load_config
from shared.schemas import AnswerResult, CoachResult, Turn
from shared.sim.models import Order

if TYPE_CHECKING:
    from system2.mcp_client import ToolCaller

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
    plan_pid: Optional[str] = None,
) -> AnswerResult:
    """知識問答；參數與回傳型別同 system1.answer.answer()。

    plan_pid 是連接的規劃檔案，只有 System 2 使用（docs/spec/architecture_profile.md 第 2.3 節）；System 1 忽略。
    """
    if _system(system) == "S2":
        from system2.answer import answer as s2_answer

        return s2_answer(user_id, message, history, session_id, test_case_id, run_no, plan_pid=plan_pid)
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
    system: Optional[SystemName] = None,
    plan_pid: Optional[str] = None,
) -> CoachResult:
    """投資練習教練；參數與回傳型別同 system1.coach.coach_reply()。plan_pid 同 answer()（System 1 忽略）。"""
    if _system(system) == "S2":
        from system2.answer import coach_reply as s2_coach

        return s2_coach(user_id, session_id, account_id, trigger, message, history, pending_orders,
                        eval_target, test_case_id, run_no, plan_pid=plan_pid)
    from system1.coach import coach_reply as s1_coach

    return s1_coach(user_id, session_id, account_id, trigger, message, history, pending_orders,
                    eval_target, test_case_id, run_no)


# ---------------------------------------------------------------- 理財規劃練習室（只有 System 2）
# 輔助 Agent 的 caller 省略時用行程內共用的 MCP Client（第一次使用時啟動 Server）；畫面不必傳。


def plan_reply(profile_id: str, session_id: str, step: int, trigger: str, message: str,
               history: list[Turn], counterfactual: dict | None = None):
    """理財規劃教練（docs/spec/architecture_plan.md 第 7.6 節）；回傳 system2.plan_answer.PlanReply，永遠不丟例外。

    counterfactual 為平行人生的 {"day", "option_id"}（trigger 為 counterfactual，docs/spec/architecture_daily.md 第 17.6 節）。
    """
    from system2.plan_answer import plan_reply as s2_plan_reply

    return s2_plan_reply(profile_id, session_id, step, trigger, message, history,  # type: ignore[arg-type]
                         counterfactual=counterfactual)


def plan_intake(profile_id: str, session_id: str, message: str, history: list[Turn],
                caller: "Optional[ToolCaller]" = None):
    """第 2 步的資料蒐集員（docs/spec/architecture_flow.md 第 7 節）；回傳 system2.plan_answer.IntakeReply，永遠不丟例外。"""
    from system2.plan_answer import plan_intake as s2_plan_intake

    return s2_plan_intake(profile_id, session_id, message, history, caller=caller)


def plan_report(profile_id: str, rerun: bool = False, caller: "Optional[ToolCaller]" = None) -> dict | None:
    """第 3 步的初步分析報告（docs/spec/architecture_flow.md 第 8 節）；AI 無法使用時回傳範本報告，永遠不丟例外。"""
    from system2.plan_answer import plan_report as s2_plan_report

    return s2_plan_report(profile_id, rerun, caller=caller)


def plan_grade_reason(profile_id: str, fields: dict, caller: "Optional[ToolCaller]" = None) -> dict | None:
    """第 5 步的結構化理由評分（評分員）；LLM 無法使用時回傳 None（由畫面改用規則評分）。"""
    from system2.plan_answer import plan_grade_reason as s2_grade

    return s2_grade(profile_id, fields, caller=caller)


def plan_alt_scenario(profile_id: str, caller: "Optional[ToolCaller]" = None) -> dict | None:
    """第 4 步：AI 依資產與負債提出第二個方案（只有 System 2；AI 無法使用時由程式配）。"""
    from system2.plan_answer import plan_alt_scenario as s2_alt

    return s2_alt(profile_id, caller=caller)


def plan_tradeoff_draft(profile_id: str, caller: "Optional[ToolCaller]" = None) -> dict | None:
    """第 5 步送出理由之後：AI 的取捨對照（只有 System 2；AI 無法使用時由程式撰寫）；還沒送出時回傳 None。"""
    from system2.plan_answer import plan_tradeoff_draft as s2_tradeoff

    return s2_tradeoff(profile_id, caller=caller)


def life_review(profile_id: str, rerun: bool = False, caller: "Optional[ToolCaller]" = None) -> dict | None:
    """模擬財務人生的年終 AI 評等（只有 System 2）；已有結果時直接回傳，rerun 為 True 時重新評等。"""
    from system2.plan_answer import life_review as s2_life_review

    return s2_life_review(profile_id, rerun, caller=caller)


def life_meeting_brief(profile_id: str, quarter: int | None = None,
                       caller: "Optional[ToolCaller]" = None) -> dict | None:
    """季度會議摘要（只有 System 2；docs/spec/architecture_client.md 第 13.2 節）：每季只產生一次並保存，之後只讀。"""
    from system2.plan_answer import meeting_brief as s2_meeting_brief

    return s2_meeting_brief(profile_id, quarter, caller=caller)


def plan_reply_stream(profile_id: str, session_id: str, step: int, trigger: str, message: str,
                      history: list[Turn]):
    """理財規劃教練的逐句查核串流；回傳 system2.plan_stream.PlanStreamEvent 的迭代器，最後一個事件為 done。"""
    from system2.plan_stream import plan_reply_stream as s2_stream

    return s2_stream(profile_id, session_id, step, trigger, message, history)  # type: ignore[arg-type]


def plan_prefetch_opening(profile_id: str, step: int) -> None:
    """在背景預先產生某一步的開場評語（config 的 plan.prefetch_opening 為 true 時由畫面呼叫）。"""
    from system2.plan_answer import prefetch_opening

    prefetch_opening(profile_id, step)


def plan_cached_opening(profile_id: str, step: int):
    """取出已預先產生的開場評語；沒有時回傳 None。"""
    from system2.plan_answer import cached_opening

    return cached_opening(profile_id, step)
