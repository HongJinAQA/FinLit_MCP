"""模擬財務人生的服務（docs/spec/architecture_life.md 第 10.2 節）：開始、預覽、月結、年終。

讀寫一律透過 shared/db.py；計算一律透過 shared/life/engine.py 與 review.py。畫面與 MCP Server 只呼叫這裡。
"""

from pydantic import BaseModel

from shared import db
from shared.config import LifeV2Settings, load_config
from shared.db import VersionConflict
from shared.life import cards, engine, review
from shared.life.market import LifeMarket, load_market
from shared.life.models import (
    CardEffect,
    LifePlan,
    LifeState,
    MonthDecisions,
    MonthLog,
    MonthResult,
    OrderInput,
    TradeResult,
)
from shared.life.rules import LifeRules, load_rules
from shared.plan import calc, flow
from shared.plan import client as client_info
from shared.plan import service as plan_service
from shared.plan.models import PlanProfile
from shared.sim import costs

TREND_MONTHS = 6

__all__ = ["VersionConflict", "LifeError", "start", "preview", "advance", "history", "year_end", "restart"]


class LifeError(Exception):
    """操作順序不對（例如還沒完成規劃書就開始模擬）時丟出；訊息可以直接顯示給使用者。"""


class MarketRow(BaseModel):
    """預覽中的一檔標的（只用代稱）。"""

    code: str
    alias: str
    kind_label: str
    price: float
    change: float
    trend: list[float]
    shares: int = 0
    value: int = 0


class MonthPreview(BaseModel):
    """下一個月（還沒月結）的畫面資料。"""

    month: int
    months: int
    card: cards.CardView
    income: int
    living: int
    min_payments: int
    plan: LifePlan
    surplus: int
    market: list[MarketRow]
    state: LifeState
    last: MonthLog | None = None


def v2_files() -> LifeV2Settings:
    """規則版本 2 的檔案（config 的 life.v2；讀不到設定時用預設值）。"""
    try:
        return load_config().life.v2
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        return LifeV2Settings()


def engine_version(profile_id: str) -> int:
    """這次模擬的規則版本；還沒開始或沒有記錄的舊存檔為 1（docs/spec/architecture_client.md 第 4.1 節）。"""
    run = db.get_life_run(profile_id)
    return 1 if run is None else version_of(run["plan"])


def version_of(stored: dict) -> int:
    """life_runs.plan_json 的規則版本。"""
    return int(stored.get("engine_version", 1))


def _market(version: int = 1) -> LifeMarket:
    """某個規則版本的行情與代稱（盲測詞一律用版本 1，見 load_market().blind_terms()）。"""
    return load_market(v2_files().market_file) if version >= 2 else load_market()


def _rules(version: int = 1) -> LifeRules:
    """某個規則版本的規則檔。"""
    return load_rules(v2_files().rules_file) if version >= 2 else load_rules()


def _deck(version: int = 1, name: str = "你") -> cards.Deck:
    """某個規則版本的卡片；name 為版本 2 文字中對客戶的稱呼。"""
    return cards.load_deck(v2_files().cards_file, name) if version >= 2 else cards.load_deck()


def market_for(profile_id: str) -> LifeMarket:
    """這次模擬用的行情（依規則版本）。"""
    return _market(engine_version(profile_id))


def rules_for(profile_id: str) -> LifeRules:
    """這次模擬用的規則檔（依規則版本）。"""
    return _rules(engine_version(profile_id))


def name_for(profile: PlanProfile) -> str:
    """版本 2 的文字中對客戶的稱呼；self 模式為「你」。"""
    return profile.display_name if profile.mode == "persona" else "你"


def _context(profile: PlanProfile, version: int = 1) -> engine.EngineContext:
    """引擎需要的外部資料。"""
    return engine.context_for(profile, _market(version), _rules(version), plan_service.rules(), costs.cost_params())


def _run(profile_id: str) -> dict:
    """已開始的模擬；還沒開始時丟出 LifeError。"""
    run = db.get_life_run(profile_id)
    if run is None:
        raise LifeError("還沒開始模擬財務人生")
    return run


