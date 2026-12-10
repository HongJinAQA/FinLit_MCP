"""理財規劃練習室的畫面（docs/spec/architecture_flow.md 第 15 節；原 architecture_plan.md 第 9 節）；只負責畫面。

- 步驟、評分與月份推進：shared/plan/flow.py；數字：shared/plan/service.py 與 calc.py（與 MCP 工具同一套計算）。
- AI 教練：shared/entry.plan_reply_stream() / plan_reply()（右側面板）。
- 匿名 profile_id 放在網址的 ?pid=（決策 D-03）。
"""

import hashlib
import json
import uuid

import pandas as pd
import streamlit as st

from shared.db import VersionConflict
from shared.numbers import group_digits
from shared.plan import calc, flow, intake, learning, service
from shared.plan.models import (
    ALLOCATION_LABELS,
    PRIORITY_LABELS,
    WITHDRAW_USE_LABELS,
    Allocation,
    AssetItem,
    DebtItem,
    ExpenseItem,
    GoalItem,
    IncomeItem,
    Insurance,
    PlanProfile,
)
from shared.plan.personas import list_personas
from shared.schemas import Turn
from ui.widgets import money_input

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
            return f"{f.formula}\n\n= {f.substituted}\n\n= {calc.formula_result(f)}"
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
    """側欄：角色卡、步驟進度與頁面選擇；回傳選擇的頁面名稱。"""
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
        if st.button("換一個角色或重新開始", key="plan_restart"):
            _set_pid(None)
            st.rerun()
    return page


def _go_next(pid: str, step: int) -> None:
    """前往下一步並重新整理畫面。"""
    _reset_nav()
    flow.go_to(pid, step)
    st.rerun()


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


RANK_BLANK = "請選擇"


def _ranking_inputs(current: list[str], key: str) -> list[str] | None:
    """五個排序下拉選單（第 1 位到第 5 位，預設空白）；完整且不重複時回傳排序，否則回傳 None。"""
    labels = list(PRIORITY_LABELS.values())
    keys = list(PRIORITY_LABELS)
    cols = st.columns(5)
    picked = []
    for i, col in enumerate(cols):
        default = PRIORITY_LABELS[current[i]] if len(current) == 5 else RANK_BLANK
        with col:
            choice = st.selectbox(f"第 {i + 1} 位", [RANK_BLANK] + labels, index=([RANK_BLANK] + labels).index(default),
                                  key=f"{key}_{i}")
        picked.append(choice)
    if RANK_BLANK in picked or len(set(picked)) != 5:
        return None
    return [keys[labels.index(label)] for label in picked]


