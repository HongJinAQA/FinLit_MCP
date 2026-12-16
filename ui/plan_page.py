"""理財規劃練習室的畫面（docs/spec/architecture_flow.md 第 15 節；原 architecture_plan.md 第 9 節）；只負責畫面。

- 步驟、評分與月份推進：shared/plan/flow.py；數字：shared/plan/service.py 與 calc.py（與 MCP 工具同一套計算）。
- AI 教練：shared/entry.plan_reply_stream() / plan_reply()（右下角的圓形按鈕與浮動面板，
  docs/spec/architecture_client.md 第 7 節）。
- 匿名 profile_id 放在網址的 ?pid=（決策 D-03）。
"""

import hashlib
import json
import uuid

import pandas as pd
import streamlit as st

from shared.db import VersionConflict
from shared.numbers import group_digits
from shared.life import service as life
from shared.plan import calc, flow, intake, learning, service
from shared.plan.client import VALUE_LABELS, client_for, reserve_use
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
from shared.plan.personas import Persona, list_personas
from shared.schemas import Turn
from ui.widgets import ai_name, info_cards, money_input, plain_text, request_scroll, run_scroll_top, run_with_progress

DISCLOSURE = ("理財規劃練習室是教育用的練習工具，不是投資顧問服務，也不推薦任何金融商品、保險商品或個股。"
              "畫面上的數字由系統的計算服務產生；AI {coach}負責解釋與追問，回答中的數字都經過查核。")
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
    """設定或清除網址中的 profile_id，並清掉這位使用者的畫面暫存（教練面板也會收起來）。"""
    if pid is None:
        st.query_params.clear()
    else:
        st.query_params["pid"] = pid
    for key in [k for k in st.session_state if str(k).startswith("plan_")]:
        del st.session_state[key]


NAV_KEY = "plan_page_radio"
NAV_RESET = "plan_nav_reset"
EXTRA_ICONS = {"學習角落": ":material/menu_book:", "資料與隱私": ":material/shield:"}
# 側欄步驟選單：隱藏圓圈，每個選項是一列可點的區塊，選到的那一列加底色；最後兩個（其他頁面）前面加分隔線
NAV_CSS = """<style>
.st-key-plan_page_radio div[role="radiogroup"] { gap: 2px; width: 100%; }
.st-key-plan_page_radio div[role="radiogroup"] > label {
  width: 100%; margin: 0; padding: 7px 10px; border-radius: 8px; cursor: pointer; transition: background .15s;
}
.st-key-plan_page_radio div[role="radiogroup"] > label > div:first-child { display: none; }
.st-key-plan_page_radio div[role="radiogroup"] > label:hover { background: rgba(128, 128, 128, .12); }
.st-key-plan_page_radio div[role="radiogroup"] > label:has(input:checked) {
  background: rgba(255, 75, 75, .12); box-shadow: inset 3px 0 0 #ff4b4b; font-weight: 600;
}
.st-key-plan_page_radio div[role="radiogroup"] > label:nth-last-child(2) {
  margin-top: 10px; position: relative;
}
.st-key-plan_page_radio div[role="radiogroup"] > label:nth-last-child(2)::before {
  content: ""; position: absolute; top: -6px; left: 0; right: 0; border-top: 1px solid rgba(128, 128, 128, .25);
}
</style>"""


def nav_text(option: str, step: int | None, state: flow.StepState, here: int, locked: bool) -> str:
    """側欄選單上顯示的文字（Material Symbols 圖示）：已完成打勾、進行中、還沒開放加鎖，其他頁面（step 為 None）各有圖示。"""
    if step is None:
        return f"{EXTRA_ICONS[option]} {option}"
    if step in state.completed:
        mark = ":green[:material/check_circle:]"
    elif step == here:
        mark = ":primary[:material/radio_button_checked:]"
    elif locked:
        mark = ":material/lock:"
    else:
        mark = ":material/radio_button_unchecked:"
    return f"{mark} {option}"


def nav_css(locked: list[int]) -> str:
    """側欄選單的樣式；locked 是還沒開放的選項位置（從 1 起算），這些列變淡且不能點。"""
    rules = "".join(f'.st-key-plan_page_radio div[role="radiogroup"] > label:nth-child({i}) '
                    "{ opacity: .45; pointer-events: none; }\n" for i in locked)
    return NAV_CSS.replace("</style>", rules + "</style>")


def _reset_nav() -> None:
    """讓側欄回到目前的步驟（完成一步後呼叫），並在下一次畫面捲回頂端（決策 D-145）。

    只刪掉選單的值不夠：選單以 key 辨認（Streamlit 1.66），瀏覽器會在下一次互動時送回舊的選項，
    畫面因此跳回舊步驟、按鈕的點擊也會遺失。所以這裡只做標記，由 sidebar 在建立選單前明確設定新值。
    """
    st.session_state[NAV_RESET] = True
    request_scroll()


def step_label(step: int, client: bool) -> str:
    """側欄選單上的步驟名稱：畫面編號＋標題；client 為是否替客戶規劃。"""
    return f"{flow.display_no(step)}. {flow.step_title(step, client)}"


def _is_client(pid: str) -> bool:
    """這份規劃是否替客戶做的（否則是用自己的數字）。"""
    return service.require_profile(pid).is_client


def coach_name(client: bool) -> str:
    """AI 教練在畫面上的稱呼：替客戶規劃時是「督導」，用自己的數字時是「教練」。"""
    return "督導" if client else "教練"


def back_button(pid: str, step: int) -> None:
    """每一頁上方的返回按鈕（試玩回饋，決策 D-145）：回到上一個步驟；第 1 步回到選擇客戶的開始頁。"""
    prev = [n for n in flow.VISIBLE_STEPS if n < step]
    if prev:
        label = f"← 回到第 {flow.display_no(prev[-1])} 步「{flow.step_title(prev[-1], _is_client(pid))}」"
    else:
        label = "← 回到選擇客戶"
    if st.button(label, key=f"plan_back_{step}"):
        if prev:
            _go_next(pid, prev[-1])
        else:
            _set_pid(None)
            request_scroll()
            st.rerun()


def back_to_step(pid: str, state: flow.StepState, page: str) -> None:
    """「學習角落」「資料與隱私」的返回按鈕：回到目前的步驟。"""
    step = flow.visible_step(state.step, state.completed)
    title = flow.step_title(step, _is_client(pid))
    if st.button(f"← 回到第 {flow.display_no(step)} 步「{title}」", key=f"plan_back_{page}"):
        _reset_nav()
        st.rerun()


def _flash(kind: str, text: str) -> None:
    """下一次重新執行時顯示的提示。"""
    st.session_state["plan_flash"] = (kind, text)


def _show_flash() -> None:
    """顯示並清除提示。"""
    item = st.session_state.pop("plan_flash", None)
    if item:
        getattr(st, item[0])(item[1])


# ---------------------------------------------------------------- 開始頁


def _start(mode: str, persona_id: str | None = None) -> None:
    """建立新的規劃並進入第 1 步。"""
    _set_pid(service.create_profile("persona" if mode == "persona" else "self", persona_id).profile_id)
    request_scroll()
    st.rerun()


def client_card(persona: Persona) -> None:
    """開始頁的一張客戶卡：背景、第一次見面說的話、目標、在意的事與 2 項要求。"""
    info = persona.client
    with st.container(border=True, height="stretch", key=f"plan_client_{persona.id}"):
        st.markdown(f"#### {persona.title}")
        if info is None:
            st.markdown(persona.summary)
        else:
            st.markdown(info.background)
            st.markdown(f"> 「{info.opening}」")
            goals = "、".join(f"{g['name']}（{g['months']} 個月內 {money(g['amount'])}）"
                              for g in persona.profile.get("goals", []))
            st.markdown(f"**目標**：{goals}  \n**在意的事**：" + "、".join(VALUE_LABELS[v] for v in info.values))
            st.markdown("**要求**\n" + "\n".join(f"- {r.text}" for r in info.requirements))
        if st.button(f"替{persona.profile['display_name']}規劃", key=f"plan_start_{persona.id}", type="primary"):
            _start("persona", persona.id)


def start_page() -> None:
    """還沒有 profile 時：選擇一位客戶；用自己的數字與匯入規劃檔收在下方。"""
    st.title("理財規劃練習室")
    st.markdown("**你是理財規劃師。** 選一位客戶，了解狀況、設計方案，再一起走過模擬的一年。")
    st.caption("教育用途，非投資建議；客戶與數字都是虛構的。")
    st.subheader("選擇你的客戶")
    personas = list_personas()
    for i in range(0, len(personas), 2):
        for col, persona in zip(st.columns(2), personas[i:i + 2]):
            with col:
                client_card(persona)
    with st.expander("用我自己的數字（建議先替一位客戶練習一次）"):
        st.markdown("不替客戶規劃，整理你本人的收支與目標，從第 1 步做到模擬一年。")
        st.caption("資料只存在這台電腦的資料庫。預設不讓 AI 教練讀取你的原始金額，只給它算好的比率。")
        if st.button("從空白開始", key="plan_start_self"):
            _start("self")
    with st.expander("匯入規劃檔"):
        uploaded = st.file_uploader("選擇先前匯出的 JSON 檔", type=["json"], key="plan_import")
        if uploaded is not None and st.button("匯入", key="plan_import_go"):
            try:
                _set_pid(service.import_data(json.loads(uploaded.getvalue().decode("utf-8"))))
            except (ValueError, KeyError, TypeError) as exc:
                st.error(f"無法匯入：{exc}")
            else:
                request_scroll()
                st.rerun()


# ---------------------------------------------------------------- 側欄


