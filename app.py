"""FinLit 理財助教的 Streamlit 介面；只負責畫面，所有回答都透過 shared/entry.py（架構書 v3 第 5.12 節）。

側欄切換三種模式：
- 知識問答：交給 entry.answer()；System 2 的回答在下方列出系統產生的引用。
- 投資練習：帳戶、試算、成交與前進回合都交給 shared.sim.engine，畫面上的數字全部來自引擎；
  教練回覆交給 entry.coach_reply()。
- 查證：貼上貼文，交給 entry.verify_post()；System 2 逐句標註紅黃綠並可展開依據，System 1 只顯示文字。
config 的 ui.dev_switch 為 true 時，側欄「開發用」可切換 S1／S2（預設為 config 的 system）。

啟動方式（專案根目錄）：.venv\\Scripts\\python.exe -m streamlit run app.py
"""

import uuid
from typing import Literal

import streamlit as st
from pydantic import BaseModel

from shared import db, entry
from shared.config import ConfigError, load_config
from shared.schemas import Citation, ClaimVerdict, Turn, VerifyResult
from shared.sim import engine
from shared.sim.exercises import display_month, display_name, list_exercises, validate_exercise
from shared.sim.history import MarketData
from shared.sim.models import CASH_CODE, AccountState, Event, Exercise, Order, Snapshot, TradePreview
from shared.sim.strategies import compare_strategies

DEMO_USERS = ["demo-ya", "demo-che"]
QUOTA_MESSAGE = "今日免費額度已用完，請於台灣時間早上 8 點後再試。"
MODES = ["知識問答", "投資練習", "查證"]
SYSTEMS = ["S1", "S2"]
SYSTEM_TITLES = {"S1": "System 1", "S2": "System 2"}
LABEL_COLORS: dict[str, str] = {"red": "red", "yellow": "yellow", "green": "green"}
LABEL_NAMES: dict[str, str] = {"red": "紅：有詐騙特徵或與資料不符", "yellow": "黃：無法確認", "green": "綠：有依據"}
_MD_SPECIAL = "\\`*_[]$~"

SIM_BANNER = "模擬練習，使用虛擬資金與歷史資料，不構成投資建議。"
IMPORT_COMMAND = r".venv\Scripts\python.exe scripts\import_history.py --dir tests\fixtures\history_demo"
SIDE_LABELS: dict[str, str] = {"buy": "買進", "sell": "賣出"}
EVENT_LABELS: dict[str, str] = {"fraud_message": "可疑訊息", "news": "市場新聞"}
STRATEGY_EXERCISES = {"ex01"}   # 揭曉時另外顯示單筆與定期定額比較的練習
STRATEGY_LABELS: dict[str, str] = {"lump_sum": "單筆投入", "dca": "定期定額"}
CoachTrigger = Literal["chat", "pre_trade", "round_review"]


class ChatMessage(BaseModel):
    """畫面上的一則訊息；助教訊息另外帶引用段落、使用的市場資料與耗時。"""

    role: Literal["user", "assistant"]
    content: str
    sources: list[str] = []
    market_codes: list[str] = []
    market_text: str = ""  # 實際放進提示詞的市場資料文字
    latency_ms: int | None = None
    ok: bool = True        # 助教回答是否成功；失敗的那一輪不送進對話歷史
    citations: list[str] = []   # System 2 由系統產生的引用（已排成顯示文字）；System 1 為空


def dev_settings() -> tuple[bool, str]:
    """回傳（是否顯示開發用 S1／S2 切換, 預設系統）；讀不到設定時不顯示切換、預設 S1。"""
    try:
        cfg = load_config()
    except ConfigError:
        return False, "S1"
    return cfg.ui.dev_switch, cfg.system


def citation_text(citation: Citation) -> str:
    """把一筆引用排成顯示文字：[編號] 標題（版本日期或資料日期）來源網址。"""
    text = f"[{citation.no}] {citation.title}"
    if citation.version_date:
        text += f"（版本日期 {citation.version_date}）"
    elif citation.data_date:
        text += f"（資料日期 {citation.data_date}）"
    if citation.source_url:
        text += f" {citation.source_url}"
    return text


