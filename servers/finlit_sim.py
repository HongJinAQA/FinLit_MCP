"""finlit-sim MCP Server：包裝 shared/sim 的查詢與試算函式（架構書 v3 第 5.2 節）。

- 只提供查詢與試算；**不提供** execute_trades、advance_round、create_account（LLM 不能改變帳戶狀態）。
- 計算工具不需要帳戶；練習工具的 account_id 是綁定參數，由 Coordinator 注入（見 servers/common.py）。
- compare_strategies 只由 Coordinator 在練習結束的 round_review 呼叫，不提供給 LLM。
- 盲測轉換：練習的 blind 為 true 時，練習工具的 data 轉成顯示版：代號換成代稱（display_name）、
  月份換成「第 n 個月」（display_month），起始月份不輸出；數字不變，所以 Audit 不受影響。
- 費率參數由 config 的 simulation 區段建立 CostParams（shared/sim/costs.cost_params）。

MCP primitives（架構書 v3 第 5.2 節「Resources 與 Prompts」）：
- Resources（唯讀，不需要帳戶、不改變狀態）：sim://rules/costs（目前的費率與稅率參數及其知識庫文件 ID）、
  sim://exercise/{exercise_id}（練習的顯示資訊：title、learning_goals、intro、rounds 等）。
  sim://exercise 不輸出 instruments、aliases、起始月份、events 與 scripted_student；盲測練習的文字中
  真實代號與名稱換成代稱、年月換成「（期間於練習結束後揭曉）」。帳戶資料不提供 Resource（account_id 無法綁定在 URI 上）。
- Prompt：coach_review（版本 v1），以 system2.coach_prompt_file 的原文加上回合檢討的任務說明組成；
  只含「第 n 個月」，不含任何帳戶資料或引擎數字（數字一律由工具取得）。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_sim
"""

import math
import re
from typing import Literal

from fastmcp import FastMCP

import shared.sim.engine as engine
from servers.common import (
    failed,
    ok,
    register_tools,
    render_prompt,
    resource_json,
    run_stdio,
    tool_function,
    with_task,
)
from shared.config import PROJECT_ROOT, load_config
from shared.schemas import ToolResult
from shared.sim.costs import cost_params, round_half_up, tax_rate
from shared.sim.costs import trade_cost as _trade_cost
from shared.sim.exercises import display_month, display_name
from shared.sim.history import MarketData
from shared.sim.models import (
    CASH_CODE,
    AccountState,
    Exercise,
    Order,
    Snapshot,
    StrategyComparison,
    TradePreview,
)
from shared.sim.strategies import compare_strategies as _compare_strategies

SERVER_NAME = "finlit-sim"
CALC_SOURCE = "sim:calc"
ENGINE_SOURCE = "sim:engine"
RATE_PRECISION = 1e-6
RATE_LOW, RATE_HIGH = -0.99, 1.0   # 年報酬率的搜尋與驗證範圍
MAX_YEARS = 100

Timing = Literal["end", "begin"]


# ---------- 計算工具（不需要帳戶） ----------


def _periods(years: float) -> int:
    """把年數換成月數；年數必須大於 0、不超過 100，且乘以 12 後是整數（容許 1e-9 誤差）。"""
    if not 0 < years <= MAX_YEARS:
        raise ValueError(f"years 必須大於 0 且不超過 {MAX_YEARS}：{years}")
    periods = years * 12
    if abs(periods - round(periods)) > 1e-9:
        raise ValueError(f"years × 12 必須是整數月數：{years}")
    return int(round(periods))


def _fv(payment: float, annual_rate: float, periods: int, timing: Timing) -> float:
    """每月定額投入的期末金額（按月複利，月利率 = 年利率 ÷ 12）；年利率為 0 時就是投入總額。"""
    r = annual_rate / 12
    if r == 0:
        return payment * periods
    value = payment * ((1 + r) ** periods - 1) / r
    return value * (1 + r) if timing == "begin" else value


