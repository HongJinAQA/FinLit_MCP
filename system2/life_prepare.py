"""Coordinator 的 plan 模式最後一步（模擬財務人生，flow.LIFE_STEP）：預先呼叫、允許清單、步驟說明與盲測詞
（docs/spec/architecture_life.md 第 13 節）。
"""

from pathlib import PurePath

from shared.life import daily_service as daily
from shared.life import service as life
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP, display_no
from system2.mcp_client import ToolCaller
from system2.plan_prepare import TRIGGER_NOTES, PlanContext, run_specs

BASE_TOOLS = ["validate_plan_profile", "search_docs", "get_plan_summary", "plan_cashflow", "plan_emergency_fund",
              "plan_debt_payoff", "get_fact_sheet", "get_life_month", "get_life_day", "get_behaviors"]
SHOWN_STEP = display_no(LIFE_STEP)   # 畫面上的步驟編號
MONTH_NOTE = (f"使用者在第 {SHOWN_STEP} 步「模擬財務人生」的" + "第 {n} 個月。依本月卡片、行情與他的計畫，說明各選項對現金、"
              "預備金與負債的影響，讓他自己決定。")
DAY_NOTE = (f"使用者在第 {SHOWN_STEP} 步「模擬財務人生」的" + "第 {d} 天（{date}）。依 get_life_day 今天發生的事、"
            "待選擇的事件與他的計畫，說明各選項對現金、預備金與負債的影響，讓他自己決定。")
OPTIONS_NOTE = ("get_life_day 的 after_options 是系統試算各選項當天執行後的狀態（emergency_months 為預備金月數，cash 為現金，"
                "goal 為目標儲蓄，_change 為和現在的差額）。說到選項對預備金或現金的影響時，直接引用這些數字，不要自己計算或估計；沒有列出時不要寫數字。")
MEETING_NOTE = (f"使用者在第 {SHOWN_STEP} 步「模擬財務人生」的" + "第 {d} 天，正在開第 {q} 次季度會議，要決定維持或調整計畫，"
                "並寫下理由。依 get_quarter_review 說明哪些要求符合、哪些項目和計畫有落差，再問他打算維持還是調整、理由是什麼；"
                "不要說應該維持或應該調整。")
SELF_MEETING_NOTE = (f"使用者在第 {SHOWN_STEP} 步「模擬財務人生」的" + "第 {d} 天，正在做第 {q} 次季度自我檢視，要決定維持或調整"
                     "自己的計畫，並寫下理由。依 get_quarter_review 說明哪些項目和計畫有落差，再問他打算維持還是調整、理由是什麼；"
                     "不要說應該維持或應該調整。")
NOT_STARTED_NOTE = (f"使用者在第 {SHOWN_STEP} 步「模擬財務人生」，還沒開始模擬：說明接下來 365 天會怎麼進行"
                    "（每天自動前進、遇到選擇會暫停、可以隨時暫停調整），並請他確認計畫 v1。")
YEAR_END_NOTE = "使用者已過完這一年，正在看年終資產盤點。依 get_life_review 的燈號與行為紀錄帶他複盤，不要更改評等。"
COUNTERFACTUAL_NOTE = ("觸發方式：counterfactual。使用者在年終回顧按了「如果當初…」：第 {d} 天的「{title}」原本選「{original}」，"
                       "想知道改選「{new}」會怎樣。依 replay_counterfactual 的結果說明兩條路線在年終指標上的差額，並說明有幾天的"
                       "事件因此不同、有哪些操作被跳過；不要說哪個選擇比較好。")
FEEDBACK_NOTE = ("觸發方式：step_feedback。使用者剛在畫面上做了今天的選擇，內容在 <user_message>；"
                 "說明這個選擇對現金、預備金與負債的影響，再問一個問題，不要評斷對錯。")


def counterfactual_timeout() -> float:
    """config 的 life.counterfactual_timeout_s（讀不到設定時為 10 秒，D-117）。"""
    try:
        from shared.config import load_config

        return load_config().life.counterfactual_timeout_s
    except Exception:  # noqa: BLE001 — 設定讀不到時用預設值
        return 10.0


def counterfactual_enabled() -> bool:
    """config 的 life.counterfactual_tool（讀不到設定時為 True）；false 只給展示腳本拿掉平行人生的工具（D-105）。"""
    try:
        from shared.config import load_config

        return load_config().life.counterfactual_tool
    except Exception:  # noqa: BLE001
        return True


