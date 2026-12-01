"""理財規劃的步驟狀態機、規則評分與月份推進（docs/spec/architecture_plan.md 第 7.1、7.2 節）。

- 不呼叫 LLM：沒有 AI 也能從步驟 1 走到規劃書，每月追蹤也能進行。
- 只有介面會呼叫這裡會改變狀態的函式（送出答案、推進月份）；它們不是 MCP 工具，LLM 無從呼叫。
- 步驟狀態存在 plan_sessions（樂觀鎖）；同時有兩個操作修改時，後到的丟出 VersionConflict。
"""

from itertools import combinations
from typing import Literal

from pydantic import BaseModel

from shared import db
from shared.db import VersionConflict
from shared.plan import calc, service
from shared.plan.models import ALLOCATION_LABELS, PRIORITY_LABELS, Allocation, PlanProfile
from shared.plan.personas import PlanEvent, draw_event, load_persona

STEP_TITLES: dict[int, str] = {
    1: "界定範圍", 2: "蒐集資料", 3: "財務健檢", 4: "優先順序", 5: "方案試算", 6: "我的規劃書", 7: "模擬財務人生",
}
TOPIC = "cashflow_debt"
TOPIC_LABEL = "現金流與負債管理（含緊急預備金）"
MIN_REASON_CHARS = 20
BADGE_LABELS: dict[str, str] = {
    "debt_cleared": "🏅 高利負債還清", "emergency_3": "🛟 預備金滿 3 個月", "emergency_6": "🛡️ 預備金滿 6 個月",
    "streak_3": "📅 連續月結 3 個月",
}
# 第 3 步「最大的問題」的關鍵字
ITEM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "high_interest_debt": ("卡債", "信用卡", "循環", "高利", "利息", "欠款", "負債"),
    "emergency_fund": ("預備金", "緊急", "存款不夠", "存款太少", "沒存款", "急用", "存款只有"),
    "insurance": ("保險", "保障", "醫療險", "意外險", "壽險"),
    "goal_saving": ("儲蓄", "存錢", "目標"),
    "investing": ("投資", "ETF", "股票"),
}
CASHFLOW_KEYWORDS = ("支出", "花太多", "月光", "結餘", "儲蓄率", "收支", "存不了", "存不到")
Grade = Literal["correct", "partial", "wrong"]


class StepError(Exception):
    """步驟的操作不合法（例如還沒完成前一步、資料不完整）；訊息可以直接顯示給使用者。"""


class StepState(BaseModel):
    """一位使用者的規劃進度（存在 plan_sessions）。"""

    step: int = 1
    completed: list[int] = []
    topic: str | None = None
    problem_answer: str | None = None
    problem_grade: Grade | None = None
    ranking_attempts: list[dict] = []
    chosen_scenario_id: int | None = None
    scenario_review: dict | None = None
    reason: str | None = None
    reason_grade: dict | None = None
    month: int = 0
    income_delta: int = 0               # 調薪事件累計的每月收入增加
    badges: list[str] = []
    unlocked: bool = False
    finished: bool = False

    @property
    def max_step(self) -> int:
        """目前可以進入的最大步驟：已完成的最大步驟 + 1（最多 7）。"""
        return min(7, max(self.completed, default=0) + 1)

    @property
    def ranking_submitted(self) -> bool:
        """第 4 步是否已經送出過排序（送出後教練才可以談建議順序）。"""
        return bool(self.ranking_attempts)


# ---------------------------------------------------------------- 讀寫


def load_state(profile_id: str) -> tuple[int, StepState]:
    """讀取步驟狀態；沒有時建立。回傳（版本, 狀態）。"""
    stored = db.get_plan_session(profile_id)
    if stored is None:
        try:
            version = db.save_plan_session(profile_id, StepState().model_dump(), -1)
        except VersionConflict:
            stored = db.get_plan_session(profile_id)
        else:
            return version, StepState()
    assert stored is not None
    return stored[0], StepState(**stored[1])


def _save(profile_id: str, version: int, state: StepState) -> StepState:
    """以樂觀鎖寫回狀態。"""
    db.save_plan_session(profile_id, state.model_dump(), version)
    return state