@tool_function(CALC_SOURCE)
def fv_monthly(payment: int, annual_rate: float, years: float, timing: Timing = "end") -> ToolResult:
    """每月定期定額投入的期末金額（按月複利）。

    Args:
        payment: 每月投入金額（元，大於 0）
        annual_rate: 年利率或年報酬率，小數表示，例如 2% 寫 0.02
        years: 投入年數，例如 3；乘以 12 必須是整數
        timing: end 為每月月底投入（預設），begin 為月初投入
    """
    if payment <= 0:
        raise ValueError(f"payment 必須大於 0：{payment}")
    if not RATE_LOW <= annual_rate <= RATE_HIGH:
        raise ValueError(f"annual_rate 必須介於 {RATE_LOW} 與 {RATE_HIGH}：{annual_rate}")
    periods = _periods(years)
    fv = round_half_up(_fv(payment, annual_rate, periods, timing))
    total_paid = payment * periods
    monthly_rate = annual_rate / 12
    return ok("fv_monthly", CALC_SOURCE, {
        "fv": fv,
        "total_paid": total_paid,
        "interest": fv - total_paid,
        "steps": {
            "monthly_rate": monthly_rate,
            "periods": periods,
            "growth_factor": (1 + monthly_rate) ** periods,
            "timing": timing,
        },
    })


@tool_function(CALC_SOURCE)
def required_annual_rate(payment: int, years: float, target_fv: int, timing: Timing = "end") -> ToolResult:
    """每月定額投入要在期限內達到目標金額，所需的年報酬率（按月複利，二分法求解，精度 1e-6）。

    Args:
        payment: 每月投入金額（元，大於 0）
        years: 投入年數；乘以 12 必須是整數
        target_fv: 目標金額（元，大於 0）
        timing: end 為每月月底投入（預設），begin 為月初投入
    """
    if payment <= 0 or target_fv <= 0:
        raise ValueError(f"payment 與 target_fv 都必須大於 0：{payment}、{target_fv}")
    periods = _periods(years)
    total_paid = payment * periods
    lo, hi = RATE_LOW, RATE_HIGH
    if not _fv(payment, lo, periods, timing) <= target_fv <= _fv(payment, hi, periods, timing):
        return failed(
            "required_annual_rate", CALC_SOURCE,
            f"NO_SOLUTION: 年報酬率在 {RATE_LOW:.0%} 至 {RATE_HIGH:.0%} 之間都無法達到 {target_fv:,} 元",
        )
    while hi - lo > RATE_PRECISION / 10:
        mid = (lo + hi) / 2
        if _fv(payment, mid, periods, timing) < target_fv:
            lo = mid
        else:
            hi = mid
    rate = round((lo + hi) / 2, 6)
    return ok("required_annual_rate", CALC_SOURCE, {
        "annual_rate": rate,
        "steps": {"periods": periods, "total_paid": total_paid, "monthly_rate": rate / 12, "timing": timing},
    })


@tool_function(CALC_SOURCE)
def annualized_return(start_value: float, end_value: float, months: int) -> ToolResult:
    """由期初與期末金額計算累積報酬率與年化報酬率：年化 = (期末 ÷ 期初)^(12 ÷ 月數) − 1。

    Args:
        start_value: 期初金額（大於 0）
        end_value: 期末金額（不得為負）
        months: 經過的月數（大於 0）
    """
    if months <= 0:
        raise ValueError(f"months 必須大於 0：{months}")
    if start_value <= 0 or end_value < 0:
        raise ValueError(f"start_value 必須大於 0、end_value 不得為負：{start_value}、{end_value}")
    ratio = end_value / start_value
    return ok("annualized_return", CALC_SOURCE, {
        "annualized": ratio ** (12 / months) - 1,
        "cum_return": ratio - 1,
        "steps": {"ratio": ratio, "years": months / 12},
    })


@tool_function(CALC_SOURCE)
def recovery_gain(drawdown: float) -> ToolResult:
    """從跌幅回到原點所需的漲幅：gain = 1 ÷ (1 + drawdown) − 1。

    Args:
        drawdown: 跌幅，以負的小數表示，例如下跌 20% 寫 -0.2；必須大於 -1 且不大於 0
    """
    if not -1 < drawdown <= 0:
        raise ValueError(f"drawdown 必須大於 -1 且不大於 0：{drawdown}")
    return ok("recovery_gain", CALC_SOURCE, {
        "gain": 1 / (1 + drawdown) - 1,
        "steps": {"remaining": 1 + drawdown},
    })