def coach_prompt(profile_id: str, default: str, client: str, own: str | None = None) -> str:
    """第 6 步教練的提示詞檔（architecture_client.md 第 6 節）：客戶的模擬用 client（版本 2，或還沒開始）；
    self 模式的版本 2（或還沒開始）用 own（D-214 的 self 版；省略或核准前與 default 相同）；版本 1 的舊存檔用 default。"""
    own = own or default
    if life.started(profile_id):
        if life.engine_version(profile_id) < 2:
            return default
        return client if life.profile_of(profile_id).is_client else own
    profile = plan_service.load_profile(profile_id)
    return client if profile is not None and profile.is_client else own


def prompt_version(profile_id: str) -> str | None:
    """寫進 turns 的提示詞版本：第 6 步實際使用的提示詞檔名（例如 life-coach-v3）；讀不到設定或資料時為 None。"""
    try:
        from shared.config import load_config

        settings = load_config().life
        file = coach_prompt(profile_id, settings.coach_prompt_file, settings.client_coach_prompt_file,
                            settings.self_coach_prompt_file)
    except Exception:  # noqa: BLE001 — 紀錄用，失敗時沿用 plan 的版本
        return None
    return PurePath(file).stem.replace("_", "-")


def allowed_tools(levels: list[str], finished: bool = False, meeting_due: bool = False) -> list[str]:
    """模擬財務人生開放給 LLM 的工具；季度會議到期後加上 get_quarter_review，年終後加上 get_life_review 與
    replay_counterfactual（設定關閉時不加），有 R 時加上 get_plan_raw。不開放 propose_plan_update。"""
    tools = list(BASE_TOOLS)
    if meeting_due:
        tools.append("get_quarter_review")
    if finished:
        tools.append("get_life_review")
        if counterfactual_enabled():
            tools.append("replay_counterfactual")
    if "R" in levels:
        tools.append("get_plan_raw")
    return tools


def prepare_life(caller: ToolCaller, profile_id: str, message: str, trigger: str | None, cap: str,
                 levels: list[str], next_ref: int, tool_timeout_s: float, search_timeout_s: float,
                 top_k: int = 3, counterfactual: dict | None = None) -> PlanContext:
    """模擬財務人生的 PREPARE：客戶資料表 → 本月狀況 →（年終後）年終盤點 →（平行人生）重跑比較 →（聊天）知識檢索；
    依固定順序編號。季度會議待處理時，以 get_quarter_review 取代當天的狀況（architecture_client.md 第 2.6 節）。trigger 為 counterfactual 時預先呼叫 replay_counterfactual，結果放進答案卷給 A3 比對（D-104）。
    過完一年後（平行人生以外）不預先呼叫客戶資料表（D-146）。"""
    started = life.started(profile_id)
    finished = started and life.finished(profile_id)
    is_daily = started and daily.is_daily(profile_id)
    view = daily.today(profile_id) if is_daily and not finished else None
    meeting = view.state.meeting if view is not None else None
    ctx = PlanContext(step=LIFE_STEP, allowed_tools=allowed_tools(levels, finished, daily.meeting_due(profile_id)))
    specs: list[tuple] = []
    asks = trigger == "counterfactual" and finished and counterfactual is not None and counterfactual_enabled()
    if not finished or asks:
        # 過完一年後的聊天不預先呼叫客戶資料表：它的行為紀錄和年終盤點重複，加上知識檢索會超過答案卷的預算，
        # 教練一律降級（D-146）；需要時教練仍可自己呼叫 get_fact_sheet（在允許清單中）
        specs.append(("get_fact_sheet", {}, True))
    if meeting is not None:
        specs.append(("get_quarter_review", {}, True))
        if view is not None and view.state.pending is not None:
            # 會議當天還有選擇題（例如第 3 個月的卡片）：使用者也可能在問那一題
            specs.append(("get_life_day", {}, True))
    elif is_daily and not finished:
        specs.append(("get_life_day", {}, True))
    elif started and not is_daily:
        # 每日人生過完一年後不再預先呼叫本月狀況：月份是舊的每月模擬用的，和年終盤點一起放會超過答案卷的預算（D-111）
        specs.append(("get_life_month", {}, True))
    if finished and not asks:
        # 平行人生不預先呼叫本月狀況與年終盤點：replay_counterfactual 已含兩條路線的年終指標，
        # 四筆結果會超過答案卷的預算（D-110）
        specs.append(("get_life_review", {}, True))
    if asks:
        assert counterfactual is not None
        specs.append(("replay_counterfactual", {"day": int(counterfactual["day"]),
                                                "option_id": str(counterfactual["option_id"])}, True))
    if (trigger or "chat") == "chat" and len(message.strip()) >= 4:
        specs.append(("search_docs", {"query": message, "k": top_k}, True))
    bound = {"cap": cap, "caller": "coordinator", "user_id": profile_id}
    run_specs(caller, specs, bound, ctx, next_ref, tool_timeout_s, search_timeout_s, top_k,
              budgets={"replay_counterfactual": max(tool_timeout_s, counterfactual_timeout())})
    if not started:
        ctx.notes.append(NOT_STARTED_NOTE)
    elif finished:
        ctx.notes.append(YEAR_END_NOTE)
    elif meeting is not None and view is not None:
        note = MEETING_NOTE if life.profile_of(profile_id).is_client else SELF_MEETING_NOTE    # 第 13.8 節
        ctx.notes.append(note.format(d=view.state.day, q=meeting))
    elif view is not None:
        ctx.notes.append(DAY_NOTE.format(d=view.state.day, date=view.log.date_label if view.log else "還沒開始第 1 天"))
    else:
        ctx.notes.append(MONTH_NOTE.format(n=len(life.history(profile_id)) + 1))
    if view is not None and view.state.pending is not None:
        ctx.notes.append(OPTIONS_NOTE)
    ctx.allow_restated = started and life.profile_of(profile_id).is_client
    note = _counterfactual_note(ctx.records) if asks else None
    if note:
        ctx.notes.append(note)
    if trigger == "step_feedback":
        ctx.notes.append(FEEDBACK_NOTE)
    elif trigger in TRIGGER_NOTES:
        ctx.notes.append(TRIGGER_NOTES[trigger])
    if ctx.skipped:
        ctx.notes.append("部分資料暫時無法取得（" + "、".join(ctx.skipped) + "），不要猜測這些資料。")
    ctx.blind_terms, ctx.blind_replacements = life.load_market().blind_terms()
    return ctx