def confirmation_form(pid: str, profile: PlanProfile, draft_note: str | None = None, suffix: str = "") -> None:
    """資料確認表：量化資料、目標、優先順序與擔心的事；按「確認寫入」才存檔。

    profile 是套上草稿後的檔案；suffix 隨草稿改變，讓表格重新載入資料蒐集員整理的新內容。
    """
    cc = st.column_config
    if draft_note:
        st.info(draft_note)
    with st.form("plan_s2_form"):
        st.markdown("**每月收入**")
        incomes = _editor([i.model_dump() for i in profile.incomes],
                          {"name": cc.TextColumn("項目", required=True), "monthly": cc.NumberColumn("每月金額", min_value=0, step=1000, format="localized")},
                          f"plan_s2_income{suffix}")
        st.markdown("**每月生活支出**（不含負債的每月還款）")
        expenses = _editor([e.model_dump() for e in profile.expenses],
                           {"name": cc.TextColumn("項目", required=True), "monthly": cc.NumberColumn("每月金額", min_value=0, step=500, format="localized"),
                            "essential": cc.CheckboxColumn("必要支出", default=True)}, f"plan_s2_expense{suffix}")
        st.markdown("**資產**")
        assets = _editor([a.model_dump() for a in profile.assets],
                         {"name": cc.TextColumn("項目", required=True), "value": cc.NumberColumn("金額", min_value=0, step=1000, format="localized"),
                          "liquid": cc.CheckboxColumn("隨時可動用", default=True)}, f"plan_s2_asset{suffix}")
        st.markdown("**負債**")
        debts = _editor([{**d.model_dump(), "annual_rate": round(d.annual_rate * 100, 4)} for d in profile.debts],
                        {"name": cc.TextColumn("項目", required=True), "balance": cc.NumberColumn("餘額", min_value=0, step=1000, format="localized"),
                         "annual_rate": cc.NumberColumn("年利率（%）", min_value=0.0, max_value=100.0, step=0.1),
                         "min_payment": cc.NumberColumn("每月還款", min_value=0, step=500, format="localized"),
                         "kind": cc.SelectboxColumn("種類", options=DEBT_KINDS, default="other")}, f"plan_s2_debt{suffix}")
        no_debt = st.checkbox("我沒有任何負債", value=profile.no_debt_confirmed, key=f"plan_s2_nodebt{suffix}")
        st.markdown("**基本保障**")
        cols = st.columns(3)
        choice = {"有": True, "沒有": False}
        answers = {}
        for col, (key, label) in zip(cols, (("medical", "醫療險"), ("accident", "意外險"), ("life", "壽險"))):
            current = getattr(profile.insurance, key)
            options = ["請選擇", "有", "沒有"]
            index = 0 if current is None else (1 if current else 2)
            with col:
                picked = st.selectbox(label, options, index=index, key=f"plan_s2_ins_{key}{suffix}")
            answers[key] = choice.get(picked)
        dependents = st.number_input("需要扶養的人數", min_value=0, max_value=20, value=profile.dependents,
                                     key=f"plan_s2_dependents{suffix}")
        st.markdown("**你的目標**（最多 3 個：想存多少錢、希望幾個月內達成）")
        goals = _editor([g.model_dump() for g in profile.goals],
                        {"name": cc.TextColumn("目標", required=True), "amount": cc.NumberColumn("金額", min_value=1, step=1000, format="localized"),
                         "months": cc.NumberColumn("幾個月內", min_value=1, max_value=120, step=1)}, f"plan_s2_goals{suffix}")
        st.markdown("**這五件事，你會怎麼排？**（1 最先處理；沒有標準答案，依你自己的想法）")
        ranking = _ranking_inputs(profile.priority_ranking, f"plan_s2_rank{suffix}")
        worries = st.text_area("你最擔心的事是什麼？", value=profile.worries, max_chars=300, key=f"plan_s2_worries{suffix}")
        saved = st.form_submit_button("確認寫入")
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
                "goals": [GoalItem(name=r["name"], amount=int(r.get("amount") or 0), months=int(r.get("months") or 0))
                          for r in goals][:3],
                "priority_ranking": ranking or [], "worries": worries.strip(),
            })
            PlanProfile.model_validate(updated.model_dump())
            service.save_profile(updated)
            flow.save_intake_draft(pid, {})
        except VersionConflict:
            st.error("資料已在別的分頁更新，請重新整理後再修改。")
            return
        except (ValueError, TypeError) as exc:
            st.error(f"有欄位不合法：{exc}")
            return
        _flash("success", "已寫入" if ranking else "已寫入；五件事的排序還沒排完整")
        st.rerun()