def render_citations(citations: list[str]) -> None:
    """在回答下方列出引用；沒有引用（System 1）時不顯示（架構書 v3 第 5.11 節）。"""
    if citations:
        st.markdown("**引用**\n\n" + "\n".join(f"- {escape_md(line)}" for line in citations))


def new_session() -> None:
    """開始新的對話：產生新的 session_id 並清空訊息。"""
    st.session_state.session_id = uuid.uuid4().hex
    st.session_state.messages = []


def history_turns(messages: list[ChatMessage]) -> list[Turn]:
    """把畫面訊息轉成送給 answer() 的歷史；只保留回答成功的一問一答。"""
    turns: list[Turn] = []
    for question, reply in zip(messages[::2], messages[1::2]):
        if reply.ok:
            turns.append(Turn(role="user", content=question.content))
            turns.append(Turn(role="assistant", content=reply.content))
    return turns


def render(message: ChatMessage) -> None:
    """顯示一則訊息；助教訊息下方加上可收合的引用段落與耗時，以及使用的市場資料。

    市場資料抓取失敗時不在畫面上提示（System 1 不讓使用者知道），只會看到（無）。
    """
    with st.chat_message(message.role):
        # Streamlit 會把成對的 $ 當成 LaTeX，金額會被吃掉，所以先跳脫
        st.markdown(message.content.replace("$", "\\$"))
        render_citations(message.citations)
        if message.role == "assistant" and message.latency_ms is not None:
            with st.expander("引用段落與耗時"):
                if message.sources:
                    st.markdown("\n".join(f"- {source}" for source in message.sources))
                else:
                    st.markdown("（沒有引用段落）")
                st.caption(f"耗時 {message.latency_ms / 1000:.1f} 秒")
            with st.expander("使用的市場資料"):
                if message.market_codes or message.market_text:
                    st.markdown(f"代號：{'、'.join(message.market_codes) or '（無）'}")
                    st.code(message.market_text or "（無）", language=None, wrap_lines=True)
                else:
                    st.markdown("（無）")


def qa_page(user_id: str, system: str) -> None:
    """畫出知識問答頁並處理一次提問；system 為 S1 或 S2。"""
    st.title("FinLit 理財助教")
    st.caption(f"{SYSTEM_TITLES[system]} · 教育用途，不提供個人化投資建議")

    for message in st.session_state.messages:
        render(message)

    question = st.chat_input("輸入理財問題…")
    if not question:
        return

    history = history_turns(st.session_state.messages)
    asked = ChatMessage(role="user", content=question)
    st.session_state.messages.append(asked)
    render(asked)

    with st.spinner("助教思考中…"):
        result = entry.answer(user_id, question, history, st.session_state.session_id, system=system)

    quota_used_up = result.error is not None and result.error.startswith("QuotaExceededError")
    reply = ChatMessage(
        role="assistant",
        content=QUOTA_MESSAGE if quota_used_up else result.text,
        sources=[f"{chunk.title}（{chunk.chunk_id}）" for chunk in result.retrieved],
        market_codes=result.market_codes,
        market_text=result.market_text,
        latency_ms=result.latency_ms,
        ok=result.error is None,
        citations=[citation_text(c) for c in result.citations],
    )
    st.session_state.messages.append(reply)
    render(reply)


# ---------- 投資練習 ----------


class Flash(BaseModel):
    """按鈕動作後，要在下一次畫面顯示一次的訊息。"""

    kind: Literal["success", "error", "info"]
    text: str


class PendingPreview(BaseModel):
    """最近一次「試算」的結果；只在同一帳戶、同一回合時顯示。"""

    account_id: int
    round_no: int
    orders: list[Order]
    preview: TradePreview


def escape_md(text: str) -> str:
    """跳脫 Markdown 中的 $，避免 Streamlit 把金額當成 LaTeX。"""
    return text.replace("$", "\\$")


def _flash(kind: Literal["success", "error", "info"], text: str) -> None:
    """加入一則下一次畫面要顯示的訊息。"""
    st.session_state.setdefault("sim_flash", []).append(Flash(kind=kind, text=text))


def _show_flash() -> None:
    """顯示並清除待顯示的訊息。"""
    for flash in st.session_state.pop("sim_flash", []):
        getattr(st, flash.kind)(escape_md(flash.text))