@tool_function(CALC_SOURCE)
def trade_cost(
    side: Literal["buy", "sell"],
    price: float,
    shares: int,
    instrument_type: Literal["stock", "etf", "bond_etf"],
) -> ToolResult:
    """一筆台股交易的成交金額、手續費與證交稅（與模擬引擎 shared/sim/costs.py 的規則相同）。

    Args:
        side: buy 買進或 sell 賣出（證交稅只在賣出時收取）
        price: 成交價（元，大於 0）
        shares: 股數（大於 0）
        instrument_type: stock 股票、etf、bond_etf 債券 ETF
    """
    if shares <= 0 or price <= 0 or not math.isfinite(price):
        raise ValueError(f"price 與 shares 都必須大於 0：{price}、{shares}")
    params = cost_params()
    amount, fee, tax = _trade_cost(side, instrument_type, shares, price, params)
    cash_change = amount - fee - tax if side == "sell" else -(amount + fee)
    return ok("trade_cost", CALC_SOURCE, {
        "amount": amount,
        "fee": fee,
        "tax": tax,
        "cash_change": cash_change,
        "steps": {
            "fee_rate": params.fee_rate,
            "fee_discount": params.fee_discount,
            "fee_min": params.fee_min,
            "tax_rate": tax_rate(instrument_type, params) if side == "sell" else 0.0,
        },
    })


# ---------- 練習工具（account_id 為綁定參數） ----------


class _Display:
    """把引擎的資料轉成顯示版；盲測時代號換成代稱、月份換成「第 n 個月」。"""

    def __init__(self, exercise: Exercise, market: MarketData) -> None:
        """記下練習與行情；盲測代稱的反查表由 aliases 建立。"""
        self.exercise = exercise
        self.market = market
        self.blind = exercise.blind
        self._reverse = {alias: code for code, alias in exercise.aliases.items()}

    def code(self, code: str) -> str:
        """代號的顯示版：盲測為代稱（現金維持 CASH），否則為原代號。"""
        if not self.blind or code == CASH_CODE:
            return code
        return display_name(self.exercise, code, self.market)

    def name(self, code: str) -> str:
        """標的名稱的顯示版：盲測為代稱，否則為「代號 名稱」；現金為「現金」。"""
        return display_name(self.exercise, code, self.market)

    def month(self, round_no: int, month: str) -> str:
        """月份的顯示版：盲測為「第 n 個月」，否則為真實年月。"""
        return display_month(round_no) if self.blind else month

    def text(self, text: str | None, codes: set[str]) -> str | None:
        """盲測時把文字中的真實代號換成代稱（例如不可執行的原因）。"""
        if text is None or not self.blind:
            return text
        for code in sorted(codes, key=len, reverse=True):
            if code and code != CASH_CODE:
                text = text.replace(code, self.name(code))
        return text

    def weights(self, weights: dict[str, float]) -> dict[str, float]:
        """權重表的鍵換成顯示版代號。"""
        return {self.code(code): value for code, value in weights.items()}

    def real_code(self, code: str) -> str:
        """把 LLM 或 Coordinator 傳來的代號還原成真實代號：盲測時接受代稱。"""
        return self._reverse.get(code.strip(), code.strip())

    def account(self, state: AccountState) -> dict:
        """AccountState 的顯示版（不含 user_id；盲測不含起始月份）。"""
        holdings = []
        for h in state.holdings.values():
            holdings.append({
                "code": self.code(h.code), "name": self.name(h.code), "shares": h.shares,
                "cost_total": h.cost_total, "avg_cost": h.cost_total / h.shares if h.shares else None,
            })
        data = {
            "account_id": state.id,
            "exercise_id": state.exercise_id,
            "blind": self.blind,
            "status": state.status,
            "round_no": state.current_round,
            "rounds": self.exercise.rounds,
            "month": self.month(state.current_round, state.month),
            "cash": state.cash,
            "invested": state.invested,
            "costs_total": state.costs_total,
            "round_contribution": state.round_contribution,
            "holdings": holdings,
            "round_trades": [self._trade(t.model_dump()) for t in state.round_trades],
            "round_dividends": [{**d.model_dump(), "code": self.code(d.code)} for d in state.round_dividends],
            "round_splits": [{**s.model_dump(), "code": self.code(s.code)} for s in state.round_splits],
        }
        if not self.blind:
            data["start_month"] = state.start_month
        return data

    def _trade(self, trade: dict) -> dict:
        """一筆成交紀錄的顯示版。"""
        return {**trade, "code": self.code(trade["code"]), "month": self.month(trade["round_no"], trade["month"])}

    def snapshot(self, snapshot: Snapshot) -> dict:
        """Snapshot 的顯示版。"""
        data = snapshot.model_dump()
        data["month"] = self.month(snapshot.round_no, snapshot.month)
        data["holdings"] = [{**h, "code": self.code(h["code"]), "name": self.name(h["code"])} for h in data["holdings"]]
        data["weights"] = self.weights(snapshot.weights)
        data["trades"] = [self._trade(t) for t in data["trades"]]
        data["splits"] = [{**s, "code": self.code(s["code"])} for s in data["splits"]]
        data["dividends"] = [{**d, "code": self.code(d["code"])} for d in data["dividends"]]
        return data

    def preview(self, preview: TradePreview, orders: list[Order]) -> dict:
        """TradePreview 的顯示版；不可執行原因中的真實代號也換成代稱。"""
        codes = {*self.exercise.instruments, *(o.code for o in orders)}
        data = preview.model_dump()
        data["lines"] = [
            {**line, "code": self.code(line["code"]), "name": self.name(line["code"]),
             "reason": self.text(line["reason"], codes)}
            for line in data["lines"]
        ]
        data["reason"] = self.text(preview.reason, codes)
        data["weights_after"] = self.weights(preview.weights_after)
        return data

    def comparison(self, comparison: StrategyComparison) -> dict:
        """StrategyComparison 的顯示版；盲測不輸出起始月份。"""
        data = comparison.model_dump()
        data["code"] = self.code(comparison.code)
        data["name"] = self.name(comparison.code)
        if self.blind:
            data["start_month"] = display_month(1)
        return data