def step2(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 2：蒐集資料（左側資料確認表；右側資料蒐集員的對話，整理的內容先放在草稿）。"""
    st.header("② 蒐集資料")
    st.caption("金額都以「每月」計算；利率請填年利率（例如 15% 填 15）。")
    draft = state.intake_draft
    note = None
    suffix = ""
    if draft:
        note = ("資料蒐集員整理了這些資料（AI 整理，尚未確認）：" + "、".join(intake.draft_sections(draft))
                + "。請檢查後按「確認寫入」。")
        suffix = "_" + hashlib.sha1(json.dumps(draft, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    confirmation_form(pid, intake.effective(profile, draft), note, suffix)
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
    """初步分析報告的燈號儀表板：七項指標（目標所需沒有燈號）；每個數字的 help 是公式。"""
    result = service.summary(profile)
    metrics = calc.report_metrics(profile, service.rules())
    for row in (metrics[:4], metrics[4:]):
        cols = st.columns(4)
        for col, m in zip(cols, row):
            icon = f"{LIGHT_ICON[m['light']]} " if m["light"] else ""
            col.metric(f"{icon}{m['label']}", m["display"], help=(
                (_formula_help(result.formulas, m["formula"]) or "") + f"\n\n參考：{m['reference']}"))
    s = result.data
    chart = pd.DataFrame({"金額": [s["income_total"], s["living_expenses"], s["min_payments"], max(s["surplus"], 0)]},
                         index=["收入", "生活支出", "最低還款", "結餘"])
    st.bar_chart(chart, horizontal=True, height=200)
    with st.expander("ⓘ 全部的計算式"):
        for f in result.formulas:
            st.markdown(f"- **{f.name}** = {f.formula} = {f.substituted} = **{calc.formula_result(f)}**")
        st.caption(f"規則版本 {result.rule_version}")


def load_report(pid: str, rerun: bool = False) -> dict:
    """取得報告：已有未過期的報告直接用；否則交給 entry.plan_report（AI 產生、程式檢查），拿不到時用範本報告。"""
    from shared import entry

    existing = flow.current_report(pid)
    if existing is not None and not rerun:
        return existing
    with st.spinner("正在產生初步分析報告…"):
        return entry.plan_report(pid, rerun) or flow.ensure_report(pid)


def step3(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 3：初步分析報告（只描述現況）與確認區。"""
    st.header("③ 初步分析報告")
    _dashboard(profile)
    rep = load_report(pid)
    if rep.get("source") == "template":
        st.caption("（AI 暫時無法使用，以下為系統依數字產生的報告）")
    st.markdown(group_digits(rep["overview"]))
    labels = {m["key"]: m["label"] for m in calc.report_metrics(profile, service.rules())}
    st.markdown(group_digits("\n".join(f"- **{labels.get(i['key'], i['key'])}**：{i['text']}" for i in rep["items"]))
                .replace("$", "\\$"))
    st.markdown(group_digits(rep["ranking_note"]).replace("$", "\\$"))
    if st.button("重新產生報告", key="plan_s3_rerun"):
        load_report(pid, rerun=True)
        st.rerun()
    st.divider()
    st.markdown(f"**{rep['closing']}**")
    accepted = st.checkbox("資料與重點正確", value=state.report_confirmed, key="plan_s3_ok")
    st.caption("需要的話，可以在這裡調整你的排序：")
    ranking = _ranking_inputs(profile.priority_ranking, "plan_s3_rank")
    c1, c2 = st.columns(2)
    if c1.button("確認報告，下一步", key="plan_s3_go", type="primary"):
        try:
            if ranking is None:
                raise flow.StepError("五件事都要排進去，而且不能重複")
            flow.confirm_report(pid, accepted, ranking)
        except (flow.StepError, VersionConflict, ValueError) as exc:
            st.error(str(exc))
        else:
            _go_next(pid, 4)
    if c2.button("回到第 2 步修改", key="plan_s3_back"):
        _go_next(pid, 2)


def _month(value: int | None, empty: str = "期間內未達成") -> str:
    """月份的顯示：0 為「已達到」，None 為 empty。"""
    if value is None:
        return empty
    return "已達到" if value == 0 else f"第 {value} 個月"


def _assumptions(profile: PlanProfile, target: float) -> None:
    """方案試算的假設（設計原則 3）：規則版本、門檻、利率、策略與衝擊；示意的項目加註。"""
    r = service.rules()
    mark = lambda key: "（示意）" if key in r.illustrative else ""  # noqa: E731
    rows = [
        ("規則版本", r.version),
        ("高利負債門檻", f"年利率 {r.high_interest_rate * 100:g}% 以上"),
        ("預備金參考範圍", f"一般常見 {r.emergency_months_min:g} 到 {r.emergency_months_target:g} 個月（只是參考）；"
                       f"你的目標 {target:g} 個月"),
        ("負債的年利率", "、".join(f"{d.name} {d.annual_rate * 100:g}%" for d in profile.debts) or "（沒有負債）"),
        ("還款策略", "額外還款先還年利率最高的負債"),
        ("投資", "以投入本金計算，不假設任何報酬"),
        ("衝擊測試" + mark("shock_outflow_months"),
         f"第 {r.shock_month} 個月發生 {r.shock_outflow_months:g} 個月必要支出的突發支出"),
        ("起點的比例" + mark("default_weights"), "、".join(f"{w * 100:g}%" for w in r.default_weights)),
        ("方案差異門檻", f"至少一個用途相差每月結餘的 {r.scenario_diff_min * 100:g}%"),
        ("試算月數", f"{flow._horizon()} 個月"),
    ]
    with st.expander("試算的假設"):
        st.dataframe(pd.DataFrame(rows, columns=["項目", "內容"]), hide_index=True, use_container_width=True)


def _months_value(value: float | None) -> str:
    """覆蓋月數的顯示：小數一位；沒有必要支出時為「—」。"""
    return "—" if value is None else f"{value:.1f} 個月"


def _low_text(m: dict) -> str:
    """覆蓋月數最低點與發生的月份（第 0 個月顯示「動用當下」）。"""
    if m.get("coverage_low") is None:
        return "—"
    month = m.get("coverage_low_month")
    withdrew = bool((m.get("withdrawal") or {}).get("amount"))
    when = ("動用當下" if withdrew else "現在") if month == 0 else f"第 {month} 個月"
    return f"{m['coverage_low']:.1f} 個月（{when}）"


def _compare_table(items: list[dict]) -> pd.DataFrame:
    """方案比較表：每個方案一欄，列出同一組指標（全部由程式計算，不排名）。

    「現有存款的動用」已從第 4 步移除（決策 D-85），只有舊資料的方案有動用時才列出動用的列。
    """
    rows: dict[str, list[str]] = {}

    def put(label: str, values: list[str]) -> None:
        rows[label] = values

    for key, label in ALLOCATION_LABELS.items():
        put(f"每月{label}", [f"{getattr(s['allocation'], key):,} 元" for s in items])
    metrics = [s["metrics"] or {} for s in items]
    if any(s["withdrawal"].amount for s in items):
        put("動用存款", [f"{s['withdrawal'].amount:,} 元 → {WITHDRAW_USE_LABELS[s['withdrawal'].use]}"
                         if s["withdrawal"].amount else "沒有動用" for s in items])
        put("動用後覆蓋月數", [_months_value(m.get("coverage_after")) for m in metrics])
        put("回補到動用前", [
            "—（沒有動用）" if m.get("recovered") is None else _month(m.get("recovery_month"), "期間內未回補")
            for m in metrics])
    else:
        put("預備金覆蓋月數", [_months_value(m.get("coverage_after")) for m in metrics])
    put("覆蓋月數最低點", [_low_text(m) for m in metrics])
    target = metrics[0].get("target_months") if metrics and metrics[0] else None
    put(f"達到你的目標（{target:g} 個月）" if target is not None else "達到你的目標",
        [_month(m.get("target_month")) for m in metrics])
    goal_names = [g["name"] for g in (metrics[0].get("goals") or [])] if metrics else []
    for i, name in enumerate(goal_names):
        put(f"目標「{name}」達成", [
            f"{_month(m['goals'][i]['reach_month'])}（期限第 {m['goals'][i]['deadline']} 個月）" if m.get("goals") else "—"
            for m in metrics])
    put("前 12 個月利息", [f"{m.get('interest_12', 0):,} 元" for m in metrics])
    put("高利負債還清", [_month(m.get("high_interest_free_month"), "期間內未還清") for m in metrics])
    put("衝擊後預備金", [
        "—" if (m.get("shock") or {}).get("emergency_months_after") is None
        else f"{m['shock']['emergency_months_after']:.1f} 個月" for m in metrics])
    put("衝擊的現金缺口", [f"{(m.get('shock') or {}).get('cash_shortfall', 0):,} 元" for m in metrics])
    for i, name in enumerate(goal_names):
        put(f"衝擊後「{name}」延後", [
            "—" if m["shock"]["goals"][i]["delay_months"] is None else f"{m['shock']['goals'][i]['delay_months']} 個月"
            for m in metrics])
    return pd.DataFrame(rows, index=[s["name"] for s in items]).T


TARGET_NOTE = "一般常見 3 到 6 個月，只是參考；合理的月數會因收入穩定度、家人支援與保險而不同。"


def _target_input(pid: str, state: flow.StepState, summary: dict, locked: bool) -> float:
    """「你的預備金目標」（第 18.7 節）：0–24 個月、間距 0.5，預設為參考下界；改了就存進步驟狀態。"""
    target = flow.target_months(state)
    c1, c2 = st.columns([1, 2])
    value = c1.number_input("你的預備金目標（月）", 0.0, float(flow.TARGET_MAX), float(target), step=0.5,
                            key="plan_s4_target", disabled=locked)
    months = summary["emergency_months"]
    now = "—" if months is None else f"{months:.1f} 個月"
    c2.caption(f"預備金覆蓋月數 = 流動存款 ÷ 每月必要支出，目前 {now}。{TARGET_NOTE}")
    if not locked and float(value) != float(target):
        try:
            flow.set_emergency_target(pid, float(value))
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            st.rerun()
    return target


USER_NAME = "我的方案"
ALT_SOURCE = {"llm": "AI 依你的資產與負債提出", "rule": "AI 暫時無法使用，由系統依你的資料配出"}


def _user_editor(pid: str, profile: PlanProfile, state: flow.StepState, surplus: int, target: float,
                 locked: bool) -> None:
    """「你的方案」（方案槽 1）：五個用途的金額（千分位輸入），存檔後自動請 AI 提出第二個方案。"""
    existing = flow.user_scenario(pid)
    start = existing["allocation"] if existing else flow.default_allocation(profile)
    st.subheader("你的方案")
    if existing is None:
        st.caption("依你的排序試算（起點，不是推薦），你可以自由調整。存好之後，AI 會依你的資產與負債提出第二個方案給你比較。")
    rules = service.rules()
    name = st.text_input("方案名稱", value=existing["name"] if existing else USER_NAME, max_chars=flow.NAME_MAX,
                         key="plan_s4_name_1")
    values = {}
    cols = st.columns(5)
    for col, key in zip(cols, ALLOCATION_LABELS):
        with col:
            values[key] = money_input(ALLOCATION_LABELS[key], int(getattr(start, key)), f"plan_s4_1_{key}",
                                      max_value=surplus, disabled=locked)
    allocation = Allocation(**values)
    total = allocation.total()
    st.progress(min(1.0, total / surplus), text=f"已分配 {money(total)}／每月結餘 {money(surplus)}，"
                                                 f"{'還差 ' + money(surplus - total) if total <= surplus else '超過 ' + money(total - surplus)}")
    errors = calc.validate_allocation(profile, allocation, rules)
    for e in errors:
        st.warning(e)
    if not errors:
        preview = calc.scenario_metrics(profile, allocation, rules, flow._horizon(), None, target).data
        for hint in calc.emergency_hints(preview["coverage_after"], target, rules, flow.target_is_custom(state),
                                         False):
            st.info(hint)
    changed = existing is None or existing["allocation"] != allocation or existing["name"] != (name or USER_NAME)
    if st.button("存好我的方案" if existing is None else "更新我的方案", key="plan_s4_save", type="primary",
                 disabled=bool(errors) or locked or not changed):
        try:
            flow.save_scenario(pid, flow.USER_SLOT, allocation, name or USER_NAME)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            st.rerun()


def _alt_section(pid: str, locked: bool) -> None:
    """「AI 的方案」（方案槽 2）：你的方案存好或改過後自動產生；可以請 AI 重新提出。"""
    from shared import entry

    if flow.user_scenario(pid) is None:
        return
    if flow.alt_needed(pid):
        with st.spinner("AI 正在依你的資產與負債提出第二個方案…"):
            result = entry.plan_alt_scenario(pid)
        if result is None or result.get("error"):
            st.warning((result or {}).get("error") or "暫時無法產生第二個方案，請重新整理後再試。")
            return
        st.rerun()
    alt = flow.load_state(pid)[1].alt_scenario or {}
    scenario = next((s for s in flow.scenarios(pid) if s["slot"] == flow.ALT_SLOT), None)
    if scenario is None:
        return
    st.subheader(f"AI 的方案：{scenario['name']}")
    st.caption(ALT_SOURCE.get(alt.get("by", "rule"), ALT_SOURCE["rule"]) + "；只是另一種分法，不是推薦。")
    st.markdown("、".join(f"{ALLOCATION_LABELS[k]} {v:,} 元" for k, v in scenario["allocation"].model_dump().items()
                         if v))
    if alt.get("note"):
        st.info(group_digits(alt["note"]))
    left = flow.alt_reruns_left(pid)
    if st.button(f"請 AI 重新提出（還可以 {left} 次）", key="plan_s4_alt_rerun", disabled=locked or left <= 0):
        with st.spinner("AI 正在重新提出…"):
            result = entry.plan_alt_scenario(pid)
        if result and result.get("error"):
            st.warning(result["error"])
        else:
            st.rerun()


def step4(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 4：你設計一個方案、AI 提出第二個，用同一組指標比較，選定一個（第 16.3 節；不評好壞）。"""
    st.header("④ 方案試算與比較")
    locked = flow.life_locked(pid)
    if locked:
        st.info(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {flow.LIFE_STEP} 步重新開始模擬。")
    summary = service.summary(profile).data
    surplus = summary["surplus"]
    if surplus <= 0:
        st.error(f"每月結餘是 {money(surplus)}，要先回到第 2 步調整收支。")
        return
    st.markdown(f"每月結餘 **{money(surplus)}**（負債的最低還款 {money(summary['min_payments'])} 已先扣除，是必付項目）。"
                "請設計**一個**方案，把結餘剛好分完；AI 會依你的資產與負債提出第二個方案，兩個比較後選一個。")
    if profile.priority_ranking:
        st.caption("你的排序：" + " → ".join(PRIORITY_LABELS[k] for k in profile.priority_ranking))
    target = _target_input(pid, state, summary, locked)
    _assumptions(profile, target)
    _user_editor(pid, profile, state, surplus, target, locked)
    _alt_section(pid, locked)
    items = flow.scenarios(pid)
    if not items:
        return
    rules = service.rules()
    st.subheader("方案比較")
    st.caption("同一組指標，全部由系統計算；不排名、不標好壞，選哪一個由你決定。")
    st.dataframe(_compare_table(items), use_container_width=True)
    for s in items:
        for hint in s["hints"]:
            st.info(f"{s['name']}：{hint}")
    for w in flow.scenario_warnings(pid):
        st.warning(w)
    if len(items) < rules.scenario_min:
        st.info("等 AI 提出第二個方案後，就可以比較並選定。")
        return
    cols = st.columns(len(items))
    for col, s in zip(cols, items):
        with col:
            st.markdown(f"**{s['name']}**" + ("（已選定）" if s["chosen"] else ""))
            if st.button(f"選定{s['name']}", key=f"plan_s4_choose_{s['slot']}", disabled=locked or s["chosen"]):
                try:
                    flow.choose_scenario(pid, s["id"])
                except flow.StepError as exc:
                    st.error(str(exc))
                else:
                    ask_coach("step_feedback", f"我選定了{s['name']}")
                    st.rerun()
    if 4 in state.completed and st.button("下一步：寫規劃書", key="plan_s4_next", type="primary"):
        _go_next(pid, 5)


GOAL_OTHER = "其他（自己寫）"


def _goal_text(profile: PlanProfile, picked: str, other: str) -> str:
    """目標文字：選自己的目標時由程式組成「名稱：金額 元，n 個月內」（決策 D-89）；選「其他」時用說明。"""
    if picked == GOAL_OTHER:
        return other.strip()
    goal = next((g for g in profile.goals if g.name == picked), None)
    return picked if goal is None else f"{goal.name}：{goal.amount:,} 元，{goal.months} 個月內"


def load_tradeoff_draft(pid: str, rerun: bool = False) -> dict | None:
    """接受的取捨草稿：目前選定方案已有草稿時直接用；否則請 AI 草擬（AI 無法使用時由程式草擬）。"""
    from shared import entry

    existing = flow.current_tradeoff_draft(pid)
    if existing is not None and not rerun:
        return existing
    with st.spinner("AI 正在草擬這個方案的取捨…"):
        return entry.plan_tradeoff_draft(pid) or flow.current_tradeoff_draft(pid)


def step5(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 5：規劃書與結構化理由（目標 → 為什麼選這個方案 → 接受的取捨；第 16.4 節）。"""
    st.header("⑤ 我的規劃書")
    locked = flow.life_locked(pid)
    if locked:
        st.info(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {flow.LIFE_STEP} 步重新開始模擬。")
    try:
        doc = flow.plan_document(pid)
    except flow.StepError as exc:
        st.error(str(exc))
        return
    st.markdown(flow.plan_markdown(doc).replace("$", "\\$"))
    st.subheader("為什麼這樣安排？")
    prior = state.reason_struct or {}
    goal_options = [g.name for g in profile.goals] + [GOAL_OTHER]
    reasons = flow.risk_note_required(pid)
    if reasons:
        st.info("、".join(reasons) + "。請在「③ 接受的取捨」說明怎麼承擔這個風險，例如遇到突發支出時怎麼辦。")
    picked = st.selectbox("① 你的目標", goal_options, key="plan_s5_goal_pick")
    other_goal = ""
    if picked == GOAL_OTHER:
        other_goal = st.text_input("目標的說明", value=prior.get("goal", ""), max_chars=100,
                                   placeholder="例如：一年內存到 5 萬元的旅遊基金", key="plan_s5_goal")
    draft = None if locked else load_tradeoff_draft(pid)
    draft_text = (draft or {}).get("text", "")
    digest = hashlib.sha1(draft_text.encode("utf-8")).hexdigest()[:8]
    key_tradeoff = f"plan_s5_tradeoff_{(draft or {}).get('scenario_id')}_{digest}"
    with st.form("plan_s5_form"):
        why = st.text_area(f"② 為什麼選「{doc['scenario_name']}」？", value=prior.get("scenario_why", ""),
                           max_chars=200, key="plan_s5_why",
                           placeholder="可以引用報告中的數字，例如：預備金只能撐 1.8 個月，所以先補預備金")
        tradeoff = st.text_area("③ 這個方案放棄了什麼，或要承擔什麼風險？（AI 草擬，可以修改）",
                                value=prior.get("tradeoff") or draft_text, max_chars=flow.TRADEOFF_MAX, key=key_tradeoff)
        sent = st.form_submit_button("送出理由", type="primary", disabled=locked)
    if draft and draft.get("by") == "rule":
        st.caption("（AI 暫時無法使用，取捨草稿由系統依兩個方案的比較產生）")
    if not locked and st.button("請 AI 重新草擬取捨", key="plan_s5_redraft"):
        load_tradeoff_draft(pid, rerun=True)
        st.rerun()
    if sent:
        fields = {"goal": _goal_text(profile, picked, other_goal), "scenario_why": why, "tradeoff": tradeoff}
        try:
            if picked == GOAL_OTHER and not other_goal.strip():
                raise flow.StepError("選「其他」時，請寫下目標的說明")
            errors = flow.validate_reason(fields)
            if errors:
                raise flow.StepError(errors[0])
            grade = grade_reason(pid, fields)
            flow.submit_reason(pid, fields, grade)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            ask_coach("step_feedback", "我的理由：" + "；".join(str(v).strip() for v in fields.values()))
            st.rerun()
    if state.reason_grade and state.reason_struct and "legacy" not in state.reason_struct:
        g = state.reason_grade
        verified = state.reason_struct.get("number_verified")
        st.markdown(f"**回饋**（目標 {g.get('goal', 0)}/2、數字 {g.get('numbers', 0)}/2、取捨 {g.get('tradeoff', 0)}/2）："
                    f"{g['feedback']}")
        st.caption("理由中的數字：" + ("✓ 已在報告中找到" if verified else "沒有在報告中找到"))
    elif state.reason_struct and "legacy" in state.reason_struct:
        st.info("流程改版後，理由改成三欄，請重新填寫。")
    st.download_button("下載規劃書（Markdown）", flow.plan_markdown(doc, state.reason_struct), file_name="my_plan.md",
                       mime="text/markdown", key="plan_s5_download")
    if 5 in state.completed and st.button("開始模擬財務人生", key="plan_s5_next", type="primary"):
        _go_next(pid, flow.LIFE_STEP)


def grade_reason(pid: str, fields: dict) -> dict | None:
    """結構化理由的評分：交給 AI 評分員（評分員 v2）；LLM 無法使用時回傳 None（改用規則評分）。"""
    from shared import entry

    with st.spinner("評分中…"):
        return entry.plan_grade_reason(pid, fields)


def step6(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 6：模擬財務人生（ui/life_page.py）。"""
    from ui import life_page

    life_page.render(pid, profile, state)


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
        text = group_digits(msg["content"]) if msg["role"] == "assistant" else msg["content"]
        st.markdown(text.replace("$", "\\$"))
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
                yield group_digits(event.text).replace("$", "\\$")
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


CHAT_HEIGHT = 480   # 對話框固定高度（像素），超過時捲動，並自動捲到最新一則
# 對話框內：使用者的訊息靠右（頭像在右、泡泡貼右），AI 的訊息靠左
CHAT_CSS = """<style>
[class*="st-key-plan_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {
  flex-direction: row-reverse; margin-left: 15%;
}
[class*="st-key-plan_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"])
  [data-testid="stChatMessageContent"] {
  flex: 0 1 auto; margin-left: auto; padding: 0.5rem 0.9rem; border-radius: 0.8rem;
  background-color: rgba(28, 131, 225, 0.12);
}
[class*="st-key-plan_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarAssistant"]) {
  margin-right: 15%;
}
</style>"""


def chat_box(name: str):
    """固定高度、可捲動的對話框；使用者與 AI 的訊息分左右（CHAT_CSS）。"""
    st.html(CHAT_CSS)
    return st.container(height=CHAT_HEIGHT, autoscroll=True, key=f"plan_chat_box_{name}")


def coach_panel(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """AI 教練面板：待確認的變更、說明按鈕，接著是固定高度的對話框，輸入框緊接在下方（新的回答串流在框內最下方）。"""
    st.subheader("🤖 AI 教練")
    messages: list[dict] = st.session_state.setdefault(f"plan_chat_{pid}", [])
    _prefetch(pid, state.step)
    _pending_cards(pid)
    pending = st.session_state.pop("plan_coach_trigger", None)
    opening = st.button("請教練說明這一步", key="plan_coach_opening")
    chat = chat_box("coach")
    question = st.chat_input("問教練…", key="plan_chat_input")
    with chat:
        for msg in messages[-20:]:
            _render_message(msg)
        if any(m.get("role") == "assistant" for m in messages):
            _pending_cards_hint(pid)
        if opening:
            _call_coach(pid, state.step, "step_opening", "", messages)
        if pending:
            _call_coach(pid, state.step, pending["trigger"], pending["message"], messages)
        if question:
            _call_coach(pid, state.step, "chat", question, messages)


INTAKE_NOTICE = "你在對話中輸入的內容（含金額）會傳給 AI 服務處理；不想提供的話，可以直接在左邊的資料確認表填寫。"


def intake_panel(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """第 2 步右側：資料蒐集員的對話（決策 D-42：一律開啟，固定顯示提醒）。"""
    from shared import entry

    st.subheader("🗂️ 資料蒐集員")
    st.caption(INTAKE_NOTICE)
    messages: list[dict] = st.session_state.setdefault(f"plan_intake_{pid}", [])
    if not messages:
        messages.append({"role": "assistant", "content": intake.opening(intake.effective(profile, state.intake_draft))})
    chat = chat_box("intake")
    question = st.chat_input("跟資料蒐集員說…", key="plan_intake_input")
    with chat:
        # 對話在上、輸入框緊接在下方；送出後先顯示使用者的訊息，回覆整理好再重新整理畫面
        for msg in messages[-20:]:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"].replace("$", "\\$"))
                if msg.get("applied"):
                    st.caption("已整理到左邊的確認表：" + "、".join(msg["applied"]))
        if question:
            with st.chat_message("user"):
                st.markdown(question.replace("$", "\\$"))
            session_id = st.session_state.setdefault("plan_session_id", uuid.uuid4().hex)
            history = [Turn(role=m["role"], content=m["content"]) for m in messages[1:]]
            with st.spinner("整理中…"):
                reply = entry.plan_intake(pid, session_id, question, history)
            messages.append({"role": "user", "content": question})
            messages.append({"role": "assistant", "content": reply.text, "applied": reply.applied})
            st.rerun()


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
             5: lambda: step5(pid, profile, state), 6: lambda: step6(pid, profile, state)}[step]()
    with side:
        if page.startswith("2."):
            intake_panel(pid, profile, state)
        else:
            coach_panel(pid, profile, state)