def _complete(state: StepState, step: int) -> None:
    """把 step 標為完成，並前進到下一步。"""
    if step not in state.completed:
        state.completed = sorted(state.completed + [step])
    state.step = min(7, max(state.step, step + 1))


def _require(state: StepState, step: int) -> None:
    """確認可以操作這一步。"""
    if step > state.max_step:
        raise StepError(f"請先完成第 {state.max_step} 步「{STEP_TITLES[state.max_step]}」")


def go_to(profile_id: str, step: int) -> StepState:
    """切換到某一步（不能跳過還沒完成的步驟）。"""
    version, state = load_state(profile_id)
    if not 1 <= step <= 7:
        raise StepError("步驟必須介於 1 與 7")
    _require(state, step)
    state.step = step
    return _save(profile_id, version, state)


def life_locked(profile_id: str) -> bool:
    """模擬財務人生已開始時，計畫 v1 鎖定（第 5、6 步不能再修改）。"""
    return db.get_life_run(profile_id) is not None


def _require_unlocked(profile_id: str) -> None:
    """計畫 v1 已鎖定時丟出 StepError。"""
    if life_locked(profile_id):
        raise StepError("模擬財務人生已經開始，計畫已鎖定；要修改請先在第 7 步重新開始模擬")


def complete_life(profile_id: str) -> StepState:
    """模擬財務人生完成 12 個月：第 7 步標為完成（shared/life/service.py 呼叫）。"""
    version, state = load_state(profile_id)
    if 7 not in state.completed:
        state.completed = sorted(state.completed + [7])
    state.finished = True
    return _save(profile_id, version, state)


def reopen_life(profile_id: str) -> StepState:
    """重新開始模擬：第 7 步改回未完成。"""
    version, state = load_state(profile_id)
    state.completed = [s for s in state.completed if s != 7]
    state.finished = False
    if state.step > 7:
        state.step = 7
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 1、2


def complete_scope(profile_id: str, accepted_disclosure: bool) -> StepState:
    """步驟 1：勾選揭露並選擇主題（MVP 只有一個主題）。"""
    if not accepted_disclosure:
        raise StepError("請先閱讀並勾選服務說明與揭露")
    version, state = load_state(profile_id)
    service.set_consent(profile_id, service.CONSENT_TERMS, True)
    state.topic = TOPIC
    _complete(state, 1)
    return _save(profile_id, version, state)


def complete_data(profile_id: str) -> StepState:
    """步驟 2：檔案完整度必須為 100%。"""
    version, state = load_state(profile_id)
    _require(state, 2)
    result = service.validate(service.require_profile(profile_id)).data
    if result["completeness"] < 1:
        raise StepError("資料還不完整：" + "、".join(result["missing"]))
    _complete(state, 2)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 3：最大的問題


def grade_problem(answer: str, profile: PlanProfile) -> tuple[Grade, str]:
    """第 3 步的規則評分：是否提到建議順序的第一項（儲蓄率紅燈時，提到收支也算對）。"""
    pri = service.priorities(profile).data
    lights = service.summary(profile).data["lights"]
    top = pri["recommended"][0]
    keywords = list(ITEM_KEYWORDS[top])
    if lights["savings_rate"] == "red":
        keywords += CASHFLOW_KEYWORDS
    if any(k in answer for k in keywords):
        return "correct", f"沒錯，最需要先處理的是「{PRIORITY_LABELS[top]}」：{pri['items'][top]['reason']}。"
    urgent = [k for k in pri["recommended"][:3] if pri["items"][k]["status"] in ("urgent", "needed")]
    if any(any(word in answer for word in ITEM_KEYWORDS[k]) for k in urgent):
        return "partial", f"你提到的也很重要，但最急迫的是「{PRIORITY_LABELS[top]}」：{pri['items'][top]['reason']}。"
    return "wrong", f"再看一次儀表板的紅燈：最急迫的是「{PRIORITY_LABELS[top]}」：{pri['items'][top]['reason']}。"