def started(profile_id: str) -> bool:
    """是否已開始模擬。"""
    return db.get_life_run(profile_id) is not None


def plan_of(profile_id: str) -> LifePlan:
    """鎖定的計畫 v1。"""
    return LifePlan(**_run(profile_id)["plan"])


def start(profile_id: str, dca_code: str | None = None) -> LifePlan:
    """規劃書（第 LIFE_STEP − 1 步）完成後開始模擬：鎖定計畫 v1 與定期定額標的；重複呼叫回傳既有的計畫。"""
    existing = db.get_life_run(profile_id)
    if existing is not None:
        return LifePlan(**existing["plan"])
    _, state = flow.load_state(profile_id)
    if flow.LIFE_STEP - 1 not in state.completed:
        raise LifeError("請先選定一個方案，並完成第 5 步的規劃書")
    allocation = flow.chosen_allocation(profile_id)
    if allocation is None:
        raise LifeError("請先在第 4 步選定一個方案")
    if dca_code is not None and dca_code not in _market().codes():
        raise LifeError("定期定額的標的不存在")
    profile = plan_service.require_profile(profile_id)
    withdrawal = flow.chosen_withdrawal(profile_id)
    plan = LifePlan(allocation=allocation, dca_code=dca_code, emergency_target_months=flow.target_months(state),
                    **({"withdrawal": withdrawal} if withdrawal else {}))
    start_state = engine.start_state(profile, plan_service.rules(), plan.withdrawal)
    # 檔案在開始時存一份快照：模擬期間的基本收支以快照為準，不受之後修改影響
    stored = plan.model_dump() | {"profile": profile.model_dump()}
    return LifePlan(**db.create_life_run(profile_id, stored, start_state.model_dump())["plan"])


def target_of(plan: LifePlan) -> float:
    """計畫的預備金目標月數；舊資料沒有鎖定時用規則檔的參考下界（決策 D-68）。"""
    if plan.emergency_target_months is not None:
        return plan.emergency_target_months
    return plan_service.rules().emergency_months_min


def _dca_of(profile_id: str, plan: LifePlan | None) -> str | None:
    """目前的定期定額標的：每日人生在模擬中可以更改（決策 D-142），其餘用計畫鎖定的標的。"""
    if plan is None:
        return None
    from shared.life import daily_service   # 延遲匯入：daily_service 匯入了本模組

    if daily_service.is_daily(profile_id):
        try:
            return daily_service.current_dca(profile_id)
        except LifeError:
            return plan.dca_code
    return plan.dca_code


def profile_of(profile_id: str) -> PlanProfile:
    """開始模擬時的檔案快照。"""
    return PlanProfile(**_run(profile_id)["plan"]["profile"])


def _months(profile_id: str) -> list[dict]:
    """已月結的月份。"""
    return db.list_life_months(profile_id)


def current_state(profile_id: str) -> LifeState:
    """目前的帳面：每日人生為最新一天；每月模擬為最近一次月結，還沒月結時為起始帳面。"""
    day = db.latest_life_day(profile_id)
    if day is not None:
        return LifeState(**day["state"]["life"])
    months = _months(profile_id)
    return LifeState(**(months[-1]["state"] if months else _run(profile_id)["start"]))


def history(profile_id: str) -> list[MonthLog]:
    """全部已月結的月份明細。"""
    return [MonthLog(**m["log"]) for m in _months(profile_id)]


def finished(profile_id: str) -> bool:
    """是否已完成全部月份。"""
    return started(profile_id) and len(_months(profile_id)) >= rules_for(profile_id).months


def card_for(profile_id: str, month: int, profile: PlanProfile) -> tuple[cards.Card, int]:
    """第 month 個月的卡片與縮放後的金額。"""
    version = engine_version(profile_id)
    ctx = _context(profile, version)
    card = cards.draw(_deck(version, name_for(profile)), profile_id, month)
    return card, cards.scaled_amount(card, ctx.income, ctx.living)


