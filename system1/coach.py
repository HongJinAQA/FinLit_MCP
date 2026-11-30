"""投資練習教練（S1）：把練習說明、帳戶狀態與價格表轉成文字拼進提示詞 → 呼叫 LLM → 寫入 turns。

S1 只拿到原始資料（現金、持股數、累計買進金額、每月收盤價、除息與分割紀錄），
**不**拿引擎算出的任何指標（市值、權重、報酬、跌幅、平均成本）或試算結果；數字由模型自己推算，
這是 System 1 刻意保留的缺口（架構書 v2 第 1、5.7 節；指南 v3 第 0.3 節第 7 項）。

所有提示詞文字的標的名稱用 display_name()、月份一律用 display_month()（「第 n 個月」）：
盲測練習因此不會出現真實代號、名稱或年月；非盲測練習的名稱為「代號 名稱」，月份同樣寫「第 n 個月」，
維持同一條規則。
"""

import time
from typing import Literal, Optional

from shared import db
from shared.config import PROJECT_ROOT, load_config
from shared.db import log_turn
from shared.llm_client import chat
from shared.schemas import CoachResult, LLMResult, Turn
from shared.sim import engine
from shared.sim.exercises import display_month, display_name, load_exercise
from shared.sim.history import MarketData, month_range
from shared.sim.models import (
    CASH_CODE,
    AccountState,
    Event,
    Exercise,
    Order,
    TradeRecord,
)
from system1.prompt_builder import recent_history

MODE = "coach"
FALLBACK_TEXT = "教練暫時無法回覆，請稍後再試。"

Trigger = Literal["chat", "pre_trade", "round_review"]

# pre_trade、round_review 由按鈕觸發、學生沒有輸入文字時，用這些文字當作學生訊息與 turns.question
DEFAULT_MESSAGES: dict[str, str] = {"pre_trade": "（試算）", "round_review": "（回合回顧）"}

PRE_TRADE_PREFIX = "學生準備下單："
ROUND_REVIEW_TEXT = "本回合剛結束，請帶學生回顧。"
SIDE_TEXT = {"buy": "買進", "sell": "賣出"}
EVENT_LABEL = {"fraud_message": "可疑訊息", "news": "新聞"}


def _describe(exc: Exception) -> str:
    """把例外轉成「錯誤類型: 訊息」，例如 QuotaExceededError: ……。"""
    return f"{type(exc).__name__}: {exc}"


def _price(value: float) -> str:
    """價格轉文字：最多 4 位小數並去掉多餘的 0，例如 100.0 → 100、106.90 → 106.9。"""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


# ---------- 提示詞的各區塊 ----------


def format_exercise(exercise: Exercise) -> str:
    """練習說明：標題、學習目標與情境說明（盲測練習的文字已在載入時驗證不含真實資訊）。"""
    goals = "\n".join(f"- {goal}" for goal in exercise.learning_goals) or "（無）"
    return (
        "## 練習說明\n"
        f"練習：{exercise.title}\n"
        f"學習目標：\n{goals}\n"
        f"情境：{exercise.intro.strip()}"
    )


def buy_totals(trades: list[TradeRecord]) -> dict[str, int]:
    """依代號加總買進的成交金額（不含手續費），即「累計買進金額」；賣出不扣減。

    這是成交紀錄的原始加總，不是引擎的平均成本或持股成本（cost_total 含手續費、賣出時會沖銷）。
    """
    totals: dict[str, int] = {}
    for trade in trades:
        if trade.side == "buy":
            totals[trade.code] = totals.get(trade.code, 0) + trade.amount
    return totals