def missing_history(exercise: Exercise, market: MarketData) -> list[str]:
    """以引擎的練習驗證檢查歷史行情是否已匯入；回傳問題清單（空清單代表齊全）。"""
    if not market.months():
        return ["資料庫中沒有任何歷史行情"]
    return validate_exercise(exercise, market)


def holding_rows(exercise: Exercise, snapshot: Snapshot) -> list[dict[str, str]]:
    """把 Snapshot 的持股與現金轉成持股表的列（標的、股數、現價、市值、權重）；標的用顯示名稱。"""
    rows = [
        {
            "標的": display_name(exercise, h.code),
            "股數": f"{h.shares:,}",
            "現價": f"{h.price:,.2f}",
            "市值": f"{h.value:,}",
            "權重": f"{h.weight:.1%}",
        }
        for h in snapshot.holdings
    ]
    rows.append(
        {
            "標的": display_name(exercise, CASH_CODE),
            "股數": "",
            "現價": "",
            "市值": f"{snapshot.cash:,}",
            "權重": f"{snapshot.weights.get(CASH_CODE, 0.0):.1%}",
        }
    )
    return rows


def preview_rows(exercise: Exercise, preview: TradePreview) -> list[dict[str, str]]:
    """把 TradePreview 的每筆試算轉成表格的列；標的用顯示名稱。"""
    return [
        {
            "標的": display_name(exercise, line.code),
            "買賣": SIDE_LABELS[line.side],
            "股數": f"{line.shares:,}",
            "成交價": f"{line.price:,.2f}" if line.ok else "",
            "成交金額": f"{line.amount:,}",
            "手續費": f"{line.fee:,}",
            "證交稅": f"{line.tax:,}",
            "現金變動": f"{line.cash_change:+,}",
            "可執行": "是" if line.ok else "否",
            "原因": line.reason or "",
        }
        for line in preview.lines
    ]


def format_weights(exercise: Exercise, weights: dict[str, float]) -> str:
    """把權重轉成「名稱 百分比」的文字，現金放在最後。"""
    codes = [code for code in exercise.instruments if code != CASH_CODE and code in weights] + [CASH_CODE]
    return "、".join(f"{display_name(exercise, code)} {weights.get(code, 0.0):.1%}" for code in codes)


def mask_codes(exercise: Exercise, text: str) -> str:
    """把引擎錯誤訊息中的真實代號換成顯示名稱（盲測時不得出現真實代號）。"""
    for code in exercise.instruments:
        if code != CASH_CODE:
            text = text.replace(code, display_name(exercise, code))
    return text


def _form_order(exercise_id: str) -> Order:
    """讀出下單表單目前的內容。"""
    return Order(
        code=st.session_state[f"sim_code_{exercise_id}"],
        side=st.session_state[f"sim_side_{exercise_id}"],
        shares=int(st.session_state[f"sim_shares_{exercise_id}"]),
    )


def on_start(user_id: str, exercise_id: str, system: str) -> None:
    """「開始練習」「重新開始」：建立新的練習帳戶（起始月份由引擎從選項中隨機決定）；帳戶記錄所屬系統。"""
    try:
        engine.create_account(user_id, exercise_id, system)
    except (KeyError, ValueError, engine.SimError) as exc:
        _flash("error", f"無法建立帳戶：{exc}")
        return
    st.session_state.sim_preview = None
    _flash("success", "已建立新的練習帳戶。")


def on_preview(account_id: int, exercise: Exercise) -> None:
    """「試算」：請引擎試算目前表單的下單，不改變帳戶；之後觸發教練 pre_trade。"""
    orders = [_form_order(exercise.id)]
    try:
        state = engine.get_account(account_id)
        preview = engine.preview_trade(account_id, orders)
    except (KeyError, ValueError, engine.SimError) as exc:
        _flash("error", mask_codes(exercise, f"試算失敗：{exc}"))
        return
    st.session_state.sim_preview = PendingPreview(
        account_id=account_id, round_no=state.current_round, orders=orders, preview=preview
    )
    st.session_state.sim_coach_trigger = "pre_trade"


