"""帳戶、成交、前進回合與配息。

前半部是純函式（輸入帳戶狀態、練習、行情與成本參數，回傳新的狀態），不碰資料庫，
方便單元測試與 System 2 重用；後半部是架構書 v2 第 5.5 節的主要函式，負責讀寫 shared/db.py。
同樣的輸入一定得到同樣的輸出。
"""

from typing import Protocol

from shared import db
from shared.sim.costs import cost_params, round_half_up, trade_cost
from shared.sim.exercises import ExerciseError, choose_start_month, load_exercise, validate_exercise
from shared.sim.history import MarketData, month_add
from shared.sim.metrics import (
    annualized_return,
    avg_cost,
    cum_return,
    holding_value,
    market_value,
    max_drawdown,
    nav,
    recovery_gain,
    volatility,
    weights,
)
from shared.sim.models import (
    CASH_CODE,
    AccountState,
    CostParams,
    DividendLine,
    Event,
    Exercise,
    Holding,
    HoldingView,
    Instrument,
    Order,
    Snapshot,
    SplitLine,
    SystemName,
    TradeLine,
    TradePreview,
    TradeRecord,
    TradeResult,
)


class SimError(Exception):
    """模擬引擎無法執行的操作，例如練習已結束還要前進回合。"""


class Market(Protocol):
    """引擎需要的行情介面；shared.sim.history.MarketData 符合這個介面。"""

    def price(self, code: str, month: str) -> float:
        """回傳某標的某月的收盤價。"""

    def dividend(self, code: str, month: str) -> float:
        """回傳某標的某月的每股現金股利，沒有除息時為 0。"""

    def split(self, code: str, month: str) -> int:
        """回傳某標的某月的分割比例，沒有分割時為 1。"""

    def instrument(self, code: str) -> Instrument:
        """回傳標的資料。"""


# ---------- 純函式 ----------


def round_month(state: AccountState, round_no: int) -> str:
    """回傳回合對應的真實月份；回合 1 是帳戶的實際起始月份。"""
    return month_add(state.start_month, round_no - 1)


def current_prices(state: AccountState, market: Market) -> dict[str, float]:
    """取出帳戶持股在目前月份的收盤價。"""
    return {code: market.price(code, state.month) for code in state.holdings}


def _start_round(state: AccountState, exercise: Exercise, market: Market, params: CostParams) -> AccountState:
    """回合開始的處理（指南 v3 第 4.4 節）：分割 → 定期投入（依單位淨值增加單位數）→ 除息。

    分割時股數乘以 ratio，累計成本不變，平均成本因此自動變為原本的 1 ÷ ratio。
    """
    state = state.model_copy(deep=True)
    state.round_contribution = 0
    state.round_splits = []
    state.round_dividends = []
    state.round_trades = []

    for code, holding in sorted(state.holdings.items()):
        ratio = market.split(code, state.month)
        if ratio > 1 and holding.shares > 0:
            before = holding.shares
            holding.shares *= ratio
            state.round_splits.append(
                SplitLine(code=code, ratio=ratio, shares_before=before, shares_after=holding.shares)
            )

    contribution = exercise.monthly_contribution
    if contribution > 0:
        state.cash += contribution
        state.invested += contribution
        state.units += contribution / state.prev_nav
        state.round_contribution = contribution

    for code, holding in sorted(state.holdings.items()):
        per_share = market.dividend(code, state.month)
        if per_share <= 0 or holding.shares <= 0:
            continue
        amount = round_half_up(holding.shares * per_share)
        state.cash += amount
        state.round_dividends.append(
            DividendLine(code=code, shares=holding.shares, cash_dividend=per_share, amount=amount)
        )
    return state


def new_account(
    user_id: str,
    exercise: Exercise,
    market: Market,
    params: CostParams,
    system: SystemName = "S1",
    start_month: str | None = None,
) -> AccountState:
    """建立回合 1 的帳戶：單位數 = 初始現金 ÷ 1.0，並完成回合 1 的開始處理。

    start_month 為 None 時從練習的起始月份選項中隨機選一個（非盲測練習只有一個選項）。
    """
    start = choose_start_month(exercise, start_month)
    state = AccountState(
        user_id=user_id,
        exercise_id=exercise.id,
        system=system,
        start_month=start,
        current_round=1,
        month=start,
        cash=exercise.initial_cash,
        units=exercise.initial_cash / 1.0,
        invested=exercise.initial_cash,
    )
    return _start_round(state, exercise, market, params)


def _check_order(order: Order, exercise: Exercise, market: Market) -> str | None:
    """檢查單筆下單的基本條件；回傳錯誤原因，沒有問題時回傳 None。"""
    if order.shares <= 0:
        return "股數必須大於 0"
    if order.code == CASH_CODE or order.code not in exercise.instruments:
        return f"{order.code} 不在本練習允許的標的清單"
    try:
        instrument = market.instrument(order.code)
    except KeyError:
        return f"查無標的 {order.code}"
    if not instrument.tradable or instrument.type in ("cash", "index"):
        return f"{order.code} 不可交易"
    return None