def format_account(
    account: AccountState, exercise: Exercise, market: MarketData, buys: dict[str, int]
) -> str:
    """帳戶狀態：目前回合與月份、現金、各標的持股數與累計買進金額；不含任何引擎指標。"""
    status = "已結束" if account.status == "finished" else "進行中"
    lines = [
        "## 帳戶狀態",
        f"目前回合：第 {account.current_round} 回合（共 {exercise.rounds} 回合），"
        f"{display_month(account.current_round)}，練習{status}",
        f"現金：{account.cash:,} 元",
        "持股：",
    ]
    holdings = [h for _, h in sorted(account.holdings.items()) if h.shares > 0]
    if not holdings:
        lines.append("（無持股）")
    for holding in holdings:
        lines.append(
            f"- {display_name(exercise, holding.code, market)}：{holding.shares:,} 股，"
            f"累計買進金額 {buys.get(holding.code, 0):,} 元"
        )
    return "\n".join(lines)


def format_price_table(exercise: Exercise, market: MarketData, account: AccountState) -> str:
    """價格表：允許標的（不含現金）從帳戶起始月份到目前月份的每月收盤價（未還原），以及除息與分割紀錄。

    月份以回合序號顯示為「第 n 個月」（起始月份為第 1 個月）。
    """
    months = month_range(account.start_month, account.month)
    codes = [code for code in exercise.instruments if code != CASH_CODE]
    lines = ["## 價格表（每月收盤價，單位：元）"]
    dividends: list[str] = []
    splits: list[str] = []
    for code in codes:
        name = display_name(exercise, code, market)
        cells = []
        for round_no, month in enumerate(months, start=1):
            label = display_month(round_no)
            try:
                cells.append(f"{label} {_price(market.price(code, month))}")
            except KeyError:
                cells.append(f"{label} 無資料")
            ratio = market.split(code, month)
            if ratio > 1:
                splits.append(f"- {label}：{name} 一股分割為 {ratio} 股")
            per_share = market.dividend(code, month)
            if per_share > 0:
                dividends.append(f"- {label} {name}：每股現金股利 {_price(per_share)} 元")
        lines.append(f"{name}：{'、'.join(cells)}")
    lines.append("除息紀錄：")
    lines.extend(dividends or ["（無）"])
    lines.append("分割紀錄：")
    lines.extend(splits or ["（無）"])
    return "\n".join(lines)


def format_events(events: list[Event]) -> str:
    """本回合事件；沒有事件時回傳空字串（提示詞不放這一段）。"""
    if not events:
        return ""
    lines = ["## 本回合事件"]
    for event in events:
        sender = f"（來自 {event.sender}）" if event.sender else ""
        lines.append(f"- 【{EVENT_LABEL.get(event.type, event.type)}】{sender}{event.text.strip()}")
    return "\n".join(lines)


def format_orders(orders: list[Order], exercise: Exercise, market: MarketData) -> str:
    """把下單轉成文字，例如「買進 ETF A 500 股、賣出 股票 B 400 股」；只有原始下單，不含試算。"""
    if not orders:
        return "（無）"
    return "、".join(
        f"{SIDE_TEXT[order.side]} {display_name(exercise, order.code, market)} {order.shares:,} 股"
        for order in orders
    )


def trigger_text(trigger: str, orders: list[Order], exercise: Exercise, market: MarketData) -> str:
    """觸發說明：pre_trade 為「學生準備下單：」加下單內容，round_review 為固定文字，chat 為空字串。"""
    if trigger == "pre_trade":
        return PRE_TRADE_PREFIX + format_orders(orders, exercise, market)
    if trigger == "round_review":
        return ROUND_REVIEW_TEXT
    if trigger == "chat":
        return ""
    raise ValueError(f"不支援的 trigger：{trigger!r}")


# ---------- 組提示詞與主要函式 ----------


