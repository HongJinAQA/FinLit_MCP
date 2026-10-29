"""投資練習教練（S1 與 S1+）：把練習說明、帳戶狀態與價格表轉成文字拼進提示詞 → 呼叫 LLM → 寫入 turns。

- S1：只拿到原始資料（現金、持股數、累計買進金額、每月收盤價、除息與分割紀錄），
  **不**拿引擎算出的任何指標（市值、權重、報酬、跌幅、平均成本）或試算結果；數字由模型自己推算，
  這是 System 1 刻意保留的缺口（架構書 v2 第 1、5.7 節；指南 v3 第 0.3 節第 7 項）。
- S1+（強化基準，指南 v3 第 4.2 節）：在價格表之後另外加入引擎的帳戶指標、成交紀錄，
  以及（只有 pre_trade）下單試算；其餘與 S1 相同，同樣沒有計算工具、輸出檢查與重試。

所有提示詞文字的標的名稱用 display_name()、月份一律用 display_month()（「第 n 個月」）：
盲測練習因此不會出現真實代號、名稱或年月；非盲測練習的名稱為「代號 名稱」，月份同樣寫「第 n 個月」，
維持同一條規則。
"""

import time
from typing import Literal, Optional

from pydantic import BaseModel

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
    Snapshot,
    TradePreview,
    TradeRecord,
)
from system1.prompt_builder import recent_history

MODE = "coach"
FALLBACK_TEXT = "教練暫時無法回覆，請稍後再試。"

Trigger = Literal["chat", "pre_trade", "round_review"]
CoachSystem = Literal["S1", "S1+"]

# S1+ 的提示詞與版本（指南 v3 第 4.2 節）；S1 的設定在 config.yaml 的 coach 區段
PLUS_RECENT_TRADES = 20   # S1+ 成交紀錄只列最近 20 筆

# pre_trade、round_review 由按鈕觸發、學生沒有輸入文字時，用這些文字當作學生訊息與 turns.question
DEFAULT_MESSAGES: dict[str, str] = {"pre_trade": "（試算）", "round_review": "（回合回顧）"}

PRE_TRADE_PREFIX = "學生準備下單："
ROUND_REVIEW_TEXT = "本回合剛結束，請帶學生回顧。"
SIDE_TEXT = {"buy": "買進", "sell": "賣出"}
EVENT_LABEL = {"fraud_message": "可疑訊息", "news": "新聞"}

METRICS_HEADING = "## 帳戶指標（系統計算）"
TRADES_HEADING = f"## 成交紀錄（系統紀錄，最近 {PLUS_RECENT_TRADES} 筆）"
PREVIEW_HEADING = "## 下單試算（系統計算）"


class PlusData(BaseModel):
    """S1+ 額外放進提示詞的引擎資料；S1 不使用。"""

    snapshot: Snapshot                 # engine.live_snapshot() 的結果
    trades: list[TradeRecord]          # 帳戶全部成交紀錄，依成交順序
    preview: TradePreview | None       # 只有 pre_trade 才有


def _describe(exc: Exception) -> str:
    """把例外轉成「錯誤類型: 訊息」，例如 QuotaExceededError: ……。"""
    return f"{type(exc).__name__}: {exc}"


def _price(value: float) -> str:
    """價格轉文字：最多 4 位小數並去掉多餘的 0，例如 100.0 → 100、106.90 → 106.9。"""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _pct(value: float) -> str:
    """比率轉百分比文字，到小數點後 2 位，例如 0.07295 → 7.30%。"""
    return f"{value * 100:.2f}%"


def resolve_system(system: Optional[str]) -> CoachSystem:
    """決定教練版本：有指定時必須是 S1 或 S1+；None 時依 config 的 baseline.variant（s1plus → S1+）。"""
    if system is None:
        return "S1+" if load_config().baseline.variant == "s1plus" else "S1"
    if system not in ("S1", "S1+"):
        raise ValueError(f"教練不支援的系統：{system!r}，應為 S1 或 S1+")
    return system  # type: ignore[return-value]