def _load(account_id: int) -> tuple[AccountState, _Display]:
    """讀出帳戶與顯示轉換器；帳戶或練習不存在時丟出 LookupError。"""
    try:
        state = engine.get_account(account_id)
    except engine.SimError as exc:
        raise LookupError(str(exc)) from exc
    exercise = engine.load_exercise(state.exercise_id)
    return state, _Display(exercise, MarketData.from_db())


def _engine_tool(tool: str, account_id: int, build) -> ToolResult:
    """執行一個練習工具；帳戶不存在為 NOT_FOUND，引擎拒絕為 SIM_ERROR。"""
    try:
        state, view = _load(account_id)
        data = build(state, view)
    except (LookupError, KeyError) as exc:
        return failed(tool, ENGINE_SOURCE, f"NOT_FOUND: {exc}")
    except engine.SimError as exc:
        return failed(tool, ENGINE_SOURCE, f"SIM_ERROR: {exc}")
    return ok(tool, ENGINE_SOURCE, data)


@tool_function(ENGINE_SOURCE)
def get_account(account_id: int) -> ToolResult:
    """查詢練習帳戶目前的狀態：回合、現金、投入本金、累計成本、持股與本回合的成交、配息、分割。

    Args:
        account_id: 練習帳戶（由系統綁定）
    """
    return _engine_tool("get_account", account_id, lambda state, view: view.account(state))


@tool_function(ENGINE_SOURCE)
def get_snapshot(account_id: int, round_no: int | None = None, live: bool = False) -> ToolResult:
    """查詢練習帳戶某回合結束時的全部指標（市值、損益、單位淨值、累積與年化報酬、權重、最大回撤等）。

    Args:
        account_id: 練習帳戶（由系統綁定）
        round_no: 指定回合；省略時取最後一個已結束的回合（還沒有任何回合結束時改用目前回合的即時值）
        live: true 時改回傳目前回合（尚未結束）的即時指標
    """

    def build(state: AccountState, view: _Display) -> dict:
        """依參數取出 Snapshot 並轉成顯示版。"""
        snapshots = engine.get_snapshots(state.id)
        is_live = False
        if live or (round_no is None and not snapshots):
            snapshot, is_live = engine.live_snapshot(state.id), state.status == "active"
        elif round_no is None:
            snapshot = snapshots[-1]
        else:
            matched = [s for s in snapshots if s.round_no == round_no]
            if not matched:
                raise LookupError(f"回合 {round_no} 尚未結束或不存在")
            snapshot = matched[0]
        return {**view.snapshot(snapshot), "live": is_live}

    return _engine_tool("get_snapshot", account_id, build)


