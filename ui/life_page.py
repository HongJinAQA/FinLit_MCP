"""模擬財務人生的畫面（docs/spec/architecture_daily.md 第 10 節：每日人生）；理財規劃練習室的最後一步，只負責畫面。

數字全部來自 shared/life/daily_service.py 與 service.py；365 天只用代稱與「第 m 個月第 d 天」，真實標的與期間在年終才揭曉。
每天自動前進（st.fragment 的 run_every）；有選擇事件或按「暫停並調整」時停止計時。
第 18 節（Y6）：指標卡一定完整顯示數字、有選擇事件時也可以下單、隨時可以看總結、持股顯示目前報酬。
客戶模式（docs/spec/architecture_client.md 第 12 節，TodayView.client）：客戶來問、規劃師選建議；沒有下單、
暫停並調整、付款帳戶與定期定額的選擇；行情區只有持股表；季度會議可以建議提前還高利負債。self 模式照舊。
"""

import time
import uuid

import pandas as pd
import streamlit as st

from shared.db import VersionConflict
from shared.life import daily_env, meetings
from shared.life import daily_service as daily
from shared.life import review as life_review
from shared.life import service as life
from shared.life.behaviors import BEHAVIOR_LABELS
from shared.life.days import FREE_OPTION, MEAL_SLOTS, PAY_FROM_LABELS, ChoiceInput, DayAction, DayLog
from shared.life.models import MeetingInput, MeetingRecord, OrderInput
from shared.numbers import group_digits
from shared.plan import flow
from shared.plan import service as plan_service
from shared.plan.client import client_for, life_checks
from shared.plan.models import ALLOCATION_LABELS, WITHDRAW_USE_LABELS, Allocation, PlanProfile
from ui.widgets import money_input, parse_money, plain_text, request_scroll, run_scroll_to, run_with_progress, stat_cards

LIGHT_ICON = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
SIDE_LABELS = {"buy": "買進", "sell": "賣出"}
ORDER_MODES = {"amount": "依金額", "shares": "依股數"}   # D-97：預設依金額
NO_DCA = "不設定（投資金額留在現金）"
FREE_KINDS = {"expense": "支出", "income": "收入", "none": "不影響金錢"}
LINE_ICON = {"meal": "🍱", "bill": "🧾", "income": "💰", "event": "📌", "invest": "📈", "debt": "💳", "market": "📊",
             "info": "ℹ️", "action": "🛠️", "summary": ""}
FEED_CSS = """<style>
.st-key-life_feed p { margin-bottom: 0.15rem; }
.st-key-life_feed_latest { border-left: 3px solid #e8a33d; padding-left: 0.5rem; animation: life-roll-in 0.6s ease-out; }
@keyframes life-roll-in { from { opacity: 0; transform: translateY(-12px); } to { opacity: 1; transform: none; } }
</style>"""
FEED_KINDS = ("income", "event", "invest", "debt", "market", "action")   # 捲簾只列這些（三餐與帳單太瑣碎）
TRADE_TAB, ALLOCATION_TAB, SAVE_TAB = "下單買賣", "調整分配", "存錢與還款"   # 暫停時只有這 3 個分頁（第 4.6 節）
MORE_LABEL = "更多：定期定額、三餐、付款帳戶"
ADJUST_KEY = "life_adjust"   # 調整資產（含下單）區塊的容器；「📈 下單買賣」會捲到這裡
SUMMARY_KEY = "life_summary_open"
CIRCLED = {1: "①", 2: "②", 3: "③", 4: "④", 5: "⑤", 6: "⑥"}
MEETING_DECISIONS = {"keep": "維持原計畫", "adjust": "調整分配"}
HIGH_INTEREST_TEXT = {"none": "沒有高利負債", "cleared": "已還清", "reduced": "減少了", "not_reduced": "沒有減少"}
MAX_MONTHLY = 10_000_000     # 每月分配一格的上限（元）


def money(value: float | None) -> str:
    """金額顯示（整數元，千分位）。"""
    return "—" if value is None else f"{value:,.0f} 元"


def months_text(value: float | None) -> str:
    """預備金月數顯示。"""
    return "—" if value is None else f"{value:.1f} 個月"


def signed_money(value: int) -> str:
    """帶正負號的金額（報酬、變化）。"""
    return f"{value:+,} 元"


def rate_text(value: float | None) -> str:
    """報酬率（%，帶正負號）；沒有成本時為「—」。"""
    return "—" if value is None else f"{value * 100:+.2f}%"


def profit_text(profit: int, rate: float | None) -> str:
    """目前報酬：金額與報酬率。"""
    return f"{signed_money(profit)}（{rate_text(rate)}）"


INDICATOR_TEXT = {
    "liquidity": months_text,
    "savings": lambda v: "—" if v is None else f"{v * 100:.1f}%",
    "debt": lambda v: "高利負債已還清" if v == 0 else f"高利負債剩 {v:,} 元",
    "execution": lambda v: f"偏離 {v} 個月",
    "fraud": lambda v: {"avoided": "識破詐騙", "victim": "誤信詐騙", "none": "沒有遇到"}.get(str(v), str(v)),
}


def points_text(value: float | int | None) -> str:
    """分數（最多一位小數，整數不顯示小數點）。"""
    return "—" if value is None else f"{round(value, 1):g}"


def indicator_text(item: life_review.Indicator) -> str:
    """一項年終指標的數值文字；不認得的指標，數字當成分數、文字照原樣顯示（之後新增的面向不必改畫面）。"""
    if item.key in INDICATOR_TEXT:
        return INDICATOR_TEXT[item.key](item.value)
    if item.value is None or isinstance(item.value, str):
        return item.value or "—"
    return f"{points_text(item.value)} 分"


def total_text(result: object) -> str | None:
    """合計分數「72／100 分」（年終盤點或平行人生的一條路線）；沒有計分的規則版本為 None。"""
    total, top = getattr(result, "total_points", None), getattr(result, "max_points", None)
    if total is None:
        return None
    return f"{points_text(total)} 分" if top is None else f"{points_text(total)}／{points_text(top)} 分"


def item_lines(item: life_review.Indicator) -> list[str]:
    """一項指標的各子項（detail["items"]：label、points、max、note）；沒有子項時為空。"""
    lines = []
    for row in item.detail.get("items") or []:
        points, top, note = row.get("points"), row.get("max"), row.get("note")
        score = "不計分" if points is None else points_text(points) + (f"／{points_text(top)}" if top is not None else "") + " 分"
        lines.append(f"- {row.get('label', '')}：{score}" + (f"（{note}）" if note else ""))
    return lines


