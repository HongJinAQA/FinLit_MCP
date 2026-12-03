"""模擬財務人生的畫面（docs/spec/architecture_life.md 第 16 節）；理財規劃練習室的最後一步，只負責畫面。

數字全部來自 shared/life/service.py；第 1–12 個月只用代稱與「第 n 個月」，真實標的與期間在年終才揭曉。
"""

import uuid

import pandas as pd
import streamlit as st

from shared.db import VersionConflict
from shared.life import review as life_review
from shared.life import service as life
from shared.life.behaviors import BEHAVIOR_LABELS
from shared.life.models import CardChoice, MonthDecisions, OrderInput, Repayment
from shared.plan import flow
from shared.plan.models import ALLOCATION_LABELS, WITHDRAW_USE_LABELS, Allocation, PlanProfile

LIGHT_ICON = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
SIDE_LABELS = {"buy": "買進", "sell": "賣出"}
NO_DCA = "不設定（投資金額留在現金）"


def money(value: float | None) -> str:
    """金額顯示（整數元，千分位）。"""
    return "—" if value is None else f"{value:,.0f} 元"


def months_text(value: float | None) -> str:
    """預備金月數顯示。"""
    return "—" if value is None else f"{value:.1f} 個月"


def render(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """模擬財務人生的進入點：還沒開始 → 開始頁；進行中 → 每月頁；完成 → 年終盤點。"""
    st.header("⑥ 模擬財務人生")
    if not life.started(pid):
        start_page(pid)
    elif life.finished(pid):
        year_end_page(pid)
    else:
        month_page(pid)


# ---------------------------------------------------------------- 開始


def start_page(pid: str) -> None:
    """開始前：顯示計畫 v1，選定期定額標的，按「開始模擬」。"""
    st.markdown("接下來用 **12 個月** 執行你的計畫。收支是虛擬的，行情是真實的歷史資料，以盲測進行："
                "標的只顯示代稱（例如「ETF A」），時間只顯示「第 n 個月」，年底才揭曉。"
                "每個月會有一張卡片，你也可以調整分配、買賣 ETF 與股票、額外還款。")
    allocation = flow.chosen_allocation(pid)
    if allocation is None:
        st.warning("請先在第 4 步選定一個方案。")
        return
    st.markdown("**你的計畫 v1（每月）**  \n" + "  \n".join(
        f"{ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in allocation.model_dump().items() if v) or "（沒有分配）")
    withdrawal = flow.chosen_withdrawal(pid)
    if withdrawal is not None and withdrawal.amount > 0:
        where = "第 1 個月和定期定額一起買進（沒有設定時留在現金）" if withdrawal.use == "invest" else "開始時就處理"
        st.markdown(f"**現有存款的動用（一次性）**：{withdrawal.amount:,} 元用於{WITHDRAW_USE_LABELS[withdrawal.use]}，{where}。")
    target = flow.target_months(flow.load_state(pid)[1])
    st.markdown(f"**預備金目標**：{target:g} 個月（第 4 步設定）。投資時預備金低於這個月數，或還有高利負債，會記在行為紀錄。")
    invests = allocation.invest > 0 or (withdrawal is not None and withdrawal.amount > 0 and withdrawal.use == "invest")
    market = life.load_market()
    options = [NO_DCA] + [f"{market.alias(c)}（{market.kind_label(c)}）" for c in market.codes()]
    picked = st.selectbox("投資的金額要自動定期定額買哪一檔？", options, key="life_dca",
                          disabled=not invests,
                          help="計畫中的投資金額每月自動買進；不設定時留在現金，由你自己決定買什麼。")
    dca = None if picked == NO_DCA else market.codes()[options.index(picked) - 1]
    if st.button("開始模擬", key="life_start", type="primary"):
        try:
            life.start(pid, dca)
        except life.LifeError as exc:
            st.error(str(exc))
        else:
            st.rerun()


# ---------------------------------------------------------------- 每月


def _status(preview: life.MonthPreview) -> None:
    """頂端：月份、現金、預備金、負債、投資市值（以上個月月結為準）。"""
    last = preview.last
    state = preview.state
    market_value = last.market_value if last else 0
    cols = st.columns(5)
    cols[0].metric("進度", f"第 {preview.month} / {preview.months} 個月")
    cols[1].metric("現金", money(state.cash))
    cols[2].metric("預備金", months_text(last.emergency_months if last else None))
    cols[3].metric("負債合計", money(state.debt_total))
    cols[4].metric("投資市值", money(market_value))


def _card(preview: life.MonthPreview) -> str | None:
    """本月卡片；決策卡回傳使用者選的選項 id。"""
    card = preview.card
    with st.container(border=True):
        st.markdown(f"**🃏 {card.title}**　`{card.category_label}`")
        st.markdown(card.text)
        picked_id = None
        if card.kind == "decision":
            labels = [o["label"] for o in card.options]
            picked = st.radio("你的選擇", labels, index=None, key=f"life_card_{preview.month}")
            picked_id = None if picked is None else card.options[labels.index(picked)]["id"]
            if picked is not None and st.button("請教練看看我的選擇", key=f"life_ask_{preview.month}"):
                from ui.plan_page import ask_coach

                ask_coach("step_feedback", f"第 {preview.month} 個月的卡片「{card.title}」，我選了：{picked}")
        else:
            st.caption("這是事件卡，月結時自動生效。")
    return picked_id


def _allocation(preview: life.MonthPreview) -> Allocation | None:
    """本月收支與分配；有調整時回傳新的分配，照計畫時回傳 None。"""
    plan = preview.plan.allocation
    st.markdown(f"**本月收支**：收入 {money(preview.income)}、生活支出 {money(preview.living)}、"
                f"最低還款 {money(preview.min_payments)}，結餘約 **{money(preview.surplus)}**。")
    st.caption("計畫 v1：" + "、".join(f"{ALLOCATION_LABELS[k]} {v:,} 元" for k, v in plan.model_dump().items() if v)
               + "（預備金與沒分配的錢都留在現金）")
    with st.expander("這個月要調整分配嗎？"):
        values = {}
        cols = st.columns(5)
        for col, key in zip(cols, ALLOCATION_LABELS):
            with col:
                values[key] = int(st.number_input(ALLOCATION_LABELS[key], 0, 10_000_000, int(getattr(plan, key)),
                                                  step=500, key=f"life_alloc_{key}_{preview.month}"))
        adjusted = Allocation(**values)
        if adjusted.total() > max(preview.surplus, 0):
            st.warning(f"分配合計 {money(adjusted.total())} 超過本月結餘，不足的部分會動用現金；現金不夠時會變成信用卡循環。")
    return None if adjusted == plan else adjusted


def _market(preview: life.MonthPreview) -> list[OrderInput]:
    """行情表與下單；回傳本月要送出的下單。"""
    st.markdown("**行情（本月收盤）與你的持股**")
    table = pd.DataFrame([{"標的": r.alias, "類型": r.kind_label, "本月收盤": r.price,
                           "本月漲跌": f"{r.change * 100:+.1f}%", "近幾個月走勢": r.trend,
                           "持股（股）": r.shares, "市值": r.value} for r in preview.market])
    st.dataframe(table, hide_index=True, use_container_width=True,
                 column_config={"近幾個月走勢": st.column_config.LineChartColumn("近幾個月走勢")})
    aliases = [r.alias for r in preview.market]
    code_of = {r.alias: r.code for r in preview.market}
    editor = st.data_editor(pd.DataFrame(columns=["標的", "買賣", "股數"]), num_rows="dynamic",
                            use_container_width=True, key=f"life_orders_{preview.month}",
                            column_config={"標的": st.column_config.SelectboxColumn("標的", options=aliases),
                                           "買賣": st.column_config.SelectboxColumn("買賣", options=["買進", "賣出"]),
                                           "股數": st.column_config.NumberColumn("股數", min_value=1, step=1)})
    orders = []
    for row in editor.to_dict("records"):
        alias, side, shares = row.get("標的"), row.get("買賣"), row.get("股數")
        if alias in code_of and side in ("買進", "賣出") and shares and not pd.isna(shares) and int(shares) > 0:
            orders.append(OrderInput(code=code_of[alias], side="buy" if side == "買進" else "sell", shares=int(shares)))
    return orders


def _preview_orders(pid: str, orders: list[OrderInput], aliases: dict[str, str]) -> None:
    """下單試算：手續費、證交稅、對現金的影響；不可成交的列出原因。"""
    results = life.preview_orders(pid, orders)
    rows = [{"標的": aliases[t.code], "買賣": SIDE_LABELS[t.side], "股數": t.shares, "成交金額": t.amount,
             "手續費": t.fee, "證交稅": t.tax, "現金變化": t.cash_change, "結果": "可成交" if t.ok else t.reason}
            for t in results]
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def _repayments(preview: life.MonthPreview) -> list[Repayment]:
    """額外還款（從現金）。"""
    debts = [d for d in preview.state.debts if d.balance > 0]
    if not debts:
        return []
    with st.expander("要用現金額外還款嗎？"):
        names = [d.name for d in debts]
        name = st.selectbox("還哪一筆", names, key=f"life_repay_name_{preview.month}",
                            format_func=lambda n: next(f"{d.name}（餘額 {d.balance:,} 元，年利率 {d.annual_rate * 100:g}%）"
                                                       for d in debts if d.name == n))
        amount = int(st.number_input("金額", 0, 10_000_000, 0, step=1000, key=f"life_repay_amount_{preview.month}"))
    return [Repayment(debt_name=name, amount=amount)] if amount > 0 else []


def _last_month(preview: life.MonthPreview) -> None:
    """上個月的月結摘要與行為紀錄。"""
    last = preview.last
    if last is None:
        return
    with st.expander(f"第 {last.month} 個月的月結", expanded=False):
        st.markdown(f"利息 {money(last.interest)}、還款 {money(last.debt_paid)}、股利 {money(last.dividends)}、"
                    f"淨資產 {money(last.net_worth)}、儲蓄率 "
                    + ("—" if last.savings_rate is None else f"{last.savings_rate * 100:.1f}%"))
        for b in last.behaviors:
            st.markdown(f"- 📝 {BEHAVIOR_LABELS.get(b.id, b.id)}")


def _history_chart(pid: str) -> None:
    """已月結月份的淨資產、現金與負債走勢（以第 n 個月標示）。"""
    logs = life.history(pid)
    if len(logs) < 2:
        return
    chart = pd.DataFrame({"淨資產": [log.net_worth for log in logs], "現金": [log.cash_end for log in logs],
                          "負債": [log.debt_total for log in logs], "投資市值": [log.market_value for log in logs]},
                         index=[log.month for log in logs])
    st.line_chart(chart, x_label="第幾個月", height=220)


def month_page(pid: str) -> None:
    """每月頁：卡片、收支與分配、行情與下單、額外還款、月結。"""
    try:
        preview = life.preview(pid)
    except life.LifeError as exc:
        st.error(str(exc))
        return
    _status(preview)
    option = _card(preview)
    adjusted = _allocation(preview)
    orders = _market(preview)
    aliases = {r.code: r.alias for r in preview.market}
    if orders and st.button("試算下單", key=f"life_quote_{preview.month}"):
        _preview_orders(pid, orders, aliases)
    repayments = _repayments(preview)
    need_choice = preview.card.kind == "decision" and option is None
    if need_choice:
        st.info("先在卡片上做選擇，才能月結。")
    idem = st.session_state.setdefault(f"life_idem_{preview.month}", uuid.uuid4().hex)
    if st.button("月結，進入下一個月", key=f"life_go_{preview.month}", type="primary", disabled=need_choice):
        decisions = MonthDecisions(card=CardChoice(card_id=preview.card.id, option_id=option), allocation=adjusted,
                                   orders=orders, repayments=repayments)
        try:
            result = life.advance(pid, preview.month, idem, decisions)
        except (life.LifeError, VersionConflict) as exc:
            st.error(str(exc))
        else:
            failed = [t for t in result.log.trades if not t.ok]
            if failed:
                st.session_state["plan_flash"] = ("warning", "有下單沒有成交：" + "、".join(
                    f"{aliases[t.code]} {SIDE_LABELS[t.side]} {t.shares} 股（{t.reason}）" for t in failed))
            st.rerun()
    _last_month(preview)
    _history_chart(pid)


# ---------------------------------------------------------------- 年終


def year_end_page(pid: str) -> None:
    """年終資產盤點：燈號、參考等第、資產負債表、揭曉、參考欄、下載與重新開始。"""
    review = life.year_end(pid)
    st.subheader("年終資產盤點")
    cols = st.columns(3)
    for i, item in enumerate(review.indicators):
        value = item.value
        if item.key == "liquidity":
            shown = months_text(value)
        elif item.key == "savings":
            shown = "—" if value is None else f"{value * 100:.1f}%"
        elif item.key == "debt":
            shown = "高利負債已還清" if value == 0 else f"高利負債剩 {value:,} 元"
        elif item.key == "execution":
            shown = f"偏離 {value} 個月"
        else:
            shown = {"avoided": "識破詐騙", "victim": "誤信詐騙", "none": "沒有遇到"}.get(str(value), str(value))
        cols[i % 3].metric(f"{LIGHT_ICON[item.light]} {item.label}", shown)
    st.markdown("**投資行為紀錄**（只記錄，不亮燈、不影響等第）  \n" + "  \n".join(invest_lines(review)))
    st.markdown(f"**參考等第：{review.reference_grade}**（只看燈號：紅燈與黃燈的個數，不使用權重）")
    ai = _ai_review(pid)
    if ai:
        tag = "（AI 暫時無法使用，以下為系統依燈號產生的評語）" if ai.get("source") == "template" else ""
        st.markdown(f"**AI 評等：{ai['grade']}**{tag}　{ai['reason']}")
        c1, c2 = st.columns(2)
        c1.markdown("**做得好的地方**  \n" + "  \n".join(f"- {s['text']}" for s in ai["strengths"]))
        c2.markdown("**行為建議**  \n" + "  \n".join(f"- {s['text']}" for s in ai["suggestions"]))
        st.markdown(f"**下一輪可以試試**：{ai['next_round']}")
        if st.button("重新評等", key="life_rerun_review"):
            _ai_review(pid, rerun=True)
            st.rerun()
    if review.behaviors:
        with st.expander("這一年的行為紀錄"):
            for b in review.behaviors:
                st.markdown(f"- 第 {b.month} 個月：{BEHAVIOR_LABELS.get(b.id, b.id)}")
    st.markdown("**年初與年底的資產負債表**")
    s, e = review.start_sheet, review.end_sheet
    sheet = pd.DataFrame([
        {"項目": "現金", "年初": s.cash, "年底": e.cash}, {"項目": "目標儲蓄", "年初": s.goal, "年底": e.goal},
        {"項目": "其他資產", "年初": s.other_assets, "年底": e.other_assets},
        {"項目": "投資市值", "年初": s.market_value, "年底": e.market_value},
        {"項目": "負債合計", "年初": s.debt_total, "年底": e.debt_total},
        {"項目": "淨資產", "年初": s.net_worth, "年底": e.net_worth}])
    st.dataframe(sheet, hide_index=True, use_container_width=True)
    st.markdown(f"**揭曉**：這 12 個月的行情是 **{review.period_label}**")
    st.dataframe(pd.DataFrame([{"代稱": r.alias, "實際標的": f"{r.code} {r.name}", "類型": r.kind_label,
                                "期間漲跌（不含股利）": f"{r.period_change * 100:+.1f}%"} for r in review.reveal]),
                 hide_index=True, use_container_width=True)
    ref = review.reference
    st.caption(f"參考（不計入燈號）：淨資產變化 {money(ref['net_worth_change'])}、投資損益（含股利）"
               f"{money(ref['invest_profit'])}、全年利息 {money(ref['interest_paid'])}")
    st.download_button("下載完整規劃書（Markdown）", full_plan_markdown(pid), file_name="my_plan_with_review.md",
                       mime="text/markdown", key="life_download")
    if st.button("重新開始模擬", key="life_restart"):
        life.restart(pid)
        st.rerun()


def _ai_review(pid: str, rerun: bool = False) -> dict | None:
    """年終 AI 評等：第一次顯示時產生並保存（之後重新整理不重跑）；rerun 時重新評等。"""
    from shared import entry

    stored = life.ai_review(pid)
    if stored and not rerun:
        return stored
    with st.spinner("AI 評審正在看你這一年的紀錄…"):
        return entry.life_review(pid, rerun)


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
    parts += [f"- {LIGHT_ICON[i.light]} {i.label}" for i in review.indicators]
    parts.append("\n投資行為紀錄（只記錄，不亮燈、不影響等第）：\n")
    parts += invest_lines(review)
    parts.append(f"\n參考等第：{review.reference_grade}")
    ai = life.ai_review(pid)
    if ai:
        parts.append(f"\nAI 評等：{ai['grade']}；{ai['reason']}\n")
        parts += [f"- 建議：{s['text']}" for s in ai["suggestions"]]
        parts.append(f"\n下一輪：{ai['next_round']}")
    parts.append(f"\n行情期間：{review.period_label}")
    return "\n".join(parts)