def fallback_text(records: list) -> str | None:
    """模擬財務人生的 FALLBACK：列出客戶資料表的主要比例；年終後沒有客戶資料表時列出年終燈號（D-146）；
    都沒有時回傳 None（改用一般的模板）。"""
    sheet = next((r.result.data for r in records if r.tool == "get_fact_sheet" and r.result.status == "ok"), None)
    if not sheet:
        return _review_fallback(records)
    parts = []
    if sheet.get("emergency_months") is not None:
        parts.append(f"預備金約 {sheet['emergency_months']:.1f} 個月")
    if sheet.get("savings_rate") is not None:
        parts.append(f"儲蓄率 {sheet['savings_rate'] * 100:.1f}%")
    parts.append("還有高利負債" if sheet.get("has_high_interest_debt") else "沒有高利負債")
    return "我暫時無法產生說明，以下是系統算出的數字：" + "；".join(parts) + "。本月的選擇由你決定，可以先看看畫面上的卡片與行情。"


LIGHT_WORDS: dict[str, str] = {"green": "綠燈", "yellow": "黃燈", "red": "紅燈"}


def _review_fallback(records: list) -> str | None:
    """年終盤點的 FALLBACK：只列各項指標的燈號（不含金額）；沒有年終盤點時回傳 None。"""
    review = next((r.result.data for r in records if r.tool == "get_life_review" and r.result.status == "ok"), None)
    items = [i for i in (review or {}).get("indicators", []) if isinstance(i, dict) and i.get("light") in LIGHT_WORDS]
    if not items:
        return None
    lights = "；".join(f"{i.get('label', i.get('key', ''))}{LIGHT_WORDS[i['light']]}" for i in items)
    return f"我暫時無法產生說明，以下是系統算出的年終燈號：{lights}。可以先看看畫面上的年終資產盤點。"



def _counterfactual_note(records: list) -> str | None:
    """平行人生的步驟說明：事件與兩個選項的文字取自預先呼叫的工具結果（沒有 R 時已去掉金額）；工具失敗時為 None。"""
    rec = next((r for r in records if r.tool == "replay_counterfactual" and r.result.status == "ok"), None)
    if rec is None:
        return None
    data = rec.result.data
    return COUNTERFACTUAL_NOTE.format(d=data["day"], title=data["event"], original=data["original_choice"],
                                      new=data["new_choice"])
