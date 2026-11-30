"""理財規劃練習室的畫面（docs/spec/architecture_plan.md 第 9 節）；只負責畫面。

- 步驟、評分與月份推進：shared/plan/flow.py；數字：shared/plan/service.py 與 calc.py（與 MCP 工具同一套計算）。
- AI 教練：shared/entry.plan_reply_stream() / plan_reply()（右側面板）。
- 匿名 profile_id 放在網址的 ?pid=（決策 D-03）。
"""

import json
import uuid

import pandas as pd
import streamlit as st

from shared.db import VersionConflict
from shared.plan import calc, flow, learning, service
from shared.plan.models import (
    ALLOCATION_LABELS,
    PRIORITY_LABELS,
    Allocation,
    AssetItem,
    DebtItem,
    ExpenseItem,
    IncomeItem,
    Insurance,
    PlanProfile,
)
from shared.plan.personas import list_personas
from shared.schemas import Turn

DISCLOSURE = ("理財規劃練習室是教育用的練習工具，不是投資顧問服務，也不推薦任何金融商品、保險商品或個股。"
              "畫面上的數字由系統的計算服務產生；AI 教練負責解釋與追問，回答中的數字都經過查核。")
LIGHT_ICON = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
PAGES_EXTRA = ["學習角落", "資料與隱私"]
DEBT_KINDS = ["credit_card", "student_loan", "mortgage", "car", "personal", "other"]


# ---------------------------------------------------------------- 共用


def money(value: float | None) -> str:
    """金額顯示。"""
    return "—" if value is None else f"{calc.money(value):,} 元"


def _pid() -> str | None:
    """網址中的 profile_id；檔案不存在時移除。"""
    pid = st.query_params.get("pid")
    if pid and service.load_profile(pid) is None:
        del st.query_params["pid"]
        return None
    return pid or None


def _set_pid(pid: str | None) -> None:
    """設定或清除網址中的 profile_id，並清掉這位使用者的畫面暫存。"""
    if pid is None:
        st.query_params.clear()
    else:
        st.query_params["pid"] = pid
    for key in [k for k in st.session_state if str(k).startswith("plan_")]:
        del st.session_state[key]


NAV_KEY = "plan_page_radio"
NAV_RESET = "plan_nav_reset"


def _reset_nav() -> None:
    """讓側欄回到目前的步驟（完成一步後呼叫）。

    只刪掉選單的值不夠：選單以 key 辨認（Streamlit 1.66），瀏覽器會在下一次互動時送回舊的選項，
    畫面因此跳回舊步驟、按鈕的點擊也會遺失。所以這裡只做標記，由 sidebar 在建立選單前明確設定新值。
    """
    st.session_state[NAV_RESET] = True


def _flash(kind: str, text: str) -> None:
    """下一次重新執行時顯示的提示。"""
    st.session_state["plan_flash"] = (kind, text)


def _show_flash() -> None:
    """顯示並清除提示。"""
    item = st.session_state.pop("plan_flash", None)
    if item:
        getattr(st, item[0])(item[1])


def _formula_help(formulas: list, name: str) -> str | None:
    """某個指標的公式說明（給 st.metric 的 help）。"""
    for f in formulas:
        if f.name == name:
            return f"{f.formula}\n\n= {f.substituted}"
    return None


# ---------------------------------------------------------------- 開始頁


def start_page() -> None:
    """還沒有 profile 時：選擇練習角色或自己的數字，或匯入規劃檔。"""
    st.title("理財規劃練習室")
    st.caption("照 CFP 理財規劃的步驟，練習管理自己的現金流、負債與緊急預備金。")
    st.info(DISCLOSURE)
    st.subheader("先用角色練習")
    personas = list_personas()
    cols = st.columns(len(personas))
    for col, persona in zip(cols, personas):
        with col:
            st.markdown(f"**{persona.title}**")
            st.caption(persona.summary)
            if st.button("用這個角色練習", key=f"plan_start_{persona.id}"):
                _set_pid(service.create_profile("persona", persona.id).profile_id)
                st.rerun()
    st.subheader("用我自己的數字")
    st.caption("資料只存在這台電腦的資料庫。預設不讓 AI 教練讀取你的原始金額，只給它算好的比率。")
    if st.button("從空白開始", key="plan_start_self"):
        _set_pid(service.create_profile("self").profile_id)
        st.rerun()
    with st.expander("匯入規劃檔"):
        uploaded = st.file_uploader("選擇先前匯出的 JSON 檔", type=["json"], key="plan_import")
        if uploaded is not None and st.button("匯入", key="plan_import_go"):
            try:
                _set_pid(service.import_data(json.loads(uploaded.getvalue().decode("utf-8"))))
            except (ValueError, KeyError, TypeError) as exc:
                st.error(f"無法匯入：{exc}")
            else:
                st.rerun()