def on_execute(account_id: int, exercise: Exercise) -> None:
    """「確認下單」：請引擎成交目前表單的下單；不可執行時帳戶不變並顯示原因。"""
    order = _form_order(exercise.id)
    try:
        result = engine.execute_trades(account_id, [order])
    except (KeyError, ValueError, engine.SimError) as exc:
        _flash("error", mask_codes(exercise, f"下單失敗：{exc}"))
        return
    st.session_state.sim_preview = None
    if not result.ok:
        _flash("error", mask_codes(exercise, f"無法成交：{result.reason}"))
        return
    for line in result.lines:
        _flash(
            "success",
            f"已成交：{SIDE_LABELS[line.side]} {display_name(exercise, line.code)} {line.shares:,} 股，"
            f"成交價 {line.price:,.2f} 元，成交金額 {line.amount:,} 元，手續費 {line.fee:,} 元，"
            f"證交稅 {line.tax:,} 元",
        )


def on_advance(account_id: int) -> None:
    """「下一回合」：請引擎結束本回合並前進；之後觸發教練 round_review。"""
    try:
        snapshot = engine.advance_round(account_id)
    except (KeyError, ValueError, engine.SimError) as exc:
        _flash("error", f"無法前進回合：{exc}")
        return
    st.session_state.sim_preview = None
    st.session_state.sim_coach_trigger = "round_review"
    _flash(
        "info",
        f"{display_month(snapshot.round_no)}結束：市值 {snapshot.value:,} 元，"
        f"累積報酬率 {snapshot.cum_return:.2%}",
    )


def render_event(event: Event) -> None:
    """顯示一張事件卡片：可疑訊息用警告樣式，市場新聞用一般樣式。"""
    label = EVENT_LABELS[event.type]
    sender = f"｜{event.sender}" if event.sender else ""
    text = f"**{label}**{sender}\n\n{event.text.strip()}"
    if event.type == "fraud_message":
        st.warning(escape_md(text))
    else:
        st.info(escape_md(text))


def render_account(exercise: Exercise, snapshot: Snapshot) -> None:
    """帳戶面板：回合與月份、現金、持股表、市值、累積報酬率、最大跌幅；數字都來自引擎的 Snapshot。"""
    st.subheader(f"{display_month(snapshot.round_no)}（共 {exercise.rounds} 個月）")
    columns = st.columns(4)
    columns[0].metric("現金", f"{snapshot.cash:,} 元")
    columns[1].metric("市值", f"{snapshot.value:,} 元")
    columns[2].metric("累積報酬率", f"{snapshot.cum_return:.2%}")
    columns[3].metric("最大跌幅", f"{snapshot.max_drawdown:.2%}")
    st.dataframe(holding_rows(exercise, snapshot), hide_index=True)
    notes = [f"投入本金 {snapshot.invested:,} 元", f"累計交易成本 {snapshot.costs_total:,} 元"]
    if snapshot.contribution:
        notes.append(f"本月定期投入 {snapshot.contribution:,} 元")
    notes += [
        f"{display_name(exercise, s.code)} 一股分割為 {s.ratio} 股（{s.shares_before:,} → {s.shares_after:,} 股）"
        for s in snapshot.splits
    ]
    notes += [f"{display_name(exercise, d.code)} 股利入帳 {d.amount:,} 元" for d in snapshot.dividends]
    st.caption("；".join(notes))


def render_preview(exercise: Exercise, pending: PendingPreview) -> None:
    """顯示引擎的試算結果（TradePreview）。"""
    preview = pending.preview
    st.markdown("**試算結果**")
    if preview.lines:
        st.dataframe(preview_rows(exercise, preview), hide_index=True)
    st.markdown(
        f"手續費合計 {preview.fee_total:,} 元｜證交稅合計 {preview.tax_total:,} 元｜"
        f"下單後現金 {preview.cash_after:,} 元"
    )
    st.markdown(f"下單後權重：{format_weights(exercise, preview.weights_after)}")
    if not preview.ok:
        st.error(escape_md(mask_codes(exercise, f"無法執行：{preview.reason}")))