def submit_problem(profile_id: str, answer: str) -> tuple[StepState, str]:
    """步驟 3：送出「最大的問題」，之後才揭曉儀表板評語。回傳（狀態, 評語）。"""
    text = answer.strip()
    if len(text) < 2:
        raise StepError("請先寫下你覺得最大的問題")
    version, state = load_state(profile_id)
    _require(state, 3)
    grade, comment = grade_problem(text, service.require_profile(profile_id))
    state.problem_answer = text[:500]
    state.problem_grade = grade
    _complete(state, 3)
    return _save(profile_id, version, state), comment


# ---------------------------------------------------------------- 步驟 4：優先順序


def grade_ranking(ranking: list[str], recommended: list[str]) -> dict:
    """比對排序：每個位置是否正確，以及兩兩順序一致的比例。"""
    if sorted(ranking) != sorted(recommended):
        raise StepError("五個項目都要排進去，而且不能重複")
    correct = [a == b for a, b in zip(ranking, recommended)]
    pos = {k: i for i, k in enumerate(recommended)}
    pairs = list(combinations(ranking, 2))
    agree = sum(1 for a, b in pairs if pos[a] < pos[b])
    return {"ranking": ranking, "correct": correct, "all_correct": all(correct),
            "pair_score": calc.ratio(agree / len(pairs))}


def submit_ranking(profile_id: str, ranking: list[str]) -> tuple[StepState, dict]:
    """步驟 4：送出排序；全部答對或送出至少 2 次即完成。回傳（狀態, 評分與逐項理由）。"""
    version, state = load_state(profile_id)
    _require(state, 4)
    pri = service.priorities(service.require_profile(profile_id)).data
    result = grade_ranking(ranking, pri["recommended"])
    result["feedback"] = [
        {"item": k, "label": PRIORITY_LABELS[k], "ok": ok, "expected_rank": pri["recommended"].index(k) + 1,
         "reason": pri["items"][k]["reason"], "status": pri["items"][k]["status"]}
        for k, ok in zip(ranking, result["correct"])
    ]
    state.ranking_attempts = state.ranking_attempts + [
        {k: result[k] for k in ("ranking", "correct", "all_correct", "pair_score")}]
    if result["all_correct"] or len(state.ranking_attempts) >= 2:
        _complete(state, 4)
    return _save(profile_id, version, state), result


# ---------------------------------------------------------------- 步驟 5：方案試算


def default_allocation(profile: PlanProfile) -> Allocation:
    """依建議順序給一個起始分配（使用者可以再調整）：結餘的 75% 給第一優先、其餘給第二優先。"""
    surplus = max(0, service.summary(profile).data["surplus"])
    order = service.priorities(profile).data["recommended"]
    slot = {"high_interest_debt": "debt_extra", "emergency_fund": "emergency", "insurance": "insurance",
            "goal_saving": "goal", "investing": "invest"}
    values = {k: 0 for k in ALLOCATION_LABELS}
    first = calc.money(surplus * 0.75)
    values[slot[order[0]]] += first
    values[slot[order[1]]] += surplus - first
    return Allocation(**values)


def save_scenario(profile_id: str, label: Literal["A", "B"], allocation: Allocation) -> dict:
    """試算一個方案並保存（同一個 label 只留最新的）；回傳試算結果與 id。"""
    _require_unlocked(profile_id)
    version, state = load_state(profile_id)
    _require(state, 5)
    profile = service.require_profile(profile_id)
    months = _months()
    try:
        result = calc.simulate(profile, allocation, months, service.rules())
    except ValueError as exc:
        raise StepError(str(exc)) from exc
    sid = db.add_plan_scenario(profile_id, label, allocation.model_dump(), result.data)
    if state.chosen_scenario_id is not None and not any(
            s["id"] == state.chosen_scenario_id for s in db.list_plan_scenarios(profile_id)):
        state.chosen_scenario_id = None
        _save(profile_id, version, state)
    return {"id": sid, "label": label, "result": result.data, "formulas": [f.model_dump() for f in result.formulas]}