# ---------------------------------------------------------------- 側欄


def sidebar(profile: PlanProfile, state: flow.StepState) -> str:
    """側欄：角色卡、步驟進度、徽章與頁面選擇；回傳選擇的頁面名稱。"""
    with st.sidebar:
        st.subheader(f"👤 {profile.display_name}")
        st.caption("練習角色（虛構數字）" if profile.mode == "persona" else "我自己的數字")
        options = [f"{n}. {t}" for n, t in flow.STEP_TITLES.items() if n <= state.max_step] + PAGES_EXTRA
        marks = []
        for n, t in flow.STEP_TITLES.items():
            mark = "✓" if n in state.completed else ("●" if n == state.step else "○")
            marks.append(f"{mark} {n} {t}")
        st.markdown("  \n".join(marks))
        current = f"{state.step}. {flow.STEP_TITLES[state.step]}"
        # 在建立選單前設定 session_state，Streamlit 會把這個值送到瀏覽器，覆蓋瀏覽器記住的舊選項
        if st.session_state.pop(NAV_RESET, False) or st.session_state.get(NAV_KEY) not in options:
            st.session_state[NAV_KEY] = current
        page = st.radio("前往", options, key=NAV_KEY)
        if state.badges:
            st.markdown("**徽章**  \n" + "  \n".join(flow.BADGE_LABELS[b] for b in state.badges))
        if st.button("換一個角色或重新開始", key="plan_restart"):
            _set_pid(None)
            st.rerun()
    return page


# ---------------------------------------------------------------- 各步驟


def step1(pid: str, state: flow.StepState) -> None:
    """步驟 1：界定範圍。"""
    st.header("① 界定範圍")
    st.markdown(f"這次練習的主題：**{flow.TOPIC_LABEL}**")
    st.markdown("CFP 理財規劃的第一步是說清楚這次要處理什麼、不處理什麼。這次只處理收支、負債與緊急預備金；"
                "保險、退休與投資會在之後的主題練習。")
    st.info(DISCLOSURE)
    accepted = st.checkbox("我已閱讀並了解以上說明", value=1 in state.completed, key="plan_s1_accept")
    if st.button("確認範圍，下一步", key="plan_s1_go", type="primary"):
        try:
            flow.complete_scope(pid, accepted)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            _reset_nav()
            st.rerun()


def _editor(rows: list[dict], columns: dict, key: str) -> list[dict]:
    """可編輯的表格；回傳去掉空白列後的資料。"""
    frame = pd.DataFrame(rows, columns=list(columns)) if rows else pd.DataFrame(columns=list(columns))
    edited = st.data_editor(frame, num_rows="dynamic", use_container_width=True, key=key, column_config=columns)
    result = []
    for row in edited.to_dict("records"):
        if str(row.get("name") or "").strip() and str(row.get("name")) != "nan":
            result.append({k: v for k, v in row.items() if not (isinstance(v, float) and pd.isna(v))})
    return result