@tool_function(ENGINE_SOURCE)
def preview_trade(account_id: int, orders: list[Order]) -> ToolResult:
    """試算一批下單（以本月收盤價、先賣後買）：每筆的金額、手續費、證交稅，以及下單後的現金與權重；不會成交。

    Args:
        account_id: 練習帳戶（由系統綁定）
        orders: 下單清單，每筆為 {code, side, shares}；盲測時 code 可以用代稱
    """

    def build(state: AccountState, view: _Display) -> dict:
        """把代稱還原成真實代號後呼叫引擎試算。"""
        real = [o.model_copy(update={"code": view.real_code(o.code)}) for o in orders]
        return view.preview(engine.preview_trade(state.id, real), real)

    return _engine_tool("preview_trade", account_id, build)


@tool_function(ENGINE_SOURCE)
def compare_strategies(account_id: int, code: str | None = None) -> ToolResult:
    """以練習的期間比較單筆投入與定期定額的期末結果（只由 Coordinator 在練習結束時呼叫）。

    Args:
        account_id: 練習帳戶（由系統綁定）
        code: 比較的標的；省略時為練習清單中第一個非現金標的，盲測時可以用代稱
    """

    def build(state: AccountState, view: _Display) -> dict:
        """依練習的起始月份、回合數與初始資金比較兩種策略（與 app.py 的揭曉區塊相同）。"""
        exercise = view.exercise
        target = view.real_code(code) if code else next(c for c in exercise.instruments if c != CASH_CODE)
        comparison = _compare_strategies(target, state.start_month, exercise.rounds, exercise.initial_cash)
        return view.comparison(comparison)

    return _engine_tool("compare_strategies", account_id, build)


CALC_TOOLS = [fv_monthly, required_annual_rate, annualized_return, recovery_gain, trade_cost]
ACCOUNT_TOOLS = [get_account, get_snapshot, preview_trade, compare_strategies]
TOOLS = [*CALC_TOOLS, *ACCOUNT_TOOLS]


# ---------- Resources（唯讀） ----------

CONFIG_SOURCE = "sim:config"
EXERCISE_SOURCE = "sim:exercise"
PROMPT_VERSION = "v1"
MAX_ROUND = 120
# config.yaml simulation 區段註解標示的知識庫文件 ID（費率數字以這些文件為準）
COST_DOC_REFS: dict[str, str | None] = {
    "fee_rate": "D-01",
    "fee_discount": None,     # 券商折扣，不是法規數字
    "fee_min": "D-01",
    "tax_rate_stock": "D-02",
    "tax_rate_etf": "D-02",
}
_EXERCISE_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# 盲測文字中要遮蔽的年月：2024-01、2024/1、2024 年 1 月、2024 年、民國 113 年
_YEAR_MONTH = re.compile(r"(?:19|20)\d{2}\s*(?:[-/.]\s*\d{1,2}|年\s*(?:\d{1,2}\s*月)?)|民國\s*\d{2,3}\s*年")
PERIOD_HIDDEN = "（期間於練習結束後揭曉）"


@tool_function(CONFIG_SOURCE)
def cost_rules() -> ToolResult:
    """目前模擬引擎使用的交易成本參數（config 的 simulation 區段）與各參數的知識庫文件 ID。"""
    params = cost_params()
    return ok("cost_rules", CONFIG_SOURCE, {
        "fee_rate": params.fee_rate,
        "fee_discount": params.fee_discount,
        "fee_min": params.fee_min,
        "tax_rate_stock": params.tax_rate_stock,
        "tax_rate_etf": params.tax_rate_etf,
        "tax_rate_bond_etf": tax_rate("bond_etf", params),
        "doc_refs": dict(COST_DOC_REFS),
        "rules": [
            "手續費 = 成交金額 × fee_rate × fee_discount，不足 fee_min 元以 fee_min 計",
            "證交稅只在賣出時收取：股票用 tax_rate_stock，ETF 與債券 ETF 用 tax_rate_etf",
        ],
    })


def _real_names(exercise: Exercise) -> dict[str, str]:
    """練習標的的真實名稱（代號 → 名稱），從行情資料庫讀取；讀不到時回傳空 dict（只遮蔽代號）。"""
    try:
        market = MarketData.from_db()
    except Exception:  # noqa: BLE001 — 資料庫還沒有行情時不影響顯示
        return {}
    names: dict[str, str] = {}
    for code in exercise.instruments:
        try:
            names[code] = market.instrument(code).name
        except KeyError:
            continue
    return names