def review_scenario(profile: PlanProfile, allocation: Allocation) -> dict:
    """第 5 步的規則評分：選定的方案是否違反建議順序的前面項目。"""
    pri = service.priorities(profile).data
    items = pri["items"]
    issues: list[str] = []
    if items["high_interest_debt"]["status"] == "urgent" and allocation.debt_extra == 0:
        issues.append("還有高利負債，但方案沒有安排額外還款")
    if items["emergency_fund"]["status"] == "urgent" and allocation.emergency == 0 and allocation.debt_extra == 0:
        issues.append("預備金不到 3 個月，但方案沒有安排存預備金")
    if allocation.invest > 0 and items["investing"]["status"] == "later":
        issues.append("前面還有需要先處理的項目，方案就開始投資")
    return {"ok": not issues, "issues": issues}


def choose_scenario(profile_id: str, scenario_id: int) -> tuple[StepState, dict]:
    """步驟 5：選定一個方案。回傳（狀態, 規則評分）。"""
    _require_unlocked(profile_id)
    version, state = load_state(profile_id)
    _require(state, 5)
    scenario = next((s for s in db.list_plan_scenarios(profile_id) if s["id"] == scenario_id), None)
    if scenario is None:
        raise StepError("找不到這個方案，請重新試算")
    db.choose_plan_scenario(profile_id, scenario_id)
    review = review_scenario(service.require_profile(profile_id), Allocation(**scenario["allocation"]))
    state.chosen_scenario_id = scenario_id
    state.scenario_review = review
    _complete(state, 5)
    return _save(profile_id, version, state), review


def chosen_allocation(profile_id: str) -> Allocation | None:
    """目前選定方案的分配；還沒選定時為 None。"""
    scenario = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    return None if scenario is None else Allocation(**scenario["allocation"])


# ---------------------------------------------------------------- 步驟 6：規劃書


def plan_document(profile_id: str) -> dict:
    """規劃書的內容：預算分配、里程碑與優先順序（重新以目前的檔案試算，數字一定是最新的）。"""
    profile = service.require_profile(profile_id)
    allocation = chosen_allocation(profile_id)
    if allocation is None:
        raise StepError("請先在第 5 步選定一個方案")
    summary = service.summary(profile).data
    sim = calc.simulate(profile, allocation, _months(), service.rules()).data
    reach3 = next((r["month"] for r in sim["rows"] if (r["emergency_months"] or 0) >= 3), None)
    return {
        "name": profile.display_name, "summary": summary, "allocation": allocation.model_dump(),
        "priorities": service.priorities(profile).data["recommended_labels"],
        "milestones": {"high_interest_free_month": sim["high_interest_free_month"], "emergency_3_month": reach3,
                       "net_worth_end": sim["net_worth_end"], "interest_paid_total": sim["interest_paid_total"]},
        "months": sim["months"],
    }


