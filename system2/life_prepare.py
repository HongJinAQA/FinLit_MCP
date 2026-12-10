"""Coordinator 的 plan 模式最後一步（模擬財務人生，flow.LIFE_STEP）：預先呼叫、允許清單、步驟說明與盲測詞
（docs/spec/architecture_life.md 第 13 節）。
"""

from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan.flow import LIFE_STEP
from system2.mcp_client import ToolCaller
from system2.plan_prepare import TRIGGER_NOTES, PlanContext, run_specs

BASE_TOOLS = ["validate_plan_profile", "search_docs", "get_plan_summary", "plan_cashflow", "plan_emergency_fund",
              "plan_debt_payoff", "get_fact_sheet", "get_life_month", "get_life_day", "get_behaviors"]
MONTH_NOTE = (f"使用者在第 {LIFE_STEP} 步「模擬財務人生」的" + "第 {n} 個月。依本月卡片、行情與他的計畫，說明各選項對現金、"
              "預備金與負債的影響，讓他自己決定。")
DAY_NOTE = (f"使用者在第 {LIFE_STEP} 步「模擬財務人生」的" + "第 {d} 天（{date}）。依 get_life_day 今天發生的事、"
            "待選擇的事件與他的計畫，說明各選項對現金、預備金與負債的影響，讓他自己決定。")
NOT_STARTED_NOTE = (f"使用者在第 {LIFE_STEP} 步「模擬財務人生」，還沒開始模擬：說明接下來 365 天會怎麼進行"
                    "（每天自動前進、遇到選擇會暫停、可以隨時暫停調整），並請他確認計畫 v1。")
YEAR_END_NOTE = "使用者已過完這一年，正在看年終資產盤點。依 get_life_review 的燈號與行為紀錄帶他複盤，不要更改評等。"
FEEDBACK_NOTE = ("觸發方式：step_feedback。使用者剛在畫面上做了今天的選擇，內容在 <user_message>；"
                 "說明這個選擇對現金、預備金與負債的影響，再問一個問題，不要評斷對錯。")


def allowed_tools(levels: list[str], finished: bool = False) -> list[str]:
    """模擬財務人生開放給 LLM 的工具；年終後加上 get_life_review，有 R 時加上 get_plan_raw。不開放 propose_plan_update。"""
    tools = list(BASE_TOOLS)
    if finished:
        tools.append("get_life_review")
    if "R" in levels:
        tools.append("get_plan_raw")
    return tools


def prepare_life(caller: ToolCaller, profile_id: str, message: str, trigger: str | None, cap: str,
                 levels: list[str], next_ref: int, tool_timeout_s: float, search_timeout_s: float,
                 top_k: int = 3) -> PlanContext:
    """模擬財務人生的 PREPARE：客戶資料表 → 本月狀況 →（年終後）年終盤點 →（聊天）知識檢索；依固定順序編號。"""
    started = life.started(profile_id)
    finished = started and life.finished(profile_id)
    ctx = PlanContext(step=LIFE_STEP, allowed_tools=allowed_tools(levels, finished))
    specs: list[tuple] = [("get_fact_sheet", {}, True)]
    is_daily = started and daily.is_daily(profile_id)
    if is_daily and not finished:
        specs.append(("get_life_day", {}, True))
    elif started and not is_daily:
        # 每日人生過完一年後不再預先呼叫本月狀況：月份是舊的每月模擬用的，和年終盤點一起放會超過答案卷的預算（D-111）
        specs.append(("get_life_month", {}, True))
    if finished:
        specs.append(("get_life_review", {}, True))
    if (trigger or "chat") == "chat" and len(message.strip()) >= 4:
        specs.append(("search_docs", {"query": message, "k": top_k}, True))
    bound = {"cap": cap, "caller": "coordinator", "user_id": profile_id}
    run_specs(caller, specs, bound, ctx, next_ref, tool_timeout_s, search_timeout_s, top_k)
    if not started:
        ctx.notes.append(NOT_STARTED_NOTE)
    elif finished:
        ctx.notes.append(YEAR_END_NOTE)
    elif is_daily:
        view = daily.today(profile_id)
        ctx.notes.append(DAY_NOTE.format(d=view.state.day, date=view.log.date_label if view.log else "還沒開始第 1 天"))
    else:
        ctx.notes.append(MONTH_NOTE.format(n=len(life.history(profile_id)) + 1))
    if trigger == "step_feedback":
        ctx.notes.append(FEEDBACK_NOTE)
    elif trigger in TRIGGER_NOTES:
        ctx.notes.append(TRIGGER_NOTES[trigger])
    if ctx.skipped:
        ctx.notes.append("部分資料暫時無法取得（" + "、".join(ctx.skipped) + "），不要猜測這些資料。")
    ctx.blind_terms, ctx.blind_replacements = life.load_market().blind_terms()
    return ctx


def fallback_text(records: list) -> str | None:
    """模擬財務人生的 FALLBACK：列出客戶資料表的主要比例；沒有資料時回傳 None（改用一般的模板）。"""
    sheet = next((r.result.data for r in records if r.tool == "get_fact_sheet" and r.result.status == "ok"), None)
    if not sheet:
        return None
    parts = []
    if sheet.get("emergency_months") is not None:
        parts.append(f"預備金約 {sheet['emergency_months']:.1f} 個月")
    if sheet.get("savings_rate") is not None:
        parts.append(f"儲蓄率 {sheet['savings_rate'] * 100:.1f}%")
    parts.append("還有高利負債" if sheet.get("has_high_interest_debt") else "沒有高利負債")
    return "我暫時無法產生說明，以下是系統算出的數字：" + "；".join(parts) + "。本月的選擇由你決定，可以先看看畫面上的卡片與行情。"