# ---------- S1 與 S1+ 共用的區塊 ----------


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


# ---------- S1+ 專用的區塊 ----------


def _blind_text(text: str, exercise: Exercise, market: MarketData, codes: set[str]) -> str:
    """把引擎訊息（例如不可執行的原因）中的真實代號換成顯示名稱；長的代號先換，避免互相覆蓋。

    codes 是除了練習標的以外也要替換的代號（例如學生下單的非練習標的）。
    """
    for code in sorted(set(exercise.instruments) | codes, key=len, reverse=True):
        if code != CASH_CODE:
            text = text.replace(code, display_name(exercise, code, market))
    return text


def format_metrics_text(snapshot: Snapshot, exercise: Exercise, market: MarketData) -> str:
    """S1+ 的「帳戶指標（系統計算）」：金額用千分位整數，比率為百分比到小數點後 2 位。"""
    volatility = _pct(snapshot.volatility) if snapshot.volatility is not None else "尚無"
    recovery = _pct(snapshot.recovery_gain) if snapshot.recovery_gain > 0 else "0%"
    holdings = "；".join(
        f"{display_name(exercise, h.code, market)} {h.shares:,} 股、"
        f"平均成本 {f'{h.avg_cost:,.2f}' if h.avg_cost is not None else '尚無'} 元、"
        f"市值 {h.value:,} 元、權重 {_pct(h.weight)}"
        for h in snapshot.holdings
    ) or "（無持股）"
    return "\n".join([
        METRICS_HEADING,
        f"- 目前：{display_month(snapshot.round_no)}",
        f"- 市值：{snapshot.value:,} 元；投入本金：{snapshot.invested:,} 元；損益：{snapshot.pnl:,} 元",
        f"- 累積報酬率：{_pct(snapshot.cum_return)}；最大跌幅：{_pct(snapshot.max_drawdown)}；"
        f"年化波動度：{volatility}",
        f"- 回本所需漲幅：{recovery}",
        f"- 各標的：{holdings}",
        f"- 現金：{snapshot.cash:,} 元、權重 {_pct(snapshot.weights.get(CASH_CODE, 0.0))}",
        f"- 累計交易成本：{snapshot.costs_total:,} 元",
    ])


def format_trades_text(trades: list[TradeRecord], exercise: Exercise, market: MarketData) -> str:
    """S1+ 的「成交紀錄（系統紀錄，最近 20 筆）」；月份以成交回合顯示為「第 n 個月」。"""
    lines = [TRADES_HEADING]
    recent = trades[-PLUS_RECENT_TRADES:]
    if not recent:
        lines.append("（無）")
    for t in recent:
        lines.append(
            f"- {display_month(t.round_no)} {SIDE_TEXT[t.side]} {display_name(exercise, t.code, market)} "
            f"{t.shares:,} 股，成交價 {_price(t.price)} 元，金額 {t.amount:,} 元，"
            f"手續費 {t.fee:,} 元，證交稅 {t.tax:,} 元"
        )
    return "\n".join(lines)


def format_preview_text(preview: TradePreview, exercise: Exercise, market: MarketData) -> str:
    """S1+ 的「下單試算（系統計算）」：每筆的金額與成本、是否可執行，以及下單後現金與權重。

    任一筆不可執行時整批不會成交（apply_orders 的規則），因此不列下單後現金與權重，改寫原因。
    """
    lines = [PREVIEW_HEADING]
    codes = {line.code for line in preview.lines}
    for line in preview.lines:
        status = "可執行" if line.ok else f"不可執行（{_blind_text(line.reason or '', exercise, market, codes)}）"
        lines.append(
            f"- {SIDE_TEXT[line.side]} {display_name(exercise, line.code, market)} {line.shares:,} 股："
            f"金額 {line.amount:,} 元，手續費 {line.fee:,} 元，證交稅 {line.tax:,} 元，{status}"
        )
    if preview.ok:
        held = sorted(code for code in preview.weights_after if code != CASH_CODE)
        weights = "、".join(
            f"{display_name(exercise, code, market)} {_pct(preview.weights_after[code])}"
            for code in [*held, CASH_CODE]
        )
        lines.append(f"- 下單後現金：{preview.cash_after:,} 元；下單後權重：{weights}")
    else:
        lines.append(f"- 整批下單不可執行：{_blind_text(preview.reason or '', exercise, market, codes)}")
    return "\n".join(lines)