def sidebar(profile: PlanProfile, state: flow.StepState) -> int | str:
    """側欄：身分（客戶與規劃師）、步驟進度與頁面選擇；回傳選擇的步驟（內部編號）或其他頁面的名稱。
    """
    with st.sidebar:
        if profile.is_client:
            st.subheader(f":material/person: 客戶：{profile.owner}")
            st.caption(f"你是{profile.owner}的理財規劃師。")
        else:
            st.subheader(f":material/person: {profile.display_name}")
            st.caption("我自己的數字")
        # 選單列出全部步驟；還沒開放的步驟用 🔒 標示、在畫面上不能點（nav_css），被選到時也留在目前的步驟
        by_label = {step_label(n, profile.is_client): n for n in flow.VISIBLE_STEPS}
        locked = {label for label, n in by_label.items() if n > state.max_step}
        options = list(by_label) + PAGES_EXTRA
        here = flow.visible_step(state.step, state.completed)
        done = sum(1 for n in flow.VISIBLE_STEPS if n in state.completed)
        st.html(nav_css([i + 1 for i, label in enumerate(options) if label in locked]))
        st.progress(done / len(flow.VISIBLE_STEPS), text=f"規劃進度 {done} / {len(flow.VISIBLE_STEPS)}")
        current = step_label(here, profile.is_client)
        # 在建立選單前設定 session_state，Streamlit 會把這個值送到瀏覽器，覆蓋瀏覽器記住的舊選項
        if (st.session_state.pop(NAV_RESET, False) or st.session_state.get(NAV_KEY) not in options
                or st.session_state.get(NAV_KEY) in locked):
            st.session_state[NAV_KEY] = current

        page = st.radio("規劃步驟", options, key=NAV_KEY, on_change=request_scroll, label_visibility="collapsed",
                        format_func=lambda o: nav_text(o, by_label.get(o), state, here, o in locked))
        if page in locked:
            page = current
        if st.button("換一位客戶或重新開始" if profile.is_client else "重新開始", key="plan_restart"):
            _set_pid(None)
            request_scroll()
            st.rerun()
    return by_label.get(page, page)


def _go_next(pid: str, step: int) -> None:
    """前往下一步並重新整理畫面。"""
    _reset_nav()
    flow.go_to(pid, step)
    st.rerun()


# ---------------------------------------------------------------- 各步驟


# 每一步最上方的一句話：現在要做什麼（docs/spec/architecture_client.md 第 7 節第 3 點；鍵為內部步驟編號）
STEP_HINTS: dict[int, str] = {
    1: "讀完這次的服務範圍，勾選「我已閱讀並了解以上說明」，再按「確認範圍，下一步」。",
    2: "核對收入、支出、資產、負債與目標，補齊後按「確認寫入」；完整度到 100% 就可以進入下一步。",
    3: "看每張卡片的燈號與說明，弄清楚目前的財務狀況，再按「下一步：方案試算與比較」。",
    4: "把每月結餘分配到三個用途並存好，和教練的對照方案比較取捨，再決定採用你的方案。",
    5: "寫下目標、選這個方案的原因與接受的取捨，按「送出理由」看回饋，再開始模擬。",
    6: "確認生活條件與計畫內容，再按「開始模擬」。",
}
# 替客戶規劃時的說明（沒有列出的步驟和上面相同）；{name} 換成客戶的名字
CLIENT_STEP_HINTS: dict[int, str] = {
    2: "看懂{name}的資料，在「你的判斷」選出最大的風險與處理順序，再按「完成判斷，下一步」。",
    3: "對照你的判斷與系統指標，弄清楚{name}目前的財務狀況，再按「下一步：方案試算與比較」。",
    4: "把{name}可分配的每月結餘分到三個用途並存好，看看符不符合要求，和督導的對照方案比較取捨，再向{name}提出你的方案。",
    5: "寫下{name}的目標、提出這個方案的原因與接受的取捨，按「送出理由」看回饋，再開始模擬。",
}
# 模擬財務人生開始後、年終的說明
LIFE_HINTS: dict[str, str] = {
    "running": "時間會自動前進；遇到事件時做選擇，想買賣或調整資產就按「📈 下單買賣」或「⏸ 暫停並調整」。",
    # 規則版本 2：一年有 3 次季度會議（docs/spec/architecture_client.md 第 4.2 節）
    "running_v2": "時間會自動前進；遇到重要事件時做選擇，第 3、6、9 個月底開季度會議，決定維持或調整計畫；"
                  "想自己調整就按「📈 下單買賣」或「⏸ 暫停並調整」。",
    # 客戶模式沒有下單與暫停並調整（architecture_client.md 第 12.2、12.3 節）；{name} 換成客戶的名字
    "running_client": "時間會自動前進；{name}遇到重要事件會來問你的建議，第 3、6、9 個月底開季度會議，"
                      "決定維持或調整計畫；想停下來看看就按「⏸ 暫停」。",
    "finished": "看年終盤點與評等，找出影響最大的決定；也可以用「🔀 如果當初…」換一個選擇重跑這一年。",
}


def step_hint(pid: str, step: int) -> str:
    """這一步現在要做什麼（一句話）；模擬財務人生依還沒開始、進行中、已結束而不同。"""
    if step == flow.LIFE_STEP and life.started(pid):
        if life.finished(pid):
            return LIFE_HINTS["finished"]
        if life.engine_version(pid) >= 2 and life.profile_of(pid).is_client:
            return LIFE_HINTS["running_client"].format(name=life.profile_of(pid).owner)
        return LIFE_HINTS["running_v2" if life.engine_version(pid) >= 2 else "running"]
    profile = service.require_profile(pid)
    if profile.is_client and step in CLIENT_STEP_HINTS:
        return CLIENT_STEP_HINTS[step].format(name=profile.owner)
    return STEP_HINTS[step]


SCOPE_TEXT = "緊急預備金、目標儲蓄與小額投資的資金配置；不含個別商品、保險與稅務規劃"