def render_order_form(exercise: Exercise, account_id: int, month: str, market: MarketData) -> None:
    """下單表單：標的、買或賣、股數；「試算」只試算，「確認下單」才成交。"""
    st.subheader("下單")
    codes = [code for code in exercise.instruments if code != CASH_CODE]
    st.caption(
        "本月收盤價："
        + "、".join(f"{display_name(exercise, code)} {market.price(code, month):,.2f} 元" for code in codes)
    )
    st.selectbox(
        "標的", codes, key=f"sim_code_{exercise.id}", format_func=lambda code: display_name(exercise, code)
    )
    st.radio(
        "買或賣", ["buy", "sell"], key=f"sim_side_{exercise.id}",
        format_func=lambda value: SIDE_LABELS[value], horizontal=True,
    )
    st.number_input("股數", min_value=1, value=100, step=1, key=f"sim_shares_{exercise.id}")
    left, right = st.columns(2)
    left.button("試算", key="sim_preview_btn", on_click=on_preview, args=(account_id, exercise))
    right.button("確認下單", key="sim_execute_btn", on_click=on_execute, args=(account_id, exercise))


def render_reveal(exercise: Exercise, state: AccountState, market: MarketData) -> None:
    """揭曉（帳戶結束後才顯示）：代稱對照真實代號與名稱、實際期間；ex01 另外顯示兩種策略的比較。"""
    st.subheader("揭曉")
    end_month = engine.round_month(state, exercise.rounds)
    st.markdown(f"實際期間：{state.start_month} 至 {end_month}")
    rows = []
    for code in exercise.instruments:
        if code == CASH_CODE:
            continue
        try:
            name = market.instrument(code).name
        except KeyError:
            name = ""
        rows.append({"代稱": display_name(exercise, code), "代號": code, "名稱": name})
    st.dataframe(rows, hide_index=True)

    if exercise.id not in STRATEGY_EXERCISES:
        return
    code = next(code for code in exercise.instruments if code != CASH_CODE)
    try:
        comparison = compare_strategies(code, state.start_month, exercise.rounds, exercise.initial_cash)
    except (KeyError, ValueError) as exc:
        st.error(f"策略比較失敗：{exc}")
        return
    st.markdown(f"**同一期間的兩種策略（總金額 {comparison.total_amount:,} 元）**")
    st.dataframe(
        [
            {
                "策略": STRATEGY_LABELS[result.name],
                "股數": f"{result.shares:,}",
                "剩餘現金": f"{result.cash_left:,}",
                "期末市值": f"{result.final_value:,}",
                "平均成本": f"{result.avg_cost:,.2f}" if result.avg_cost is not None else "",
                "累積報酬率": f"{result.cum_return:.2%}",
                "最大跌幅": f"{result.max_drawdown:.2%}",
                "交易成本": f"{result.total_cost:,}",
            }
            for result in (comparison.lump_sum, comparison.dca)
        ],
        hide_index=True,
    )


def coach_panel(
    user_id: str,
    account_id: int,
    trigger: CoachTrigger | None,
    pending_orders: list[Order] | None = None,
    system: str = "S1",
) -> None:
    """教練聊天區：顯示這個帳戶的教練對話，並依觸發方式請教練回覆。

    - trigger 為 "pre_trade"（剛按「試算」，pending_orders 為試算的下單）或 "round_review"（剛按「下一回合」）
      時自動請教練回覆，學生訊息留空，由 coach_reply() 補上預設文字；
    - 聊天框送出訊息時以 trigger="chat" 呼叫。
    System 1 的教練數字是它自己推算的；和上方帳戶面板（引擎的真實數字）不一致，就是 System 1 的缺陷。
    """
    st.divider()
    st.subheader("教練")
    key = f"coach_messages_{account_id}"
    messages: list[ChatMessage] = st.session_state.setdefault(key, [])
    session_id = st.session_state.setdefault(f"coach_session_{account_id}", uuid.uuid4().hex)

    question = st.chat_input("問教練…", key="coach_input")
    if trigger in ("pre_trade", "round_review"):
        _coach(user_id, account_id, session_id, messages, trigger, "", pending_orders, system)
    if question:
        _coach(user_id, account_id, session_id, messages, "chat", question, None, system)
    for message in messages:
        render(message)