def step2(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 2：蒐集資料。"""
    st.header("② 蒐集資料")
    st.caption("金額都以「每月」計算；利率請填年利率（例如 15% 填 15）。")
    cc = st.column_config
    with st.form("plan_s2_form"):
        st.markdown("**每月收入**")
        incomes = _editor([i.model_dump() for i in profile.incomes],
                          {"name": cc.TextColumn("項目", required=True), "monthly": cc.NumberColumn("每月金額", min_value=0, step=1000)},
                          "plan_s2_income")
        st.markdown("**每月生活支出**（不含負債的每月還款）")
        expenses = _editor([e.model_dump() for e in profile.expenses],
                           {"name": cc.TextColumn("項目", required=True), "monthly": cc.NumberColumn("每月金額", min_value=0, step=500),
                            "essential": cc.CheckboxColumn("必要支出", default=True)}, "plan_s2_expense")
        st.markdown("**資產**")
        assets = _editor([a.model_dump() for a in profile.assets],
                         {"name": cc.TextColumn("項目", required=True), "value": cc.NumberColumn("金額", min_value=0, step=1000),
                          "liquid": cc.CheckboxColumn("隨時可動用", default=True)}, "plan_s2_asset")
        st.markdown("**負債**")
        debts = _editor([{**d.model_dump(), "annual_rate": round(d.annual_rate * 100, 4)} for d in profile.debts],
                        {"name": cc.TextColumn("項目", required=True), "balance": cc.NumberColumn("餘額", min_value=0, step=1000),
                         "annual_rate": cc.NumberColumn("年利率（%）", min_value=0.0, max_value=100.0, step=0.1),
                         "min_payment": cc.NumberColumn("每月還款", min_value=0, step=500),
                         "kind": cc.SelectboxColumn("種類", options=DEBT_KINDS, default="other")}, "plan_s2_debt")
        no_debt = st.checkbox("我沒有任何負債", value=profile.no_debt_confirmed)
        st.markdown("**基本保障**")
        cols = st.columns(3)
        choice = {"有": True, "沒有": False}
        answers = {}
        for col, (key, label) in zip(cols, (("medical", "醫療險"), ("accident", "意外險"), ("life", "壽險"))):
            current = getattr(profile.insurance, key)
            options = ["請選擇", "有", "沒有"]
            index = 0 if current is None else (1 if current else 2)
            with col:
                picked = st.selectbox(label, options, index=index, key=f"plan_s2_ins_{key}")
            answers[key] = choice.get(picked)
        dependents = st.number_input("需要扶養的人數", min_value=0, max_value=20, value=profile.dependents)
        goal = st.number_input("你原本想每月投資多少錢？（沒有就填 0）", min_value=0, step=1000,
                               value=profile.goal_invest_monthly)
        saved = st.form_submit_button("儲存")
    if saved:
        try:
            updated = profile.model_copy(update={
                "incomes": [IncomeItem(name=r["name"], monthly=int(r.get("monthly") or 0)) for r in incomes],
                "expenses": [ExpenseItem(name=r["name"], monthly=int(r.get("monthly") or 0),
                                         essential=bool(r.get("essential", True))) for r in expenses],
                "assets": [AssetItem(name=r["name"], value=int(r.get("value") or 0), liquid=bool(r.get("liquid", True)))
                           for r in assets],
                "debts": [DebtItem(name=r["name"], balance=int(r.get("balance") or 0),
                                   annual_rate=float(r.get("annual_rate") or 0) / 100,
                                   min_payment=int(r.get("min_payment") or 0), kind=r.get("kind") or "other")
                          for r in debts],
                "no_debt_confirmed": no_debt, "insurance": Insurance(**answers), "dependents": int(dependents),
                "goal_invest_monthly": int(goal),
            })
            service.save_profile(updated)
        except VersionConflict:
            st.error("資料已在別的分頁更新，請重新整理後再修改。")
            return
        except (ValueError, TypeError) as exc:
            st.error(f"有欄位不合法：{exc}")
            return
        _flash("success", "已儲存")
        st.rerun()
    result = service.validate(profile).data
    st.progress(result["completeness"], text=f"完整度 {result['completeness'] * 100:.0f}%")
    for item in result["missing"]:
        st.warning(f"還缺：{item}")
    for item in result["anomalies"]:
        st.error(f"請確認：{item}")
    if st.button("資料完成，下一步", key="plan_s2_go", type="primary", disabled=result["completeness"] < 1):
        try:
            flow.complete_data(pid)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            _reset_nav()
            st.rerun()


def _dashboard(profile: PlanProfile) -> None:
    """財務健檢的五個指標卡（每個數字的 help 是公式）。"""
    result = service.summary(profile)
    s = result.data
    lights = s["lights"]
    cols = st.columns(5)
    cols[0].metric("每月結餘", money(s["surplus"]), help=_formula_help(result.formulas, "每月結餘"))
    cols[1].metric(f"{LIGHT_ICON[lights['savings_rate']]} 儲蓄率", calc.pct(s["savings_rate"]),
                   help=_formula_help(result.formulas, "儲蓄率"))
    months = s["emergency_months"]
    cols[2].metric(f"{LIGHT_ICON[lights['emergency_months']]} 預備金", "—" if months is None else f"{months:.1f} 個月",
                   help=_formula_help(result.formulas, "預備金月數"))
    cols[3].metric(f"{LIGHT_ICON[lights['debt_service']]} 還款負擔", calc.pct(s["debt_service_ratio"]),
                   help=_formula_help(result.formulas, "每月還款負擔"))
    cols[4].metric(f"{LIGHT_ICON[lights['high_interest_debt']]} 高利負債月息",
                   money(s["high_interest_monthly_interest"]), help=_formula_help(result.formulas, "高利負債月息"))
    chart = pd.DataFrame({"金額": [s["income_total"], s["living_expenses"], s["min_payments"], max(s["surplus"], 0)]},
                         index=["收入", "生活支出", "最低還款", "結餘"])
    st.bar_chart(chart, horizontal=True, height=200)
    with st.expander("ⓘ 全部的計算式"):
        for f in result.formulas:
            st.markdown(f"- **{f.name}** = {f.formula} = {f.substituted}")
        st.caption(f"規則版本 {result.rule_version}")


def step3(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 3：財務健檢（先作答，再揭曉）。"""
    st.header("③ 財務健檢")
    if state.problem_answer is None:
        st.markdown("看儀表板之前，先用你自己的判斷回答：")
        answer = st.text_area("你覺得目前最大的財務問題是什麼？", key="plan_s3_answer", max_chars=500)
        if st.button("送出，看健檢結果", key="plan_s3_go", type="primary"):
            try:
                _, comment = flow.submit_problem(pid, answer)
            except flow.StepError as exc:
                st.error(str(exc))
            else:
                st.session_state["plan_s3_comment"] = comment
                ask_coach("step_feedback", f"我覺得最大的問題是：{answer.strip()}")
                st.rerun()
        return
    st.markdown(f"你的回答：「{state.problem_answer}」")
    comment = st.session_state.get("plan_s3_comment") or flow.grade_problem(state.problem_answer, profile)[1]
    (st.success if state.problem_grade == "correct" else st.info)(comment)
    _dashboard(profile)
    if st.button("下一步：排出優先順序", key="plan_s3_next", type="primary"):
        _reset_nav()
        flow.go_to(pid, 4)
        st.rerun()


def step4(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 4：自己排出五個項目的處理順序。"""
    st.header("④ 優先順序")
    st.markdown("依照你的狀況，這五件事你會怎麼排？（1 最先處理）")
    items = list(PRIORITY_LABELS)
    last = state.ranking_attempts[-1]["ranking"] if state.ranking_attempts else items
    ranks = {}
    cols = st.columns(5)
    for col, item in zip(cols, items):
        with col:
            ranks[item] = st.selectbox(PRIORITY_LABELS[item], [1, 2, 3, 4, 5], index=last.index(item),
                                       key=f"plan_s4_{item}")
    if st.button("送出排序", key="plan_s4_go", type="primary"):
        ordered = sorted(items, key=lambda k: ranks[k])
        if len(set(ranks.values())) != 5:
            st.error("每個名次只能用一次")
        else:
            try:
                _, result = flow.submit_ranking(pid, ordered)
            except flow.StepError as exc:
                st.error(str(exc))
            else:
                st.session_state["plan_s4_result"] = result
                ask_coach("step_feedback", "我的排序：" + " → ".join(PRIORITY_LABELS[k] for k in ordered))
                st.rerun()
    result = st.session_state.get("plan_s4_result")
    if result:
        st.markdown(f"順序一致度：{result['pair_score'] * 100:.0f}%")
        for fb in result["feedback"]:
            icon = "✅" if fb["ok"] else "❌"
            st.markdown(f"{icon} **{fb['label']}**（建議第 {fb['expected_rank']} 位）：{fb['reason']}")
    if 4 in state.completed:
        if not (result or {}).get("all_correct", False) and state.ranking_attempts:
            st.info("建議順序：" + " → ".join(service.priorities(profile).data["recommended_labels"]))
        if st.button("下一步：方案試算", key="plan_s4_next", type="primary"):
            _reset_nav()
            flow.go_to(pid, 5)
            st.rerun()
    elif state.ranking_attempts:
        st.warning("看完上面的回饋，調整後再送出一次。")


def step5(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 5：用滑桿分配每月結餘，比較兩個方案並選定一個。"""
    st.header("⑤ 方案試算")
    surplus = service.summary(profile).data["surplus"]
    if surplus <= 0:
        st.error(f"每月結餘是 {money(surplus)}，要先回到第 2 步調整收支。")
        return
    st.markdown(f"每月結餘 **{money(surplus)}**，放開滑桿後會重新試算 12 個月。投資以投入本金計算，不假設報酬。")
    default = flow.default_allocation(profile)
    values = {}
    cols = st.columns(5)
    for col, key in zip(cols, ALLOCATION_LABELS):
        with col:
            values[key] = st.slider(ALLOCATION_LABELS[key], 0, surplus, int(getattr(default, key)), step=500,
                                    key=f"plan_s5_{key}")
    allocation = Allocation(**values)
    total = allocation.total()
    if total > surplus:
        st.error(f"分配合計 {money(total)} 超過每月結餘 {money(surplus)}")
    else:
        st.caption(f"已分配 {money(total)}，剩下 {money(surplus - total)} 會留在活存。")
        preview = calc.simulate(profile, allocation, 12, service.rules()).data
        c1, c2, c3 = st.columns(3)
        c1.metric("12 個月後淨資產", money(preview["net_worth_end"]))
        c2.metric("累計利息", money(preview["interest_paid_total"]))
        hi = preview["high_interest_free_month"]
        c3.metric("高利負債還清", "—" if hi is None else f"第 {hi} 個月")
    b1, b2 = st.columns(2)
    for col, label in ((b1, "A"), (b2, "B")):
        if col.button(f"存成方案 {label}", key=f"plan_s5_save_{label}", disabled=total > surplus):
            try:
                flow.save_scenario(pid, label, allocation)
            except flow.StepError as exc:
                st.error(str(exc))
            else:
                st.rerun()
    scenarios = flow.db.list_plan_scenarios(pid)
    if scenarios:
        chart = pd.DataFrame({f"方案 {s['label']}": [r["net_worth"] for r in s["result"]["rows"]] for s in scenarios},
                             index=range(1, 13))
        st.line_chart(chart, x_label="月份", y_label="淨資產")
        cols = st.columns(len(scenarios))
        for col, sc in zip(cols, scenarios):
            r = sc["result"]
            with col:
                st.markdown(f"**方案 {sc['label']}**" + ("（已選定）" if sc["chosen"] else ""))
                st.markdown("  \n".join(f"{ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in sc["allocation"].items() if v))
                st.markdown(f"累計利息 {money(r['interest_paid_total'])}；期末淨資產 {money(r['net_worth_end'])}")
                if st.button(f"選定方案 {sc['label']}", key=f"plan_s5_choose_{sc['label']}"):
                    _, review = flow.choose_scenario(pid, sc["id"])
                    st.session_state["plan_s5_review"] = review
                    st.rerun()
    review = st.session_state.get("plan_s5_review") or state.scenario_review
    if review:
        if review["ok"]:
            st.success("這個方案符合你排出的優先順序。")
        for issue in review["issues"]:
            st.warning(issue)
    if 5 in state.completed and st.button("下一步：寫規劃書", key="plan_s5_next", type="primary"):
        _reset_nav()
        flow.go_to(pid, 6)
        st.rerun()


def step6(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 6：規劃書與理由。"""
    st.header("⑥ 我的規劃書")
    try:
        doc = flow.plan_document(pid)
    except flow.StepError as exc:
        st.error(str(exc))
        return
    st.markdown(flow.plan_markdown(doc))
    reason = st.text_area("用自己的話寫下：為什麼這樣安排？（至少 20 字）", value=state.reason or "",
                          key="plan_s6_reason", max_chars=1000)
    if st.button("送出理由", key="plan_s6_go", type="primary"):
        try:
            if len(reason.strip()) < flow.MIN_REASON_CHARS:
                raise flow.StepError(f"理由至少要 {flow.MIN_REASON_CHARS} 個字")
            grade = grade_reason(pid, reason)
            flow.submit_reason(pid, reason, grade)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            ask_coach("step_feedback", f"我的理由：{reason.strip()}")
            st.rerun()
    if state.reason_grade:
        g = state.reason_grade
        st.markdown(f"**回饋**（順序 {g['priority']}/2、數字 {g['numbers']}/2、取捨 {g['tradeoff']}/2）：{g['feedback']}")
    st.download_button("下載規劃書（Markdown）", flow.plan_markdown(doc, state.reason), file_name="my_plan.md",
                       mime="text/markdown", key="plan_s6_download")
    if 6 in state.completed and st.button("開始每月追蹤", key="plan_s6_next", type="primary"):
        _reset_nav()
        flow.go_to(pid, 7)
        st.rerun()


def grade_reason(pid: str, reason: str) -> dict | None:
    """規劃書理由的評分：交給 AI 評分員；沒有接上 AI 時回傳 None（改用規則評分）。"""
    try:
        from shared import entry
    except ImportError:
        return None
    grade_fn = getattr(entry, "plan_grade_reason", None)
    if grade_fn is None:
        return None
    with st.spinner("評分中…"):
        return grade_fn(pid, reason)


def step7(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 7：每月追蹤。"""
    st.header("⑦ 每月追蹤")
    unlock = flow.unlock_status(profile)
    met = sum(c["met"] for c in unlock["conditions"])
    st.progress(met / len(unlock["conditions"]), text="🔓 投資練習已解鎖" if unlock["unlocked"]
                else "解鎖投資練習：" + "、".join(f"{'✓' if c['met'] else '○'} {c['name']}" for c in unlock["conditions"]))
    months = flow.db.list_plan_months(pid)
    if months:
        chart = pd.DataFrame({"淨資產": [m["balances"]["net_worth"] for m in months],
                              "現金": [m["balances"]["cash"] for m in months],
                              "負債": [m["balances"]["debt_total"] for m in months]},
                             index=[m["month"] for m in months])
        st.line_chart(chart, x_label="月份")
    if state.finished:
        st.success("12 個月的練習結束了！")
        last = months[-1]["balances"]
        st.markdown(f"淨資產 {money(last['net_worth'])}、累計利息 {money(last['cum_interest'])}、"
                    f"預備金 {last.get('emergency_months') or 0:.1f} 個月")
        return
    preview = flow.preview_month(pid)
    month = preview["month"]
    st.subheader(f"第 {month} 個月")
    if preview["event"]:
        st.warning(f"📮 本月事件：{preview['event']['text']}")
    allocation = Allocation(**preview["allocation"])
    with st.expander("這個月要調整分配嗎？"):
        values = {}
        cols = st.columns(5)
        for col, key in zip(cols, ALLOCATION_LABELS):
            with col:
                values[key] = st.number_input(ALLOCATION_LABELS[key], 0, max(preview["surplus"], 0),
                                              int(getattr(allocation, key)), step=500, key=f"plan_s7_{key}_{month}")
        adjusted = Allocation(**values)
    actual_living = None
    if profile.mode == "self":
        actual_living = int(st.number_input("這個月實際的生活支出", min_value=0, step=500,
                                            value=service.summary(profile).data["living_expenses"],
                                            key=f"plan_s7_living_{month}"))
    idem = st.session_state.setdefault(f"plan_idem_{month}", uuid.uuid4().hex)
    if st.button("前進一個月", key=f"plan_s7_go_{month}", type="primary"):
        try:
            flow.advance_month(pid, month, idem, adjusted if adjusted != allocation else None, actual_living)
        except (flow.StepError, VersionConflict) as exc:
            st.error(str(exc))
        else:
            st.rerun()
    review = flow.month_review(pid)
    if review:
        st.markdown(f"**第 {review['month']} 個月：計畫與實際**")
        rows = [{"項目": {"income": "收入", "living": "生活支出", **ALLOCATION_LABELS}.get(k, k),
                 "計畫": v["planned"], "實際": v["actual"], "差異": v["diff"]}
                for k, v in review["variance"]["items"].items() if v["planned"] or v["actual"]]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


# ---------------------------------------------------------------- 其他頁面


def learning_page(state: flow.StepState) -> None:
    """學習角落：目前步驟的推薦教材。"""
    st.header("學習角落")
    for doc in learning.docs_for_step(state.step):
        with st.expander(doc.title):
            st.markdown(doc.body.replace("$", "\\$"))


def privacy_page(pid: str) -> None:
    """資料與隱私：同意項目、匯出、刪除與 AI 讀取紀錄。"""
    st.header("資料與隱私")
    st.warning("你的規劃以網址中的代碼辨認，請不要把這個頁面的網址分享給別人。")
    consents = service.consents(pid)
    allow = st.toggle("允許 AI 教練讀取我的原始金額（關閉時只給它算好的比率與指標）", value=consents[service.CONSENT_RAW],
                      key="plan_consent_raw")
    if allow != consents[service.CONSENT_RAW]:
        service.set_consent(pid, service.CONSENT_RAW, allow)
        st.rerun()
    st.download_button("匯出我的規劃檔（JSON，未加密，請妥善保管）",
                       json.dumps(service.export_data(pid), ensure_ascii=False, indent=2), file_name="finlit_plan.json",
                       mime="application/json", key="plan_export")
    st.subheader("AI 讀過哪些資料")
    access = flow.db.list_plan_access(pid)
    if access:
        st.dataframe(pd.DataFrame([{"時間": a["created_at"], "工具": a["tool"], "等級": a["level"],
                                    "欄位": "、".join(a["fields"]), "用途": a["purpose"] or ""} for a in access]),
                     hide_index=True, use_container_width=True)
    else:
        st.caption("目前沒有紀錄。")
    st.subheader("刪除")
    confirm = st.checkbox("我確定要刪除全部資料（無法復原）", key="plan_delete_confirm")
    if st.button("刪除全部資料", key="plan_delete", disabled=not confirm):
        service.delete_all(pid)
        _set_pid(None)
        st.rerun()


# ---------------------------------------------------------------- 主畫面


COACH_DISCLOSURE = "教育用途，非投資建議。"
QUOTA_PREFIX = "QuotaExceededError"


def ask_coach(trigger: str, message: str) -> None:
    """請教練在下一次重新執行時回覆（步驟送出作答後呼叫）。"""
    st.session_state["plan_coach_trigger"] = {"trigger": trigger, "message": message}


def _history(messages: list[dict]) -> list[Turn]:
    """教練對話轉成歷史（只保留回答成功的一問一答）。"""
    turns: list[Turn] = []
    for question, answer in zip(messages[::2], messages[1::2]):
        if answer.get("ok", True):
            turns.append(Turn(role="user", content=question["content"]))
            turns.append(Turn(role="assistant", content=answer["content"]))
    return turns


def _coach_message(reply) -> dict:
    """把教練回覆轉成畫面暫存的訊息。"""
    return {"role": "assistant", "content": reply.text, "ok": reply.error is None or reply.fallback,
            "checked": reply.checked, "numbers": reply.numbers, "fallback": reply.fallback,
            "formulas": [f.model_dump() for f in reply.formulas],
            "citations": [f"[{c.no}] {c.title}" for c in reply.citations]}


def _render_message(msg: dict) -> None:
    """畫出一則對話；教練的回答附上「數字已查核」與固定揭露。"""
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"].replace("$", "\\$"))
        if msg["role"] != "assistant":
            return
        if msg.get("numbers"):
            label = f"✓ 數字已查核 {msg['checked']}/{msg['numbers']}"
            with st.expander(label if msg["checked"] == msg["numbers"] else f"⚠️ {label}"):
                for f in msg.get("formulas") or []:
                    line = f"- **{f['name']}** = {f['formula']}"
                    if f.get("substituted"):
                        line += f" = {f['substituted']}"
                    st.markdown(line)
                if not msg.get("formulas"):
                    st.caption("數字來自你提供的資料或本輪的計算工具。")
        for cite in msg.get("citations") or []:
            st.caption(f"📖 {cite}")
        st.caption(COACH_DISCLOSURE)


def _pending_cards(pid: str) -> None:
    """AI 提出、等待使用者確認的資料變更。"""
    for change in service.pending_changes(pid):
        with st.container(border=True):
            st.markdown(f"**教練建議修改** `{change['field']}` → **{change['value']:,}**")
            st.caption(f"理由：{change['reason']}")
            c1, c2 = st.columns(2)
            if c1.button("確認", key=f"plan_change_ok_{change['id']}", type="primary"):
                try:
                    service.decide_change(pid, change["id"], True)
                except (KeyError, ValueError, VersionConflict) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()
            if c2.button("不要", key=f"plan_change_no_{change['id']}"):
                service.decide_change(pid, change["id"], False)
                st.rerun()


def _stream_reply(pid: str, session_id: str, step: int, trigger: str, message: str, history: list[Turn]):
    """以逐句查核串流顯示教練回答（第 8.3 節）；回傳最後的 PlanReply。"""
    from shared import entry

    final: dict = {}

    def sentences():
        """把串流事件轉成畫面上的文字：通過查核的句子，以及「正在修正數字…」。"""
        for event in entry.plan_reply_stream(pid, session_id, step, trigger, message, history):
            if event.type == "sentence":
                yield event.text.replace("$", "\\$")
            elif event.type == "status":
                yield f"\n\n_（{event.text}）_\n\n"
            elif event.type == "done":
                final["reply"] = event.reply

    with st.chat_message("assistant"):
        st.write_stream(sentences())
    return final.get("reply")


def _call_coach(pid: str, step: int, trigger: str, message: str, messages: list[dict]) -> None:
    """呼叫教練並把問答加入對話；串流結束後重新整理畫面，以查核後的全文與「數字已查核」取代串流內容。"""
    from shared import entry

    label = message if trigger == "chat" else {"step_opening": "（請教練說明這一步）",
                                               "step_feedback": f"（送出作答）{message}"}.get(trigger, message)
    session_id = st.session_state.setdefault("plan_session_id", uuid.uuid4().hex)
    reply = entry.plan_cached_opening(pid, step) if trigger == "step_opening" else None
    if reply is None:
        with st.chat_message("user"):
            st.markdown(label)
        reply = _stream_reply(pid, session_id, step, trigger, message, _history(messages))
    if reply is None or reply.superseded:
        return
    messages.append({"role": "user", "content": label})
    if reply.error and reply.error.startswith(QUOTA_PREFIX):
        messages.append({"role": "assistant", "content": "今日免費額度已用完，請於台灣時間早上 8 點後再試。", "ok": False})
        return
    messages.append(_coach_message(reply))
    st.rerun()


def _prefetch(pid: str, step: int) -> None:
    """config 的 plan.prefetch_opening 為 true 時，第一次看到某一步就在背景預先產生開場評語。"""
    try:
        from shared.config import load_config

        enabled = load_config().plan.prefetch_opening
    except Exception:  # noqa: BLE001
        enabled = False
    key = f"plan_prefetched_{step}"
    if enabled and not st.session_state.get(key):
        from shared import entry

        st.session_state[key] = True
        entry.plan_prefetch_opening(pid, step)


def coach_panel(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """AI 教練面板：待確認的變更、對話與輸入框。"""
    st.subheader("🤖 AI 教練")
    messages: list[dict] = st.session_state.setdefault(f"plan_chat_{pid}", [])
    _prefetch(pid, state.step)
    _pending_cards(pid)
    pending = st.session_state.pop("plan_coach_trigger", None)
    question = st.chat_input("問教練…", key="plan_chat_input")
    if st.button("請教練說明這一步", key="plan_coach_opening"):
        _call_coach(pid, state.step, "step_opening", "", messages)
    if pending:
        _call_coach(pid, state.step, pending["trigger"], pending["message"], messages)
    if question:
        _call_coach(pid, state.step, "chat", question, messages)
    for msg in messages[-20:]:
        _render_message(msg)
    if any(m.get("role") == "assistant" for m in messages):
        _pending_cards_hint(pid)


def _pending_cards_hint(pid: str) -> None:
    """本輪有新的待確認變更時，提醒使用者在上方確認。"""
    if service.pending_changes(pid):
        st.info("教練提出了資料變更，請在上方確認或拒絕。")


_purged = False


def purge_once() -> None:
    """每個行程啟動後清理一次超過保存期限的對話與存取紀錄（config 的 plan.retention_days）。"""
    global _purged
    if _purged:
        return
    _purged = True
    try:
        from shared.config import load_config

        flow.db.purge_plan_logs(load_config().plan.retention_days)
    except Exception:  # noqa: BLE001 — 清理失敗不影響使用
        pass


def render() -> None:
    """理財規劃練習室的進入點（app.py 呼叫）。"""
    purge_once()
    pid = _pid()
    if pid is None:
        start_page()
        return
    profile = service.require_profile(pid)
    _, state = flow.load_state(pid)
    page = sidebar(profile, state)
    _show_flash()
    main, side = st.columns([3, 2], gap="large")
    with main:
        if page == "學習角落":
            learning_page(state)
        elif page == "資料與隱私":
            privacy_page(pid)
        else:
            step = int(page.split(".")[0])
            {1: lambda: step1(pid, state), 2: lambda: step2(pid, profile, state),
             3: lambda: step3(pid, profile, state), 4: lambda: step4(pid, profile, state),
             5: lambda: step5(pid, profile, state), 6: lambda: step6(pid, profile, state),
             7: lambda: step7(pid, profile, state)}[step]()
    with side:
        coach_panel(pid, profile, state)