def blind_text(text: str, exercise: Exercise, names: dict[str, str] | None = None) -> str:
    """盲測文字的顯示版：真實名稱與代號換成代稱（先換長的），年月換成 PERIOD_HIDDEN；非盲測原樣回傳。"""
    if not exercise.blind:
        return text
    replacements: dict[str, str] = {}
    for code in {*exercise.instruments, *exercise.aliases}:
        if code == CASH_CODE:
            continue
        alias = display_name(exercise, code)
        replacements[code] = alias
        name = (names or {}).get(code)
        if name:
            replacements[name] = alias
    for real in sorted(replacements, key=len, reverse=True):
        text = text.replace(real, replacements[real])
    return _YEAR_MONTH.sub(PERIOD_HIDDEN, text)


@tool_function(EXERCISE_SOURCE)
def exercise_info(exercise_id: str) -> ToolResult:
    """練習的顯示資訊（title、learning_goals、intro、rounds、blind、initial_cash、monthly_contribution）。

    不輸出 instruments、aliases、起始月份、events、scripted_student；盲測練習的文字經 blind_text() 轉換。
    """
    if not _EXERCISE_ID.fullmatch(exercise_id):
        raise ValueError(f"exercise_id 格式不符：{exercise_id}")
    try:
        exercise = engine.load_exercise(exercise_id)
    except KeyError:
        return failed("exercise_info", EXERCISE_SOURCE, f"NOT_FOUND: 沒有練習 {exercise_id}")
    names = _real_names(exercise) if exercise.blind else {}
    return ok("exercise_info", EXERCISE_SOURCE, {
        "exercise_id": exercise.id,
        "title": blind_text(exercise.title, exercise, names),
        "learning_goals": [blind_text(g, exercise, names) for g in exercise.learning_goals],
        "intro": blind_text(exercise.intro, exercise, names),
        "rounds": exercise.rounds,
        "blind": exercise.blind,
        "initial_cash": exercise.initial_cash,
        "monthly_contribution": exercise.monthly_contribution,
    })


# ---------- Prompt ----------


def coach_review_prompt(round_no: int) -> str:
    """coach_review（v1）的內容：教練提示詞原文（system2.coach_prompt_file）加上回合檢討的任務；round_no 不合法時丟出 ValueError。

    只寫「第 n 個月」，不放帳戶資料或引擎數字；教練需要的數字一律呼叫 get_snapshot、get_account 取得。
    """
    if isinstance(round_no, bool) or not 1 <= round_no <= MAX_ROUND:
        raise ValueError(f"round_no 必須介於 1 與 {MAX_ROUND}：{round_no}")
    template = (PROJECT_ROOT / load_config().system2.coach_prompt_file).read_text(encoding="utf-8")
    month = display_month(round_no)
    return with_task(template, (
        f"## 本次任務（coach_review {PROMPT_VERSION}）\n"
        f"學生剛結束{month}。請先呼叫 get_snapshot（round_no={round_no}）與 get_account 取得結果，"
        "再依工具結果回顧這個月：市值與損益的變化、本月的成交與成本、最大跌幅，以及學生的決定背後的觀念。\n"
        "月份一律寫「第 n 個月」，標的一律使用工具結果中的名稱（盲測時為代稱）。"
    ))


def build_server() -> FastMCP:
    """建立 finlit-sim 的 FastMCP Server，註冊工具、Resources 與 Prompt；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)

    @mcp.resource("sim://rules/costs", name="sim_cost_rules", mime_type="application/json",
                  description="模擬引擎目前的手續費與證交稅參數及其知識庫文件 ID（D-01、D-02）；內容為 ToolResult JSON")
    def sim_cost_rules() -> str:
        """sim://rules/costs。"""
        return resource_json(cost_rules())

    @mcp.resource("sim://exercise/{exercise_id}", name="sim_exercise", mime_type="application/json",
                  description="練習的顯示資訊（盲測時不含真實代號、名稱與年月）；內容為 ToolResult JSON")
    def sim_exercise(exercise_id: str) -> str:
        """sim://exercise/{exercise_id}。"""
        return resource_json(exercise_info(exercise_id))

    @mcp.prompt(name="coach_review", version=PROMPT_VERSION,
                description=f"（{PROMPT_VERSION}）以 FinLit 投資練習教練規則檢討一個回合（第 n 個月）")
    def coach_review(round_no: int) -> str:
        """coach_review 的 MCP 包裝。"""
        return render_prompt(coach_review_prompt, round_no=round_no)

    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