def preview(profile_id: str) -> MonthPreview:
    """下一個月的畫面資料：卡片、收支、行情（顯示到本月收盤，決策 D-24）與帳面；全部月份完成時丟出 LifeError。"""
    if finished(profile_id):
        raise LifeError("12 個月已經全部完成")
    profile = profile_of(profile_id)
    ctx = _context(profile)
    state = current_state(profile_id)
    n = state.month + 1
    card, amount = card_for(profile_id, n, profile)
    plan = plan_of(profile_id)
    living = ctx.living + state.living_delta
    min_payments = sum(d.min_payment for d in state.debts if d.balance > 0)
    rows = []
    for code in ctx.market.codes():
        price = ctx.market.price(code, n)
        shares = state.shares(code)
        rows.append(MarketRow(code=code, alias=ctx.market.alias(code), kind_label=ctx.market.kind_label(code),
                              price=price, change=ctx.market.change(code, n),
                              trend=[ctx.market.price(code, m) for m in range(max(0, n - TREND_MONTHS), n + 1)],
                              shares=shares, value=calc.money(shares * price)))
    logs = history(profile_id)
    return MonthPreview(month=n, months=ctx.rules.months, card=cards.view(card, amount, ctx.market, n),
                        income=ctx.income, living=living, min_payments=min_payments, plan=plan,
                        surplus=ctx.income - living - min_payments, market=rows, state=state,
                        last=logs[-1] if logs else None)


def preview_orders(profile_id: str, orders: list[OrderInput]) -> list[TradeResult]:
    """下單試算（不改變帳面）。"""
    profile = profile_of(profile_id)
    state = current_state(profile_id)
    return engine.preview_orders(state, orders, state.month + 1, _context(profile))


def card_effect(profile_id: str, month: int, option_id: str | None, profile: PlanProfile,
                state: LifeState) -> tuple[cards.Card, CardEffect]:
    """第 month 個月卡片的效果（決策卡必須選一個選項）。"""
    card, amount = card_for(profile_id, month, profile)
    try:
        return card, cards.effect(card, option_id, amount, state.insured)
    except ValueError as exc:
        raise LifeError("請先選擇這張卡片的選項") from exc


def advance(profile_id: str, expected_month: int, idem_key: str, decisions: MonthDecisions) -> MonthResult:
    """月結（冪等）：同一個 idem_key 重送時回傳已寫入的結果；畫面過時時丟出 VersionConflict。

    第 12 個月月結後產生年終盤點（不含 AI 評等），並把模擬財務人生（flow.LIFE_STEP）標為完成。
    """
    existing = next((m for m in _months(profile_id) if m["month"] == expected_month), None)
    if existing is not None:
        if existing["idem_key"] == idem_key:
            return MonthResult(state=LifeState(**existing["state"]), log=MonthLog(**existing["log"]))
        raise VersionConflict(f"第 {expected_month} 個月已經月結過，請重新整理畫面")
    plan = plan_of(profile_id)
    state = current_state(profile_id)
    if expected_month != state.month + 1:
        raise VersionConflict(f"畫面已過時：下一個月是第 {state.month + 1} 個月")
    if expected_month > _rules().months:
        raise LifeError("12 個月已經全部完成")
    profile = profile_of(profile_id)
    option = decisions.card.option_id if decisions.card else None
    card, effect = card_effect(profile_id, expected_month, option, profile, state)
    result = engine.step(state, plan, decisions, effect, _context(profile))
    card_record = {"id": card.id, "option_id": option, "title": card.title}
    row, repeated = db.insert_life_month(profile_id, expected_month, idem_key, decisions.model_dump(), card_record,
                                         result.state.model_dump(), result.log.model_dump())
    if repeated:
        return MonthResult(state=LifeState(**row["state"]), log=MonthLog(**row["log"]))
    if expected_month == _rules().months:
        _finish(profile_id)
    return result


def _finish(profile_id: str) -> None:
    """產生年終盤點並把模擬財務人生標為完成。"""
    db.save_life_review(profile_id, build_year_end(profile_id).model_dump())
    flow.complete_life(profile_id)


def build_year_end(profile_id: str) -> review.YearEndReview:
    """由月份紀錄計算年終盤點；規則檔有 scoring 時（版本 2）用四個評分面向。"""
    start_state = LifeState(**_run(profile_id)["start"])
    rules = rules_for(profile_id)
    score = None
    if rules.scoring is not None:
        from shared.life import daily_service   # 延遲匯入：daily_service 匯入了本模組

        score = daily_service.score(profile_id)
    return review.build_review(history(profile_id), start_state, current_state(profile_id), market_for(profile_id),
                               rules, score)