def _simulate(
    state: AccountState, orders: list[Order], exercise: Exercise, market: Market, params: CostParams
) -> tuple[list[TradeLine], int, dict[str, Holding]]:
    """依序試算一批下單（先賣後買，以本月收盤價成交），回傳每筆結果、下單後現金與持股。

    不可執行的那一筆不影響現金與持股，之後的下單照樣試算，方便一次列出所有問題。
    """
    cash = state.cash
    holdings = {code: h.model_copy() for code, h in state.holdings.items()}
    lines: list[TradeLine] = []
    ordered = [o for o in orders if o.side == "sell"] + [o for o in orders if o.side == "buy"]

    for order in ordered:
        reason = _check_order(order, exercise, market)
        price = 0.0
        amount = fee = tax = 0
        if reason is None:
            price = market.price(order.code, state.month)
            amount, fee, tax = trade_cost(
                order.side, market.instrument(order.code).type, order.shares, price, params
            )
            held = holdings.get(order.code)
            if order.side == "sell" and (held is None or held.shares < order.shares):
                reason = f"賣出 {order.shares} 股超過持股 {held.shares if held else 0} 股"
            elif order.side == "buy" and amount + fee > cash:
                reason = f"現金不足：需要 {amount + fee} 元，可用 {cash} 元"

        cash_change = 0
        if reason is None:
            if order.side == "sell":
                cash_change = amount - fee - tax
                held = holdings[order.code]
                # 賣出時依平均成本沖銷持股成本
                held.cost_total -= round_half_up(held.cost_total * order.shares / held.shares)
                held.shares -= order.shares
                if held.shares == 0:
                    del holdings[order.code]
            else:
                cash_change = -(amount + fee)
                held = holdings.setdefault(order.code, Holding(code=order.code, shares=0, cost_total=0))
                held.shares += order.shares
                held.cost_total += amount + fee
            cash += cash_change
        lines.append(
            TradeLine(
                code=order.code, side=order.side, shares=order.shares, price=price, amount=amount,
                fee=fee, tax=tax, cash_change=cash_change, ok=reason is None, reason=reason,
            )
        )
    return lines, cash, holdings


def preview_orders(
    state: AccountState, orders: list[Order], exercise: Exercise, market: Market, params: CostParams
) -> TradePreview:
    """試算一批下單，不改變帳戶；任一筆不可執行時 ok 為 False，reason 為第一個錯誤。"""
    if state.status != "active":
        lines, cash, holdings = [], state.cash, state.holdings
        reason: str | None = "練習已結束"
    else:
        lines, cash, holdings = _simulate(state, orders, exercise, market, params)
        reason = next((line.reason for line in lines if not line.ok), None)
        if not lines:
            reason = "沒有任何下單"
    prices = {code: market.price(code, state.month) for code in holdings}
    return TradePreview(
        lines=lines,
        ok=reason is None,
        reason=reason,
        fee_total=sum(line.fee for line in lines if line.ok),
        tax_total=sum(line.tax for line in lines if line.ok),
        cash_after=cash,
        weights_after=weights(cash, holdings, prices),
    )


def apply_orders(
    state: AccountState, orders: list[Order], exercise: Exercise, market: Market, params: CostParams
) -> TradeResult:
    """成交一批下單；任一筆不可執行時全部拒絕，回傳的帳戶與原本相同。"""
    preview = preview_orders(state, orders, exercise, market, params)
    if not preview.ok:
        return TradeResult(ok=False, reason=preview.reason, lines=preview.lines, account=state)

    _, cash, holdings = _simulate(state, orders, exercise, market, params)
    new_state = state.model_copy(deep=True)
    new_state.cash = cash
    new_state.holdings = holdings
    for line in preview.lines:
        new_state.costs_total += line.fee + line.tax
        new_state.round_trades.append(
            TradeRecord(
                round_no=state.current_round, month=state.month, code=line.code, side=line.side,
                shares=line.shares, price=line.price, amount=line.amount, fee=line.fee, tax=line.tax,
            )
        )
    return TradeResult(ok=True, reason=None, lines=preview.lines, account=new_state)


def round_events(exercise: Exercise, round_no: int) -> list[Event]:
    """回傳某回合的事件（在回合開始時顯示）。"""
    return [e for e in exercise.events if e.round == round_no]