def plan_markdown(doc: dict, reason: str | None = None) -> str:
    """把規劃書排成 Markdown（給使用者下載；決策 D-05）。"""
    s = doc["summary"]
    lines = [f"# {doc['name']}的理財規劃書", "", "教育用途，非投資建議。數字由理財規劃練習室的計算服務產生。", "",
             "## 現況", f"- 每月收入：{s['income_total']:,} 元", f"- 每月結餘：{s['surplus']:,} 元",
             f"- 儲蓄率：{calc.pct(s['savings_rate'])}",
             f"- 緊急預備金：約 {s['emergency_months'] or 0:.1f} 個月",
             f"- 高利負債：{s['high_interest_debt']:,} 元", "", "## 優先順序"]
    lines += [f"{i}. {label}" for i, label in enumerate(doc["priorities"], 1)]
    lines += ["", "## 每月結餘分配"]
    lines += [f"- {ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in doc["allocation"].items() if v]
    m = doc["milestones"]
    lines += ["", f"## {doc['months']} 個月的里程碑",
              f"- 高利負債還清：{'第 ' + str(m['high_interest_free_month']) + ' 個月' if m['high_interest_free_month'] else '期間內未還清'}",
              f"- 預備金達 3 個月：{'第 ' + str(m['emergency_3_month']) + ' 個月' if m['emergency_3_month'] else '期間內未達成'}",
              f"- 累計利息：{m['interest_paid_total']:,} 元", f"- 期末淨資產：{m['net_worth_end']:,} 元"]
    if reason:
        lines += ["", "## 我的理由", reason]
    return "\n".join(lines) + "\n"


def rule_grade_reason(reason: str, profile: PlanProfile) -> dict:
    """LLM 無法使用時的理由評分（規則版）：提到優先項目、引用數字、提到取捨各給分。"""
    pri = service.priorities(profile).data
    top_words = [w for k in pri["recommended"][:2] for w in ITEM_KEYWORDS[k]]
    priority = 2 if any(w in reason for w in top_words) else (1 if "先" in reason else 0)
    numbers = 2 if sum(ch.isdigit() for ch in reason) >= 2 else 0
    tradeoff = 2 if any(w in reason for w in ("但是", "不過", "風險", "代價", "犧牲", "延後", "萬一", "突發")) else 0
    return {"priority": priority, "numbers": numbers, "tradeoff": tradeoff,
            "feedback": "可以再補充你用到的數字，以及這個安排的代價或風險。" if numbers + tradeoff < 4
            else "理由完整，有順序、有數字、也想到了取捨。", "by": "rule"}


def submit_reason(profile_id: str, reason: str, grade: dict | None = None) -> StepState:
    """步驟 6：寫下理由（至少 20 字）；grade 為 LLM 評分結果，沒有時用規則評分。"""
    _require_unlocked(profile_id)
    text = reason.strip()
    if len(text) < MIN_REASON_CHARS:
        raise StepError(f"理由至少要 {MIN_REASON_CHARS} 個字")
    version, state = load_state(profile_id)
    _require(state, 6)
    if state.chosen_scenario_id is None:
        raise StepError("請先在第 5 步選定一個方案")
    state.reason = text[:1000]
    state.reason_grade = grade or rule_grade_reason(text, service.require_profile(profile_id))
    _complete(state, 6)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 7：每月追蹤


def _months() -> int:
    """試算與練習的月數（config 的 plan.months；讀不到設定時為 12）。"""
    try:
        from shared.config import load_config

        return load_config().plan.months
    except Exception:  # noqa: BLE001
        return 12


def _persona(profile: PlanProfile):
    """練習角色（自己的數字模式為 None）。"""
    return load_persona(profile.persona_id) if profile.mode == "persona" and profile.persona_id else None


def preview_month(profile_id: str) -> dict:
    """下一個月的預告：月份、事件卡與目前的分配（推進前讓使用者先看到事件並調整）。"""
    _, state = load_state(profile_id)
    profile = service.require_profile(profile_id)
    month = state.month + 1
    event = draw_event(_persona(profile), profile_id, month)
    return {"month": month, "event": event.model_dump() if event else None,
            "allocation": (chosen_allocation(profile_id) or Allocation()).model_dump(),
            "surplus": service.summary(profile).data["surplus"] + state.income_delta,
            "finished": state.finished}


def _last_balances(profile_id: str) -> dict | None:
    """最近一個月的帳面。"""
    months = db.list_plan_months(profile_id)
    return months[-1]["balances"] if months else None


def advance_month(profile_id: str, expected_month: int, idem_key: str, adjustment: Allocation | None = None,
                  actual_living: int | None = None) -> dict:
    """步驟 7：推進一個月（冪等）。

    expected_month 是使用者畫面上看到的「下一個月」；與實際不符代表畫面過時（例如連點或另一個分頁已推進），
    同一個 idem_key 重送時回傳已經寫入的那個月，不會重複推進。
    """
    version, state = load_state(profile_id)
    _require(state, 7)
    existing = next((m for m in db.list_plan_months(profile_id) if m["month"] == expected_month), None)
    if existing is not None:
        if existing["idem_key"] == idem_key:
            return {"row": existing, "state": state, "repeated": True}
        raise VersionConflict(f"第 {expected_month} 個月已經推進過，請重新整理畫面")
    if expected_month != state.month + 1:
        raise VersionConflict(f"畫面已過時：下一個月是第 {state.month + 1} 個月")
    if state.finished:
        raise StepError("練習已經結束")
    profile = service.require_profile(profile_id)
    rules = service.rules()
    allocation = adjustment or chosen_allocation(profile_id) or Allocation()
    base = service.summary(profile).data
    event: PlanEvent | None = draw_event(_persona(profile), profile_id, expected_month)
    income_delta = state.income_delta + (event.amount if event and event.type == "raise" else 0)
    surplus = base["surplus"] + income_delta
    if allocation.total() > max(surplus, 0):
        raise StepError(f"分配合計 {allocation.total():,} 元超過本月結餘 {surplus:,} 元")
    living = actual_living if actual_living is not None else base["living_expenses"]
    shock = event.amount if event and event.type in ("expense_shock", "income_bonus") else 0
    free_cash = surplus - allocation.total() - (living - base["living_expenses"])
    stored = _last_balances(profile_id)
    month_state = calc.MonthState.from_balances(profile, stored) if stored else calc.MonthState(profile)
    interest = month_state.step(allocation, free_cash, "avalanche", shock)
    outflow = month_state.outflow()
    emergency = calc.ratio(month_state.cash / outflow) if outflow > 0 else None
    balances = month_state.snapshot() | {"emergency_months": emergency, "interest": interest,
                                         "high_interest_left": month_state.high_interest_left(rules)}
    planned = {"income": base["income_total"] + state.income_delta, "living": base["living_expenses"],
               **(chosen_allocation(profile_id) or Allocation()).model_dump()}
    actual = {"income": base["income_total"] + income_delta + (shock if shock > 0 else 0),
              "living": living + (-shock if shock < 0 else 0), **allocation.model_dump()}
    row = db.insert_plan_month(profile_id, expected_month, idem_key, planned, actual,
                               event.model_dump() if event else None, balances)

    badges = list(state.badges)
    initial_high = service.summary(profile).data["high_interest_debt"]
    if initial_high > 0 and balances["high_interest_left"] == 0 and "debt_cleared" not in badges:
        badges.append("debt_cleared")
    for months_needed, badge in ((3, "emergency_3"), (6, "emergency_6")):
        if emergency is not None and emergency >= months_needed and badge not in badges:
            badges.append(badge)
    if expected_month >= 3 and "streak_3" not in badges:
        badges.append("streak_3")
    state.month = expected_month
    state.income_delta = income_delta
    state.badges = badges
    state.unlocked = unlock_status(profile, balances)["unlocked"]
    state.finished = expected_month >= _months()
    if state.finished:
        _complete(state, 7)
    _save(profile_id, version, state)
    return {"row": row, "state": state, "repeated": False,
            "variance": calc.variance(planned, actual, rules).data}


def unlock_status(profile: PlanProfile, balances: dict | None = None) -> dict:
    """投資練習的解鎖條件：預備金達標且高利負債還清（規則檔的 unlock）。"""
    rules = service.rules()
    if balances is None:
        stored = _last_balances(profile.profile_id)
        if stored is None:
            s = service.summary(profile).data
            balances = {"emergency_months": s["emergency_months"], "high_interest_left": s["high_interest_debt"]}
        else:
            balances = stored
    months = balances.get("emergency_months") or 0
    high_left = int(balances.get("high_interest_left", 0))
    need = rules.unlock.emergency_months
    conditions = [
        {"name": f"緊急預備金至少 {need:g} 個月", "met": months >= need, "current": months},
        {"name": "高利負債還清", "met": high_left == 0 or not rules.unlock.high_interest_debt_cleared,
         "current": high_left},
    ]
    return {"unlocked": all(c["met"] for c in conditions), "conditions": conditions}


def month_review(profile_id: str, month: int | None = None) -> dict | None:
    """某個月份的計畫、實際、事件、差異與帳面；month 省略時為最近一個月。沒有任何月份時為 None。"""
    months = db.list_plan_months(profile_id)
    if not months:
        return None
    row = months[-1] if month is None else next((m for m in months if m["month"] == month), None)
    if row is None:
        return None
    return {**row, "variance": calc.variance(row["planned"], row["actual"], service.rules()).data}