def year_end(profile_id: str) -> review.YearEndReview:
    """年終盤點；還沒完成 12 個月時丟出 LifeError。"""
    stored = db.get_life_review(profile_id)
    if stored is not None:
        return review.YearEndReview(**stored["review"])
    if not finished(profile_id):
        raise LifeError("還沒完成 12 個月")
    result = build_year_end(profile_id)
    db.save_life_review(profile_id, result.model_dump())
    return result


def ai_review(profile_id: str) -> dict | None:
    """已存的年終 AI 評等（第 14 節）；沒有時為 None。"""
    stored = db.get_life_review(profile_id)
    return None if stored is None else stored["ai"]


def _ratio(part: float, whole: float) -> float | None:
    """比例（小數四位）；分母為 0 時為 None。"""
    return calc.ratio(part / whole) if whole else None


def fact_sheet(profile_id: str, raw: bool) -> dict:
    """客戶資料表（規格第 12.2 節）：預設只有衍生數值；raw 為 True（使用者同意）時加上金額。

    客戶模式另有 client（背景、在意的事、要求與目標；architecture_client.md 第 2.2 節），模擬開始後用開始時的快照；
    文字中的金額由 MCP Server 依權限遮蔽。self 模式沒有這個欄位。
    """
    profile = profile_of(profile_id) if started(profile_id) else plan_service.require_profile(profile_id)
    ctx = _context(profile, engine_version(profile_id))
    state = current_state(profile_id) if started(profile_id) else engine.start_state(profile, plan_service.rules())
    logs = history(profile_id) if started(profile_id) else []
    last = logs[-1] if logs else None
    market_value = last.market_value if last else 0
    assets = state.cash + state.goal + state.other_assets + market_value
    living = ctx.living + state.living_delta
    min_payments = sum(d.min_payment for d in state.debts if d.balance > 0)
    outflow = living + min_payments
    plan = plan_of(profile_id) if started(profile_id) else None
    total_alloc = plan.allocation.total() if plan else 0
    data: dict = {
        "month": state.month,
        "income_stability": "單一固定收入" if len(profile.incomes) == 1 else "多項收入",
        "debt_ratio": _ratio(state.debt_total, assets),
        "has_high_interest_debt": state.high_interest_left > 0,
        "asset_mix": {"cash": _ratio(state.cash, assets), "goal": _ratio(state.goal, assets),
                      "investments": _ratio(market_value, assets), "other": _ratio(state.other_assets, assets)},
        "savings_rate": last.savings_rate if last else _ratio(ctx.income - living - min_payments, ctx.income),
        "emergency_months": last.emergency_months if last else engine.emergency_months(state.cash, outflow),
        "emergency_target_months": None if plan is None else target_of(plan),
        "debt_service_ratio": _ratio(min_payments, ctx.income),
        "plan_allocation_share": None if plan is None else {
            k: _ratio(v, total_alloc) for k, v in plan.allocation.model_dump().items() if v},
        "dca_alias": None if (dca := _dca_of(profile_id, plan)) is None else ctx.market.alias(dca),
        "deviated_last_month": bool(last and last.deviated),
        "behaviors": [{"id": b.id, "month": b.month} for log in logs for b in log.behaviors],
    }
    run = db.get_life_run(profile_id)
    snapshot = run["plan"].get("client") if run else None
    client = client_info.ClientInfo(**snapshot) if snapshot else client_info.client_for(profile)
    if client is not None:
        data["client"] = client_info.fact_view(client, profile)
    if raw:
        bonus = 0
        if started(profile_id):
            card, amount = card_for(profile_id, 1, profile)
            bonus = amount if card.category == "yearend" else 0
        data |= {"monthly_income": ctx.income, "annual_income": ctx.income * 12 + bonus, "cash": state.cash,
                 "goal": state.goal, "market_value": market_value, "total_assets": assets,
                 "total_debt": state.debt_total, "net_worth": assets - state.debt_total,
                 "plan_allocation": None if plan is None else plan.allocation.model_dump()}
    return data