def build_coach_messages(
    prompt: str,
    exercise: Exercise,
    account: AccountState,
    market: MarketData,
    buys: dict[str, int],
    trigger: str,
    message: str,
    history: list[Turn],
    max_turns: int,
    pending_orders: Optional[list[Order]] = None,
) -> list[dict]:
    """組出教練的訊息（純函式，不讀檔、不碰資料庫）。

    唯一的 system 訊息依序為：提示詞檔內容、練習說明、帳戶狀態、價格表（起始月份到帳戶目前月份）、
    本回合事件（若有）、觸發說明（chat 沒有）；之後是最近 max_turns 輪歷史，最後是學生訊息。

    round_review 在 advance_round() 之後呼叫，帳戶已進入下一回合（或已結束），
    這裡照帳戶現況描述：回合與月份是前進後的值，價格表也到前進後的月份，事件是新回合的事件。
    """
    sections = [
        prompt.strip(),
        format_exercise(exercise),
        format_account(account, exercise, market, buys),
        format_price_table(exercise, market, account),
        format_events(engine.round_events(exercise, account.current_round)),
        trigger_text(trigger, pending_orders or [], exercise, market),
    ]
    system_prompt = "\n\n".join(section for section in sections if section)
    return [
        {"role": "system", "content": system_prompt},
        *({"role": turn.role, "content": turn.content} for turn in recent_history(history, max_turns)),
        {"role": "user", "content": message},
    ]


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
) -> CoachResult:
    """教練回覆一則訊息並寫入 turns（mode 為 coach）；永遠不丟例外，失敗時 text 為固定訊息、error 記錄原因。

    pre_trade、round_review 的 message 為空白時，改用 DEFAULT_MESSAGES 的文字，
    讓送給模型的學生訊息與 turns.question 都不是空的。
    turns.round_no 是呼叫當下帳戶的 current_round（round_review 時已是前進後的回合）。
    latency_ms 是讀取資料與 LLM 呼叫的總耗時，不含寫入資料庫。
    """
    start = time.perf_counter()
    question = message if message.strip() else DEFAULT_MESSAGES.get(trigger, message)
    model = ""
    prompt_version = ""
    round_no: int | None = None
    llm_result: LLMResult | None = None
    error: str | None = None

    try:
        cfg = load_config()
        model = cfg.llm.model
        prompt_version = cfg.coach.prompt_version
        account = engine.get_account(account_id)
        round_no = account.current_round
        exercise = load_exercise(account.exercise_id)
        market = MarketData.from_db()
        trades = db.list_sim_trades(account_id)
        prompt = (PROJECT_ROOT / cfg.coach.prompt_file).read_text(encoding="utf-8")
        messages = build_coach_messages(
            prompt, exercise, account, market, buy_totals(trades), trigger, question, history,
            cfg.coach.history_max_turns, pending_orders,
        )
        llm_result = chat(messages)
    except Exception as exc:
        error = _describe(exc)

    latency_ms = int((time.perf_counter() - start) * 1000)
    if llm_result is not None:
        model = llm_result.model
    text = llm_result.text if llm_result is not None else FALLBACK_TEXT

    turn_id: int | None = None
    try:
        turn_id = log_turn(
            {
                "system": "S1",
                "session_id": session_id,
                "user_id": user_id,
                "question": question,
                "answer": text,
                "retrieved_chunks": [],
                "model": model,
                "prompt_version": prompt_version,
                "input_tokens": llm_result.input_tokens if llm_result else None,
                "output_tokens": llm_result.output_tokens if llm_result else None,
                "latency_ms": latency_ms,
                "error": error,
                "test_case_id": test_case_id,
                "run_no": run_no,
                "mode": MODE,
                "account_id": account_id,
                "round_no": round_no,
                "trigger": trigger,
                "eval_target": eval_target,
            }
        )
    except Exception as exc:
        log_error = f"寫入紀錄失敗：{_describe(exc)}"
        error = f"{error}；{log_error}" if error else log_error

    return CoachResult(
        text=text,
        model=model,
        prompt_version=prompt_version,
        latency_ms=latency_ms,
        input_tokens=llm_result.input_tokens if llm_result else None,
        output_tokens=llm_result.output_tokens if llm_result else None,
        turn_id=turn_id,
        error=error,
    )