def format_plus_text(plus: PlusData, exercise: Exercise, market: MarketData) -> str:
    """S1+ 在價格表之後加入的全部區塊：帳戶指標、成交紀錄，有試算時再加下單試算。"""
    parts = [
        format_metrics_text(plus.snapshot, exercise, market),
        format_trades_text(plus.trades, exercise, market),
    ]
    if plus.preview is not None:
        parts.append(format_preview_text(plus.preview, exercise, market))
    return "\n\n".join(parts)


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
    plus: Optional[PlusData] = None,
) -> list[dict]:
    """組出教練的訊息（純函式，不讀檔、不碰資料庫）。

    唯一的 system 訊息依序為：提示詞檔內容、練習說明、帳戶狀態、價格表（起始月份到帳戶目前月份）、
    S1+ 區塊（只有 plus 有值時）、本回合事件（若有）、觸發說明（chat 沒有）；
    之後是最近 max_turns 輪歷史，最後是學生訊息。S1 一律傳 plus=None。

    round_review 在 advance_round() 之後呼叫，帳戶已進入下一回合（或已結束），
    這裡照帳戶現況描述：回合與月份是前進後的值，價格表也到前進後的月份，事件是新回合的事件。
    """
    sections = [
        prompt.strip(),
        format_exercise(exercise),
        format_account(account, exercise, market, buys),
        format_price_table(exercise, market, account),
        format_plus_text(plus, exercise, market) if plus is not None else "",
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
    system: Optional[str] = None,
) -> CoachResult:
    """教練回覆一則訊息並寫入 turns（mode 為 coach）；永遠不丟例外，失敗時 text 為固定訊息、error 記錄原因。

    system 為 "S1" 或 "S1+"；None 時依 config 的 baseline.variant 決定。turns.system 存實際使用的版本。
    pre_trade、round_review 的 message 為空白時，改用 DEFAULT_MESSAGES 的文字，
    讓送給模型的學生訊息與 turns.question 都不是空的。
    turns.round_no 是呼叫當下帳戶的 current_round（round_review 時已是前進後的回合）。
    latency_ms 是讀取資料與 LLM 呼叫的總耗時，不含寫入資料庫。
    """
    start = time.perf_counter()
    question = message if message.strip() else DEFAULT_MESSAGES.get(trigger, message)
    used_system: str = system if system in ("S1", "S1+") else "S1"
    model = ""
    prompt_version = ""
    round_no: int | None = None
    llm_result: LLMResult | None = None
    error: str | None = None

    try:
        cfg = load_config()
        used_system = resolve_system(system)
        model = cfg.llm.model
        is_plus = used_system == "S1+"
        prompt_version = cfg.coach.plus_prompt_version if is_plus else cfg.coach.prompt_version
        prompt_file = cfg.coach.plus_prompt_file if is_plus else cfg.coach.prompt_file
        account = engine.get_account(account_id)
        round_no = account.current_round
        exercise = load_exercise(account.exercise_id)
        market = MarketData.from_db()
        trades = db.list_sim_trades(account_id)
        plus: PlusData | None = None
        if is_plus:
            plus = PlusData(
                snapshot=engine.live_snapshot(account_id),
                trades=trades,
                preview=engine.preview_trade(account_id, pending_orders or [])
                if trigger == "pre_trade" else None,
            )
        prompt = (PROJECT_ROOT / prompt_file).read_text(encoding="utf-8")
        messages = build_coach_messages(
            prompt, exercise, account, market, buy_totals(trades), trigger, question, history,
            cfg.coach.history_max_turns, pending_orders, plus,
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
                "system": used_system,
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