def month_view(profile_id: str, month: int | None, raw: bool) -> dict:
    """工具用的月份資料（規格第 12.1 節 get_life_month）：卡片（不含效果）、行情漲跌、持股比例與帳面指標。

    month 省略時為目前要處理的月份（還沒月結）；全部完成時為最後一個月。只用代稱，不含真實代號、名稱與年份。
    """
    profile = profile_of(profile_id)
    ctx = _context(profile, engine_version(profile_id))
    logs = history(profile_id)
    current = len(logs) + 1 if len(logs) < ctx.rules.months else ctx.rules.months
    n = current if month is None else month
    if not 1 <= n <= min(current, ctx.rules.months):
        raise LifeError(f"沒有第 {n} 個月的資料")
    done = n <= len(logs)
    state = LifeState(**_months(profile_id)[n - 1]["state"]) if done else current_state(profile_id)
    card, amount = card_for(profile_id, n, profile)
    view = cards.view(card, amount, ctx.market, n, hide_amount=not raw)
    values = {h.code: h.shares * ctx.market.price(h.code, n) for h in state.holdings}
    total = sum(values.values())
    data: dict = {
        "month": n, "status": "settled" if done else "deciding",
        "card": {"title": view.title, "category": view.category_label, "text": view.text, "kind": view.kind,
                 "options": [o["label"] for o in view.options]},
        "market": [{"alias": ctx.market.alias(c), "kind": ctx.market.kind_label(c),
                    "change": calc.ratio(ctx.market.change(c, n))} for c in ctx.market.codes()],
        "holdings_share": [{"alias": ctx.market.alias(c), "share": _ratio(v, total)} for c, v in values.items()],
        "high_interest_cleared": state.high_interest_left == 0,
    }
    if done:
        log = logs[n - 1]
        chosen = _months(profile_id)[n - 1]["card"] or {}
        option = next((o["label"] for o in view.options if o["id"] == chosen.get("option_id")), None)
        data |= {"chosen_option": option, "emergency_months": log.emergency_months, "savings_rate": log.savings_rate,
                 "deviated": log.deviated, "behaviors": [b.id for b in log.behaviors]}
        if raw:
            data |= {"cash": log.cash_end, "debt_total": log.debt_total, "market_value": log.market_value,
                     "net_worth": log.net_worth, "interest": log.interest, "dividends": log.dividends}
    elif raw:
        data |= {"cash": state.cash, "debt_total": state.debt_total}
    return data


def behaviors_view(profile_id: str) -> list[dict]:
    """工具用的行為紀錄（不含金額）。"""
    from shared.life.behaviors import BEHAVIOR_LABELS

    return [{"id": b.id, "label": BEHAVIOR_LABELS.get(b.id, b.id), "month": b.month, **b.detail}
            for log in history(profile_id) for b in log.behaviors]


def save_ai_review(profile_id: str, ai: dict) -> None:
    """寫入年終 AI 評等（年終盤點本身不變）。"""
    db.save_life_review(profile_id, year_end(profile_id).model_dump(), ai)


def meeting_brief(profile_id: str, quarter: int) -> dict | None:
    """已存的第 quarter 次季度會議摘要（architecture_client.md 第 13.6 節）；沒有時為 None。"""
    return db.get_meeting_brief(profile_id, quarter)


def save_meeting_brief(profile_id: str, quarter: int, data: dict) -> None:
    """保存季度會議摘要；同一季已經有時不覆寫（只產生一次，D-195）。"""
    db.save_meeting_brief(profile_id, quarter, data)


def meeting_briefs(profile_id: str) -> dict[int, dict]:
    """全部已存的季度會議摘要：季度 → 摘要。"""
    return {int(b["quarter"]): b for b in db.list_meeting_briefs(profile_id)}


def restart(profile_id: str) -> None:
    """刪除模擬資料，可以重新開始（計畫 v1 依目前第 4 步選定的方案）。"""
    db.delete_life_data(profile_id)
    flow.reopen_life(profile_id)