def render(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """模擬財務人生的進入點：還沒開始 → 開始頁；進行中 → 每日頁；完成 → 年終盤點。"""
    st.header(f"{CIRCLED[flow.display_no(flow.LIFE_STEP)]} 模擬財務人生（365 天）")
    if not life.started(pid):
        start_page(pid, profile)
    elif life.finished(pid):
        year_end_page(pid)
    elif daily.legacy_unfinished(pid):
        st.info("這是舊版「每月」模擬的進度。模擬已改成每天進行的 365 天版本，請重新開始。")
        if st.button("重新開始（每日版）", key="life_restart_legacy", type="primary"):
            life.restart(pid)
            request_scroll()
            st.rerun()
    else:
        day_page(pid, profile)


# ---------------------------------------------------------------- 開始


def _setup(profile: PlanProfile, who: str) -> daily.DailySetup:
    """生活條件（第 16.6 節）：self 模式選城市、通勤、工作型態與三節獎金；練習角色預設為角色的值，可以調整。"""
    env = daily_env.load_env()
    persona = daily_env.person_for(profile)
    cities = [c.id for c in env.cities]
    commutes = [c.id for c in env.commutes]
    st.markdown(f"**{who}的生活條件**（決定物價、通勤與會遇到的事件；可以自己調整）")
    c1, c2, c3 = st.columns(3)
    city = c1.selectbox("住在哪裡", cities, index=cities.index(persona.city) if persona and persona.city in cities else 1,
                        key="life_city", format_func=lambda i: env.city(i).label)
    commute = c2.selectbox("通勤方式", commutes,
                           index=commutes.index(persona.commute) if persona and persona.commute in commutes else 1,
                           key="life_commute", format_func=lambda i: env.label_of(env.commutes, i))
    occupation = None
    if persona:
        c3.text_input("工作", value=persona.occupation, disabled=True, key="life_occupation_persona")
    else:
        occupation = c3.selectbox("工作型態", [o.id for o in env.occupations], key="life_occupation",
                                  format_func=lambda i: env.label_of(env.occupations, i))
    bonus = money_input("端午、中秋的三節獎金（每次，沒有就填 0）", persona.festival_bonus if persona else 0,
                        "life_festival_bonus", max_value=1_000_000)
    return daily.DailySetup(city=city, commute=commute, occupation=occupation, festival_bonus=bonus)


def start_page(pid: str, profile: PlanProfile) -> None:
    """開始前（新的模擬一律是規則版本 2）：玩法說明、生活條件與預算拆分、計畫 v1、定期定額標的，按「開始模擬」。"""
    who = life.name_for(profile)
    client = profile.is_client
    if client:
        st.markdown(client_intro(who))
    else:
        st.markdown("接下來用 **365 天** 執行你的規劃。日子會**自動前進**；"
                    "收支是虛擬的，行情是真實的歷史收盤，以盲測進行：標的只顯示代稱（例如「ETF A」），"
                    "日期只顯示「第 m 個月第 d 天」，年底才揭曉。")
        st.markdown("- **15–20 題重要事件**：遇到時時間會停下來等你選，每一題都可以「自己寫」做法；"
                    "三餐、聚餐這類小事會照你在第 2 步勾的「我在意的事」自動處理，記在流水帳。\n"
                    "- **3 次季度自我檢視**（第 3、6、9 個月底）：停下來看這一季的數據，決定維持或調整，並寫下一句理由。\n"
                    "- 需要時可以按「⏸ 暫停並調整」或「📈 下單買賣」：買賣 ETF、存錢、還款。"
                    f"在{meetings.meeting_name(False)}之外改每月分配，算是離開計畫。")
    allocation = flow.chosen_allocation(pid)
    if allocation is None:
        st.warning("請先在第 4 步選定一個方案。")
        return
    setup = _setup(profile, who)
    preview = daily.preview_setup(pid, setup)
    env = daily_env.load_env()
    person = preview.person
    with st.container(border=True):
        if person.intro:
            st.markdown(f"**{'客戶' if client else '你的角色'}**：{person.intro}")
        st.markdown(f"職業：{person.occupation}｜城市：{env.city(person.city).label}｜"
                    f"通勤：{env.label_of(env.commutes, person.commute)}｜每月 {person.payday} 日發薪"
                    + (f"｜三節獎金每次 {person.festival_bonus:,} 元" if person.festival_bonus else ""))
        b = preview.budget
        meals = "、".join(env.meals[s].get(preview.habits[s]).label for s in MEAL_SLOTS)
        st.markdown(f"**{who}的生活支出怎麼變成每天的花費**（價格為台灣常見的示意價格）  \n"
                    f"- 固定帳單 {money(b.fixed)}：每月 1 日扣款（{'、'.join(b.fixed_items) or '無'}）  \n"
                    f"- 三餐：預設 {meals}，一個月約 {money(preview.meals_month)}（依{who}的餐飲預算 {money(b.food)} 校準）  \n"
                    f"- 日用品：約兩週補貨一次，一個月約 {money(b.goods)}  \n"
                    f"- 交通與其他日常：每天約 {money(preview.other_day)}")
        if b.food_from_default:
            st.caption(f"{who}的支出沒有餐飲項目，三餐以台灣一般價格另外計算，實際花費會比第 2 步的數字多。")
    st.markdown(f"**{who}的計畫 v1（每個發薪日執行）**  \n" + "  \n".join(
        f"{ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in allocation.model_dump().items() if v) or "（沒有分配）")
    withdrawal = flow.chosen_withdrawal(pid)
    if withdrawal is not None and withdrawal.amount > 0:
        where = "第一次定期定額時一起買進（沒有設定時留在現金）" if withdrawal.use == "invest" else "開始時就處理"
        st.markdown(f"**現有存款的動用（一次性）**：{withdrawal.amount:,} 元用於{WITHDRAW_USE_LABELS[withdrawal.use]}，{where}。")
    target = flow.target_months(flow.load_state(pid)[1])
    st.markdown(f"**預備金目標**：{target:g} 個月（第 4 步設定）。投資時預備金低於這個月數，或還有高利負債，會記在行為紀錄。")
    invests = allocation.invest > 0 or (withdrawal is not None and withdrawal.amount > 0 and withdrawal.use == "invest")
    if client:
        st.markdown(client_dca_text(who, allocation.invest))
    elif invests:
        st.caption("📈 定期定額要買哪一檔，開始模擬後在畫面上方選（看得到行情再決定）。")
    if st.button("開始模擬", key="life_start", type="primary"):
        try:
            daily.start_daily(pid, None, setup)
        except life.LifeError as exc:
            st.error(str(exc))
        else:
            request_scroll()
            st.session_state["life_running"] = True     # 定期定額的選擇框在每日頁頂端（決策 D-142）
            st.rerun()


def client_intro(who: str) -> str:
    """客戶模式開始頁的玩法說明（architecture_client.md 第 12.3 節）。"""
    return (f"接下來用 **365 天** 追蹤這份規劃：{who}照計畫過日子，你在旁邊追蹤。日子會**自動前進**；"
            "收支是虛擬的，行情是真實的歷史收盤，以盲測進行：標的只顯示代稱（例如「ETF A」），"
            "日期只顯示「第 m 個月第 d 天」，年底才揭曉。\n"
            f"- **15–20 題重要事件**：{who}遇到時會來問你的建議，你從選項中選一個，{who}會照做；"
            f"三餐、聚餐這類小事{who}會照自己的習慣處理，記在流水帳。\n"
            "- **3 次季度會議**（第 3、6、9 個月底）：督導先整理這一季的摘要，你和"
            f"{who}決定維持或調整計畫，並寫下一句理由；有高利負債時，也可以建議{who}提前還一筆。\n"
            f"- 計畫只在季度會議調整；{who}的帳戶由{who}自己操作，你不替{who}下單。")


def client_dca_text(who: str, invest: int) -> str:
    """客戶模式的定期定額說明：標的是客戶自己決定的 ETF A（第 12.2 節）。"""
    return (f"{who}的定期定額：ETF A（市值型），每月 {invest:,} 元；"
            f"標的是{who}自己決定的，你只規劃每月投入多少。")


# ---------------------------------------------------------------- 每日


def _speed() -> float:
    """自動前進每一步的秒數（設定的選項之一）。"""
    settings = daily._settings()
    return st.session_state.setdefault("life_speed", settings.day_seconds)


def _skip_quiet() -> bool:
    """自動前進時是否一次帶過平淡的日子（D-94）。"""
    return st.session_state.setdefault("life_skip_quiet", daily._settings().skip_quiet_days)


def _advance(pid: str, day: int, skip_quiet: bool = False) -> None:
    """前進一天；skip_quiet 時連續帶過平淡的日子，停在有事的日子（冪等鍵存在 session，重送不會多走）。"""
    key = f"life_idem_{day}"
    idem = st.session_state.setdefault(key, uuid.uuid4().hex)
    try:
        daily.advance(pid, day, idem, skip_quiet)
    except (life.LifeError, VersionConflict) as exc:
        st.session_state["plan_flash"] = ("warning", str(exc))
    st.session_state["life_last_tick"] = time.time()


def day_page(pid: str, profile: PlanProfile) -> None:
    """每日頁：計時器只在「自動前進中、沒有待選擇的事件與季度會議」時開啟（D-77）。"""
    st.html(FEED_CSS)
    view = daily.today(pid)
    running = st.session_state.setdefault("life_running", True)
    ticking = running and not _waiting(view) and not view.finished
    run_every = float(_speed()) if ticking else None
    st.fragment(_day_body, run_every=run_every)(pid, profile)


def _waiting(view: daily.TodayView) -> bool:
    """今天有沒有要先完成的事（選擇事件或季度會議）；完成之前時間不前進。"""
    return view.state.pending is not None or view.state.meeting is not None


def _day_body(pid: str, profile: PlanProfile) -> None:
    """每日頁的內容（fragment）：自動前進、狀態、選擇或會議、今天、調整、流水帳；行情收在最下面。

    每一段放在固定順序的容器裡：中間的段落出現或消失時，後面的位置不變，瀏覽器才會保留展開的狀態。
    """
    view = daily.today(pid)
    state = view.state
    running = st.session_state.get("life_running", True)
    if running and not _waiting(view) and state.day < view.days:
        last = st.session_state.get("life_last_tick")
        now = time.time()
        if last is None:
            st.session_state["life_last_tick"] = now
        elif now - last >= _speed() * 0.8:
            _advance(pid, state.day, _skip_quiet())
            view = daily.today(pid)
            state = view.state
            if _waiting(view):
                st.rerun()               # 整頁重跑：計時器隨之停止
    if state.day >= view.days and not _waiting(view):
        if st.button("過完這一年，看年終盤點", key="life_finish", type="primary"):
            daily.finish(pid)
            request_scroll()
            st.rerun()
    who = life.name_for(profile)
    top, controls, dca, summary, question, now, adjust = (st.container() for _ in range(7))
    with top:
        _status(view, who)
        _requirements(profile, view)
    with controls:
        _controls(pid, view)
    with dca:
        _dca_card(pid, view, who)
    if st.session_state.get(SUMMARY_KEY) and state.day > 0:
        with summary:
            _summary(pid)
    with question:
        if state.pending is not None:
            _choice(pid, view)
        elif state.meeting is not None:
            _meeting(pid, view)
    with now:
        _today(view)
    if not running and state.day > 0 and not view.client:    # 客戶模式沒有「暫停並調整」（第 12.3 節）
        with adjust, st.container(key=ADJUST_KEY):
            _adjust(pid, view)             # 有選擇事件時也可以調整與下單（D-113）
        run_scroll_to(ADJUST_KEY)
    _feed(pid)
    _market(pid, view)


def _status(view: daily.TodayView, who: str) -> None:
    """頂端（who 的帳戶）：進度、日期、現金、目標儲蓄、投資市值、負債、預備金月數。"""
    state, log = view.state, view.log
    st.progress(min(state.day / view.days, 1.0), text=f"第 {state.day} / {view.days} 天")
    if log is not None:
        tag = f"　🎌 {log.holiday}" if log.holiday else ("" if log.trading else "　休市")
        st.markdown(f"### {log.date_label}{tag}")
    st.caption(f"{who}的帳戶")
    held = [r for r in view.market if r.shares]
    cost = sum(r.cost for r in held)
    profit = sum(r.profit for r in held)
    invest_sub = f"報酬 {profit_text(profit, profit / cost if cost else None)}" if held else "目前沒有持股"
    if view.client:                        # 客戶模式不顯示損益、沒有修改付款帳戶的入口（D-197、D-202）
        invest_sub = f"持有 {len(held)} 檔" if held else "目前沒有持股"
    stat_cards([
        ("現金", money(view.cash)),
        ("目標儲蓄", money(view.goal), f"付款帳戶：{PAY_FROM_LABELS[state.pay_from]}",
         None if view.client else "在「暫停並調整」的「更多」修改"),
        ("投資市值", money(view.market_value), invest_sub),
        ("負債合計", money(view.debt_total)),
        ("預備金", months_text(view.emergency_months)),
        ("淨資產", money(view.net_worth)),
    ])


def _requirements(profile: PlanProfile, view: daily.TodayView) -> None:
    """客戶的要求與已月結的月份中符合的月數（小字，一直看得到）；self 模式與規則版本 1 沒有。"""
    client = client_for(profile) if view.engine_version >= 2 else None
    if client is None or not client.requirements:
        return
    if view.state.meeting is not None and view.state.pending is None:
        return                             # 會議頁已經列出要求（含還沒月結的這個月），不重複顯示
    months = len(view.state.marks)
    if not months:
        rows = [f"{r.text}（第 1 個月底開始檢查）" for r in client.requirements]
    else:
        rows = [f"{c['text']}（{months} 個月中有 {c['months_met']} 個月符合）"
                for c in life_checks(client, profile, view.state.marks)]
    st.caption(f"📋 {profile.display_name}的要求：" + "｜".join(rows))


def _pause() -> None:
    """「暫停並調整」：停止時間。

    這三個暫停的動作都用 on_click：畫面重跑一開始可能剛好到了前進一天的時間，又遇到選擇事件而整頁重跑，
    寫在 if st.button 裡的動作就會遺失；on_click 在重跑之前執行，時間已經停住，不會再前進。
    """
    st.session_state["life_running"] = False
    st.session_state.pop("life_tab", None)


def _instruments(view: daily.TodayView) -> str:
    """可以買賣的標的種類（規則版本 2 只有 ETF）。"""
    return "ETF " if view.engine_version >= 2 else "ETF 與股票"


def _open_trade() -> None:
    """「下單買賣」：停止時間、打開下單分頁並捲到下單區。"""
    st.session_state["life_running"] = False
    st.session_state["life_tab"] = TRADE_TAB
    request_scroll(ADJUST_KEY)


def _open_summary() -> None:
    """「目前總結」：停止時間並顯示總結。"""
    st.session_state["life_running"] = False
    st.session_state[SUMMARY_KEY] = True


def _speed_settings() -> None:
    """自動前進的速度，以及要不要跳過平淡的日子。"""
    settings = daily._settings()
    options = settings.day_seconds_options
    speed = st.selectbox("自動前進的速度", options, index=options.index(_speed()) if _speed() in options else 0,
                         key="life_speed_pick", format_func=lambda s: f"每 {s:g} 秒一步")
    if speed != _speed():
        st.session_state["life_speed"] = speed
        st.rerun()
    skip = st.toggle("跳過平淡的日子", value=_skip_quiet(), key="life_skip_pick",
                     help=f"開啟時，沒有事情要處理的日子一次帶過（最多 {settings.quiet_max_days} 天）。")
    if skip != _skip_quiet():
        st.session_state["life_skip_quiet"] = skip
        st.rerun()


def _controls(pid: str, view: daily.TodayView) -> None:
    """自動前進／暫停、下一天、快轉到下一個事件、下單、總結與速度。"""
    running = st.session_state.get("life_running", True)
    blocked = _waiting(view) or view.state.day >= view.days
    # 橫向容器：寬度不夠時自動換行，手機上不會變成一長串按鈕
    with st.container(horizontal=True, key="life_controls"):
        if running:
            if st.button("⏸ 暫停" if view.client else "⏸ 暫停並調整", key="life_pause", on_click=_pause):
                st.rerun()
        elif st.button("▶ 自動前進", key="life_play", type="primary"):
            st.session_state["life_running"] = True
            st.session_state["life_last_tick"] = time.time()
            st.session_state[SUMMARY_KEY] = False
            st.rerun()
        if st.button("下一天", key="life_next", disabled=blocked):
            _advance(pid, view.state.day)
            st.rerun()
        if st.button("⏩ 快轉到下一個事件", key="life_ff", disabled=blocked):
            idem = st.session_state.setdefault(f"life_ff_{view.state.day}", uuid.uuid4().hex)
            try:
                daily.fast_forward(pid, view.state.day, idem)
            except (life.LifeError, VersionConflict) as exc:
                st.session_state["plan_flash"] = ("warning", str(exc))
            st.session_state["life_last_tick"] = time.time()
            st.rerun()
        if not view.client and st.button(     # 客戶模式沒有下單（第 12.2 節）
                "📈 下單買賣", key="life_trade_open", disabled=view.state.day == 0 or view.state.day > view.days,
                help=f"暫停時間，打開買賣 {_instruments(view)}的畫面（休市日可以預約下一個交易日）；有選擇事件時也可以先下單",
                on_click=_open_trade):
            st.rerun()
        if st.button("📋 目前總結", key="life_summary_btn", disabled=view.state.day == 0,
                     help="暫停時間，看到今天為止的資產、收支、投資報酬與暫定燈號", on_click=_open_summary):
            st.rerun()
        with st.popover("⚙️ 速度", key="life_speed_box"):
            _speed_settings()
    if view.state.pending is not None and view.client:
        st.caption(f"⏸ {life.name_for(plan_service.require_profile(pid))}有事要問你，時間暫停中。")
    elif view.state.pending is not None:
        st.caption("⏸ 有事件需要你做選擇，時間暫停中。選擇之前也可以按「📈 下單買賣」或「暫停並調整」。")
    elif view.state.meeting is not None:
        if plan_service.require_profile(pid).is_client:
            st.caption("⏸ 今天要開季度會議，時間暫停中。完成會議後才會繼續前進。")
        else:
            st.caption("⏸ 今天要做季度自我檢視，時間暫停中。完成後才會繼續前進。")
    elif running:
        pace = "平淡的日子一次帶過、" if _skip_quiet() else ""
        st.caption(f"▶ 自動前進中（{pace}每 {_speed():g} 秒一步）。")
    elif view.client:
        st.caption("⏸ 已暫停。按「▶ 自動前進」或「下一天」繼續。")
    else:
        st.caption("⏸ 已暫停。調整完按「▶ 自動前進」或「下一天」繼續。")


def _summary(pid: str) -> None:
    """📋 目前總結（第 18.3 節）：到今天為止的資產、收支、投資報酬、暫定燈號、行為紀錄與選擇；可以請教練總結。"""
    s = daily.summary(pid)
    with st.container(border=True, key="life_summary"):
        st.markdown(f"#### 📋 到{s.date_label}為止的總結（第 {s.day} / {s.days} 天）")
        stat_cards([
            ("淨資產", money(s.net_worth), f"開始時 {money(s.start_net_worth)}，"
                                          f"{signed_money(s.net_worth - s.start_net_worth)}"),
            ("收入合計", money(s.income_total), "薪水、獎金、事件收入與股利"),
            ("支出合計", money(s.spending_total), "生活、事件、保費與負債還款"),
            ("收支結餘", signed_money(s.income_total - s.spending_total)),
            ("預備金", months_text(s.emergency_months), f"目標 {s.emergency_target:g} 個月"),
            ("高利負債", "已還清" if s.high_interest_left == 0 else money(s.high_interest_left)),
        ])
        if s.holdings and daily.today(pid).client:    # 客戶模式不顯示損益（D-202）
            st.markdown(f"**投資**：市值 {money(s.market_value)}")
            st.dataframe(pd.DataFrame([client_holding_row(r) for r in s.holdings]), hide_index=True, width="stretch")
        elif s.holdings:
            st.markdown(f"**投資**：成本 {money(s.invest_cost)}、市值 {money(s.market_value)}，目前報酬 "
                        f"**{profit_text(s.invest_profit, s.invest_rate)}**；累積領到股利 {money(s.dividends)}")
            st.dataframe(pd.DataFrame([holding_row(r) for r in s.holdings]), hide_index=True, width="stretch")
            st.caption("目前報酬 = 收盤市值 − 買進成本（含手續費），還沒扣賣出時的手續費與證交稅；股利另外計算。")
        else:
            st.markdown(f"**投資**：目前沒有持股；累積領到股利 {money(s.dividends)}")
        if s.indicators:
            lights = "　".join(f"{LIGHT_ICON[i.light]} {i.label} {indicator_text(i)}" for i in s.indicators)
            st.markdown(f"**暫定燈號**（以已經過完的 {s.months_closed} 個月計算，年底才是正式結果）  \n{lights}  \n"
                        f"暫定參考等第：**{s.reference_grade}**"
                        + (f"（合計 {s.total_points:g}／{s.max_points:g} 分）" if s.total_points is not None else ""))
        else:
            st.caption("第 1 個月過完之後才有暫定燈號。")
        if s.behaviors:
            st.markdown("**行為紀錄**  \n" + "  \n".join(
                f"- 第 {m} 個月：{BEHAVIOR_LABELS.get(b, b)}" for m, b in s.behaviors))
        top = "、".join(f"{t['title']} {t['count']} 次" for t in s.top_events) or "—"
        st.markdown(f"**選擇**：做了 {s.choices} 次選擇（其中 {s.free_choices} 次自己寫），最常遇到：{top}")
        _past_meetings(daily.today(pid).state.meetings, pid)
        c1, c2 = st.columns(2)
        coach = "督導" if plan_service.require_profile(pid).is_client else "教練"
        if c1.button(f"請{coach}幫我總結", key=f"life_summary_coach_{s.day}"):
            from ui.plan_page import ask_coach

            ask_coach("step_feedback", f"請幫我總結到{s.date_label}（第 {s.day} 天）為止的財務狀況："
                                       "做得好的地方、要注意的地方，以及接下來可以怎麼調整。")
            st.rerun()
        if c2.button("關閉總結", key="life_summary_close"):
            st.session_state[SUMMARY_KEY] = False
            st.rerun()


def holding_row(r: daily.MarketRow) -> dict:
    """持股表的一列：持股、平均成本、收盤、市值與目前報酬。"""
    return {"標的": r.alias, "持股（股）": f"{r.shares:,}", "平均成本": f"{r.cost / r.shares:,.2f}",
            "收盤": f"{r.close:,.2f}", "市值": money(r.value), "目前報酬": signed_money(r.profit),
            "報酬率": rate_text(r.profit_rate)}


def client_holding_row(r: daily.MarketRow) -> dict:
    """客戶模式持股表的一列：代稱、股數、市值（不顯示成本與損益，D-202）。"""
    return {"標的": r.alias, "持股（股）": f"{r.shares:,}", "市值": money(r.value)}


def asks_payment(option: dict, free_kind: str) -> bool:
    """選了這個選項要不要問付款帳戶：要付錢才問；「其他（自己寫）」選支出才問。舊存檔沒有 cost 時一律問（原本的顯示）。

    不問的時候 ChoiceInput.pay_from 為 None，引擎沿用預設的付款帳戶；反正沒有支出，結果相同。
    """
    if "cost" not in option:
        return True
    if option["id"] == FREE_OPTION:
        return free_kind == "expense"
    return option["cost"] > 0


def _client_choice(pid: str, view: daily.TodayView) -> None:
    """客戶模式的重要事件（architecture_client.md 第 12.1 節）：客戶來問，規劃師從事件的選項中選一個建議，客戶照做。

    沒有「其他（自己寫）」（選項已由 daily.today 去掉）、不問付款帳戶、不另外寫理由。
    """
    pending = view.state.pending
    assert pending is not None
    day = view.state.day
    name = life.name_for(plan_service.require_profile(pid))
    with st.container(border=True):
        tag = f"　`{pending.category}`" if pending.category else ""
        st.markdown(f"#### 🃏 {name}問你：{pending.title}{tag}")
        if view.state.meeting is not None:
            st.caption(f"今天也是第 {view.state.meeting} 次季度會議的日子：先回答這個問題，接著開會。")
        st.markdown(pending.text)
        st.caption(f"{name}會照你的建議做。")
        labels = [o["label"] for o in pending.options]
        picked = st.radio(f"你建議{name}…", labels, index=None, key=f"life_choice_{day}")
        choice = None if picked is None else ChoiceInput(option_id=pending.options[labels.index(picked)]["id"])
        c1, c2 = st.columns(2)
        if c1.button(f"給{name}這個建議", key=f"life_choose_{day}", type="primary", disabled=choice is None):
            try:
                daily.choose(pid, day, view.version, choice)
            except (life.LifeError, VersionConflict) as exc:
                st.error(str(exc))
            else:
                st.session_state["life_last_tick"] = time.time()
                st.rerun()
        if picked is not None and c2.button("請督導看看我的建議", key=f"life_ask_{day}"):
            from ui.plan_page import ask_coach

            ask_coach("step_feedback", client_advice_message(view.log.date_label if view.log else "", name,
                                                             pending.title, picked))
            st.rerun()


def client_advice_message(date: str, name: str, title: str, option: str) -> str:
    """「請督導看看我的建議」送給督導的訊息（第 12.1 節）。"""
    return f"{date}{name}問我「{title}」，我打算建議：{option}"


def _choice(pid: str, view: daily.TodayView) -> None:
    """今天的選擇事件：選項＋「其他（自己寫）」；要付錢的選項才問從哪個帳戶付。客戶模式改成客戶來問（_client_choice）。"""
    if view.client:
        _client_choice(pid, view)
        return
    pending = view.state.pending
    assert pending is not None
    day = view.state.day
    with st.container(border=True):
        tag = f"　`{pending.category}`" if pending.category else ""
        st.markdown(f"#### 🃏 {pending.title}{tag}")
        if view.state.meeting is not None:
            if plan_service.require_profile(pid).is_client:
                st.caption(f"今天也是第 {view.state.meeting} 次季度會議的日子：先完成這個選擇，接著開會。")
            else:
                st.caption(f"今天也是第 {view.state.meeting} 次季度自我檢視的日子：先完成這個選擇，接著做自我檢視。")
        st.markdown(pending.text)
        labels = [o["label"] for o in pending.options]
        picked = st.radio("你的選擇", labels, index=None, key=f"life_choice_{day}")
        option = None if picked is None else pending.options[labels.index(picked)]["id"]
        choice = None
        if option == FREE_OPTION:
            text = st.text_input("你會怎麼做？（最多 50 字）", max_chars=50, key=f"life_free_text_{day}")
            c1, c2 = st.columns(2)
            kind = c1.radio("這個做法", list(FREE_KINDS), format_func=FREE_KINDS.get, horizontal=True,
                            key=f"life_free_kind_{day}")
            with c2:
                amount = money_input("金額", 0, f"life_free_amount_{day}", max_value=10_000_000,
                                     disabled=kind == "none")
            choice = ChoiceInput(option_id=FREE_OPTION, free_text=text, free_kind=kind, free_amount=amount)
        elif option is not None:
            choice = ChoiceInput(option_id=option)
        if choice is not None and asks_payment(pending.options[labels.index(picked)], choice.free_kind):
            pays = list(PAY_FROM_LABELS)
            pay = st.radio("這次的支出從哪個帳戶付", pays, index=pays.index(view.state.pay_from), horizontal=True,
                           format_func=PAY_FROM_LABELS.get, key=f"life_pay_choice_{day}",
                           help=f"目前現金 {money(view.cash)}、目標儲蓄 {money(view.goal)}；目標儲蓄不夠的部分從現金付。")
            choice = choice.model_copy(update={"pay_from": pay})
        c1, c2 = st.columns(2)
        if c1.button("確定", key=f"life_choose_{day}", type="primary", disabled=choice is None):
            try:
                daily.choose(pid, day, view.version, choice)
            except (life.LifeError, VersionConflict) as exc:
                st.error(str(exc))
            else:
                st.session_state["life_last_tick"] = time.time()
                st.rerun()
        coach = "督導" if plan_service.require_profile(pid).is_client else "教練"
        if picked is not None and c2.button(f"請{coach}看看我的選擇", key=f"life_ask_{day}"):
            from ui.plan_page import ask_coach

            shown = "自己寫的做法" if option == FREE_OPTION else picked
            ask_coach("step_feedback", f"{view.log.date_label if view.log else ''}的事件「{pending.title}」，我選了：{shown}")
            st.rerun()


# ---------------------------------------------------------------- 季度會議（architecture_client.md 第 4.5 節）


def _percent(value: float | None) -> str:
    """比例顯示（整數百分比）。"""
    return "—" if value is None else f"{value * 100:.0f}%"


def allocation_text(allocation: Allocation) -> str:
    """每月分配的一行文字（只列有金額的用途）。"""
    parts = [f"{ALLOCATION_LABELS[k]} {v:,}" for k, v in allocation.model_dump().items() if v]
    return ("、".join(parts) + " 元") if parts else "沒有分配"


def _quarter_summary(pid: str, view: daily.TodayView, quarter: dict) -> None:
    """本季摘要：預備金、儲蓄率、高利負債、目標進度、客戶要求、落差與自動處理的事；只陳述數據。"""
    high = HIGH_INTEREST_TEXT[quarter["high_interest"]]
    left = view.state.life.high_interest_left
    last = "上次會議" if plan_service.require_profile(pid).is_client else "上次自我檢視"
    since = last if quarter["previous"] else "年初"
    stat_cards([
        ("預備金", months_text(quarter["emergency_months_now"]),
         f"{since} {months_text(quarter['emergency_months_start'])}，目標 {quarter['emergency_target_months']:g} 個月"),
        ("這一季平均儲蓄率", _percent(quarter["savings_rate_avg"])),
        ("高利負債", money(left) if left else high, f"和{since}相比：{high}" if left else None),
    ])
    if quarter["goals"]:
        st.markdown("**目標進度**  \n" + "  \n".join(
            f"- {g['name']}：{_percent(g['progress'])}（依期限，現在應有 {_percent(g['expected'])}）" for g in quarter["goals"]))
    if quarter["requirements"]:
        st.markdown("**客戶的要求**  \n" + "  \n".join(
            f"- {'符合' if r['met'] else '不符合'}：{r['text']}（{r['months']} 個月中有 {r['months_met']} 個月符合）"
            for r in quarter["requirements"]))
    if quarter["flags"]:
        st.markdown("**這一季的落差**  \n" + "  \n".join(f"- {f['label']}" for f in quarter["flags"]))
    else:
        st.markdown("**這一季的落差**：沒有")
    planned, limit = view.state.allocation.total(), daily.meeting_limit(pid)
    if planned > limit:
        st.markdown(f"目前的分配合計 {planned:,} 元，每月結餘是 {limit:,} 元。")
    auto = quarter["auto_events"]
    if auto["count"]:
        st.caption(f"日常小事自動處理了 {auto['count']} 件，最常見的是{'、'.join(auto['top'])}。")


def _meeting_allocation(view: daily.TodayView, limit: int) -> tuple[Allocation, bool]:
    """會議中調整分配的輸入框；回傳（新的分配, 每一格是否都是合法的金額）。"""
    current = view.state.allocation
    keys = ["emergency", "goal", "invest"]
    if view.state.life.high_interest_left > 0 or current.debt_extra:
        keys.append("debt_extra")
    keys += [k for k in ALLOCATION_LABELS if k not in keys and getattr(current, k)]   # 舊計畫裡還有金額的用途
    values, valid = current.model_dump(), True
    for col, key in zip(st.columns(len(keys)), keys):
        name = f"life_meeting_{key}_{view.state.meeting}"
        with col:
            values[key] = money_input(ALLOCATION_LABELS[key], int(getattr(current, key)), name, max_value=MAX_MONTHLY)
        typed = parse_money(st.session_state[name])
        valid = valid and typed is not None and typed <= MAX_MONTHLY
    picked = Allocation(**values)
    over = picked.total() - limit
    note = f"，超過 {over:,} 元" if over > 0 else (f"，還有 {-over:,} 元沒有分配（留在現金）" if over < 0 else "，全部分配完")
    st.caption(f"合計 {picked.total():,} 元／上限 {limit:,} 元（目前每月結餘）{note}。目前的分配：{allocation_text(current)}。"
               "下一個發薪日起生效。")
    return picked, valid


BRIEF_TITLES = {True: "🧑‍🏫 督導的會議摘要", False: "🧑‍🏫 教練的自我檢視摘要"}
BRIEF_NOTES = {True: "AI 督導依這一季的數字與你的規劃建議書整理，不替你決定維持或調整；數字已由程式查核。",
               False: "AI 教練依這一季的數字與你的規劃書整理，不替你決定維持或調整；數字已由程式查核。"}
BRIEF_STAGES = ["讀取這一季的數據…", "AI 正在對照你的規劃書…", "程式檢查摘要中的數字…"]


def brief_markdown(brief: dict) -> str:
    """會議摘要的內容：summary 一段、questions 條列；範本時加註。"""
    from system2.agents.meeting_brief import TEMPLATE_NOTE

    note = f"{TEMPLATE_NOTE}  \n" if brief.get("source") == "template" else ""
    return note + plain_text(brief["summary"]) + "\n\n" + "\n".join(f"- {plain_text(q)}" for q in brief["questions"])


def _meeting_brief(pid: str, client: bool) -> None:
    """會議頁的 AI 摘要（architecture_client.md 第 13.7 節）：第一次進入時產生並保存，之後只讀；沒有「重新產生」。"""
    from shared import entry

    n = daily.today(pid).state.meeting
    brief = life.meeting_brief(pid, n) if n is not None else None
    if brief is None:
        brief = run_with_progress(lambda: entry.life_meeting_brief(pid), BRIEF_STAGES, expected=8)
    with st.container(border=True, key="life_meeting_brief"):
        st.markdown(f"**{BRIEF_TITLES[client]}**")
        st.caption(BRIEF_NOTES[client])
        if brief is None:
            st.caption("摘要暫時無法產生。")
            return
        st.markdown(brief_markdown(brief))
        with st.expander("查看依據"):
            status = "成功" if brief.get("tool_status") == "ok" else "無法取得，改用系統的數字"
            st.markdown(f"- get_quarter_review（finlit-practice）：{status}  \n"
                        f"- 數字已查核 {brief.get('numbers', 0)}/{brief.get('numbers', 0)}")


def _meeting(pid: str, view: daily.TodayView) -> None:
    """季度會議（self 為季度自我檢視）：本季摘要 → AI 摘要 → 維持或調整 → 一句理由 → 送出；可以問督導／教練。
    畫面不說哪一個決定比較好。"""
    n, day = view.state.meeting, view.state.day
    assert n is not None
    client = plan_service.require_profile(pid).is_client
    with st.container(border=True, key="life_meeting"):
        st.markdown(f"#### 🤝 第 {n} 次季度會議" if client else f"#### 🪞 第 {n} 次季度自我檢視")
        _quarter_summary(pid, view, daily.quarter_view(pid, raw=True))
        _meeting_brief(pid, client)
        decision = st.radio("這次會議的決定" if client else "這次自我檢視的決定", list(MEETING_DECISIONS), index=None, horizontal=True,
                            format_func=MEETING_DECISIONS.get, key=f"life_meeting_decision_{n}")
        allocation, valid = None, True
        if decision == "adjust":
            allocation, valid = _meeting_allocation(view, daily.meeting_limit(pid))
        prepay_debt, prepay = _meeting_prepay(pid, view) if view.client else (None, 0)
        reason = st.text_area(f"用一句話寫下理由（{meetings.REASON_MIN}–{meetings.REASON_MAX} 個字）",
                              max_chars=meetings.REASON_MAX, height=80, key=f"life_meeting_reason_{n}",
                              placeholder="根據這一季的哪些數據或客戶的要求做這個決定？" if client
                              else "根據這一季的哪些數據或你在意的事做這個決定？")
        c1, c2 = st.columns(2)
        if c1.button("完成會議" if client else "完成自我檢視", key=f"life_meeting_go_{n}", type="primary", width="stretch"):
            if decision is None:
                st.error("請先選擇維持原計畫或調整分配")
            elif not valid:
                st.error("請先修正分配的金額")
            else:
                try:
                    daily.meet(pid, day, view.version,
                               MeetingInput(decision=decision, allocation=allocation, reason=reason,
                                            prepay=prepay, prepay_debt=prepay_debt if prepay else None))
                except (life.LifeError, VersionConflict) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["life_last_tick"] = time.time()
                    st.rerun()
        label = "問督導" if client else "問教練"
        if c2.button(label, key=f"life_meeting_ask_{n}", width="stretch"):
            from ui.plan_page import ask_coach

            ask_coach("step_feedback", f"第 {n} 次{meetings.meeting_name(client)}：請幫我看這一季的數據，有哪些地方是我做決定前要先想清楚的？")
            st.rerun()


def _meeting_prepay(pid: str, view: daily.TodayView) -> tuple[str | None, int]:
    """客戶模式、還有高利負債時：建議客戶從現金提前還一筆（選填，第 12.5 節）；回傳（負債名稱, 金額）。

    不阻擋客戶的 min_cash 要求（不符合只反映在評分）；金額的上限由 daily.meet 檢查。
    """
    if view.state.life.high_interest_left <= 0:
        return None, 0
    name = life.name_for(plan_service.require_profile(pid))
    n = view.state.meeting
    debts = [d.name for d in view.state.life.debts if d.high_interest and d.balance > 0]
    st.markdown(f"**建議{name}從現金提前還一筆高利負債（選填）**")
    c1, c2 = st.columns(2)
    debt = c1.selectbox("哪一筆", debts, key=f"life_meeting_prepay_debt_{n}")
    with c2:
        amount = money_input("提前還款金額", 0, f"life_meeting_prepay_{n}", max_value=MAX_MONTHLY,
                             help="填 0 代表不提前還款")
    st.caption(f"目前現金 {money(view.cash)}；提前還款會讓現金變少，請對照{name}的要求。")
    return debt, int(amount or 0)


def meeting_lines(records: list[MeetingRecord]) -> list[str]:
    """已完成的季度會議，每次一行：決定、分配的變化、當時的落差與理由。"""
    lines = []
    for m in records:
        change = f"（{allocation_text(m.before)} → {allocation_text(m.after)}）" if m.decision == "adjust" else ""
        if m.prepaid:
            change += f"，提前還「{m.prepay_debt}」{m.prepaid:,} 元"
        flags = "、".join(meetings.FLAG_LABELS[f] for f in m.flags) or "沒有"
        lines.append(f"- 第 {m.quarter} 次（第 {m.data.month} 個月）：{MEETING_DECISIONS[m.decision]}{change}；"
                     f"當時的落差：{flags}；理由：{plain_text(m.reason)}")
    return lines


def _past_meetings(records: list[MeetingRecord], pid: str) -> None:
    """已完成的季度會議（self 為季度自我檢視；目前總結與年終盤點），下方是已存的會議摘要（只讀，第 13.7 節）。"""
    if not records:
        return
    client = plan_service.require_profile(pid).is_client
    st.markdown(f"**{meetings.meeting_name(client)}**  \n" + "  \n".join(meeting_lines(records)))
    briefs = life.meeting_briefs(pid)
    for m in records:
        if m.quarter in briefs:
            with st.expander(f"第 {m.quarter} 次的{'會議' if client else '自我檢視'}摘要"):
                st.markdown(brief_markdown(briefs[m.quarter]))


# ---------------------------------------------------------------- 今天與流水帳


def _line(line) -> str:  # noqa: ANN001 — DayLine
    """流水帳的一行文字。"""
    amount = f"（{'+' if line.amount > 0 else ''}{line.amount:,} 元）" if line.amount else ""
    return f"{LINE_ICON.get(line.kind, '')} {line.text}{amount}"


def _today(view: daily.TodayView) -> None:
    """今天發生的事：事件、收入、投資等各一行；三餐、帳單等日常花費併成一行小字。"""
    log = view.log
    if log is None:
        st.info("按「下一天」或等計時器開始第 1 天。")
        return
    with st.container(border=True):
        st.markdown("  \n".join([f"**今天**　{log.headline}", *(_line(x) for x in log.lines if x.kind in FEED_KINDS)]))
        daily_lines = [_line(x) for x in log.lines if x.kind not in FEED_KINDS]
        if daily_lines:
            st.caption("　".join(daily_lines))


def feed_entry(log: DayLog) -> str:
    """捲簾的一天：日期與一句話，下面列出收入、事件、投資、負債、行情與調整（三餐與帳單省略）。"""
    head = f"`{log.date_label}`" + (f" 🎌 {log.holiday}" if log.holiday else "") + f"　{log.headline}"
    rows = []
    if log.event:
        shown = "自己寫的做法" if log.event.free_text else log.event.option_label
        rows.append(f"🃏 {log.event.title}：{shown}")
    seen_event = f"【{log.event.title}】" if log.event else None
    rows += [_line(line) for line in log.lines
             if line.kind in FEED_KINDS and not (seen_event and line.text.startswith(seen_event))]
    return head + "".join(f"  \n　{r}" for r in rows)


def _feed(pid: str) -> None:
    """過去的日子（捲簾）：新的一天捲到最上面，固定高度可以往下捲，最多 feed_days 天（Y4）。"""
    logs = daily.feed(pid)
    if len(logs) <= 1:
        return
    st.markdown(f"**📜 過去的日子**（最近 {len(logs) - 1} 天，往下捲看更早的）")
    with st.container(height=320, key="life_feed"):
        with st.container(key="life_feed_latest"):
            st.markdown(feed_entry(logs[1]))
        if len(logs) > 2:
            st.markdown("\n\n".join(feed_entry(log) for log in logs[2:]))


def _price_chart(pid: str, code: str, height: int = 240) -> None:
    """一檔標的的收盤走勢（含第 1 天以前的前導行情）；橫軸是距今第幾個交易日，不顯示日期（盲測）。"""
    history = daily.price_history(pid, code)
    frame = pd.DataFrame({"day": [k for k, _ in history], "close": [c for _, c in history]})
    # 直接給 vega-lite 規格：st.line_chart 每次重跑都要轉換圖表（約 0.3 秒），每天 1–3 秒前進時會拖慢畫面
    spec = {"height": height, "mark": {"type": "line", "tooltip": True},
            "encoding": {"x": {"field": "day", "type": "quantitative", "title": "距今第幾個交易日（0 是今天）"},
                         "y": {"field": "close", "type": "quantitative", "title": "收盤（元）",
                               "scale": {"zero": False}}}}
    st.vega_lite_chart(frame, spec, width="stretch")


def _market(pid: str, view: daily.TodayView) -> None:
    """行情與持股（收合）：選一檔看收盤走勢，下面是每檔的今日收盤、漲跌、近 30 個交易日與持股。

    客戶模式只顯示持股表（代稱、股數、市值），沒有走勢圖與損益（D-202）。
    """
    if view.client:
        with st.expander("📊 持股", key="life_market"):
            held = [r for r in view.market if r.shares]
            if held:
                st.dataframe(pd.DataFrame([client_holding_row(r) for r in held]), hide_index=True, width="stretch")
            else:
                st.caption("目前沒有持股。")
            st.caption("帳戶由客戶自己操作；定期定額在發薪日自動買進。")
        return
    with st.expander("📊 行情與持股", key="life_market"):
        st.caption("真實的歷史收盤；休市日顯示最近一個交易日的收盤。")
        rows = {r.alias: r for r in view.market}
        alias = st.segmented_control("看哪一檔的走勢", list(rows), default=list(rows)[0], key="life_chart_alias",
                                     label_visibility="collapsed") or list(rows)[0]
        _price_chart(pid, rows[alias].code)
        st.caption(f"{alias}（{rows[alias].kind_label}）最近 {daily._settings().chart_days} 個交易日的收盤，"
                   "含模擬開始前約半年的行情。")
        table = pd.DataFrame([{"標的": r.alias, "類型": r.kind_label, "收盤": r.close, "今日漲跌": f"{r.change * 100:+.2f}%",
                               "近 30 個交易日": r.trend, "持股（股）": f"{r.shares:,}", "市值": money(r.value),
                               "平均成本": f"{r.cost / r.shares:,.2f}" if r.shares else "—",
                               "目前報酬": signed_money(r.profit) if r.shares else "—",
                               "報酬率": rate_text(r.profit_rate) if r.shares else "—"}
                              for r in view.market])
        # 「標的」固定在最左邊：畫面窄時表格會橫向捲動，捲動後仍看得出每一列是哪一檔
        st.dataframe(table, hide_index=True, width="stretch",
                     column_config={"標的": st.column_config.TextColumn("標的", pinned=True, width="small"),
                                    "類型": st.column_config.TextColumn("類型", width="medium"),
                                    "收盤": st.column_config.NumberColumn("收盤", width="small"),
                                    "今日漲跌": st.column_config.TextColumn("今日漲跌", width="small"),
                                    "近 30 個交易日": st.column_config.LineChartColumn("近 30 個交易日", width="medium"),
                                    "持股（股）": st.column_config.TextColumn("持股（股）", width="small"),
                                    "市值": st.column_config.TextColumn("市值", width="small"),
                                    "平均成本": st.column_config.TextColumn("平均成本", width="small"),
                                    "目前報酬": st.column_config.TextColumn("目前報酬", width="small"),
                                    "報酬率": st.column_config.TextColumn("報酬率", width="small")})
        st.caption("這張表只顯示行情與持股；要買賣請按上方的「📈 下單買賣」。目前報酬 = 收盤市值 − 買進成本（含手續費），"
                   "還沒扣賣出時的手續費與證交稅。")


# ---------------------------------------------------------------- 定期定額（決策 D-142）


def _dca_picker(pid: str, view: daily.TodayView, key: str) -> None:
    """選定期定額的標的並儲存（只顯示代稱）；第 0 天也可以設定。"""
    rows = {r.code: r for r in view.market}
    current = daily.current_dca(pid)
    options: list[str | None] = [None, *rows]
    picked = st.selectbox("定期定額要買哪一檔？", options, index=options.index(current) if current in options else 0,
                          key=f"{key}_{view.state.day}",
                          format_func=lambda c: NO_DCA if c is None else f"{rows[c].alias}（{rows[c].kind_label}）")
    if st.button("儲存定期定額", key=f"{key}_go_{view.state.day}", type="primary", disabled=picked == current):
        try:
            daily.set_dca(pid, view.state.day, view.version, picked)
        except (life.LifeError, VersionConflict) as exc:
            st.error(str(exc))
        else:
            st.rerun()


def _dca_card(pid: str, view: daily.TodayView, who: str) -> None:
    """計畫裡有投資金額、還沒選定期定額的標的時，在頂端提示並讓使用者選（從開始頁移到模擬中，決策 D-142）。"""
    state = view.state
    if view.client:          # 客戶的標的寫在客戶資料，規劃師不選（第 12.2 節）
        return
    if state.allocation.invest + state.dca_extra <= 0 or daily.current_dca(pid) is not None or view.finished:
        return
    with st.container(border=True):
        st.markdown(f"**📈 {who}的計畫每月投資 {money(state.allocation.invest)}，還沒選定期定額要買哪一檔**")
        st.caption("發薪日會自動用投資的金額買進（休市時延到下一個交易日）；沒有設定時，投資的金額留在現金。"
                   "可以先打開最下面的「行情與持股」再決定，之後也可以在「暫停並調整」的「更多」更改。")
        _dca_picker(pid, view, "life_dca_card")


# ---------------------------------------------------------------- 調整


def _act(pid: str, view: daily.TodayView, action: DayAction) -> None:
    """送出一個調整並重新整理。"""
    try:
        daily.act(pid, view.state.day, view.version, action)
    except (life.LifeError, VersionConflict) as exc:
        st.error(str(exc))
    else:
        st.rerun()


def _adjust(pid: str, view: daily.TodayView) -> None:
    """暫停時的調整：下單買賣、調整分配、存錢與還款 3 個分頁；定期定額、三餐與付款帳戶收在「更多」。"""
    st.markdown("#### 🛠️ 調整資產")
    names = [TRADE_TAB, ALLOCATION_TAB, SAVE_TAB]
    trade, alloc, save = st.tabs(names, default=st.session_state.get("life_tab") or TRADE_TAB)
    with trade:
        _trade_tab(pid, view)
    with alloc:
        _allocation_tab(pid, view)
    with save:
        _save_tab(pid, view)
    with st.expander(MORE_LABEL):
        st.markdown("**定期定額**")
        _dca_picker(pid, view, "life_dca_tab")
        st.markdown("**三餐**")
        _meals(pid, view)
        st.markdown("**付款帳戶**")
        _pay_from(pid, view)


def _allocation_tab(pid: str, view: daily.TodayView) -> None:
    """改之後每月的分配；規則版本 2 說明在季度會議之外修改算是離開計畫。"""
    day = view.state.day
    if view.engine_version >= 2:
        name = meetings.meeting_name(plan_service.require_profile(pid).is_client)
        st.caption(f"在{name}之外改分配，算是離開計畫：和計畫差太多的月份會記為「偏離計畫」。要正式修改計畫，"
                   f"等{name}時再調整。下一個發薪日起生效；想多還負債，用「存錢與還款」。")
    else:
        st.caption("下一個發薪日起生效。和計畫 v1 差太多時，那個月會記為「偏離計畫」。想多還負債，用「存錢與還款」。")
    current = view.state.allocation
    # 第 4 步只有預備金、目標儲蓄、投資（決策 D-139）；舊計畫裡還有金額的用途照樣列出
    keys = [k for k in ALLOCATION_LABELS if k in ("emergency", "goal", "invest") or getattr(current, k)]
    values = current.model_dump()
    for col, key in zip(st.columns(len(keys)), keys):
        with col:
            values[key] = money_input(ALLOCATION_LABELS[key], int(getattr(current, key)), f"life_alloc_{key}_{day}",
                                      max_value=MAX_MONTHLY)
    if st.button("儲存分配", key=f"life_alloc_go_{day}", disabled=Allocation(**values) == current):
        _act(pid, view, DayAction(kind="set_allocation", allocation=Allocation(**values)))


def _save_tab(pid: str, view: daily.TodayView) -> None:
    """現金與目標儲蓄之間的轉存，以及額外還款。"""
    day = view.state.day
    kind = st.radio("存錢或領錢", ["save", "withdraw"], horizontal=True, key=f"life_save_kind_{day}",
                    format_func={"save": "從現金多存到目標儲蓄", "withdraw": "從目標儲蓄領出來"}.get)
    amount = money_input("金額", 0, f"life_save_amount_{day}", max_value=10_000_000)
    if st.button("送出", key=f"life_save_go_{day}", disabled=amount <= 0):
        _act(pid, view, DayAction(kind=kind, amount=amount))
    st.divider()
    debts = [d for d in view.state.life.debts if d.balance > 0]
    if not debts:
        st.caption("額外還款：目前沒有負債。")
        return
    name = st.selectbox("額外還款：還哪一筆", [d.name for d in debts], key=f"life_repay_name_{day}",
                        format_func=lambda n: next(f"{d.name}（餘額 {d.balance:,} 元，年利率 "
                                                   f"{d.annual_rate * 100:g}%）" for d in debts if d.name == n))
    amount = money_input("還款金額", 0, f"life_repay_amount_{day}", max_value=10_000_000)
    if st.button("還款", key=f"life_repay_go_{day}", disabled=amount <= 0):
        _act(pid, view, DayAction(kind="repay", debt_name=name, amount=amount))


def _meals(pid: str, view: daily.TodayView) -> None:
    """改今天（或之後）的三餐。"""
    env = daily_env.load_env()
    day, person = view.state.day, view.person
    today_meals = view.log.meals if view.log and view.log.meals else view.state.habits
    picks = {}
    for col, slot in zip(st.columns(3), MEAL_SLOTS):
        ids = [o.id for o in env.meals[slot].options]
        picks[slot] = col.selectbox(
            env.meals[slot].label, ids, index=ids.index(today_meals[slot]), key=f"life_meal_{slot}_{day}",
            format_func=lambda i, s=slot: f"{env.meals[s].get(i).label}（{daily_env.meal_price(env, s, i, person)} 元）")
    keep = st.checkbox("之後都這樣吃", key=f"life_meal_keep_{day}")
    if st.button("改今天的三餐", key=f"life_meal_go_{day}", disabled=picks == today_meals and not keep):
        _act(pid, view, DayAction(kind="set_meals", meals=picks, keep_meals=keep))


def _pay_from(pid: str, view: daily.TodayView) -> None:
    """改預設的付款帳戶。"""
    pays, current, day = list(PAY_FROM_LABELS), view.state.pay_from, view.state.day
    picked = st.radio("之後的支出從哪個帳戶付", pays, index=pays.index(current), format_func=PAY_FROM_LABELS.get,
                      key=f"life_pay_from_{day}")
    st.caption(f"目前現金 {money(view.cash)}、目標儲蓄 {money(view.goal)}。選目標儲蓄時，不夠的部分從現金付。"
               "三餐、日用品、帳單與事件的支出都適用；保費、轉入目標儲蓄、負債繳款與投資買進不受影響。"
               "遇到選擇事件時，也可以只改那一次。")
    if st.button("儲存付款帳戶", key=f"life_pay_go_{day}", disabled=picked == current):
        _act(pid, view, DayAction(kind="set_pay_from", pay_from=picked))


def _trade_tab(pid: str, view: daily.TodayView) -> None:
    """買賣：選標的、買或賣、股數，顯示走勢、持股與試算；休市日送出的是預約單（下一個交易日以收盤價成交，Y4）。"""
    day = view.state.day
    trading = view.log is None or view.log.trading
    if not trading:
        st.info("今天休市。送出的委託會變成**預約單**，在下一個交易日以當天收盤價成交（現金或持股不足時不成交）。")
    rows = {r.alias: r for r in view.market}
    c1, c2, c3 = st.columns(3)
    alias = c1.selectbox("標的", list(rows), key=f"life_trade_alias_{day}",
                         format_func=lambda a: f"{a}（{rows[a].kind_label}）")
    side = c2.radio("買賣", ["buy", "sell"], format_func=SIDE_LABELS.get, horizontal=True, key=f"life_trade_side_{day}")
    by = c3.radio("下單方式", list(ORDER_MODES), format_func=ORDER_MODES.get, horizontal=True,
                  key=f"life_trade_by_{day}")
    row = rows[alias]
    held = next((h for h in view.state.life.holdings if h.code == row.code), None)
    if by == "amount":
        label = "要投入多少錢（含手續費）" if side == "buy" else "想拿回多少錢（扣掉手續費與證交稅）"
        amount = money_input(label, 0, f"life_trade_amount_{day}", max_value=10_000_000)
        shares = daily.shares_for_amount(pid, row.code, side, amount)
        if amount > 0:
            st.caption(f"→ 換算成 **{shares:,} 股**（零股，以收盤價換算）" if shares else
                       ("→ 這個金額連 1 股都買不到" if side == "buy" else "→ 目前沒有持股可以賣"))
    else:
        shares = int(st.number_input("股數（零股可）", 1, 1_000_000, 1, key=f"life_trade_shares_{day}"))
    cost = (f"，平均成本 {held.cost_total / held.shares:,.2f} 元，目前報酬 {profit_text(row.profit, row.profit_rate)}"
            if held and held.shares else "")
    st.caption(f"持有 {row.shares:,} 股{cost}｜現金 {money(view.cash)}，最多可以買 "
               f"{daily.max_shares(pid, row.code):,} 股")
    _price_chart(pid, row.code, height=180)
    if shares <= 0:
        st.button("送出" if trading else "送出預約單", key=f"life_trade_go_{day}", type="primary", disabled=True)
    else:
        order = OrderInput(code=row.code, side=side, shares=shares)
        q = daily.quote(pid, order)
        when = "今天收盤" if trading else "最近一個交易日的收盤"
        st.caption(f"以{when} {q.price:g} 元試算 {shares:,} 股：成交金額 {money(q.amount)}、手續費 {money(q.fee)}、"
                   f"證交稅 {money(q.tax)}，現金變化 {q.cash_change:+,} 元")
        if st.button("送出" if trading else "送出預約單", key=f"life_trade_go_{day}", type="primary"):
            _act(pid, view, DayAction(kind="trade", order=order, order_amount=amount if by == "amount" else None))
    if view.state.orders:
        market = life.load_market()
        st.markdown("**預約單**（下一個交易日以收盤價成交）  \n" + "  \n".join(
            f"- {SIDE_LABELS[o.side]} {market.alias(o.code)} {o.shares:,} 股" for o in view.state.orders))
        if st.button("取消全部預約單", key=f"life_orders_cancel_{day}"):
            _act(pid, view, DayAction(kind="cancel_orders"))


def _history_chart(pid: str) -> None:
    """已月結月份的淨資產、現金與負債走勢（以第 n 個月標示）。"""
    logs = life.history(pid)
    if len(logs) < 2:
        return
    chart = pd.DataFrame({"淨資產": [log.net_worth for log in logs], "現金": [log.cash_end for log in logs],
                          "負債": [log.debt_total for log in logs], "投資市值": [log.market_value for log in logs]},
                         index=[log.month for log in logs])
    st.line_chart(chart, x_label="第幾個月", height=220)


def _year_summary(pid: str) -> None:
    """每日人生的「這一年」回顧。"""
    if not daily.is_daily(pid):
        return
    s = daily.year_summary(pid)
    st.markdown("**這一年**")
    top = "、".join(f"{t['title']} {t['count']} 次" for t in s["top_events"]) or "—"
    auto = f"- 另外有 {s['auto_events']} 件小事由系統自動處理  \n" if s["auto_events"] else ""
    st.markdown(f"- 三餐花了 {money(s['meals_cost'])}，{s['meals_total']} 餐中有 {s['meals_out']} 餐在外面買  \n"
                f"- 拿了 {s['invoices']} 張發票，中了 {s['invoice_wins']} 張，共 {money(s['invoice_prizes'])}  \n"
                f"- 做了 {s['choices']} 次選擇，其中 {s['free_choices']} 次是自己寫的做法  \n"
                f"{auto}- 最常遇到：{top}")
    _history_chart(pid)


# ---------------------------------------------------------------- 年終


YEAR_NOTE = "這一年的行情只是其中一種情況（8 檔標的中有 7 檔下跌），不代表長期結果；評分不看投資損益。"


def year_end_page(pid: str) -> None:
    """年終資產盤點：燈號、參考等第、資產負債表、揭曉、參考欄、下載與重新開始。"""
    review = life.year_end(pid)
    st.subheader("年終資產盤點")
    if life.engine_version(pid) >= 2:
        st.caption(YEAR_NOTE)
    stat_cards([(f"{LIGHT_ICON[i.light]} {i.label}", indicator_text(i)) for i in review.indicators])
    details = [(i, item_lines(i)) for i in review.indicators]
    if any(lines for _, lines in details):
        with st.expander("各項分數怎麼來的"):
            for item, lines in details:
                if lines:
                    st.markdown(f"**{item.label}**　{indicator_text(item)}  \n" + "  \n".join(lines))
    st.markdown("**投資行為紀錄**（只記錄，不亮燈、不影響等第）  \n" + "  \n".join(invest_lines(review)))
    total = total_text(review)
    if total is not None:
        st.markdown(f"**合計：{total}**　**參考等第：{review.reference_grade}**")
    else:
        st.markdown(f"**參考等第：{review.reference_grade}**（只看燈號：紅燈與黃燈的個數，不使用權重）")
    ai = _ai_review(pid)
    if ai:
        tag = "（AI 暫時無法使用，以下為系統依燈號產生的評語）" if ai.get("source") == "template" else ""
        st.markdown(group_digits(f"**AI 評等：{ai['grade']}**{tag}　{ai['reason']}"))
        c1, c2 = st.columns(2)
        c1.markdown(group_digits("**做得好的地方**  \n" + "  \n".join(f"- {s['text']}" for s in ai["strengths"])))
        c2.markdown(group_digits("**行為建議**  \n" + "  \n".join(f"- {s['text']}" for s in ai["suggestions"])))
        st.markdown(group_digits(f"**下一輪可以試試**：{ai['next_round']}"))
        if st.button("重新評等", key="life_rerun_review"):
            _ai_review(pid, rerun=True)
            st.rerun()
    if review.behaviors:
        with st.expander("這一年的行為紀錄"):
            for b in review.behaviors:
                st.markdown(f"- 第 {b.month} 個月：{BEHAVIOR_LABELS.get(b.id, b.id)}")
    _year_summary(pid)
    if daily.is_daily(pid):
        _past_meetings(daily.today(pid).state.meetings, pid)
    _what_if(pid)
    st.markdown("**年初與年底的資產負債表**")
    s, e = review.start_sheet, review.end_sheet
    sheet = pd.DataFrame([
        {"項目": "現金", "年初": s.cash, "年底": e.cash}, {"項目": "目標儲蓄", "年初": s.goal, "年底": e.goal},
        {"項目": "其他資產", "年初": s.other_assets, "年底": e.other_assets},
        {"項目": "投資市值", "年初": s.market_value, "年底": e.market_value},
        {"項目": "負債合計", "年初": s.debt_total, "年底": e.debt_total},
        {"項目": "淨資產", "年初": s.net_worth, "年底": e.net_worth}])
    st.dataframe(sheet, hide_index=True, use_container_width=True,
                 column_config={c: st.column_config.NumberColumn(c, format="localized") for c in ("年初", "年底")})
    st.markdown(f"**揭曉**：這 12 個月的行情是 **{review.period_label}**")
    st.dataframe(pd.DataFrame([{"代稱": r.alias, "實際標的": f"{r.code} {r.name}", "類型": r.kind_label,
                                "期間漲跌（不含股利）": f"{r.period_change * 100:+.1f}%"} for r in review.reveal]),
                 hide_index=True, use_container_width=True)
    ref = review.reference
    st.caption(f"參考（不計入燈號）：淨資產變化 {money(ref['net_worth_change'])}、投資損益（含股利）"
               f"{money(ref['invest_profit'])}、全年利息 {money(ref['interest_paid'])}")
    if st.button("重新開始模擬", key="life_restart"):
        life.restart(pid)
        request_scroll()
        st.rerun()
    try_yourself(pid)


def try_yourself(pid: str) -> None:
    """客戶模式年終頁最下方的「換你自己試試看」（architecture_client.md 第 14.5 節）；self 模式沒有這個區塊。

    按鈕建立新的 self 檔案並切換網址的 pid；客戶的檔案保留，可以從匯入或原網址回去。
    """
    profile = plan_service.require_profile(pid)
    if not profile.is_client:
        return
    with st.container(border=True, key="life_try_yourself"):
        st.markdown("#### 換你自己試試看")
        st.markdown(f"你剛替{profile.display_name}走完一輪。用同樣的六個步驟整理你自己的收支與目標："
                    "第 2 步由資料蒐集員陪你填，第 6 步的日常小事會照你在意的事處理。")
        if st.button("用我自己的數字開始", key="life_try_yourself_go", type="primary"):
            from ui.plan_page import _start

            _start("self")


CF_KEY = "life_cf"
def _diff_text(original: life_review.Indicator, alternative: life_review.Indicator, diff: dict) -> str:
    """對照表的差額欄（如果當初 − 原本）；不認得的指標是分數，直接相減。"""
    key = original.key
    if key not in INDICATOR_TEXT:
        if any(v is None or isinstance(v, str) for v in (original.value, alternative.value)):
            return "—"
        return f"{round(alternative.value - original.value, 1):+g} 分"
    value = {"liquidity": diff.get("emergency_months"), "savings": diff.get("savings_rate"),
             "debt": diff.get("high_interest_left"), "execution": diff.get("execution_months")}.get(key)
    if value is None:
        return "—"
    if key == "liquidity":
        return f"{value:+.1f} 個月"
    if key == "savings":
        return f"{value * 100:+.1f} 個百分點"
    if key == "debt":
        return f"{value:+,} 元"
    return f"{value:+d} 個月"


CF_ORIGINAL_COLOR = "#9AA5B1"      # 「原本」灰色
CF_ALTERNATIVE_COLOR = "#0F7C80"   # 「如果當初」青綠
CF_UP_COLOR = "#2E7D32"            # 每月差額為正（綠）
CF_DOWN_COLOR = "#E07B00"          # 每月差額為負（橘）


def _month_ends(pid: str, cf) -> list[tuple[int, int]]:  # noqa: ANN001 — replay.Counterfactual
    """每個月月底那一天：[(第幾個月, 第幾天)]；月份邊界用引擎的 month_day 與 last_day_of_month（D-136）。"""
    market = daily.context(pid).market
    n = len(cf.original.curve)
    return [(market.month_day(d)[0], d) for d in range(1, n + 1) if d == n or market.last_day_of_month(d)]


def _curve_chart(cf, pid: str) -> None:  # noqa: ANN001 — replay.Counterfactual
    """兩條資產曲線（每月月底一個點，橫軸第幾個月）、兩線之間填色、改選的月份畫虛線；下方是每月差額長條圖（D-136）。"""
    ends = _month_ends(pid, cf)
    month_of_choice = daily.context(pid).market.month_day(cf.day)[0]
    frame = pd.DataFrame({"month": [m for m, _ in ends],
                          "原本": [cf.original.curve[d - 1] for _, d in ends],
                          "如果當初": [cf.alternative.curve[d - 1] for _, d in ends]})
    frame["差額"] = frame["如果當初"] - frame["原本"]
    x = {"field": "month", "type": "quantitative", "title": "第幾個月", "axis": {"tickMinStep": 1, "format": "d"}}
    y_scale = {"zero": False}
    color = {"field": "route", "type": "nominal", "title": None,
             "scale": {"domain": ["原本", "如果當初"], "range": [CF_ORIGINAL_COLOR, CF_ALTERNATIVE_COLOR]},
             "legend": {"orient": "top"}}
    routes = {"fold": ["原本", "如果當初"], "as": ["route", "net_worth"]}
    spec = {"height": 260, "layer": [
        {"mark": {"type": "area", "opacity": 0.18, "color": CF_ALTERNATIVE_COLOR},
         "encoding": {"x": x, "y": {"field": "原本", "type": "quantitative", "title": "淨值（元）", "scale": y_scale},
                      "y2": {"field": "如果當初"}}},
        {"transform": [routes],
         "mark": {"type": "line", "point": {"filled": True, "size": 45}, "tooltip": True},
         "encoding": {"x": x, "y": {"field": "net_worth", "type": "quantitative", "title": "淨值（元）",
                                    "scale": y_scale},
                      "color": color}},
        {"data": {"values": [{"month": month_of_choice, "label": "改選"}]},
         "layer": [{"mark": {"type": "rule", "strokeDash": [4, 4], "color": "#555"},
                    "encoding": {"x": {"field": "month", "type": "quantitative"}}},
                   {"mark": {"type": "text", "align": "left", "dx": 4, "dy": -4, "baseline": "top", "color": "#555"},
                    "encoding": {"x": {"field": "month", "type": "quantitative"}, "y": {"value": 0},
                                 "text": {"field": "label"}}}]}]}
    st.vega_lite_chart(frame, spec, width="stretch")
    st.caption("每月差額（如果當初 − 原本）")
    bars = {"height": 140, "layer": [
        {"mark": {"type": "bar", "tooltip": True},
         "encoding": {"x": {"field": "month", "type": "ordinal", "title": "第幾個月", "axis": {"labelAngle": 0}},
                      "y": {"field": "差額", "type": "quantitative", "title": "差額（元）"},
                      "color": {"condition": {"test": "datum['差額'] >= 0", "value": CF_UP_COLOR},
                                "value": CF_DOWN_COLOR}}},
        {"mark": {"type": "rule", "color": "#555"}, "encoding": {"y": {"datum": 0}}}]}
    st.vega_lite_chart(frame, bars, width="stretch")


def _cf_metrics(cf) -> None:  # noqa: ANN001 — replay.Counterfactual
    """結果頂部的數字：值為「如果當初」，delta 為差額（cf.alternative 與 cf.diff，不在畫面重算）。"""
    alt = {i.key: i.value for i in cf.alternative.indicators}
    months, rate, net = cf.diff.get("emergency_months"), cf.diff.get("savings_rate"), cf.diff.get("net_worth")
    cards = [("年底淨值", money(cf.alternative.net_worth), None if net is None else f"{net:+,} 元")]
    reserve = alt.get("liquidity", cf.alternative.emergency_months)      # 規則版本 2 的面向沒有這兩項，用對照用的欄位
    savings = alt.get("savings", cf.alternative.savings_rate)
    if reserve is not None:
        cards.append(("預備金月數", months_text(reserve), None if months is None else f"{months:+.1f} 個月"))
    if savings is not None:
        cards.append(("平均儲蓄率", INDICATOR_TEXT["savings"](savings),
                      None if rate is None else f"{rate * 100:+.1f} 個百分點"))
    total = total_text(cf.alternative)
    if total is not None:
        before = getattr(cf.original, "total_points", None)
        change = None if before is None else f"{round(cf.alternative.total_points - before, 1):+g} 分"
        cards.append(("合計分數", total, change))
    for col, (label, value, delta) in zip(st.columns(len(cards)), cards):
        col.metric(label, value, delta)


def _what_if(pid: str) -> None:
    """「🔀 如果當初…」（docs/spec/architecture_daily.md 第 17.7 節）：選一天與另一個選項，重跑這一年並請教練解釋。"""
    if not daily.is_daily(pid):
        return
    days_list = daily.choice_days(pid)
    if not days_list:
        return
    with st.expander("🔀 如果當初…"):
        st.caption("選一個做過的選擇，換成另一個選項，系統會用同一段行情、同樣的機率重跑這一年。")
        by_day = {d["day"]: d for d in days_list}
        day = st.selectbox("哪一天", list(by_day), key="life_cf_day",
                           format_func=lambda d: f"{by_day[d]['date']}・{by_day[d]['title']}：你選了「{by_day[d]['choice']}」")
        options = daily.other_options(pid, day)
        if not options:
            st.caption("這個事件沒有其他選項。")
            return
        labels = {o["id"]: o["label"] for o in options}
        option = st.radio("改選", list(labels), format_func=labels.get, key=f"life_cf_option_{day}")
        key = f"{CF_KEY}_{day}_{option}"
        if st.button("重跑這一年", key="life_cf_go", type="primary"):
            try:
                st.session_state[key] = daily.counterfactual(pid, day, option)
            except life.LifeError as exc:
                st.error(str(exc))
                return
            st.session_state[key + "_coach"] = _cf_coach(pid, day, option, labels[option])
        cf = st.session_state.get(key)
        if cf is not None:
            _what_if_result(cf, st.session_state.get(key + "_coach"), pid)


def _cf_coach(pid: str, day: int, option: str, label: str):  # noqa: ANN202 — PlanReply | None
    """請教練解釋平行人生（trigger counterfactual：系統先呼叫 replay_counterfactual 放進答案卷）。"""
    from shared import entry

    session_id = st.session_state.setdefault("plan_session_id", uuid.uuid4().hex)
    message = f"如果第 {day} 天我選了「{daily.plain_label(label)}」會怎樣？"
    try:
        return entry.plan_reply(pid, session_id, flow.LIFE_STEP, "counterfactual", message, [],
                                counterfactual={"day": day, "option_id": option})
    except Exception:  # noqa: BLE001 — 教練失敗時仍顯示系統算出的結果
        return None


CF_CHANGED_BG = "background-color: #FFF4D6; font-weight: bold"   # 對照表：燈號不同的列


def _what_if_result(cf, reply, pid: str) -> None:  # noqa: ANN001 — replay.Counterfactual, PlanReply | None
    """平行人生的結果（D-136）：放在有框的「軌跡比較」區塊，三個數字、曲線與每月差額、對照表（燈號不同的列標色）、
    分歧與跳過的操作、教練解釋。"""
    with st.container(border=True):
        st.markdown("#### 軌跡比較")
        if not cf.exact:
            st.warning("這一年有部分日子是舊紀錄，只能重跑事件的選擇，買賣與存提沒有重跑，結果僅供參考。")
        st.markdown(f"**第 {cf.day} 天・{cf.event_title}**：原本「{cf.original_option['label']}」→ "
                    f"如果當初「{cf.new_option['label']}」")
        _cf_metrics(cf)
        _curve_chart(cf, pid)
        rows, changed = [], []
        for o, a in zip(cf.original.indicators, cf.alternative.indicators, strict=True):
            rows.append({"指標": o.label, "原本": f"{LIGHT_ICON[o.light]} {indicator_text(o)}",
                         "如果當初": f"{LIGHT_ICON[a.light]} {indicator_text(a)}", "差額": _diff_text(o, a, cf.diff)})
            changed.append(o.light != a.light)
        rows.append({"指標": "年底淨值", "原本": money(cf.original.net_worth),
                     "如果當初": money(cf.alternative.net_worth), "差額": f"{cf.diff['net_worth']:+,} 元"})
        rows.append({"指標": "參考等第", "原本": cf.original.reference_grade, "如果當初": cf.alternative.reference_grade,
                     "差額": "不同" if cf.diff["grade_changed"] else "相同"})
        changed += [False, False]
        table = pd.DataFrame(rows)
        styled = table.style.apply(lambda row: [CF_CHANGED_BG if changed[row.name] else ""] * len(row), axis=1)
        st.dataframe(styled, hide_index=True, width="stretch")
        if any(changed):
            st.caption("標色的列：燈號和原本不同。")
        st.markdown(f"- 改選之後，有 **{len(cf.diverged_days)} 天**的事件因此不同")
        if cf.defaults_used:
            with st.expander(f"這些日子用了預設選項（{len(cf.defaults_used)} 天）"):
                st.markdown("  \n".join(f"- 第 {d.day} 天・{d.title}：{d.option_label}" for d in cf.defaults_used))
        if cf.skipped:
            with st.expander(f"這些操作被跳過（{len(cf.skipped)} 筆）"):
                st.markdown("  \n".join(f"- 第 {k.day} 天：{k.text}（{k.reason}）" for k in cf.skipped))
        if reply is not None:
            coach = "督導" if plan_service.require_profile(pid).is_client else "教練"
            st.markdown(f"**{coach}解釋**")
            from ui.plan_page import _coach_message, _render_message

            _render_message(_coach_message(reply))


def _ai_review(pid: str, rerun: bool = False) -> dict | None:
    """年終 AI 評等：第一次顯示時產生並保存（之後重新整理不重跑）；rerun 時重新評等。"""
    from shared import entry

    stored = life.ai_review(pid)
    if stored and not rerun:
        return stored
    return run_with_progress(lambda: entry.life_review(pid, rerun),
                             ["整理這一年的燈號與行為紀錄…", "AI 評審正在看你這一年的紀錄…", "程式檢查評語中的數字…",
                              "整理做得好的地方與行為建議…"], expected=12)


def invest_lines(review: life_review.YearEndReview) -> list[str]:
    """投資行為紀錄的條列文字：每種行為出現幾個月、是哪幾個月。"""
    if review.reference["bought"] == 0:
        return ["- 這一年沒有投資"]
    records = life_review.invest_records(review.behaviors)
    if not records:
        return ["- 沒有出現需要注意的投資行為"]
    return [f"- {r['label']}：{len(r['months'])} 個月（第 {'、'.join(map(str, r['months']))} 個月）" for r in records]


def full_plan_markdown(pid: str) -> str:
    """完整規劃書：第 5 步的規劃書 + 年終盤點 + AI 評等。"""
    _, state = flow.load_state(pid)
    parts = [flow.plan_markdown(flow.plan_document(pid), state.reason_struct)]
    review = life.year_end(pid)
    parts.append("\n## 年終資產盤點\n")
    for item in review.indicators:
        parts.append(f"- {LIGHT_ICON[item.light]} {item.label}：{indicator_text(item)}")
        parts += [f"  {line}" for line in item_lines(item)]
    total = total_text(review)
    if total is not None:
        parts.append(f"\n合計：{total}")
    records = daily.today(pid).state.meetings if daily.is_daily(pid) else []
    if records:
        parts += [f"\n{meetings.meeting_name(plan_service.require_profile(pid).is_client)}：\n", *meeting_lines(records)]
    parts.append("\n投資行為紀錄（只記錄，不亮燈、不影響等第）：\n")
    parts += invest_lines(review)
    parts.append(f"\n參考等第：{review.reference_grade}")
    ai = life.ai_review(pid)
    if ai:
        parts.append(f"\nAI 評等：{ai['grade']}；{ai['reason']}\n")
        parts += [f"- 建議：{s['text']}" for s in ai["suggestions"]]
        parts.append(f"\n下一輪：{ai['next_round']}")
    parts.append(f"\n行情期間：{review.period_label}")
    if life.engine_version(pid) >= 2:
        parts.append(f"\n{YEAR_NOTE}")
    return "\n".join(parts)