def step1(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 1：界定範圍；客戶模式先說明你是誰、客戶是誰。"""
    back_button(pid, 1)
    st.header("① 界定範圍")
    info = client_for(profile)
    if info is not None:
        st.markdown(f"你是**理財規劃師**，今天第一次和客戶**{profile.owner}**見面。{profile.owner}說：")
        st.markdown(f"> 「{info.opening}」")
        st.markdown("開始之前，先和客戶說清楚這次處理什麼、不處理什麼。")
    else:
        st.markdown("理財規劃的第一步是說清楚這次處理什麼、不處理什麼。")
    st.markdown(f"**這次服務範圍**：{SCOPE_TEXT}。")
    st.info(DISCLOSURE.format(coach=coach_name(profile.is_client)))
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
RANK_KEYS = [f"plan_rank_{i}" for i in range(len(PRIORITY_LABELS))]
RANK_SOURCE = "plan_rank_source"


def ranking_options(position: int, values: list[str]) -> list[str]:
    """第 position 個排序選單的選項：空白＋還沒被其他位置選走的項目（選過的不再出現，決策 D-137）。"""
    taken = {v for i, v in enumerate(values) if i != position and v != RANK_BLANK}
    return [RANK_BLANK] + [k for k in PRIORITY_LABELS if k not in taken]


def ranking_from_values(values: list[str]) -> list[str]:
    """選單的值 → 排序（依位置，略過空白）；可以只排一部分。"""
    return [v for v in values if v in PRIORITY_LABELS]


def _ranking_values() -> list[str]:
    """目前五個排序選單的值。"""
    return [st.session_state.get(k, RANK_BLANK) for k in RANK_KEYS]


def _save_ranking(pid: str) -> None:
    """排序選單改了就存檔（不必按「確認寫入」）；草稿裡資料蒐集員整理的排序同時作廢。"""
    ranking = ranking_from_values(_ranking_values())
    try:
        profile = service.require_profile(pid)
        if profile.is_client:
            flow.save_judgment(pid, ranking, None)
        elif profile.priority_ranking != ranking:
            service.save_profile(profile.model_copy(update={"priority_ranking": ranking}))
        draft = flow.load_state(pid)[1].intake_draft
        if "priority_ranking" in draft:
            flow.save_intake_draft(pid, {k: v for k, v in draft.items() if k != "priority_ranking"})
    except (flow.StepError, VersionConflict, ValueError) as exc:
        _flash("error", f"排序沒有存到：{exc}")
        return
    st.session_state[RANK_SOURCE] = tuple(ranking)


def ranking_section(pid: str, profile: PlanProfile) -> None:
    """五件事的排序（試玩回饋，決策 D-137）：可以只排幾項或不排；選過的項目不會再出現在其他選單；改了就自動存檔。

    放在資料確認表外面：表單裡的選單要按送出才會更新，選項就沒辦法即時拿掉已選的項目。
    """
    current = list(profile.priority_ranking)
    if st.session_state.get(RANK_SOURCE) != tuple(current):
        # 第一次顯示，或資料蒐集員整理了新的排序：用檔案（含草稿）的排序重設選單
        for i, key in enumerate(RANK_KEYS):
            st.session_state[key] = current[i] if i < len(current) else RANK_BLANK
        st.session_state[RANK_SOURCE] = tuple(current)
    if profile.is_client:
        st.markdown(f"**2. 這五件事，你會替{profile.owner}怎麼排？**")
        st.caption("第 1 位最先處理；可以只排幾項，也可以不排。")
    else:
        st.markdown("**這五件事，你會怎麼排？**（1 最先處理；沒有標準答案，可以只排幾項或不排；選了就會自動儲存）")
    values = _ranking_values()
    # 客戶模式的判斷欄比較窄，五個選單直排；自己的數字放在整頁寬的確認表下方，排成一列
    cols = [st.container() for _ in RANK_KEYS] if profile.is_client else st.columns(len(RANK_KEYS))
    for i, (col, key) in enumerate(zip(cols, RANK_KEYS)):
        options = ranking_options(i, values)
        if st.session_state.get(key) not in options:
            st.session_state[key] = RANK_BLANK
        with col:
            st.selectbox(f"第 {i + 1} 位", options, key=key, on_change=_save_ranking, args=(pid,),
                         format_func=lambda v: v if v == RANK_BLANK else PRIORITY_LABELS[v])


VALUES_KEY = "plan_s2_values"
VALUES_SOURCE = "plan_s2_values_source"
VALUES_HELP = "模擬中的日常小事會照這幾件事挑做法；年終評分的「我在意的事」也看它。"


def _save_values(pid: str) -> None:
    """「我在意的事」改了就存檔（self 模式，D-203）；客戶檔案不會出現這個選單。"""
    picked = list(st.session_state.get(VALUES_KEY, []))[:3]
    try:
        profile = service.require_profile(pid)
        if not profile.is_client and list(profile.values) != picked:
            service.save_profile(profile.model_copy(update={"values": picked}))
    except (VersionConflict, ValueError) as exc:
        _flash("error", f"我在意的事沒有存到：{exc}")
        return
    st.session_state[VALUES_SOURCE] = tuple(picked)


def values_section(pid: str, profile: PlanProfile) -> None:
    """第 2 步（self）的「我在意的事」：6 個標籤選最多 3 個，選填、不算完整度；改了就自動存檔（第 14.1 節）。"""
    if profile.is_client:
        return
    current = tuple(profile.values)
    if st.session_state.get(VALUES_SOURCE) != current:
        st.session_state[VALUES_KEY] = list(current)
        st.session_state[VALUES_SOURCE] = current
    st.multiselect("我在意的事（最多 3 個）", list(VALUE_LABELS), key=VALUES_KEY, max_selections=3,
                   format_func=lambda v: VALUE_LABELS[v], on_change=_save_values, args=(pid,),
                   placeholder="選填")
    st.caption(VALUES_HELP)


def confirmation_form(pid: str, profile: PlanProfile, draft_note: str | None = None, suffix: str = "") -> None:
    """資料確認表：量化資料、目標與擔心的事；按「確認寫入」才存檔（排序在表單外，改了就存，見 ranking_section）。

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
                "priority_ranking": ranking_from_values(_ranking_values()), "worries": worries.strip(),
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
        _flash("success", "已寫入")
        st.rerun()


# 第 2 步「最大的風險」選項的白話說明（鍵為 calc.REPORT_KEYS）
RISK_TEXT: dict[str, str] = {
    "savings_rate": "每月存下來的錢太少", "emergency_months": "急用時存款撐不久", "debt_service": "每月還款太重",
    "debt_to_asset": "欠的錢比擁有的多", "high_interest_debt": "利息高的債一直滾", "protection_gap": "缺少基本的保險",
    "goals": "目標的錢存不到",
}
RISK_KEY = "plan_s2_risk"


def risk_label(key: str) -> str:
    """最大風險的選項文字：指標名稱＋白話說明。"""
    return f"{calc.REPORT_LABELS[key]}：{RISK_TEXT[key]}"


def _md_table(head: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    """唯讀的 Markdown 表格：第一欄靠左，其餘靠右。"""
    clean = [[str(c).replace("|", "｜") for c in row] for row in [head, *rows]]
    lines = ["| " + " | ".join(row) + " |" for row in clean]
    return "\n".join([lines[0], "| :-- |" + " --: |" * (len(head) - 1), *lines[1:]]).replace("$", "\\$")


def client_sheet(profile: PlanProfile) -> None:
    """唯讀的客戶資料表：收支、資產、負債、保障、目標與要求（docs/spec/architecture_client.md 第 1.5 節）。不顯示指標。"""
    info = client_for(profile)
    s = service.summary(profile).data
    if info is not None:
        st.markdown("**在意的事**：" + "、".join(VALUE_LABELS[v] for v in info.values))
        st.markdown("**對規劃的要求**\n" + "\n".join(f"- {r.text}" for r in info.requirements))
    st.markdown("**目標**\n" + "\n".join(f"- {g.name}：{g.months} 個月內存到 {money(g.amount)}" for g in profile.goals))
    left, right = st.columns(2)
    with left:
        st.markdown(_md_table(("每月收入", "金額"), [(i.name, money(i.monthly)) for i in profile.incomes]
                              + [("**合計**", f"**{money(s['income_total'])}**")]))
        st.markdown(_md_table(("資產", "金額"), [(a.name, money(a.value)) for a in profile.assets] or [("沒有", "—")]))
    with right:
        st.markdown(_md_table(("每月生活支出", "金額"), [(e.name, money(e.monthly)) for e in profile.expenses]
                              + [("**合計**", f"**{money(s['living_expenses'])}**")]))
    if profile.debts:
        st.markdown(_md_table(("負債", "餘額", "年利率", "每月還款"),
                              [(d.name, money(d.balance), f"{d.annual_rate * 100:g}%", money(d.min_payment))
                               for d in profile.debts]))
    else:
        st.markdown("**負債**：沒有")
    have = {True: "有", False: "沒有", None: "未提供"}
    ins = profile.insurance
    st.markdown(f"**保險**：醫療險{have[ins.medical]}、意外險{have[ins.accident]}、壽險{have[ins.life]}　"
                f"**需要扶養**：{profile.dependents} 人")


def _save_risk(pid: str) -> None:
    """有問題的項目改了就存檔（排序一併存；複選，決策 D-168）。"""
    try:
        flow.save_judgment(pid, ranking_from_values(_ranking_values()), list(st.session_state.get(RISK_KEY) or []))
    except (flow.StepError, VersionConflict, ValueError) as exc:
        _flash("error", f"沒有存到：{exc}")


def step2_client(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 2（客戶模式）：左邊是唯讀的客戶資料，右邊是規劃師的判斷（有問題的項目與排序），選了就存檔。"""
    back_button(pid, 2)
    st.header("② 了解客戶")
    data, judgment = st.columns([3, 2], gap="large")
    with data, st.container(border=True, key="plan_client_sheet"):
        st.subheader(f":material/lock: {profile.owner}的資料")
        st.caption("客戶提供的內容，只能看、不能改。")
        client_sheet(profile)
    with judgment, st.container(border=True, key="plan_judgment"):
        st.subheader(":material/edit_note: 你的判斷")
        st.caption("這一步只有這裡要填，選了就自動儲存；沒有標準答案。")
        if RISK_KEY not in st.session_state:
            st.session_state[RISK_KEY] = list(state.risk_picks)
        st.pills(f"**1. 你認為{profile.owner}有哪些地方有問題？（可以複選）**", list(calc.REPORT_KEYS),
                 selection_mode="multi", key=RISK_KEY, format_func=risk_label, on_change=_save_risk, args=(pid,))
        ranking_section(pid, profile)
        ready = bool(state.risk_picks)
        if st.button("完成判斷，下一步", key="plan_s2_go", type="primary", disabled=not ready,
                     help=None if ready else "先選出至少一個有問題的項目"):
            _finish_step2(pid)


def _finish_step2(pid: str) -> None:
    """完成第 2 步並前往下一步；不能完成時顯示原因。"""
    try:
        flow.complete_data(pid)
    except flow.StepError as exc:
        st.error(str(exc))
    else:
        _reset_nav()
        st.rerun()


def step2(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 2：蒐集資料（左側資料確認表；右側資料蒐集員的對話，整理的內容先放在草稿）。"""
    back_button(pid, 2)
    st.header("② 蒐集資料")
    st.markdown("**現在蒐集的是你本人的資料。**")
    st.caption("金額都以「每月」計算；利率請填年利率（例如 15% 填 15）。")
    draft = state.intake_draft
    note = None
    suffix = ""
    if draft:
        note = ("資料蒐集員整理了這些資料（AI 整理，尚未確認）：" + "、".join(intake.draft_sections(draft))
                + "。請檢查後按「確認寫入」。")
        # 排序不算進表單的 key：排序改了就存檔、草稿的排序隨之作廢，表格裡還沒送出的修改不能因此被清掉
        table_draft = {k: v for k, v in draft.items() if k != "priority_ranking"}
        if table_draft:
            suffix = "_" + hashlib.sha1(json.dumps(table_draft, sort_keys=True, ensure_ascii=False)
                                        .encode("utf-8")).hexdigest()[:8]
    effective = intake.effective(profile, draft)
    confirmation_form(pid, effective, note, suffix)
    ranking_section(pid, effective)
    values_section(pid, profile)
    result = service.validate(profile).data
    st.progress(result["completeness"], text=f"完整度 {result['completeness'] * 100:.0f}%")
    for item in result["missing"]:
        st.warning(f"還缺：{item}")
    for item in result["anomalies"]:
        st.error(f"請確認：{item}")
    if st.button("資料完成，下一步", key="plan_s2_go", type="primary", disabled=result["completeness"] < 1):
        _finish_step2(pid)


# 第 3 步的圖示（Streamlit 內建的 Material Symbols，決策 D-170）
METRIC_ICONS: dict[str, str] = {
    "savings_rate": ":material/savings:", "emergency_months": ":material/umbrella:",
    "debt_service": ":material/payments:", "debt_to_asset": ":material/account_balance:",
    "high_interest_debt": ":material/trending_up:", "protection_gap": ":material/health_and_safety:",
    "goals": ":material/flag:",
}
# 燈號 → (徽章顏色, 圖示, 文字)；None 是沒有燈號的指標（目標所需）
LIGHT_BADGES: dict[str | None, tuple[str, str, str]] = {
    "red": ("red", ":material/error:", "紅燈"), "yellow": ("orange", ":material/warning:", "黃燈"),
    "green": ("green", ":material/check_circle:", "綠燈"), None: ("gray", ":material/info:", "沒有燈號"),
}
REPORT_CSS = """<style>
[class*="st-key-plan_metric_red_"] { border-left: 5px solid #e5484d !important; }
[class*="st-key-plan_metric_yellow_"] { border-left: 5px solid #f5a524 !important; }
[class*="st-key-plan_metric_green_"] { border-left: 5px solid #30a46c !important; }
[class*="st-key-plan_metric_none_"], .st-key-plan_report_overview { border-left: 5px solid #3e8ed0 !important; }
[class*="st-key-plan_metric_"] [data-testid="stMetricValue"] { font-size: 1.6rem; }
</style>"""


def light_badge(light: str | None, suffix: str = "") -> str:
    """燈號的徽章（Markdown 語法）；suffix 接在燈號文字後面（例如「2 項」）。"""
    color, icon, text = LIGHT_BADGES[light]
    return f":{color}-badge[{icon} {text}{' ' + suffix if suffix else ''}]"


def metric_card(m: dict, text: str) -> None:
    """一項指標的卡片：圖示與名稱、燈號徽章、數值、AI（或程式）的說明與參考範圍；左邊框的顏色跟著燈號。"""
    with st.container(border=True, height="stretch", key=f"plan_metric_{m['light'] or 'none'}_{m['key']}"):
        st.markdown(f"{METRIC_ICONS[m['key']]} **{m['label']}**　{light_badge(m['light'])}")
        st.metric(m["label"], group_digits(m["display"]), label_visibility="collapsed")
        if text:
            st.markdown(plain_text(group_digits(text)))
        st.caption(plain_text(f"參考：{m['reference']}"))


def report_view(profile: PlanProfile, rep: dict) -> None:
    """初步分析報告（試玩回饋，決策 D-138、D-170）：總覽與燈號統計，再來每項指標一張卡片，兩張一列。"""
    metrics = calc.report_metrics(profile, service.rules())
    texts = {i["key"]: i["text"] for i in rep["items"]}
    st.markdown(REPORT_CSS, unsafe_allow_html=True)
    with st.container(border=True, key="plan_report_overview"):
        st.markdown(":material/summarize: **總覽**")
        st.markdown(plain_text(group_digits(rep["overview"])))
        counts = [light_badge(light, f"{sum(m['light'] == light for m in metrics)} 項") for light in ("red", "yellow", "green")]
        st.markdown("　".join(counts))
    for i in range(0, len(metrics), 2):
        for col, m in zip(st.columns(2), metrics[i:i + 2]):
            with col:
                metric_card(m, texts.get(m["key"], ""))


def _dashboard(profile: PlanProfile) -> None:
    """報告卡片下方的收支長條圖與全部的計算式（卡片已經列出每項指標的數值）。"""
    result = service.summary(profile)
    s = result.data
    chart = pd.DataFrame({"金額": [s["income_total"], s["living_expenses"], s["min_payments"], max(s["surplus"], 0)]},
                         index=["收入", "生活支出", "最低還款", "結餘"])
    st.bar_chart(chart, horizontal=True, height=200)
    with st.expander("全部的計算式", icon=":material/calculate:"):
        for f in result.formulas:
            st.markdown(f"- **{f.name}** = {f.formula} = {f.substituted} = **{calc.formula_result(f)}**")
        st.caption(f"規則版本 {result.rule_version}")


def load_report(pid: str, rerun: bool = False) -> dict:
    """取得報告：已有未過期的報告（客戶模式為固定報告）直接用；否則交給 entry.plan_report（AI 產生、程式檢查），
    拿不到時用範本報告。客戶模式沒有固定報告時直接用範本，不呼叫 AI。
    """
    from shared import entry

    existing = flow.current_report(pid)
    if existing is not None and not rerun:
        return existing
    if service.require_profile(pid).is_client:
        return flow.ensure_report(pid)          # 客戶模式不即時產生（決策 D-169）
    return run_with_progress(lambda: entry.plan_report(pid, rerun),
                             [f"整理{service.require_profile(pid).owner}的資料與七項指標…", "AI 正在撰寫初步分析報告…", "程式逐一檢查報告中的數字…",
                              "排版中…"], expected=12) or flow.ensure_report(pid)


def judgment_compare(profile: PlanProfile, state: flow.StepState) -> None:
    """「你的判斷／系統指標」並列（docs/spec/architecture_client.md 第 1.5 節，決策 D-168）：只並列，不判斷對錯。

    右邊分成兩邊都有、只有系統列出（紅黃燈但沒選）、只有你選（系統是綠燈或沒有燈號）三組。
    """
    metrics = calc.report_metrics(profile, service.rules())
    by_key = {m["key"]: m for m in metrics}
    picks = [k for k in state.risk_picks if k in by_key]
    flagged = [m["key"] for m in metrics if m["light"] in ("red", "yellow")]
    mine, system = st.columns(2)
    with mine, st.container(border=True, height="stretch", key="plan_compare_mine"):
        st.markdown("#### :material/edit_note: 你的判斷")
        if picks:
            st.markdown("**你認為有問題的項目**")
            for k in picks:
                st.markdown(f"- {by_key[k]['label']}　{light_badge(by_key[k]['light'])}")
        elif profile.worries.strip():
            st.markdown(f"**你寫的擔心**：{profile.worries.strip()}")      # 改版前的資料
        else:
            st.markdown("**有問題的項目**：還沒選，可以回第 2 步補選")
        order = " → ".join(PRIORITY_LABELS[k] for k in profile.priority_ranking)
        st.markdown(f"**處理順序**：{order or '沒有排'}")
    with system, st.container(border=True, height="stretch", key="plan_compare_system"):
        st.markdown("#### :material/monitoring: 系統指標")

        def names(keys: list[str]) -> str:
            return "、".join(by_key[k]["label"] for k in keys) or "沒有"

        st.markdown(f":material/join_inner: **兩邊都有**：{names([k for k in flagged if k in picks])}")
        st.markdown(f":material/visibility: **只有系統列為紅黃燈**：{names([k for k in flagged if k not in picks])}")
        st.markdown(f":material/person: **只有你選**：{names([k for k in picks if k not in flagged])}")
        st.caption("燈號由程式依固定門檻計算；兩邊不同不代表誰對誰錯。")


def step3(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 3：初步分析報告（只描述現況），每項指標一張卡片；看完直接進下一步（決策 D-138）。

    客戶模式在報告上方並列規劃師的判斷與系統指標，報告是每位客戶固定的一份（決策 D-169），沒有「重新產生」。
    """
    back_button(pid, 3)
    st.header("③ 初步分析報告")
    if profile.is_client:
        judgment_compare(profile, state)
    rep = load_report(pid)
    if rep.get("source") == "template":
        st.caption("（以下為系統依數字產生的報告）" if profile.is_client
                   else "（AI 暫時無法使用，以下為系統依數字產生的報告）")
    report_view(profile, rep)
    if not profile.is_client:
        with st.container(border=True, key="plan_report_ranking"):
            st.markdown(":material/psychology: **你的擔心與排序**")
            st.markdown(plain_text(group_digits(rep["ranking_note"])))
    _dashboard(profile)
    if not profile.is_client and st.button("重新產生報告", key="plan_s3_rerun", icon=":material/refresh:"):
        load_report(pid, rerun=True)
        st.rerun()
    st.divider()
    if st.button("下一步：方案試算與比較", key="plan_s3_go", type="primary"):
        try:
            flow.confirm_report(pid, True)
        except (flow.StepError, VersionConflict, ValueError) as exc:
            st.error(str(exc))
        else:
            _go_next(pid, 4)


def _month(value: int | None, empty: str = "期間內未達成") -> str:
    """月份的顯示：0 為「已達到」，None 為 empty。"""
    if value is None:
        return empty
    return "已達到" if value == 0 else f"第 {value} 個月"


def _whose(profile: PlanProfile) -> str:
    """「小陳的」或「你的」：客戶模式的數字、目標都是客戶的。"""
    return f"{profile.owner}的"


def reserve_left(profile: PlanProfile) -> int:
    """從每月結餘保留、不分配的錢（客戶的 monthly_reserve）；沒有這種要求時為 0。"""
    return service.summary(profile).data["surplus"] - calc.allocatable(profile, service.rules())


def surplus_line(profile: PlanProfile) -> str:
    """第 4 步最上方的每月結餘；客戶有要保留的錢時，寫出可以分配多少。"""
    summary = service.summary(profile).data
    reserved = reserve_left(profile)
    text = f"{profile.owner}的每月結餘" if profile.is_client else "每月結餘"
    text += f" **{money(summary['surplus'])}**（負債的最低還款 {money(summary['min_payments'])} 已先扣除，是必付項目）。"
    if not reserved:
        return text + "請把結餘分到下面三個用途、剛好分完；"
    return (text + f"**可分配 {money(summary['surplus'] - reserved)}**（另有 {money(reserved)}要留給"
            f"{reserve_use(client_for(profile))}），請把可分配的錢分到下面三個用途、剛好分完；")


def progress_text(profile: PlanProfile, total: int) -> str:
    """「已分配」進度條的文字：分母是可分配金額；超過時說明用到了客戶要保留的錢，或超過每月結餘。"""
    surplus = service.summary(profile).data["surplus"]
    reserved = reserve_left(profile)
    base = surplus - reserved
    whose = _whose(profile) if profile.is_client else ""
    lead = f"已分配 {money(total)}／{whose}{'可分配金額' if reserved else '每月結餘'} {money(base)}，"
    if total == base:
        return lead + "剛好分完"
    if total < base:
        return lead + f"還差 {money(base - total)}"
    if total <= surplus:
        return lead + f"多分了 {money(total - base)}，會用到{reserve_use(client_for(profile))}的錢（不符合要求）"
    return lead + f"超過{'每月結餘 ' if reserved else ' '}{money(total - surplus)}"


def requirement_lines(checks: list[dict]) -> str:
    """客戶要求的檢查結果，一行一項（符合／不符合）。"""
    return "  \n".join(f"{'✅' if c['met'] else '⚠️'} {MET_TEXT[c['met']]}：{c['text']}" for c in checks)


def _assumptions(profile: PlanProfile, target: float) -> None:
    """方案試算的假設（設計原則 3）：規則版本、門檻、利率、策略與衝擊；示意的項目加註。"""
    r = service.rules()
    reserved = reserve_left(profile)
    mark = lambda key: "（示意）" if key in r.illustrative else ""  # noqa: E731
    rows = [
        ("規則版本", r.version),
        ("高利負債門檻", f"年利率 {r.high_interest_rate * 100:g}% 以上"),
        ("預備金參考範圍", f"一般常見 {r.emergency_months_min:g} 到 {r.emergency_months_target:g} 個月（只是參考）；"
                       f"{_whose(profile)}目標 {target:g} 個月"),
        ("負債的年利率", "、".join(f"{d.name} {d.annual_rate * 100:g}%" for d in profile.debts) or "（沒有負債）"),
        ("負債", "每月只付最低還款（已先從結餘扣除）；想多還可以在模擬財務人生中隨時額外還款"),
        ("投資", "以投入本金計算，不假設任何報酬"),
        ("衝擊測試" + mark("shock_outflow_months"),
         f"第 {r.shock_month} 個月發生 {r.shock_outflow_months:g} 個月每月支出（生活支出＋最低還款）的突發支出"),
        ("起點的比例" + mark("default_weights"), "、".join(f"{w * 100:g}%" for w in r.default_weights)),
        *([("保留的錢", f"每月 {money(reserved)}會花掉，不算進預備金")] if reserved else []),
        ("方案差異門檻", f"至少一個用途相差{'可分配金額' if reserved else '每月結餘'}的 {r.scenario_diff_min * 100:g}%"),
        ("試算月數", f"{flow._horizon()} 個月"),
    ]
    with st.expander("試算的假設"):
        st.dataframe(pd.DataFrame(rows, columns=["項目", "內容"]), hide_index=True, use_container_width=True)


def _months_value(value: float | None) -> str:
    """覆蓋月數的顯示：小數一位；沒有每月支出時為「—」。"""
    return "—" if value is None else f"{value:.1f} 個月"


def _low_text(m: dict) -> str:
    """覆蓋月數最低點與發生的月份（第 0 個月顯示「動用當下」）。"""
    if m.get("coverage_low") is None:
        return "—"
    month = m.get("coverage_low_month")
    withdrew = bool((m.get("withdrawal") or {}).get("amount"))
    when = ("動用當下" if withdrew else "現在") if month == 0 else f"第 {month} 個月"
    return f"{m['coverage_low']:.1f} 個月（{when}）"


def shown_slots(profile: PlanProfile, items: list[dict] | None = None) -> list[str]:
    """畫面上列出的分配用途：第 4 步適用的三個用途，加上舊方案裡還有金額的用途（決策 D-139）。"""
    usable = calc.applicable_slots(profile)
    used = {k for s in items or [] for k, v in s["allocation"].model_dump().items() if v}
    return [k for k in ALLOCATION_LABELS if k in usable or k in used]


MET_TEXT = {True: "符合", False: "不符合"}


def _compare_table(items: list[dict], slots: list[str] | None = None, whose: str = "你的") -> pd.DataFrame:
    """方案比較表：每個方案一欄，列出同一組指標（全部由程式計算，不排名）。

    「現有存款的動用」已從第 4 步移除（決策 D-85），只有舊資料的方案有動用時才列出動用的列。
    slots 為要列出的分配用途（預設全部）；whose 為目標是誰的（「你的」或「小陳的」）。
    """
    rows: dict[str, list[str]] = {}

    def put(label: str, values: list[str]) -> None:
        rows[label] = values

    for key in slots or list(ALLOCATION_LABELS):
        put(f"每月{ALLOCATION_LABELS[key]}", [f"{getattr(s['allocation'], key):,} 元" for s in items])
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
    put(f"預備金達到{whose}目標（{target:g} 個月）" if target is not None else f"預備金達到{whose}目標",
        [_month(m.get("target_month")) for m in metrics])
    goal_names = [g["name"] for g in (metrics[0].get("goals") or [])] if metrics else []
    for i, name in enumerate(goal_names):
        put(f"目標儲蓄「{name}」達成", [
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


def requirement_table(items: list[dict]) -> str:
    """比較表的「客戶要求」區（Markdown 表格，長的要求會換行）：每個方案逐項顯示符合或不符合，不排名、不加總。

    沒有客戶要求（自己的數字）時為空字串；不可行的方案顯示「—」。
    """
    rows = []
    for check in next((s["requirements"] for s in items if s["requirements"]), []):
        rows.append((check["text"], *[next((MET_TEXT[c["met"]] for c in s["requirements"] if c["id"] == check["id"]), "—")
                                      for s in items]))
    return _md_table(("客戶要求", *[plain_text(s["name"]) for s in items]), rows) if rows else ""


TARGET_NOTE = "一般常見 3 到 6 個月，只是參考；合理的月數會因收入穩定度、家人支援與保險而不同。"
# 客戶模式的目標儲蓄說明（目標是客戶的）
CLIENT_GOAL_HELP = "為{name}的目標（{goals}）存的錢；「預料得到」、到了期限就會花掉。"
# 三個用途的說明（試玩回饋：預備金與目標儲蓄容易搞混，決策 D-141）
SLOT_HELP = {
    "emergency": "應付失業、生病、機車大修這類「沒預料到」的支出；放在隨時領得到的帳戶，平常不動用。"
                 "存多少用「可以撐幾個月的每月支出（生活支出＋最低還款）」來看。",
    "goal": "為你在第 2 步寫下的目標（例如出國旅遊）存的錢；「預料得到」、到了期限就會花掉。",
    "invest": "長期放著讓它成長的錢，短期內會漲跌；不假設任何報酬，只算投入的本金。",
    "debt_extra": "最低還款以外，額外多還的錢（舊方案）。",
    "insurance": "補足保障缺口的保費（舊方案）。",
}


def slot_help(profile: PlanProfile) -> dict[str, str]:
    """各用途的說明；客戶模式寫出客戶的目標。"""
    if not profile.is_client:
        return SLOT_HELP
    goals = "、".join(g.name for g in profile.goals)
    return {**SLOT_HELP, "goal": CLIENT_GOAL_HELP.format(name=profile.owner, goals=goals)}


def slot_cards(profile: PlanProfile) -> None:
    """預備金、目標儲蓄、投資三個用途的差別（卡片）。"""
    texts = slot_help(profile)
    info_cards([
        {"title": "🛟 預備金", "text": texts["emergency"], "tone": "green"},
        {"title": "🎯 目標儲蓄", "text": texts["goal"], "tone": "blue"},
        {"title": "📈 投資", "text": texts["invest"], "tone": "yellow"},
    ])


def _target_input(pid: str, profile: PlanProfile, state: flow.StepState, locked: bool) -> float:
    """預備金目標（第 18.7 節）：0–24 個月、間距 0.5，預設為參考下界；改了就存進步驟狀態。"""
    target = flow.target_months(state)
    value = st.number_input(f"{_whose(profile)}預備金目標：要能撐幾個月的每月支出（生活支出＋最低還款）？", 0.0, float(flow.TARGET_MAX), float(target),
                            step=0.5, key="plan_s4_target", disabled=locked, help=TARGET_NOTE)
    if not locked and float(value) != float(target):
        try:
            flow.set_emergency_target(pid, float(value))
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            st.rerun()
    return target


def emergency_status(summary: dict, target: float) -> dict:
    """預備金目標換算成金額（決策 D-141）：每月支出（生活支出＋最低還款）、目標金額、目前流動存款與還差多少。"""
    months = summary["emergency_months"]
    liquid = summary["liquid_assets"]
    outflow = summary["outflow"]  # 直接用摘要的每月支出；不要用四捨五入過的月數反推（41,999 的錯誤）
    goal_amount = round(outflow * target)
    return {"months": months, "liquid": liquid, "outflow": outflow, "goal_amount": goal_amount,
            "gap": max(0, goal_amount - liquid), "reached": months is not None and months >= target}


def _emergency_line(status: dict, monthly: int, target_month: int | None, target: float,
                    whose: str = "你的") -> str:
    """預備金目標與「每月存預備金」的關係（一句話）：已經達到、第幾個月達到，或期間內達不到。"""
    if status["reached"]:
        return (f"✅ 目前的存款已經達到{whose}目標 {target:g} 個月，預備金可以填 0，"
                "把錢放到目標儲蓄或投資；想多存一點也可以。")
    gap = f"還差 {money(status['gap'])}"
    if monthly <= 0:
        return f"⚠️ {gap}，但這個方案每月存預備金 0 元，預備金不會增加。"
    if target_month is None:
        return f"⚠️ {gap}；每月存 {money(monthly)}，在試算期間內達不到{whose}目標。"
    return f"📅 {gap}；每月存 {money(monthly)}，**第 {target_month} 個月**達到{whose}目標 {target:g} 個月。"


USER_NAME = "我的方案"
ALT_SOURCE = {"llm": "AI 依{whose}資產與負債提出", "rule": "AI 暫時無法使用，由系統依{whose}資料配出"}


def _user_editor(pid: str, profile: PlanProfile, state: flow.StepState, summary: dict, locked: bool) -> float:
    """「你的方案」（方案槽 1）：預備金目標與三個用途的金額放在一起（決策 D-139、D-141），存檔後自動請 AI 提出對照方案。

    回傳預備金目標月數。
    """
    surplus = summary["surplus"]
    existing = flow.user_scenario(pid)
    start = existing["allocation"] if existing else flow.default_allocation(profile)
    st.subheader("你的方案")
    if existing is None:
        st.caption("起始金額依你的排序試算（沒有排序時平均分配），不是推薦，你可以自由調整。"
                   f"存好之後，{ai_name(profile)}會依{_whose(profile)}資產與負債提出一個對照方案給你比較取捨。")
    rules = service.rules()
    name = st.text_input("方案名稱", value=existing["name"] if existing else USER_NAME, max_chars=flow.NAME_MAX,
                         key="plan_s4_name_1")
    with st.container(border=True):
        st.markdown("**🛟 預備金**：先決定目標，再決定每月存多少")
        target = _target_input(pid, profile, state, locked)
        status = emergency_status(summary, target)
        now = "—" if status["months"] is None else f"{status['months']:.1f} 個月"
        st.caption(f"每月支出（生活支出＋最低還款）約 {money(status['outflow'])} × {target:g} 個月 = 目標金額 {money(status['goal_amount'])}；"
                   f"目前流動存款 {money(status['liquid'])}（可撐 {now}）。")
        emergency = money_input("每月存預備金", int(start.emergency), "plan_s4_1_emergency", max_value=surplus,
                                disabled=locked, help=slot_help(profile)["emergency"])
        line = st.empty()
    slots = [k for k in shown_slots(profile, [existing] if existing else None) if k != "emergency"]
    values = {"emergency": emergency}
    cols = st.columns(len(slots))
    for col, key in zip(cols, slots):
        with col:
            values[key] = money_input(f"每月{ALLOCATION_LABELS[key]}", int(getattr(start, key)), f"plan_s4_1_{key}",
                                      max_value=surplus, disabled=locked, help=slot_help(profile)[key])
    allocation = Allocation(**values)
    total = allocation.total()
    st.progress(min(1.0, total / calc.allocatable(profile, rules)), text=progress_text(profile, total))
    errors = calc.validate_allocation(profile, allocation, rules)
    for e in errors:
        st.warning(e)
    target_month = None
    if not errors:
        preview = calc.scenario_metrics(profile, allocation, rules, flow._horizon(), None, target,
                                        calc.reserved_amount(profile)).data
        target_month = preview["target_month"]
        checks = calc.requirement_checks(profile, allocation, rules, None, preview["goals"])
        if checks:
            st.markdown(f"**{profile.owner}的要求**（不符合也可以存，由你決定）  \n{requirement_lines(checks)}")
    line.markdown(_emergency_line(status, allocation.emergency, target_month, target, _whose(profile)))
    changed = existing is None or existing["allocation"] != allocation or existing["name"] != (name or USER_NAME)
    if st.button("存好我的方案" if existing is None else "更新我的方案", key="plan_s4_save", type="primary",
                 disabled=bool(errors) or locked or not changed):
        try:
            flow.save_scenario(pid, flow.USER_SLOT, allocation, name or USER_NAME)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            st.rerun()
    return target


def contrast_note(profile: PlanProfile) -> str:
    """對照方案的說明：只供比較取捨，不是推薦，也不是候選方案（architecture_client.md 第 11.2 節）。"""
    if profile.is_client:
        return f"對照方案只供比較取捨，不是推薦，也不是候選方案；{profile.owner}會採用你提出的方案。"
    return "對照方案只供比較取捨，不是推薦；最後由你決定採用自己的方案。"


def propose_label(profile: PlanProfile) -> str:
    """第 4 步的決定按鈕：客戶模式「向{客戶}提出這個方案」，self「決定採用這個方案」。"""
    return f"向{profile.owner}提出這個方案" if profile.is_client else "決定採用這個方案"


def adopted_text(profile: PlanProfile) -> str:
    """按下決定按鈕後的提示：客戶一律採用（不符合要求也採用，只反映在評分）。"""
    return f"{profile.owner}採用了你的方案。" if profile.is_client else "你決定採用這個方案。"


def propose_disabled(items: list[dict], locked: bool) -> bool:
    """決定按鈕是否停用：已鎖定、還沒有對照方案，或你的方案已經採用且沒有再改過。"""
    own = next((s for s in items if s["role"] == "own"), None)
    has_contrast = any(s["role"] == "contrast" for s in items)
    return locked or own is None or not has_contrast or bool(own["chosen"])


def compare_label(scenario: dict) -> str:
    """比較表的欄名：「你的方案：…」或「對照方案：…」。"""
    return f"{'你的方案' if scenario['role'] == 'own' else '對照方案'}：{scenario['name']}"


def _alt_section(pid: str, profile: PlanProfile, locked: bool) -> None:
    """督導／教練的「對照方案」（方案槽 2）：你的方案存好或改過後自動產生；可以請 AI 重新提出。

    對照方案只供比較取捨，不是推薦、也不是候選方案，畫面上沒有選它的按鈕（architecture_client.md 第 11.2 節）。
    """
    from shared import entry

    if flow.user_scenario(pid) is None:
        return
    if flow.alt_needed(pid):
        result = run_with_progress(lambda: entry.plan_alt_scenario(pid), ALT_STAGES, expected=8)
        if result is None or result.get("error"):
            st.warning((result or {}).get("error") or "暫時無法產生對照方案，請重新整理後再試。")
            return
        st.rerun()
    alt = flow.load_state(pid)[1].alt_scenario or {}
    scenario = next((s for s in flow.scenarios(pid) if s["slot"] == flow.ALT_SLOT), None)
    if scenario is None:
        return
    st.subheader(f"{ai_name(profile)}的對照方案：{scenario['name']}")
    st.markdown(contrast_note(profile))
    st.caption(ALT_SOURCE.get(alt.get("by", "rule"), ALT_SOURCE["rule"]).format(whose=_whose(profile)) + "。")
    st.markdown("、".join(f"{ALLOCATION_LABELS[k]} {v:,} 元" for k, v in scenario["allocation"].model_dump().items()
                         if v))
    if alt.get("note"):
        st.info(group_digits(alt["note"]))
    left = flow.alt_reruns_left(pid)
    if st.button(f"請 AI 重新提出對照方案（還可以 {left} 次）", key="plan_s4_alt_rerun", disabled=locked or left <= 0):
        result = run_with_progress(lambda: entry.plan_alt_scenario(pid), ALT_STAGES, expected=8)
        if result and result.get("error"):
            st.warning(result["error"])
        else:
            st.rerun()


ALT_STAGES = ["讀取指標、目標與你的方案…", "AI 正在設計對照方案…", "程式檢查比例、可行性與說明…",
              "計算兩個方案的比較指標…"]


def step4(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 4：你設計一個方案、督導／教練提出對照方案，用同一組指標比較取捨，最後只決定你自己的方案（第 11 節；不評好壞）。

    客戶模式按「向{客戶}提出這個方案」、self 按「決定採用這個方案」（flow.propose_own），之後前往第 5 步寫規劃書；
    取捨由規劃師自己先寫，這一頁不顯示 AI 整理的取捨。
    """
    back_button(pid, 4)
    st.header("④ 方案試算與比較")
    locked = flow.life_locked(pid)
    if locked:
        st.info(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {flow.display_no(flow.LIFE_STEP)} 步重新開始模擬。")
    summary = service.summary(profile).data
    surplus = summary["surplus"]
    if surplus <= 0:
        st.error(f"{profile.owner}的每月結餘是 {money(surplus)}，沒有可以分配的錢。" if profile.is_client
                 else f"每月結餘是 {money(surplus)}，要先回到第 2 步調整收支。")
        return
    st.markdown(f"{surplus_line(profile)}{ai_name(profile)}會依{_whose(profile)}資產與負債提出一個對照方案，讓你看出取捨；"
                f"最後{'提出' if profile.is_client else '採用'}的是你自己的方案。")
    if profile.priority_ranking:
        st.caption("你的排序：" + " → ".join(PRIORITY_LABELS[k] for k in profile.priority_ranking))
    slot_cards(profile)
    target = _user_editor(pid, profile, state, summary, locked)
    _assumptions(profile, target)
    _alt_section(pid, profile, locked)
    items = flow.scenarios(pid)
    if not items:
        return
    rules = service.rules()
    st.subheader("方案比較")
    st.caption("同一組指標，全部由系統計算；不排名、不標好壞。對照方案只用來看出取捨。")
    labeled = [{**s, "name": compare_label(s)} for s in items]
    st.dataframe(_compare_table(labeled, shown_slots(profile, items), _whose(profile)), use_container_width=True,
                 height="content")        # 全部展開，不用在表格裡捲動
    requirements = requirement_table(labeled)
    if requirements:
        st.markdown(requirements)
    for s in items:
        for hint in s["hints"]:
            st.info(f"{s['name']}：{hint}")
    for w in flow.scenario_warnings(pid):
        st.warning(w)
    if len(items) < rules.scenario_min:
        st.info("等對照方案產生後，就可以比較取捨，再" + (f"向{profile.owner}提出你的方案。" if profile.is_client
                                                        else "決定採用你的方案。"))
        return
    own = next((s for s in items if s["role"] == "own"), None)
    if own is not None and own["chosen"]:
        st.success(adopted_text(profile))
    if st.button(propose_label(profile), key="plan_s4_propose", type="primary", disabled=propose_disabled(items, locked)):
        try:
            flow.propose_own(pid)
        except flow.StepError as exc:
            st.error(str(exc))
        else:
            _flash("success", adopted_text(profile))
            _reset_nav()               # 前往第 5 步；不自動請教練說話，讓玩家先寫自己的理由
            st.rerun()
    if 4 not in state.completed:
        return
    if st.button(f"下一步：{flow.step_title(5, profile.is_client)}", key="plan_s4_next", type="primary"):
        _go_next(pid, 5)


GOAL_OTHER = "其他（自己寫）"
GRADE_STAGES = ["檢查理由裡的數字有沒有出現在報告中…", "AI 正在讀你的理由…", "整理評分與回饋…"]
COMPARE_STAGES = ["比較你選的方案和另一個方案…", "AI 正在整理這個方案的取捨…", "程式檢查文字中的數字…"]


def plan_summary_cards(profile: PlanProfile, chosen: dict) -> None:
    """規劃書的重點：每月分配、預備金與目標、客戶要求（數字都由程式計算）。"""
    m = chosen["metrics"] or {}
    rows = [f"{ALLOCATION_LABELS[k]} {money(v)}" for k, v in chosen["allocation"].model_dump().items() if v]
    reserved = calc.reserved_spent(service.summary(profile).data["surplus"], chosen["allocation"],
                                   calc.reserved_amount(profile))
    if reserved:
        rows.append(f"留給{reserve_use(client_for(profile))} {money(reserved)}")
    reach = [f"{_whose(profile)}預備金目標 {m['target_months']:g} 個月：{_month(m.get('target_month'))}"] if m else []
    reach += [f"{g['name']}：{_month(g['reach_month'])}（期限第 {g['deadline']} 個月）" for g in m.get("goals", [])]
    cards = [{"title": f"💰 每月分配（{chosen['name']}）", "text": "\n".join(rows), "tone": "blue"},
             {"title": "🎯 什麼時候達成", "text": "\n".join(reach) or "—", "tone": "green"}]
    if chosen["requirements"]:
        cards.append({"title": f"📋 {profile.owner}的要求", "tone": "yellow",
                      "text": "\n".join(f"{MET_TEXT[c['met']]}：{c['text']}" for c in chosen["requirements"])})
    info_cards(cards)


def _goal_text(profile: PlanProfile, picked: str, other: str) -> str:
    """目標文字：選檔案中的目標時由程式組成「名稱：金額 元，n 個月內」（決策 D-89）；選「其他」時用說明。"""
    goal = next((g for g in profile.goals if g.name == picked), None)
    return other.strip() if goal is None else f"{goal.name}：{goal.amount:,} 元，{goal.months} 個月內"


def reason_form(pid: str, profile: PlanProfile, state: flow.StepState, scenario_name: str) -> None:
    """三欄理由：目標、為什麼選這個方案、接受的取捨；送出後由評分員評分（AI 無法使用時用規則評分）。"""
    from shared import entry

    prior = {k: str((state.reason_struct or {}).get(k) or "") for k in flow.REASON_FIELDS}
    reasons = flow.risk_note_required(pid)
    if reasons:
        st.info("、".join(reasons) + "。請在「接受的取捨」說明怎麼承擔這個風險，例如遇到突發支出時怎麼辦。")
    names = [g.name for g in profile.goals]
    picked_before = next((n for n in names if prior["goal"].startswith(f"{n}：")), GOAL_OTHER if prior["goal"] else None)
    options = [*names, GOAL_OTHER]
    picked = st.selectbox(f"① 目標：這份規劃要幫{profile.owner}達成什麼？" if profile.is_client else "① 目標：這份規劃要達成什麼？",
                          options, index=options.index(picked_before) if picked_before else 0, key="plan_s5_goal_pick")
    other = ""
    if picked == GOAL_OTHER:
        other = st.text_input("目標的說明", value=prior["goal"] if picked_before == GOAL_OTHER else "", max_chars=100,
                              placeholder="例如：一年內存到 5 萬元的旅遊基金", key="plan_s5_goal")
    with st.form("plan_s5_form"):
        why = st.text_area(f"② 為什麼選「{scenario_name}」？", value=prior["scenario_why"], max_chars=200, key="plan_s5_why",
                           placeholder="可以引用第 3 步報告中的數字，例如：預備金只能撐 1.8 個月，所以先補預備金")
        tradeoff = st.text_area(f"③ 接受的取捨：這個方案讓{profile.owner}放棄了什麼，或要承擔什麼風險？" if profile.is_client
                                else "③ 接受的取捨：這個方案放棄了什麼，或要承擔什麼風險？",
                                value=prior["tradeoff"], max_chars=flow.TRADEOFF_MAX, key="plan_s5_tradeoff")
        sent = st.form_submit_button("送出理由", type="primary")
    if not sent:
        return
    fields = {"goal": _goal_text(profile, picked, other), "scenario_why": why, "tradeoff": tradeoff}
    errors = flow.validate_reason(fields)
    if errors:
        st.error(errors[0])
        return
    grade = run_with_progress(lambda: entry.plan_grade_reason(pid, fields), GRADE_STAGES, expected=6)
    try:
        flow.submit_reason(pid, fields, grade)
        flow.go_to(pid, 5)             # 留在這一步看回饋（重新整理或問教練時也是第 5 步），按「下一步」才前往模擬
    except (flow.StepError, VersionConflict) as exc:
        st.error(str(exc))
    else:
        st.rerun()


def reason_result(pid: str, state: flow.StepState) -> None:
    """送出之後：評分與回饋，再把你寫的取捨和 AI 的對照並列（只供對照，不評對錯）。"""
    from shared import entry

    struct, grade = state.reason_struct or {}, state.reason_grade or {}
    st.subheader("你的理由與回饋")
    st.markdown(f"- **{flow.REASON_LABELS['goal']}**：{struct.get('goal', '')}\n"
                f"- **{flow.REASON_LABELS['scenario_why']}**：{struct['scenario_why']}".replace("$", "\\$"))
    if grade:
        st.markdown(f"**評分**：目標 {grade.get('goal', 0)}/2、數字 {grade.get('numbers', 0)}/2、"
                    f"取捨 {grade.get('tradeoff', 0)}/2")
        st.info(group_digits(grade.get("feedback", "")))
        st.caption(("由 AI 依評分表評分" if grade.get("by") == "llm" else "AI 暫時無法使用，由系統依規則評分")
                   + "；理由中的數字：" + ("✓ 已在報告中找到" if struct.get("number_verified") else "沒有在報告中找到"))
    draft = flow.current_tradeoff_draft(pid)
    if draft is None:
        draft = run_with_progress(lambda: entry.plan_tradeoff_draft(pid), COMPARE_STAGES, expected=6)
    draft = draft or {}
    info_cards([
        {"title": "✏️ 你寫的取捨", "text": struct.get("tradeoff", ""), "tone": "blue"},
        {"title": "🤖 AI 的對照", "text": group_digits(draft.get("text") or "暫時無法整理這個方案的取捨。"), "tone": "yellow",
         "ref": ("AI 依系統數字整理" if draft.get("by") == "llm" else "AI 暫時無法使用，由系統依兩個方案的比較整理")
                + "；看看有沒有漏掉的地方，不是標準答案。"},
    ])


def step5(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 5：客戶模式「規劃建議書」、self「我的規劃書」（flow.step_title）。

    先寫三欄理由並送出，之後才顯示評分與 AI 的對照（docs/spec/architecture_client.md 第 3 節第 4 點、第 11.2 節）。
    """
    back_button(pid, 5)
    st.header(f"⑤ {flow.step_title(5, profile.is_client)}")
    locked = flow.life_locked(pid)
    if locked:
        st.info(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {flow.display_no(flow.LIFE_STEP)} 步重新開始模擬。")
    chosen = flow.chosen_scenario(pid)
    if chosen is None:
        st.warning(f"請先在第 4 步{'向' + profile.owner + '提出' if profile.is_client else '決定採用'}你的方案。")
        return
    plan_summary_cards(profile, chosen)
    text = flow.plan_markdown(flow.plan_document(pid), state.reason_struct)
    with st.expander("看完整的規劃書"):
        st.markdown(text.replace("$", "\\$"))
    if flow.reason_submitted(state):
        reason_result(pid, state)
        if not locked:
            with st.expander("修改理由，重新送出"):
                reason_form(pid, profile, state, chosen["name"])
    elif locked:
        st.caption("這份規劃開始模擬前沒有寫理由。")
    else:
        st.subheader("為什麼這樣安排？")
        st.caption("先寫下你自己的想法；送出後會看到回饋，以及 AI 對這個方案取捨的整理。")
        if 5 in state.completed:
            st.info("這份規劃是改版前的進度，當時略過了規劃書。你可以補寫，也可以直接前往模擬財務人生。")
        reason_form(pid, profile, state, chosen["name"])
    st.download_button("下載規劃書（Markdown）", text, file_name="my_plan.md", mime="text/markdown", key="plan_s5_download")
    label = "前往模擬財務人生" if locked else "下一步：開始模擬財務人生"
    if 5 in state.completed and st.button(label, key="plan_s5_next", type="primary"):
        _go_next(pid, flow.LIFE_STEP)


def step6(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """步驟 6：模擬財務人生（ui/life_page.py）。"""
    from ui import life_page

    back_button(pid, flow.LIFE_STEP)
    life_page.render(pid, profile, state)


# ---------------------------------------------------------------- 其他頁面


def learning_page(pid: str, state: flow.StepState) -> None:
    """學習角落：目前步驟的推薦教材。"""
    back_to_step(pid, state, "learning")
    st.header("學習角落")
    for doc in learning.docs_for_step(state.step):
        with st.expander(doc.title):
            st.markdown(doc.body.replace("$", "\\$"))


# 存取紀錄的讀取者（docs/spec/architecture_client.md 第 2.1 節）；沒有列出的值照原樣顯示
CALLER_LABELS = {
    "coordinator": "系統（回答前先查）", "intake": "資料蒐集員", "report_writer": "報告撰寫員",
    "alt_planner": "方案設計員", "tradeoff_writer": "取捨草擬員", "plan_grader": "評分員", "life_reviewer": "年終評等",
    "meeting_brief": "會議摘要員",
}


def caller_label(caller: str, client: bool = False) -> str:
    """存取紀錄中讀取者的中文名稱；client 為是否替客戶規劃（教練改稱督導）。"""
    if caller == "agent":
        return coach_name(client)
    return CALLER_LABELS.get(caller, caller)


def privacy_page(pid: str, state: flow.StepState) -> None:
    """資料與隱私：同意項目、匯出、刪除與 AI 讀取紀錄。"""
    back_to_step(pid, state, "privacy")
    st.header("資料與隱私")
    profile = service.require_profile(pid)
    whose = "我的" if not profile.is_client else f"{profile.owner}的"
    st.warning("這份規劃以網址中的代碼辨認，請不要把這個頁面的網址分享給別人。")
    consents = service.consents(pid)
    allow = st.toggle(f"允許 AI {coach_name(profile.is_client)}讀取{whose}原始金額（關閉時只給它算好的比率與指標）", value=consents[service.CONSENT_RAW],
                      key="plan_consent_raw")
    if allow != consents[service.CONSENT_RAW]:
        service.set_consent(pid, service.CONSENT_RAW, allow)
        st.rerun()
    st.download_button(f"匯出{whose}規劃檔（JSON，未加密，請妥善保管）",
                       json.dumps(service.export_data(pid), ensure_ascii=False, indent=2), file_name="finlit_plan.json",
                       mime="application/json", key="plan_export")
    st.subheader("AI 讀過哪些資料")
    access = flow.db.list_plan_access(pid)
    if access:
        st.dataframe(pd.DataFrame([{"時間": a["created_at"], "讀取者": caller_label(a["caller"], profile.is_client), "工具": a["tool"],
                                    "等級": a["level"], "欄位": "、".join(a["fields"]), "用途": a["purpose"] or ""} for a in access]),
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
COACH_OPEN = "plan_coach_open"
# MCP 工具的中文名稱（「查看依據」用）；沒有列出的工具只顯示工具名稱
TOOL_LABELS = {
    "get_plan_summary": "財務摘要", "validate_plan_profile": "資料完整度檢查", "get_fact_sheet": "客戶資料表",
    "try_allocation": "分配試算", "get_plan_scenarios": "方案比較", "get_plan_raw": "原始金額",
    "propose_plan_update": "提出修改建議", "plan_cashflow": "收支試算", "plan_emergency_fund": "預備金試算",
    "plan_debt_payoff": "還款試算", "plan_variance": "計畫與實際的差異", "get_plan_step": "目前的步驟",
    "get_life_month": "模擬的月紀錄", "get_life_day": "模擬的每日紀錄", "get_behaviors": "行為紀錄",
    "get_life_review": "年終盤點", "replay_counterfactual": "平行人生重跑", "search_docs": "知識庫搜尋",
    "get_chunk": "知識庫原文", "check_claim": "說法查證", "fv_monthly": "定期投入試算",
    "required_annual_rate": "所需報酬率試算", "annualized_return": "年化報酬試算", "recovery_gain": "回本漲幅試算",
    "trade_cost": "交易成本試算", "get_quarter_review": "讀取季度檢討",
}
TOOL_STATUS = {"ok": "成功", "failed": "失敗", "snapshot": "離線資料"}


def ask_coach(trigger: str, message: str) -> None:
    """打開教練面板，並請教練在下一次重新執行時回覆（步驟送出作答後呼叫）。"""
    st.session_state[COACH_OPEN] = True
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
            "citations": [f"[{c.no}] {c.title}" for c in reply.citations],
            # 開場評語的快取可能是舊版的 PlanReply，沒有 tools 欄位
            "tools": [t.model_dump() for t in getattr(reply, "tools", [])]}


def _render_message(msg: dict) -> None:
    """畫出一則對話；教練的回答附上「查看依據」與固定揭露。"""
    with st.chat_message(msg["role"]):
        text = group_digits(msg["content"]) if msg["role"] == "assistant" else msg["content"]
        st.markdown(text.replace("$", "\\$"))
        if msg["role"] != "assistant":
            return
        if msg.get("ok", True):
            _evidence(msg)
        st.caption(COACH_DISCLOSURE)


def tool_line(tool: dict) -> str:
    """「查看依據」裡的一個工具：中文名稱、工具名稱、Server 與狀態。"""
    name = TOOL_LABELS.get(tool["tool"])
    shown = f"{name} `{tool['tool']}`" if name else f"`{tool['tool']}`"
    return f"- {shown}（{tool['server']}）：{TOOL_STATUS.get(tool['status'], tool['status'])}"


def _evidence(msg: dict) -> None:
    """「查看依據」：查核結果、用到的 MCP 工具、計算式與引用來源（docs/spec/architecture_client.md 第 7 節第 2 點）。"""
    numbers, checked = msg.get("numbers") or 0, msg.get("checked") or 0
    label = "🔎 查看依據"
    if numbers:
        label += f"（{'✓' if checked == numbers else '⚠️'} 數字已查核 {checked}/{numbers}）"
    with st.expander(label):
        result = f"{numbers} 個數字中有 {checked} 個通過查核" if numbers else "這則回答沒有需要查核的數字"
        source = "改用系統範本回答" if msg.get("fallback") else "由 AI 撰寫，沒有改用範本"
        st.markdown(f"**查核結果**：{result}；{source}。")
        tools = msg.get("tools")
        if tools:
            st.markdown("**用到的 MCP 工具**  \n" + "\n".join(tool_line(t) for t in tools))
        else:
            st.markdown("**用到的 MCP 工具**：" + ("沒有" if tools is not None else "這則回答沒有留下工具紀錄"))
        if msg.get("formulas"):
            lines = [f"- **{f['name']}** = {f['formula']}" + (f" = {f['substituted']}" if f.get("substituted") else "")
                     for f in msg["formulas"]]
            st.markdown("**計算式**  \n" + "\n".join(lines))
        elif numbers:
            st.caption("數字來自理財檔案的資料或本輪的計算工具。")
        if msg.get("citations"):
            st.markdown("**引用來源**  \n" + "\n".join(f"- 📖 {cite}" for cite in msg["citations"]))


def _allocation_card(pid: str) -> None:
    """督導提議調整「我的方案」的每月分配：所有提議合併成一張卡，確認後存回方案；不可行時說明原因、不套用。"""
    proposal = flow.allocation_proposal(pid)
    if proposal is None:
        return
    before, after = proposal["before"].model_dump(), proposal["after"].model_dump()
    with st.container(border=True):
        st.markdown(f"**{coach_name(True)}提議調整「{proposal['name']}」的每月分配**")
        st.markdown("\n".join(f"- {ALLOCATION_LABELS[k]}：{money(before[k])} → **{money(after[k])}**"
                              for k in after if after[k] != before[k]) or "- 和目前的方案相同")
        st.caption("理由：" + "；".join(dict.fromkeys(c["reason"] for c in proposal["changes"])))
        for error in proposal["errors"]:
            st.caption(f"⚠️ 現在還不能套用：{error}")
        c1, c2 = st.columns(2)
        if c1.button("確認", key="plan_alloc_ok", type="primary"):
            try:
                flow.decide_allocation(pid, True)
            except (flow.StepError, VersionConflict) as exc:
                st.error(str(exc))
            else:
                for key in [k for k in st.session_state if str(k).startswith("plan_s4_1_")]:
                    del st.session_state[key]              # 第 4 步的輸入框改成新的金額
                if flow.load_state(pid)[1].chosen_scenario_id is None:
                    _flash("success", "已更新你的方案。請在第 4 步重新比較取捨，再提出你的方案。")
                _reset_nav()
                st.rerun()
        if c2.button("不要", key="plan_alloc_no"):
            flow.decide_allocation(pid, False)
            st.rerun()


def _pending_cards(pid: str) -> None:
    """AI 提出、等待使用者確認的變更；客戶的資料唯讀：只有方案的分配可以確認，改版前留下的資料變更只能取消。"""
    read_only = service.require_profile(pid).is_client
    coach = coach_name(read_only)
    if read_only:
        _allocation_card(pid)
    for change in service.pending_changes(pid):
        if read_only and flow.is_allocation_field(change["field"]):
            continue
        with st.container(border=True):
            st.markdown(f"**{coach}建議修改** `{change['field']}` → **{change['value']:,}**")
            st.caption(f"理由：{change['reason']}")
            c1, c2 = st.columns(2)
            if read_only:
                st.caption(f"{service.CLIENT_READ_ONLY}，這筆舊的建議只能取消。")
            elif c1.button("確認", key=f"plan_change_ok_{change['id']}", type="primary"):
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

    label = message if trigger == "chat" else {"step_opening": f"（請{coach_name(_is_client(pid))}說明這一步）",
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
[class*="st-key-plan_chat_box"] [data-testid="stChatMessage"] { width: auto; max-width: 85%; }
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
    """AI 教練面板：待確認的變更、說明按鈕，接著是固定高度的對話框，輸入框緊接在下方（新的回答串流在框內最下方）。

    待確認的變更數量會變，放在自己的容器裡，後面的輸入框位置才不會移動（位置移動時瀏覽器會清掉還沒送出的文字）。
    """
    messages: list[dict] = st.session_state.setdefault(f"plan_chat_{pid}", [])
    with st.container():
        _pending_cards(pid)
    pending = st.session_state.pop("plan_coach_trigger", None)
    coach = coach_name(profile.is_client)
    opening = st.button(f"請{coach}說明這一步", key="plan_coach_opening")
    chat = chat_box("coach")
    question = st.chat_input(f"問{coach}…", key="plan_chat_input")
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


# 圓形按鈕與面板固定在右下角。Streamlit 沒有把主題顏色放進 CSS 變數，但 .stApp 會依主題設定 color-scheme，
# 所以用 light-dark() 取兩種主題的底色。z-index 低於 Streamlit 的頂端列與側欄，手機上打開側欄時不會被蓋住。
# 主要內容下方留白，捲到最底時按鈕不會擋住內容；對話框隨視窗高度縮短，輸入框一直看得到。
COACH_CSS = """<style>
[data-testid="stMainBlockContainer"] { padding-bottom: 8rem; }
div:has(> .st-key-coach_slot) { position: absolute; }
.st-key-coach_fab { position: fixed; right: 1.5rem; bottom: 1.5rem; width: 4.5rem; z-index: 1001; }
.st-key-coach_fab button {
  width: 4.5rem; height: 4.5rem; min-height: 4.5rem; padding: 0.25rem; border-radius: 50%;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.3);
}
.st-key-coach_fab button > div, .st-key-coach_fab button > div > span { flex-direction: column; gap: 0; }
.st-key-coach_fab button [data-testid="stIconEmoji"] { font-size: 1.5rem; }
.st-key-coach_fab button p { font-size: 0.75rem; line-height: 1.2; white-space: nowrap; }
.st-key-coach_panel {
  position: fixed; right: 1.5rem; bottom: 7rem; z-index: 1000; box-sizing: border-box;
  width: min(27rem, calc(100vw - 3rem)); max-height: calc(100dvh - 11.5rem); overflow-y: auto;
  padding: 0.75rem 1rem 1rem; gap: 0.6rem; border-radius: 1rem; border: 1px solid rgba(128, 128, 128, 0.4);
  background-color: light-dark(#ffffff, #0e1117); box-shadow: 0 8px 30px rgba(0, 0, 0, 0.3);
}
.st-key-coach_panel div:has(> .st-key-plan_chat_box_coach) {
  --chat-height: clamp(8rem, calc(100dvh - 25.5rem), 30rem);
  flex: 0 0 var(--chat-height) !important; height: var(--chat-height) !important; min-height: 0;
}
.st-key-coach_panel [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarAssistant"]) {
  max-width: 100%; margin-right: 0 !important;
}
@media (max-width: 640px) {
  .st-key-coach_fab { right: 1rem; bottom: 1rem; }
  .st-key-coach_panel { right: 0.75rem; bottom: 6.25rem; width: calc(100vw - 1.5rem); }
}
</style>"""


def toggle_coach() -> None:
    """展開或收起教練面板。"""
    st.session_state[COACH_OPEN] = not st.session_state.get(COACH_OPEN, False)


def floating_coach(pid: str, profile: PlanProfile, state: flow.StepState) -> None:
    """右下角的教練：圓形按鈕，按了展開浮動面板（docs/spec/architecture_client.md 第 7 節第 1 點）。

    在模擬財務人生的 fragment 之外，自動前進時不會重畫；整頁重跑時位置與 key 都不變，瀏覽器保留還沒送出的文字。
    """
    st.html(COACH_CSS)
    _prefetch(pid, state.step)
    is_open = st.session_state.get(COACH_OPEN, False)
    waiting = len(service.pending_changes(pid))
    with st.container(key="coach_fab"):
        name = coach_name(profile.is_client)
        label = f"收起{name}" if is_open else (f"待確認 {waiting}" if waiting else f"問{name}")
        st.button(label, key="plan_coach_toggle", icon=":material/close:" if is_open else "🤖", type="primary",
                  on_click=toggle_coach)
    if is_open:
        with st.container(key="coach_panel"):
            with st.container(key="coach_head", horizontal=True, vertical_alignment="center",
                              horizontal_alignment="distribute"):
                st.markdown(f"#### 🤖 AI {name}")
                st.button("✕ 關閉", key="plan_coach_close", on_click=toggle_coach)
            coach_panel(pid, profile, state)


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
            reply = run_with_progress(lambda: entry.plan_intake(pid, session_id, question, history),
                                      ["讀取你說的內容…", "AI 把內容整理成資料確認表的項目…", "檢查金額與項目是否合理…",
                                       "準備回覆…"], expected=6)
            messages.append({"role": "user", "content": question})
            messages.append({"role": "assistant", "content": reply.text, "applied": reply.applied})
            st.rerun()


def _pending_cards_hint(pid: str) -> None:
    """本輪有新的待確認變更時，提醒使用者在上方確認。"""
    if service.pending_changes(pid):
        st.info(f"{coach_name(_is_client(pid))}提出了變更，請在上方確認或拒絕。")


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
    """理財規劃練習室的進入點（app.py 呼叫）。

    教練的容器最先建立、最後才填內容：它在畫面上永遠是第一個元素，上方有沒有提示或捲動的腳本都不影響它的位置，
    整頁重跑時瀏覽器才會保留輸入框裡還沒送出的文字；教練回答（可能要幾秒）也不會擋住主要內容。
    """
    purge_once()
    coach_slot = st.container(key="coach_slot")
    run_scroll_top()             # 換步驟後捲回頂端（決策 D-145），在產生報告等耗時的內容之前送出
    pid = _pid()
    if pid is None:
        start_page()
        return
    profile = service.require_profile(pid)
    _, state = flow.load_state(pid)
    page = sidebar(profile, state)
    _show_flash()
    step = None if page in PAGES_EXTRA else flow.visible_step(int(page), state.completed)
    if step is not None:
        st.markdown(f":material/flag: **現在要做的事**：{step_hint(pid, step)}")
    if page == "學習角落":
        learning_page(pid, state)
    elif page == "資料與隱私":
        privacy_page(pid, state)
    elif step == 2 and profile.is_client:
        step2_client(pid, profile, state)
    elif step == 2:
        main, side = st.columns([3, 2], gap="large")      # 資料蒐集員是這一步的主要內容，留在頁面裡
        with main:
            step2(pid, profile, state)
        with side:
            intake_panel(pid, profile, state)
    else:
        {1: lambda: step1(pid, profile, state), 3: lambda: step3(pid, profile, state), 4: lambda: step4(pid, profile, state),
         5: lambda: step5(pid, profile, state), 6: lambda: step6(pid, profile, state)}[step]()
    with coach_slot:
        floating_coach(pid, profile, state)