def build_snapshot(
    state: AccountState,
    exercise: Exercise,
    market: Market,
    params: CostParams,
    prior_navs: list[float],
) -> Snapshot:
    """計算本回合結束時的全部指標；prior_navs 是期初 1.0 加上之前每回合結束的單位淨值。"""
    prices = current_prices(state, market)
    value = market_value(state.cash, state.holdings, prices)
    current_nav = nav(value, state.units)
    navs = [*prior_navs, current_nav]
    w = weights(state.cash, state.holdings, prices)
    return Snapshot(
        round_no=state.current_round,
        month=state.month,
        cash=state.cash,
        holdings=[
            HoldingView(
                code=code, shares=h.shares, price=prices[code], value=holding_value(h, prices[code]),
                weight=w[code], avg_cost=avg_cost(h),
            )
            for code, h in sorted(state.holdings.items())
        ],
        value=value,
        invested=state.invested,
        pnl=value - state.invested,
        units=state.units,
        nav=current_nav,
        cum_return=cum_return(current_nav),
        annualized_return=annualized_return(current_nav, state.current_round, params.annualize_min_months),
        weights=w,
        max_drawdown=max_drawdown(navs),
        volatility=volatility(navs),
        recovery_gain=recovery_gain(navs),
        costs_total=state.costs_total,
        trades=list(state.round_trades),
        splits=list(state.round_splits),
        dividends=list(state.round_dividends),
        contribution=state.round_contribution,
        events=round_events(exercise, state.current_round),
    )


def close_round(
    state: AccountState,
    exercise: Exercise,
    market: Market,
    params: CostParams,
    prior_navs: list[float],
) -> tuple[Snapshot, AccountState]:
    """結束目前回合：記錄 Snapshot；不是最後一回合時進入下一回合並完成開始處理，否則標記 finished。"""
    if state.status != "active":
        raise SimError("練習已結束，不能再前進回合")
    snapshot = build_snapshot(state, exercise, market, params, prior_navs)
    next_state = state.model_copy(deep=True)
    next_state.prev_nav = snapshot.nav
    if state.current_round >= exercise.rounds:
        next_state.status = "finished"
        return snapshot, next_state
    next_state.current_round += 1
    next_state.month = round_month(next_state, next_state.current_round)
    return snapshot, _start_round(next_state, exercise, market, params)


# ---------- 讀寫資料庫的主要函式 ----------


def _context(exercise_id: str) -> tuple[Exercise, MarketData, CostParams]:
    """讀取練習、歷史行情與成本參數。"""
    return load_exercise(exercise_id), MarketData.from_db(), cost_params()


def _require(account_id: int) -> AccountState:
    """讀出帳戶；不存在時丟出 SimError。"""
    state = db.load_sim_account(account_id)
    if state is None:
        raise SimError(f"找不到帳戶 {account_id}")
    return state


def _prior_navs(account_id: int) -> list[float]:
    """回傳期初 1.0 加上已記錄回合的單位淨值。"""
    return [1.0, *[s.nav for s in db.list_sim_snapshots(account_id)]]


def create_account(
    user_id: str, exercise_id: str, system: SystemName = "S1", start_month: str | None = None
) -> AccountState:
    """建立一個練習帳戶並寫入資料庫，回傳回合 1 的狀態。

    建立前以歷史行情驗證練習（每個起始月份都有連續 rounds 個月的價格、盲測文字不洩漏真實資訊），
    有問題時丟出 ExerciseError。
    """
    exercise, market, params = _context(exercise_id)
    problems = validate_exercise(exercise, market)
    if problems:
        raise ExerciseError(exercise.id, problems)
    state = new_account(user_id, exercise, market, params, system, start_month)
    state.id = db.insert_sim_account(state)
    return state


def get_account(account_id: int) -> AccountState:
    """讀出帳戶目前的狀態。"""
    return _require(account_id)


def preview_trade(account_id: int, orders: list[Order]) -> TradePreview:
    """試算一批下單，不改變帳戶。"""
    state = _require(account_id)
    exercise, market, params = _context(state.exercise_id)
    return preview_orders(state, orders, exercise, market, params)


def execute_trades(account_id: int, orders: list[Order]) -> TradeResult:
    """成交一批下單並寫入資料庫；不可執行時帳戶不變。"""
    state = _require(account_id)
    exercise, market, params = _context(state.exercise_id)
    result = apply_orders(state, orders, exercise, market, params)
    if result.ok:
        new_trades = result.account.round_trades[len(state.round_trades):]
        db.save_sim_state(result.account, new_trades=new_trades)
    return result


def advance_round(account_id: int) -> Snapshot:
    """結束目前回合並寫入 Snapshot，回傳剛結束回合的 Snapshot；最後一回合後丟出 SimError。"""
    state = _require(account_id)
    exercise, market, params = _context(state.exercise_id)
    snapshot, next_state = close_round(state, exercise, market, params, _prior_navs(account_id))
    db.save_sim_state(next_state, snapshot=snapshot)
    return snapshot


def get_snapshots(account_id: int) -> list[Snapshot]:
    """依回合順序列出已結束回合的 Snapshot。"""
    return db.list_sim_snapshots(account_id)


def live_snapshot(account_id: int) -> Snapshot:
    """以目前回合（尚未結束）的狀態計算指標，供介面即時顯示；不寫入資料庫。

    練習已結束時回傳最後一回合的 Snapshot。
    """
    state = _require(account_id)
    if state.status == "finished":
        return db.list_sim_snapshots(account_id)[-1]
    exercise, market, params = _context(state.exercise_id)
    return build_snapshot(state, exercise, market, params, _prior_navs(account_id))
