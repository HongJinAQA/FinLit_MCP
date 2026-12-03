"""行為偵測（docs/spec/architecture_life.md 第 7 節）：每月月結時由引擎呼叫。

行為紀錄給年終盤點與教練使用；detail 只放比例、代稱與月份等說明用的資料。
"""

from typing import TYPE_CHECKING

from shared.life.models import BehaviorEvent, CardEffect, LifeState, MonthLog
from shared.plan import calc

if TYPE_CHECKING:
    from shared.life.engine import EngineContext

INVEST_BEHAVIORS = ("invest_unprepared", "panic_sell", "concentration")
BEHAVIOR_LABELS: dict[str, str] = {
    "invest_unprepared": "預備金低於你的目標或有高利負債時投資",
    "panic_sell": "大跌時賠錢賣出",
    "concentration": "投資集中在單一個股",
    "revolving": "現金不足，動用信用卡循環",
    "sell_to_repay": "賣出投資來還高利負債",
    "fraud_avoided": "識破詐騙",
    "fraud_victim": "誤信詐騙",
    "deviation": "偏離計畫",
}


def detect(before_buy: LifeState, after: LifeState, log: MonthLog, effect: CardEffect, month_outflow: int,
           ctx: "EngineContext", target_months: float | None = None) -> list[BehaviorEvent]:
    """偵測這個月的行為；before_buy 是買進前（股利入帳後）的帳面，after 是月結後的帳面。

    target_months 是使用者的預備金目標月數；None 時用規則檔的參考下界（決策 D-68）。
    """
    target = ctx.plan_rules.emergency_months_min if target_months is None else target_months
    n = log.month
    events: list[BehaviorEvent] = []
    done = [t for t in log.trades if t.ok]
    buys = [t for t in done if t.side == "buy"]
    sells = [t for t in done if t.side == "sell"]

    if buys:
        months = calc.ratio(before_buy.cash / month_outflow) if month_outflow > 0 else None
        short = months is not None and months < target
        high = before_buy.high_interest_left > 0
        if short or high:
            events.append(BehaviorEvent(id="invest_unprepared", month=n,
                                        detail={"emergency_months": months, "target_months": target, "high_interest": high,
                                                "aliases": sorted({ctx.market.alias(t.code) for t in buys})}))

    market_drop = ctx.market.benchmark_change(n)
    held_before = {h.code: h for h in before_buy.holdings}
    for t in sells:
        held = held_before.get(t.code)
        if held is None or held.shares == 0:
            continue
        avg_cost = held.cost_total / held.shares
        own_drop = ctx.market.change(t.code, n)
        if t.price < avg_cost and (own_drop <= ctx.rules.panic_drop_instrument or market_drop <= ctx.rules.panic_drop_market):
            events.append(BehaviorEvent(id="panic_sell", month=n,
                                        detail={"alias": ctx.market.alias(t.code), "change": calc.ratio(own_drop),
                                                "market_change": calc.ratio(market_drop)}))

    values = {h.code: h.shares * ctx.market.price(h.code, n) for h in after.holdings}
    total = sum(values.values())
    if total >= ctx.rules.concentration_min_value:
        for code, value in values.items():
            share = value / total
            if ctx.market.instrument_type(code) == "stock" and share > ctx.rules.concentration_share:
                events.append(BehaviorEvent(id="concentration", month=n,
                                            detail={"alias": ctx.market.alias(code), "share": calc.ratio(share)}))

    if log.revolving_added > 0:
        events.append(BehaviorEvent(id="revolving", month=n, detail={}))

    high_names = {d.name for d in before_buy.debts if d.high_interest}
    if sells and any(r.paid > 0 and r.debt_name in high_names for r in log.repayments):
        events.append(BehaviorEvent(id="sell_to_repay", month=n, detail={}))

    if effect.fraud is not None:
        events.append(BehaviorEvent(id=f"fraud_{effect.fraud}", month=n, detail={}))

    if log.deviated:
        events.append(BehaviorEvent(id="deviation", month=n,
                                    detail={"reason": "卡片的選擇超出計畫" if effect.over_plan else "調整了本月分配"}))
    return events