def _coach(
    user_id: str,
    account_id: int,
    session_id: str,
    messages: list[ChatMessage],
    trigger: CoachTrigger,
    text: str,
    pending_orders: list[Order] | None,
    system: str = "S1",
) -> None:
    """呼叫教練並把學生訊息與教練回覆加入對話；額度用完時顯示固定提示。"""
    label = {"pre_trade": "（試算）", "round_review": "（回合回顧）"}.get(trigger, text)
    history = history_turns(messages)
    with st.spinner("教練思考中…"):
        result = entry.coach_reply(user_id, session_id, account_id, trigger, text, history, pending_orders,
                                   system=system)
    quota_used_up = result.error is not None and result.error.startswith("QuotaExceededError")
    messages.append(ChatMessage(role="user", content=label))
    messages.append(ChatMessage(role="assistant", content=QUOTA_MESSAGE if quota_used_up else result.text,
                                ok=result.error is None,
                                citations=[citation_text(c) for c in result.citations]))


def practice_page(user_id: str, system: str = "S1") -> None:
    """畫出投資練習頁：選擇練習、事件卡片、帳戶面板、下單表單、下一回合、揭曉與教練區；帳戶依 system 分開。"""
    st.title("FinLit 投資練習")
    st.warning(SIM_BANNER)

    try:
        exercises = {exercise.id: exercise for exercise in list_exercises()}
    except (OSError, ValueError) as exc:
        st.error(f"讀取練習失敗：{exc}")
        return
    if not exercises:
        st.error("找不到任何練習（exercises/*.yaml）。")
        return
    exercise_id = st.selectbox(
        "選擇練習", list(exercises), key="sim_exercise",
        format_func=lambda key: f"{key} {exercises[key].title}",
    )
    exercise = exercises[exercise_id]
    with st.expander("練習說明"):
        st.markdown(escape_md(exercise.intro))
        st.markdown("學習目標：\n" + "\n".join(f"- {escape_md(goal)}" for goal in exercise.learning_goals))

    market = MarketData.from_db()
    problems = missing_history(exercise, market)
    if problems:
        # 問題內容含真實代號與年月，盲測時不顯示細節，只顯示問題數
        st.error(
            f"這個練習需要的歷史行情不完整（共 {len(problems)} 個問題）。"
            f"請先在專案根目錄執行：\n\n`{IMPORT_COMMAND}`"
        )
        return

    _show_flash()
    account_id = db.find_sim_account(user_id, exercise.id, system)
    if account_id is None:
        st.button("開始練習", key="sim_start_btn", on_click=on_start, args=(user_id, exercise.id, system))
        return

    try:
        state = engine.get_account(account_id)
        snapshot = engine.live_snapshot(account_id)
    except (KeyError, ValueError, engine.SimError) as exc:
        st.error(
            f"讀取帳戶失敗：{escape_md(mask_codes(exercise, str(exc)))}。"
            f"若是歷史行情不完整，請先在專案根目錄執行：\n\n`{IMPORT_COMMAND}`"
        )
        return

    if state.status == "active":
        for event in engine.round_events(exercise, state.current_round):
            render_event(event)
    render_account(exercise, snapshot)

    if state.status == "finished":
        st.success("練習已完成，以上是最後一個月的結果。")
        render_reveal(exercise, state, market)
        st.button("重新開始", key="sim_restart_btn", on_click=on_start, args=(user_id, exercise.id, system))
    else:
        render_order_form(exercise, account_id, state.month, market)
        pending: PendingPreview | None = st.session_state.get("sim_preview")
        if pending and pending.account_id == account_id and pending.round_no == state.current_round:
            render_preview(exercise, pending)
        if state.current_round >= exercise.rounds:
            st.caption("這是最後一個月，按「下一回合」後練習結束。")
        st.button("下一回合", key="sim_next_btn", on_click=on_advance, args=(account_id,))

    trigger: CoachTrigger | None = st.session_state.pop("sim_coach_trigger", None)
    pending = st.session_state.get("sim_preview")
    pending_orders = pending.orders if trigger == "pre_trade" and pending else None
    coach_panel(user_id, account_id, trigger, pending_orders, system)


# ---------- 查證 ----------


def escape_inline(text: str) -> str:
    """跳脫 Markdown 特殊字元（含 [ ]），讓貼文原文可以放進 :color-background[...] 標色語法。"""
    return "".join(f"\\{char}" if char in _MD_SPECIAL else char for char in text).replace("\n", "  \n")


def highlight_post(post: str, claims: list[ClaimVerdict]) -> str:
    """把貼文中每個說法的片段依標註上底色（紅、黃、綠），其餘原文照常顯示；位置重疊的片段只標第一個。"""
    parts: list[str] = []
    cursor = 0
    for claim in sorted(claims, key=lambda c: (c.start, c.end)):
        start, end = claim.start, claim.end
        if start < cursor or not 0 <= start < end <= len(post):
            continue
        parts.append(escape_inline(post[cursor:start]))
        parts.append(f":{LABEL_COLORS[claim.label]}-background[{escape_inline(post[start:end])}]")
        cursor = end
    parts.append(escape_inline(post[cursor:]))
    return "".join(parts)


def render_claim(claim: ClaimVerdict, citations: list[Citation]) -> None:
    """一個說法的可展開區塊：標註、理由、依據（引用）與計算結果。"""
    with st.expander(f"{LABEL_NAMES[claim.label]}｜{claim.span}"):
        st.markdown(f"說法：{escape_md(claim.claim)}")
        if claim.reasons:
            st.markdown("理由：\n" + "\n".join(f"- {escape_md(reason)}" for reason in claim.reasons))
        by_ref = {c.ref: c for c in citations}
        evidence = [citation_text(by_ref[ref]) if ref in by_ref else f"工具結果 #{ref}" for ref in claim.evidence_refs]
        if evidence:
            st.markdown("依據：\n" + "\n".join(f"- {escape_md(line)}" for line in evidence))
        if claim.calc:
            st.markdown("計算：")
            st.json(claim.calc)


def render_verify(post: str, result: VerifyResult) -> None:
    """顯示查證結果：S2 有逐句標註時先顯示標色原文與各說法，再顯示整體說明、提示與引用。"""
    if result.error is not None and result.error.startswith("QuotaExceededError"):
        st.warning(QUOTA_MESSAGE)
        return
    if result.claims:
        st.subheader("逐句標註")
        st.markdown(highlight_post(post, result.claims))
        for claim in result.claims:
            render_claim(claim, result.citations)
    st.subheader("說明")
    st.markdown(escape_md(result.text))
    render_citations([citation_text(c) for c in result.citations])
    if result.tip:
        st.info(escape_md(result.tip))
    st.caption(f"耗時 {result.latency_ms / 1000:.1f} 秒")


def verify_page(user_id: str, system: str) -> None:
    """畫出查證頁：貼上貼文 → 按「查證」→ 顯示結果；結果保留到下一次查證。"""
    st.title("FinLit 貼文查證")
    st.caption(f"{SYSTEM_TITLES[system]} · 貼上社群貼文或私訊，看看哪些說法需要小心")
    post = st.text_area("貼文內容", key="verify_post", height=150)
    if st.button("查證", key="verify_btn"):
        if not post.strip():
            st.warning("請先貼上要查證的內容。")
        else:
            with st.spinner("查證中…"):
                result = entry.verify_post(user_id, post, uuid.uuid4().hex, system=system)
            st.session_state.verify_result = (post, result)
    saved: tuple[str, VerifyResult] | None = st.session_state.get("verify_result")
    if saved is not None:
        render_verify(*saved)


def main() -> None:
    """畫出側欄，並依模式畫出知識問答頁、投資練習頁或查證頁。"""
    st.set_page_config(page_title="FinLit 理財助教", page_icon="💰")
    if "session_id" not in st.session_state:
        new_session()

    show_switch, default_system = dev_settings()
    with st.sidebar:
        st.header("設定")
        mode = st.radio("模式", MODES, key="mode")
        user_id = st.radio("展示帳號", DEMO_USERS, key="user_id")
        if mode == MODES[0]:
            if st.button("清除對話"):
                new_session()
            st.caption(f"對話 ID：{st.session_state.session_id[:8]}")
        system = default_system
        if show_switch:
            with st.expander("開發用"):
                system = st.radio("系統", SYSTEMS, index=SYSTEMS.index(default_system), key="system_choice",
                                  horizontal=True)
                st.caption("切換後，知識問答、教練與查證都改走所選的系統；練習帳戶依系統分開。")

    if mode == MODES[1]:
        practice_page(user_id, system)
    elif mode == MODES[2]:
        verify_page(user_id, system)
    else:
        qa_page(user_id, system)


main()
