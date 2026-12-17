"""理財規劃的步驟狀態機與規則評分（docs/spec/architecture_flow.md；原 docs/spec/architecture_plan.md 第 7.1 節）。

- 6 個步驟：界定範圍 → 蒐集資料 → 初步分析報告 → 方案試算與比較 → 我的規劃書 → 模擬財務人生（LIFE_STEP）。
- 不呼叫 LLM：沒有 AI 也能從步驟 1 走到模擬財務人生（報告用範本、理由用規則評分）。
- 只有介面會呼叫這裡會改變狀態的函式（送出答案、選定方案）；它們不是 MCP 工具，LLM 無從呼叫。
- 步驟狀態存在 plan_sessions（樂觀鎖）；同時有兩個操作修改時，後到的丟出 VersionConflict。
- 舊版（7 步）的狀態在讀取時自動轉換（決策 D-49）。
"""

from itertools import combinations
from typing import Any, Literal

from pydantic import BaseModel, ValidationError, model_validator

from shared import db, lexicon, numbers
from shared.db import VersionConflict
from shared.plan import calc, report, service
from shared.plan.client import client_for, reserve_use, share_limits
from shared.plan.models import (
    ALLOCATION_LABELS,
    MAX_MONEY,
    PRIORITY_LABELS,
    WITHDRAW_USE_LABELS,
    Allocation,
    PlanProfile,
    Withdrawal,
)
from shared.plan.report import CASHFLOW_KEYWORDS, ITEM_KEYWORDS

STEP_TITLES: dict[int, str] = {
    1: "界定範圍", 2: "蒐集資料", 3: "初步分析報告", 4: "方案試算與比較", 5: "我的規劃書", 6: "模擬財務人生",
}
# 客戶模式的標題（內部編號不變）；第 5 步是交給客戶的「規劃建議書」（docs/spec/architecture_client.md 第 11 節）
CLIENT_STEP_TITLES: dict[int, str] = {2: "了解客戶", 5: "規劃建議書"}
LIFE_STEP = 6
LAST_STEP = 6
# 不在畫面上顯示的步驟：K4 起六個步驟都顯示（docs/spec/architecture_client.md 第 3 節第 3 點，取代決策 D-140）
HIDDEN_STEPS: frozenset[int] = frozenset()
VISIBLE_STEPS = tuple(n for n in STEP_TITLES if n not in HIDDEN_STEPS)
DISPLAY_NO: dict[int, int] = {n: i for i, n in enumerate(VISIBLE_STEPS, 1)}


def step_title(step: int, client: bool) -> str:
    """步驟的標題；client 為 True（替客戶規劃）時第 2 步是「了解客戶」、第 5 步是「規劃建議書」。"""
    return CLIENT_STEP_TITLES.get(step, STEP_TITLES[step]) if client else STEP_TITLES[step]


def display_no(step: int) -> int:
    """畫面上顯示的步驟編號（有隱藏的步驟時往前遞補）；隱藏的步驟顯示為前一個可見步驟的編號。"""
    if step in DISPLAY_NO:
        return DISPLAY_NO[step]
    return DISPLAY_NO[max(n for n in VISIBLE_STEPS if n < step)]


def visible_step(step: int, completed: list[int]) -> int:
    """把內部步驟換成畫面上可以停留的步驟：停在隱藏的步驟時，已完成就往後、沒完成就往前。"""
    if step not in HIDDEN_STEPS:
        return step
    if step in completed:
        return min(n for n in VISIBLE_STEPS if n > step)
    return max(n for n in VISIBLE_STEPS if n < step)


FLOW_VERSION = 2
TOPIC = "cashflow_debt"
TOPIC_LABEL = "現金流與負債管理（含緊急預備金）"
SLOTS = ("1", "2", "3")
NAME_MAX = 12
USER_SLOT = "1"         # 使用者自己設計的方案（第 16.3 節）
ALT_SLOT = "2"          # 方案設計員（AI 或程式）的「對照方案」：只供比較，不能選定（architecture_client.md 第 11 節）
CONTRAST_TEXT = "對照方案只供比較，不能選定；請提出你自己設計的方案"
ScenarioRole = Literal["own", "contrast"]
ALT_NOTE_MAX = 150
TRADEOFF_MAX = 200
# 結構化理由的三欄：(最少字數, 最多字數)；Y5 刪掉「引用的數字」（決策 D-87）
REASON_FIELDS: dict[str, tuple[int, int]] = {"goal": (2, 100), "scenario_why": (2, 200), "tradeoff": (2, TRADEOFF_MAX)}
# number 只用來顯示舊資料
REASON_LABELS = {"goal": "目標", "number": "引用的數字", "scenario_why": "為什麼選這個方案", "tradeoff": "接受的取捨"}
TRADEOFF_WORDS = ("但是", "不過", "風險", "代價", "犧牲", "延後", "萬一", "突發", "放棄", "少了")
# 需要說明風險時，取捨欄要有的「風險承擔」詞（決策 D-61）
RISK_WORDS = ("風險", "突發", "萬一", "急用", "預備金", "存款", "回補", "保險", "家人", "緊急")
RISK_FEEDBACK = "你的方案動用了存款或目標低於一般常見的範圍，可以說明遇到突發支出時要怎麼承擔。"
TARGET_MAX = 24          # 預備金目標月數上限（決策 D-57）
# 舊版 7 步 → 新版 6 步（第 3、4 步合併）
_LEGACY_STEPS = {1: 1, 2: 2, 3: 3, 4: 3, 5: 4, 6: 5, 7: 6}

__all__ = ["CASHFLOW_KEYWORDS", "ITEM_KEYWORDS", "VersionConflict"]


class StepError(Exception):
    """步驟的操作不合法（例如還沒完成前一步、資料不完整）；訊息可以直接顯示給使用者。"""


class StepState(BaseModel):
    """一位使用者的規劃進度（存在 plan_sessions；docs/spec/architecture_flow.md 第 5.2 節）。"""

    flow_version: int = FLOW_VERSION
    step: int = 1
    completed: list[int] = []
    topic: str | None = None
    intake_draft: dict = {}
    risk_picks: list[str] = []          # 第 2 步規劃師判斷有問題的項目（calc.REPORT_KEYS；只有客戶模式；決策 D-168）
    report: dict | None = None
    report_confirmed: bool = False
    chosen_scenario_id: int | None = None
    scenario_saves: int = 0
    reason_struct: dict | None = None
    reason_grade: dict | None = None
    emergency_target_months: float | None = None   # 使用者自訂的預備金目標月數；None 用參考下界（決策 D-57）
    alt_scenario: dict | None = None    # AI 的方案：base（產生時你的方案）、by、note、runs、failed（第 16.3 節）
    tradeoff_draft: dict | None = None  # AI 的取捨對照：scenario_id、text、by、after_reason（送出理由之後才產生）
    research: dict = {}
    finished: bool = False

    @model_validator(mode="before")
    @classmethod
    def _legacy_risk_pick(cls, raw: Any) -> Any:
        """D-168 以前的狀態只有單選的 risk_pick：轉成一項的 risk_picks。"""
        if isinstance(raw, dict) and "risk_pick" in raw:
            raw = dict(raw)
            old = raw.pop("risk_pick")
            if old and not raw.get("risk_picks"):
                raw["risk_picks"] = [old]
        return raw

    @property
    def max_step(self) -> int:
        """目前可以進入的最大步驟：已完成的最大步驟 + 1（最多 LAST_STEP）。"""
        return min(LAST_STEP, max(self.completed, default=0) + 1)


# ---------------------------------------------------------------- 讀寫與舊狀態轉換


def migrate_state(raw: dict) -> dict:
    """把舊版（7 步）的狀態轉成 StepState v2 的 dict（決策 D-49）；已是新版時原樣回傳。"""
    if raw.get("flow_version") == FLOW_VERSION:
        return raw
    old_completed = set(raw.get("completed") or [])
    completed = sorted({_LEGACY_STEPS[s] for s in old_completed if s in _LEGACY_STEPS and s != 3})
    legacy = {k: raw[k] for k in ("problem_answer", "problem_grade", "ranking_attempts", "reason", "scenario_review")
              if raw.get(k) is not None}
    return {
        "flow_version": FLOW_VERSION,
        "step": _LEGACY_STEPS.get(int(raw.get("step") or 1), 1),
        "completed": completed,
        "topic": raw.get("topic"),
        "report_confirmed": 3 in completed,
        "chosen_scenario_id": raw.get("chosen_scenario_id"),
        "reason_struct": {"legacy": raw["reason"]} if raw.get("reason") else None,
        "reason_grade": raw.get("reason_grade"),
        "research": {"legacy": legacy} if legacy else {},
        "finished": bool(raw.get("finished")),
    }


LinkStatus = Literal["none", "missing", "client", "incomplete", "ready"]


def link_status(profile_id: str | None) -> LinkStatus:
    """知識問答與投資練習能不能讀這份規劃的財務摘要（docs/spec/architecture_profile.md 第 2.2 節）。

    none：沒有 pid；missing：檔案不存在；client：範例客戶的檔案（不論第 2 步，一律不連接，D-214）；
    incomplete：第 2 步「蒐集資料」還沒完成；ready：可以讀。不寫入任何資料。
    """
    if not profile_id:
        return "none"
    profile = service.load_profile(profile_id)
    if profile is None:
        return "missing"
    if profile.is_client:
        return "client"
    stored = db.get_plan_session(profile_id)
    if stored is None:
        return "incomplete"
    raw = stored[1]
    state = StepState(**(raw if raw.get("flow_version") == FLOW_VERSION else migrate_state(raw)))
    return "ready" if 2 in state.completed else "incomplete"


def load_state(profile_id: str) -> tuple[int, StepState]:
    """讀取步驟狀態；沒有時建立，舊版時轉換後寫回。回傳（版本, 狀態）。"""
    stored = db.get_plan_session(profile_id)
    if stored is None:
        try:
            version = db.save_plan_session(profile_id, StepState().model_dump(), -1)
        except VersionConflict:
            stored = db.get_plan_session(profile_id)
        else:
            return version, StepState()
    assert stored is not None
    version, raw = stored
    if raw.get("flow_version") != FLOW_VERSION:
        migrated = StepState(**migrate_state(raw))
        try:
            version = db.save_plan_session(profile_id, migrated.model_dump(), version)
        except VersionConflict:
            return load_state(profile_id)
        return version, migrated
    return version, StepState(**raw)


def _save(profile_id: str, version: int, state: StepState) -> StepState:
    """以樂觀鎖寫回狀態。"""
    db.save_plan_session(profile_id, state.model_dump(), version)
    return state


def _complete(state: StepState, step: int) -> None:
    """把 step 標為完成，並前進到下一步。"""
    if step not in state.completed:
        state.completed = sorted(state.completed + [step])
    state.step = min(LAST_STEP, max(state.step, step + 1))


def _require(profile_id: str, state: StepState, step: int) -> None:
    """確認可以操作這一步。"""
    if step > state.max_step:
        shown = visible_step(state.max_step, state.completed)
        title = step_title(shown, service.require_profile(profile_id).is_client)
        raise StepError(f"請先完成第 {display_no(shown)} 步「{title}」")


def go_to(profile_id: str, step: int) -> StepState:
    """切換到某一步（不能跳過還沒完成的步驟）。"""
    version, state = load_state(profile_id)
    if not 1 <= step <= LAST_STEP:
        raise StepError(f"步驟必須介於 1 與 {LAST_STEP}")
    _require(profile_id, state, step)
    state.step = step
    return _save(profile_id, version, state)


def life_locked(profile_id: str) -> bool:
    """模擬財務人生已開始時，計畫 v1 鎖定（第 4、5 步不能再修改）。"""
    return db.get_life_run(profile_id) is not None


def _require_unlocked(profile_id: str) -> None:
    """計畫 v1 已鎖定時丟出 StepError。"""
    if life_locked(profile_id):
        raise StepError(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {display_no(LIFE_STEP)} 步重新開始模擬")


def complete_life(profile_id: str) -> StepState:
    """模擬財務人生完成 12 個月：最後一步標為完成（shared/life/service.py 呼叫）。"""
    version, state = load_state(profile_id)
    if LIFE_STEP not in state.completed:
        state.completed = sorted(state.completed + [LIFE_STEP])
    state.finished = True
    return _save(profile_id, version, state)


def reopen_life(profile_id: str) -> StepState:
    """重新開始模擬：模擬財務人生改回未完成。"""
    version, state = load_state(profile_id)
    state.completed = [s for s in state.completed if s != LIFE_STEP]
    state.finished = False
    if state.step > LIFE_STEP:
        state.step = LIFE_STEP
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 1、2


def complete_scope(profile_id: str, accepted_disclosure: bool) -> StepState:
    """步驟 1：勾選揭露並選擇主題（只有一個主題）。"""
    if not accepted_disclosure:
        raise StepError("請先閱讀並勾選服務說明與揭露")
    version, state = load_state(profile_id)
    service.set_consent(profile_id, service.CONSENT_TERMS, True)
    state.topic = TOPIC
    _complete(state, 1)
    return _save(profile_id, version, state)


def complete_data(profile_id: str) -> StepState:
    """步驟 2：檔案完整度必須為 100%（含目標與擔心的事）；客戶模式還要選出至少一個有問題的項目。"""
    version, state = load_state(profile_id)
    _require(profile_id, state, 2)
    profile = service.require_profile(profile_id)
    if profile.is_client and not state.risk_picks:
        raise StepError("請先選出你認為有問題的項目")
    result = service.validate(profile).data
    if result["completeness"] < 1:
        raise StepError("資料還不完整：" + "、".join(result["missing"]))
    _complete(state, 2)
    return _save(profile_id, version, state)


def save_judgment(profile_id: str, ranking: list[str], risks: list[str] | None) -> StepState:
    """第 2 步「你的判斷」（客戶模式）：一次存五件事的排序與有問題的項目（docs/spec/architecture_client.md 第 1.4 節）。

    risks 為 calc.REPORT_KEYS 中的項目（複選，決策 D-168），依 REPORT_KEYS 的順序保存；worries 一併設為各項的
    中文名稱。None 代表不改這些項目，只存排序；空清單代表全部取消。排序可以只排一部分（決策 D-137）。
    內容沒有變時不寫入檔案，報告不會過期。
    """
    version, state = load_state(profile_id)
    _require(profile_id, state, 2)
    profile = service.require_profile(profile_id)
    if not profile.is_client:
        raise StepError("用自己的數字時，請在資料確認表寫下擔心的事")
    picks: list[str] | None = None
    if risks is not None:
        if any(r not in calc.REPORT_KEYS for r in risks):
            raise StepError("請從清單中選出有問題的項目")
        picks = [k for k in calc.REPORT_KEYS if k in risks]
    update: dict[str, Any] = {"priority_ranking": list(ranking)}
    if picks is not None:
        update["worries"] = "、".join(calc.REPORT_LABELS[k] for k in picks)
    if any(getattr(profile, key) != value for key, value in update.items()):
        try:
            service.save_profile(profile.model_copy(update=update))
        except ValidationError as exc:
            raise StepError("五件事的排序不能重複") from exc
    if picks is None or picks == state.risk_picks:
        return state
    version, state = load_state(profile_id)
    state.risk_picks = picks
    return _save(profile_id, version, state)


def save_intake_draft(profile_id: str, draft: dict) -> StepState:
    """保存第 2 步資料蒐集員抽出、尚未確認的草稿（F2）。"""
    version, state = load_state(profile_id)
    state.intake_draft = draft
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 3：初步分析報告


def report_fresh(rep: dict | None, profile: PlanProfile) -> bool:
    """報告是否還有效：檔案版本與規則版本都和產生時相同（決策 D-46）。"""
    return bool(rep) and rep.get("profile_version") == profile.version \
        and rep.get("rule_version") == service.rules().version


def current_report(profile_id: str) -> dict | None:
    """目前有效的報告；沒有或已過期時回傳 None。客戶模式有符合目前指標的固定報告時直接用它（決策 D-169）。"""
    profile = service.require_profile(profile_id)
    fixed = report.fixed_report(profile, service.rules())
    if fixed is not None:
        return fixed
    _, state = load_state(profile_id)
    return state.report if report_fresh(state.report, profile) else None


def save_report(profile_id: str, rep: dict) -> dict:
    """保存報告（加上檔案與規則版本、累計產生次數）；回傳保存的內容。"""
    version, state = load_state(profile_id)
    profile = service.require_profile(profile_id)
    runs = int((state.report or {}).get("runs", 0)) + 1 if report_fresh(state.report, profile) else 1
    saved = {**rep, "profile_version": profile.version, "rule_version": service.rules().version, "runs": runs}
    state.report = saved
    _save(profile_id, version, state)
    return saved


def ensure_report(profile_id: str) -> dict:
    """取得有效的報告；沒有時以程式的範本報告產生並保存（不呼叫 LLM）。"""
    existing = current_report(profile_id)
    if existing is not None:
        return existing
    return save_report(profile_id, report.template_report(service.require_profile(profile_id), service.rules()))


def confirm_report(profile_id: str, accepted: bool, ranking: list[str] | None = None) -> StepState:
    """步驟 3：確認報告的資料與重點；可以一併調整排序（有變更時先存回檔案）。"""
    if not accepted:
        raise StepError("請先確認資料與重點是否正確；有錯誤可以回第 2 步修改")
    version, state = load_state(profile_id)
    _require(profile_id, state, 3)
    profile = service.require_profile(profile_id)
    research = dict(state.research)
    if ranking is not None and list(ranking) != list(profile.priority_ranking):
        if sorted(ranking) != sorted(PRIORITY_LABELS):
            raise StepError("五件事都要排進去，而且不能重複")
        was_fresh = report_fresh(state.report, profile)
        profile = service.save_profile(profile.model_copy(update={"priority_ranking": list(ranking)}))
        research["ranking_changes"] = int(research.get("ranking_changes", 0)) + 1
        version, state = load_state(profile_id)
        if was_fresh and state.report:
            # 只改了排序：報告的指標不變，更新版本與排序的那一段，不必重新產生
            state.report = {**state.report, "profile_version": profile.version,
                            "ranking_note": report.ranking_note(profile)}
    research["worry"] = report.worry_match(profile, service.rules(), state.risk_picks if profile.is_client else None)
    state.research = research
    state.report_confirmed = True
    _complete(state, 3)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 4：方案試算與比較


def default_allocation(profile: PlanProfile) -> Allocation:
    """滑桿起點：依使用者的排序試算（不是推薦；決策 D-38）。"""
    return calc.default_allocation(profile, service.rules())


def target_months(state: StepState) -> float:
    """預備金目標月數：使用者自訂的值，沒有設定時為參考下界（規則檔 emergency_months_min）。"""
    if state.emergency_target_months is None:
        return service.rules().emergency_months_min
    return state.emergency_target_months


def target_is_custom(state: StepState) -> bool:
    """使用者是否自訂了預備金目標月數。"""
    return state.emergency_target_months is not None


def set_emergency_target(profile_id: str, months: float | None) -> StepState:
    """設定預備金目標月數（0–24 個月、間距 0.5；None 恢復為參考下界）；模擬開始後不能改。"""
    _require_unlocked(profile_id)
    version, state = load_state(profile_id)
    _require(profile_id, state, 4)
    if months is not None:
        value = float(months)
        if not 0 <= value <= TARGET_MAX or round(value * 2) != value * 2:
            raise StepError(f"預備金目標要介於 0 到 {TARGET_MAX} 個月，間距 0.5 個月")
        months = value
    state.emergency_target_months = months
    return _save(profile_id, version, state)


def _horizon() -> int:
    """方案比較的試算月數（config 的 plan.scenario_horizon_months；讀不到設定時為 60）。"""
    try:
        from shared.config import load_config

        return load_config().plan.scenario_horizon_months
    except Exception:  # noqa: BLE001
        return 60


def _slot(slot: int | str) -> str:
    """方案槽 1–3。"""
    label = str(slot)
    if label not in SLOTS:
        raise StepError("方案槽必須是 1、2 或 3")
    return label


def _name(name: str | None, slot: str) -> str:
    """方案名稱：去掉空白，最多 NAME_MAX 個字；空白時用「方案 n」。"""
    text = (name or "").strip()[:NAME_MAX]
    return text or f"方案 {slot}"


def save_scenario(profile_id: str, slot: int | str, allocation: Allocation, name: str | None = None,
                  withdrawal: Withdrawal | None = None) -> dict:
    """把一個方案（每月分配 + 現有存款的一次性動用）存進方案槽（同一槽只留最新的）。

    不可行（硬限制，第 18.4 節）時丟出 StepError，訊息說明修正方式；低於預備金目標不是錯誤。
    """
    _require_unlocked(profile_id)
    label = _slot(slot)
    version, state = load_state(profile_id)
    _require(profile_id, state, 4)
    profile = service.require_profile(profile_id)
    errors = calc.validate_allocation(profile, allocation, service.rules(), withdrawal)
    if errors:
        raise StepError(errors[0])
    w = withdrawal if withdrawal is not None and withdrawal.amount > 0 else None
    metrics = calc.scenario_metrics(profile, allocation, service.rules(), _horizon(), w, target_months(state),
                                    calc.reserved_amount(profile))
    sid = db.add_plan_scenario(profile_id, label, allocation.model_dump(), metrics.data, _name(name, label),
                               None if w is None else w.model_dump())
    state.scenario_saves += 1
    if state.chosen_scenario_id is not None and not any(
            s["id"] == state.chosen_scenario_id for s in db.list_plan_scenarios(profile_id)):
        _unchoose(state)       # 選定的方案被新的內容取代：要重新比較並選定
    _save(profile_id, version, state)
    return {"id": sid, "slot": label, "name": _name(name, label), "metrics": metrics.data}


def rename_scenario(profile_id: str, slot: int | str, name: str) -> None:
    """替方案改名（1–12 字）。"""
    label = _slot(slot)
    try:
        db.rename_plan_scenario(profile_id, label, _name(name, label))
    except KeyError as exc:
        raise StepError(f"方案 {label} 還沒有存") from exc


def _unchoose(state: StepState) -> None:
    """取消選定的方案：第 4 步與之後的步驟改回未完成（寫過的理由保留，重新選定後可以修改再送出）。"""
    state.chosen_scenario_id = None
    state.completed = [s for s in state.completed if s < 4]
    state.step = min(state.step, 4)


def delete_scenario(profile_id: str, slot: int | str) -> None:
    """刪除一個方案槽；刪掉的是選定的方案時取消選定，並把第 4 步改回未完成。"""
    _require_unlocked(profile_id)
    label = _slot(slot)
    version, state = load_state(profile_id)
    chosen = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    db.delete_plan_scenario(profile_id, label)
    if chosen is not None and chosen["label"] == label:
        _unchoose(state)
        _save(profile_id, version, state)


def scenarios(profile_id: str) -> list[dict]:
    """已存的方案（依方案槽排序），附上以目前檔案與目標月數重新計算的比較指標與中性提示。

    requirements 為客戶要求的檢查（不可行或 self 模式時為空清單）。不可行時 errors 有值、metrics 為 None；withdrawal 為 Withdrawal（舊資料沒有動用時 amount 為 0）。
    role 為 "own"（方案槽 1，玩家自己設計的）或 "contrast"（方案槽 2 的對照方案；舊資料的方案槽 3 也算對照）。
    """
    profile = service.require_profile(profile_id)
    rules = service.rules()
    state = load_state(profile_id)[1]
    target, custom = target_months(state), target_is_custom(state)
    alt = state.alt_scenario or {}
    result = []
    for s in db.list_plan_scenarios(profile_id):
        allocation = Allocation(**s["allocation"])
        withdrawal = Withdrawal(**(s.get("withdrawal") or {}))
        errors = calc.validate_allocation(profile, allocation, rules, withdrawal)
        metrics = None if errors else calc.scenario_metrics(profile, allocation, rules, _horizon(), withdrawal,
                                                            target, calc.reserved_amount(profile)).data
        hints = [] if metrics is None else calc.emergency_hints(metrics["coverage_after"], target, rules, custom,
                                                                    withdrawal.amount > 0,
                                                                    profile.owner if profile.is_client else "")
        is_alt = s["label"] == ALT_SLOT and bool(alt)
        checks = [] if metrics is None else calc.requirement_checks(profile, allocation, rules, withdrawal,
                                                                    metrics["goals"])
        result.append({"id": s["id"], "slot": s["label"], "name": s.get("name") or f"方案 {s['label']}",
                       "chosen": s["chosen"], "allocation": allocation, "withdrawal": withdrawal,
                       "metrics": metrics, "errors": errors, "hints": hints, "requirements": checks,
                       "source": (alt.get("by", "rule") if is_alt else "user"),
                       "note": alt.get("note", "") if is_alt else "",
                       "role": scenario_role(s["label"])})
    return result


def scenario_role(slot: str) -> ScenarioRole:
    """方案槽的角色：方案槽 1 是玩家自己的方案（own），其他都是對照方案（contrast）。"""
    return "own" if slot == USER_SLOT else "contrast"


# ---------------------------------------------------------------- 步驟 4、5：教練提議調整你的方案（客戶模式，architecture_client.md 第 2.4 節）

ALLOCATION_PREFIX = "allocation:"


def is_allocation_field(field: str) -> bool:
    """變更的欄位是否為方案的每月分配（allocation:用途）。"""
    return field.startswith(ALLOCATION_PREFIX)


def _allocation_slot(field: str) -> str:
    """allocation:用途 → 用途；格式或用途不對時丟出 StepError。"""
    slot = field.removeprefix(ALLOCATION_PREFIX)
    if not is_allocation_field(field) or slot not in ("emergency", "goal", "invest"):
        raise StepError("客戶的資料是唯讀的，不能修改；只能用 allocation:emergency、allocation:goal 或 allocation:invest "
                        "調整規劃師自己的方案")
    return slot


def allocation_proposal(profile_id: str) -> dict | None:
    """待確認的分配調整，合併成一次變更：before、after（Allocation）、changes（原始紀錄）與 errors（不可行的原因）。

    沒有待確認的調整，或還沒存自己的方案時為 None。同一個用途有兩筆時以較新的為準。
    """
    changes = [c for c in service.pending_changes(profile_id) if is_allocation_field(c["field"])]
    user = next((s for s in db.list_plan_scenarios(profile_id) if s["label"] == USER_SLOT), None)
    if not changes or user is None:
        return None
    before = Allocation(**user["allocation"])
    after = before.model_copy(update={_allocation_slot(c["field"]): int(c["value"]) for c in changes})
    errors = calc.validate_allocation(service.require_profile(profile_id), after, service.rules(),
                                      Withdrawal(**(user.get("withdrawal") or {})))
    return {"name": user.get("name") or f"方案 {USER_SLOT}", "before": before, "after": after, "changes": changes,
            "errors": errors}


def propose_allocation(profile_id: str, field: str, value: int, reason: str) -> dict:
    """教練提議把「我的方案」的一個用途改成每月 value 元：只建立待確認的變更，不修改方案。

    回傳 {"pending_id", "errors"}；errors 為目前所有提議合併後不可行的原因（例如還沒有減少另一個用途）。
    """
    if not service.require_profile(profile_id).is_client:
        raise StepError("用自己的數字時不能提議修改方案")
    slot = _allocation_slot(field)
    _require_unlocked(profile_id)
    user = next((s for s in db.list_plan_scenarios(profile_id) if s["label"] == USER_SLOT), None)
    if user is None:
        raise StepError("規劃師還沒有存自己的方案，請他先在第 4 步存好")
    if not 0 <= value <= MAX_MONEY:
        raise StepError("每月金額不能是負數，也不能超過上限")
    older = [c for c in service.pending_changes(profile_id) if c["field"] == field]
    if int(Allocation(**user["allocation"]).model_dump()[slot]) == value and not older:
        raise StepError("這個用途目前就是這個金額，不需要調整")
    for change in older:                       # 同一個用途只留最新的提議
        db.decide_pending_change(profile_id, change["id"], "rejected")
    pending_id = db.add_pending_change(profile_id, field, value, reason)
    proposal = allocation_proposal(profile_id)
    return {"pending_id": pending_id, "errors": proposal["errors"] if proposal else []}


def decide_allocation(profile_id: str, accept: bool) -> None:
    """規劃師確認或拒絕所有待確認的分配調整（一次處理）；確認時以 save_scenario 存回自己的方案。

    不可行或計畫已鎖定時丟出 StepError，方案不變、提議留在待確認清單。
    """
    proposal = allocation_proposal(profile_id)
    if proposal is None:
        raise StepError("沒有待確認的調整")
    if accept:
        withdrawal = next(s["withdrawal"] for s in scenarios(profile_id) if s["slot"] == USER_SLOT)
        save_scenario(profile_id, USER_SLOT, proposal["after"], proposal["name"], withdrawal)
    for change in proposal["changes"]:
        db.decide_pending_change(profile_id, change["id"], "applied" if accept else "rejected")


# ---------------------------------------------------------------- 步驟 4：AI 的第二個方案（第 16.3 節）


def _alt_max_reruns() -> int:
    """每個「你的方案」最多請 AI 重新提出幾次（config 的 plan.alt_max_reruns；讀不到時為 3）。"""
    try:
        from shared.config import load_config

        return load_config().plan.alt_max_reruns
    except Exception:  # noqa: BLE001
        return 3


def user_scenario(profile_id: str) -> dict | None:
    """使用者自己設計的方案（方案槽 1）；還沒存時為 None。"""
    return next((s for s in scenarios(profile_id) if s["slot"] == USER_SLOT), None)


def alt_needed(profile_id: str) -> bool:
    """是否要（重新）產生 AI 的方案：你的方案已存，而且還沒有 AI 的方案或你的方案改過。"""
    user = user_scenario(profile_id)
    if user is None or user["errors"] or life_locked(profile_id):
        return False
    alt = load_state(profile_id)[1].alt_scenario
    has_slot = any(s["label"] == ALT_SLOT for s in db.list_plan_scenarios(profile_id))
    return not alt or not has_slot or alt.get("base") != user["allocation"].model_dump()


def alt_reruns_left(profile_id: str) -> int:
    """這個「你的方案」還可以請 AI 重新提出幾次。"""
    alt = load_state(profile_id)[1].alt_scenario or {}
    return max(0, _alt_max_reruns() - int(alt.get("runs", 1)) + 1)


def alt_input(profile_id: str) -> dict:
    """給方案設計員的輸入（不含金額）：指標、目標、排序、可用的用途、預備金目標與你的方案的比例。

    替客戶規劃時另有 requirements（文字與 share_limits 的百分比上下限）；文字中的金額由 MCP Server 換掉。
    """
    user = user_scenario(profile_id)
    if user is None:
        raise StepError("請先存好你的方案")
    profile = service.require_profile(profile_id)
    rules = service.rules()
    base = calc.allocatable(profile, rules)
    limits = share_limits(client_for(profile), base)
    return {
        "metrics": report.report_input(profile, rules, raw=False)["metrics"],
        "goals": [{"name": g.name, "months": g.months} for g in profile.goals],
        "ranking": [PRIORITY_LABELS[k] for k in profile.priority_ranking],
        "usable": [k for k in Allocation.model_fields if k in calc.applicable_slots(profile)],
        "emergency_target_months": target_months(load_state(profile_id)[1]),
        "user_scenario": {"name": user["name"], "shares": calc.allocation_shares(user["allocation"], base)},
        "min_diff_pct": round(rules.scenario_diff_min * 100),
        **({"requirements": limits} if limits else {}),
    }


def unmet_needs(profile: PlanProfile, target: float) -> list[str]:
    """還沒顧到的需要（對應的分配用途）：預備金低於目標 → emergency。

    額外還債已從第 4 步拿掉（決策 D-139），高利負債不再對應分配用途。
    """
    s = service.summary(profile).data
    needs = []
    if s["emergency_months"] is not None and s["emergency_months"] < target:
        needs.append("emergency")
    return [k for k in needs if k in calc.applicable_slots(profile)]


def check_alt(profile: PlanProfile, user: Allocation, proposal: dict,
              target: float | None = None) -> tuple[Allocation | None, str, str, list[str]]:
    """檢查方案設計員的輸出（第 16.3 節）；回傳（分配或 None, 名稱, 說明, 沒通過的檢查）。

    分配不合法時為 None（由呼叫端改用程式配的方案）；只有說明不合法時換成程式的說明。
    有還沒顧到的需要（預備金低於目標 target、高利負債）而方案完全沒有分給其中任何一個時，也不採用
    （提示詞規則 2「依資產與負債配置」；連線測試中模型曾把八成結餘放進投資、預備金與還債都是 0）。
    違反客戶要求的用途上下限（slot_min、slot_max）時同樣不採用。
    """
    rules = service.rules()
    base = calc.allocatable(profile, rules)
    target = rules.emergency_months_min if target is None else target
    failed: list[str] = []
    shares = proposal.get("shares") if isinstance(proposal, dict) else None
    keys = list(Allocation.model_fields)
    if not isinstance(shares, dict) or set(shares) != set(keys) \
            or not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100 for v in shares.values()):
        return None, "", "", ["比例格式不對"]
    if sum(shares.values()) != 100:
        return None, "", "", [f"比例合計 {sum(shares.values())}，不是 100"]
    usable = calc.applicable_slots(profile)
    if any(shares[k] and k not in usable for k in keys):
        return None, "", "", ["用了不適用的用途"]
    needs = unmet_needs(profile, target)
    if needs and not any(shares[k] for k in needs):
        return None, "", "", ["沒有依資產與負債配置"]
    allocation = calc.allocation_from_shares(shares, base)
    if calc.validate_allocation(profile, allocation, rules):
        return None, "", "", ["換算後不可行"]
    if not calc.scenario_distinct(allocation, user, base, rules):
        return None, "", "", ["和你的方案沒有差異"]
    client = client_for(profile)
    broken = [c["id"] for c in calc.requirement_checks(profile, allocation, rules) if not c["met"]]
    if client is not None and any(r.id in broken and r.kind in ("slot_min", "slot_max") for r in client.requirements):
        return None, "", "", ["不符合客戶要求的上下限"]
    name = str(proposal.get("name") or "").strip()[:NAME_MAX] or "AI 的方案"
    note = str(proposal.get("note") or "").strip()
    user_shares = calc.allocation_shares(user, base)
    allowed = list(shares.values()) + list(user_shares.values()) + [abs(shares[k] - user_shares[k]) for k in keys] \
        + [round(rules.scenario_diff_min * 100)] \
        + [v for limit in share_limits(client, base) for k, v in limit.items() if k in ("min_pct", "max_pct")]
    if not note or len(note) > ALT_NOTE_MAX:
        failed.append("說明的長度不對")
    elif lexicon.find_advice(note):
        failed.append("說明有投資建議用語")
    elif not all(any(numbers.matches(m, v) for v in allowed) for m in numbers.extract_numbers(note)):
        failed.append("說明有比例以外的數字")
    if failed:
        note = calc.shares_note(allocation, user, base)
    return allocation, name, note, failed


def save_alt_scenario(profile_id: str, proposal: dict | None, failed: list[str] | None = None) -> dict:
    """存 AI 的方案（方案槽 2）：proposal 不合法或為 None 時改用程式配的方案（決策 D-84）。

    回傳 state.alt_scenario；連程式都配不出有差異的方案時丟出 StepError。
    """
    user = user_scenario(profile_id)
    if user is None:
        raise StepError("請先存好你的方案")
    profile = service.require_profile(profile_id)
    failed = list(failed or [])
    allocation, name, note, by = None, "", "", "llm"
    if proposal is not None:
        allocation, name, note, checks = check_alt(profile, user["allocation"], proposal,
                                                   target_months(load_state(profile_id)[1]))
        failed += checks
    if allocation is None:
        picked = calc.alt_allocation(profile, service.rules(), user["allocation"])
        if picked is None:
            raise StepError("你的方案已經把結餘集中在可用的用途，系統配不出明顯不同的第二個方案；可以調整你的方案再試")
        name, allocation = picked
        note = calc.shares_note(allocation, user["allocation"], calc.allocatable(profile, service.rules()))
        by = "rule"
    if name == user["name"]:
        name = (name[:NAME_MAX - 2] + "（AI）") if by == "llm" else "系統的方案"
    save_scenario(profile_id, ALT_SLOT, allocation, name)
    version, state = load_state(profile_id)
    base = user["allocation"].model_dump()
    prior = state.alt_scenario or {}
    runs = int(prior.get("runs", 0)) + 1 if prior.get("base") == base else 1
    state.alt_scenario = {"base": base, "by": by, "note": note, "runs": runs, "failed": failed}
    _save(profile_id, version, state)
    return state.alt_scenario


COVERAGE_KEYS = ("target_months", "coverage_after", "coverage_low", "coverage_low_month", "recovery_month",
                 "recovered", "target_month")


def coverage_view(scenario: dict) -> dict:
    """方案的存款動用與預備金指標，不含金額（給 MCP 工具與評分員；第 18.10 節）。"""
    m = scenario.get("metrics") or {}
    w = scenario["withdrawal"]
    return {"has_withdrawal": w.amount > 0, "withdraw_use": w.use if w.amount > 0 else None,
            **{k: m.get(k) for k in COVERAGE_KEYS}, "hints": scenario.get("hints", [])}


def scenario_warnings(profile_id: str) -> list[str]:
    """兩兩比較：沒有真正取捨（每個用途的差距都小於門檻）的方案組合。"""
    profile = service.require_profile(profile_id)
    rules = service.rules()
    base = calc.allocatable(profile, rules)
    of = "每月結餘" if base == service.summary(profile).data["surplus"] else "可分配金額"
    items = scenarios(profile_id)
    warnings = []
    for a, b in combinations(items, 2):
        if not calc.scenario_distinct(a["allocation"], b["allocation"], base, rules, a["withdrawal"],
                                      b["withdrawal"]):
            warnings.append(f"{a['name']}和{b['name']}幾乎相同：每個用途（含動用存款）的差距都小於{of}的 "
                            f"{rules.scenario_diff_min * 100:g}%")
    return warnings


def choose_scenario(profile_id: str, scenario_id: int) -> StepState:
    """步驟 4：選定玩家自己的方案（方案槽 1）並前進到第 5 步；已存方案至少 scenario_min 個（即對照方案已產生）、
    兩兩都有差異且都可行才可以選定。

    對照方案（方案槽 2、舊資料的 3）只供比較，選它時丟出 StepError（architecture_client.md 第 11 節，D-207）；
    所以 research 的 chosen_slot 一律為 "1"。已經選定方案槽 2 的舊進度不受影響，直到重新提出時才換成方案槽 1。
    換成另一個方案時，第 5 步改回未完成：理由是針對原本的方案寫的，要重新確認後再送出。
    """
    _require_unlocked(profile_id)
    version, state = load_state(profile_id)
    _require(profile_id, state, 4)
    rules = service.rules()
    items = scenarios(profile_id)
    target = next((s for s in items if s["id"] == scenario_id), None)
    if target is None:
        raise StepError("找不到這個方案，請重新儲存")
    if target["slot"] != USER_SLOT:
        raise StepError(CONTRAST_TEXT)
    if len(items) < rules.scenario_min:
        raise StepError(f"至少要存 {rules.scenario_min} 個方案，比較之後再選定")
    bad = [s["name"] for s in items if s["errors"]]
    if bad:
        raise StepError("、".join(bad) + " 已經不可行（資料改過），請重新調整後再存")
    warnings = scenario_warnings(profile_id)
    if warnings:
        raise StepError(warnings[0] + "；請調整讓方案之間有真正的取捨")
    db.choose_plan_scenario(profile_id, scenario_id)
    base = calc.allocatable(service.require_profile(profile_id), rules)
    state.research = {**state.research, "scenarios": {
        "saved": len(items), "saves": state.scenario_saves, "chosen_slot": target["slot"],
        "pairwise": {f"{a['slot']}-{b['slot']}": calc.allocation_diff(a["allocation"], b["allocation"], base,
                                                                       a["withdrawal"], b["withdrawal"])
                     for a, b in combinations(items, 2)},
        "withdrawal": target["withdrawal"].model_dump(), "target_months": target_months(state),
        "target_custom": target_is_custom(state)}}
    if state.chosen_scenario_id != scenario_id:
        state.completed = [s for s in state.completed if s != 5]
        state.research.pop("reason", None)
    state.chosen_scenario_id = scenario_id
    _complete(state, 4)
    return _save(profile_id, version, state)


def propose_own(profile_id: str) -> StepState:
    """步驟 4 的決定：客戶模式「向客戶提出這個方案」、self「決定採用這個方案」，一律是方案槽 1（畫面只呼叫這個函式）。

    沒有方案槽 1 時丟出 StepError；其他檢查同 choose_scenario。
    """
    own = next((s for s in db.list_plan_scenarios(profile_id) if s["label"] == USER_SLOT), None)
    if own is None:
        raise StepError("請先存好你自己的方案")
    return choose_scenario(profile_id, own["id"])


def chosen_scenario(profile_id: str) -> dict | None:
    """目前選定的方案（含名稱與指標）；還沒選定時為 None。"""
    return next((s for s in scenarios(profile_id) if s["chosen"]), None)


def chosen_allocation(profile_id: str) -> Allocation | None:
    """目前選定方案的分配；還沒選定時為 None。"""
    scenario = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    return None if scenario is None else Allocation(**scenario["allocation"])


def chosen_withdrawal(profile_id: str) -> Withdrawal | None:
    """目前選定方案的存款動用（沒有動用時 amount 為 0）；還沒選定時為 None。"""
    scenario = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    return None if scenario is None else Withdrawal(**(scenario.get("withdrawal") or {}))


def risk_note_required(profile_id: str) -> list[str]:
    """第 5 步的取捨是否要說明怎麼承擔風險（第 18.8 節）：回傳原因，空清單代表不需要。

    原因：選定的方案動用了存款，或使用者自訂的預備金目標低於參考下界。
    """
    chosen = chosen_scenario(profile_id)
    state = load_state(profile_id)[1]
    rules = service.rules()
    reasons = []
    if chosen is not None and chosen["withdrawal"].amount > 0:
        after = (chosen["metrics"] or {}).get("coverage_after")
        shown = "" if after is None else f"（動用後預備金可撐 {after:.1f} 個月）"
        reasons.append(f"你的方案動用了存款 {chosen['withdrawal'].amount:,} 元{shown}")
    if target_is_custom(state) and target_months(state) < rules.emergency_months_min:
        owner = service.require_profile(profile_id).owner
        reasons.append(f"{owner}的預備金目標 {target_months(state):g} 個月低於一般常見的 "
                       f"{rules.emergency_months_min:g} 到 {rules.emergency_months_target:g} 個月")
    return reasons


def scenario_brief(chosen: dict | None, base: int, risk_note_required: bool = False) -> dict:
    """選定方案的衍生摘要（給評分員）：名稱、各用途佔可分配金額（base）的比例、存款動用與預備金、達成月份與衝擊結果，不含金額。

    risk_note_required 為 True 代表取捨應該說明怎麼承擔風險（第 18.8 節）；替客戶規劃時另有每項要求是否符合。
    """
    if not chosen:
        return {}
    alloc = chosen["allocation"].model_dump()
    m = chosen.get("metrics") or {}
    shock = m.get("shock") or {}
    return {
        "name": chosen["name"],
        "shares": {k: round(v / base, 4) if base > 0 else None for k, v in alloc.items()},
        **coverage_view(chosen), "risk_note_required": risk_note_required,
        "high_interest_free_month": m.get("high_interest_free_month"),
        "goals": [{k: g[k] for k in ("name", "deadline", "reach_month", "within_deadline")} for g in m.get("goals", [])],
        "shock": {"emergency_months_after": shock.get("emergency_months_after"),
                  "has_cash_shortfall": bool(shock.get("cash_shortfall")),
                  "goal_delays": [g.get("delay_months") for g in shock.get("goals", [])]},
        **({"requirements": chosen["requirements"]} if chosen.get("requirements") else {}),
    }


def grader_input(profile_id: str) -> dict:
    """給評分員的選定方案摘要（不含金額）；還沒選定方案時為空的 dict。"""
    base = calc.allocatable(service.require_profile(profile_id), service.rules())
    return scenario_brief(chosen_scenario(profile_id), base, bool(risk_note_required(profile_id)))


# ---------------------------------------------------------------- 步驟 5：規劃書與結構化理由


def plan_document(profile_id: str) -> dict:
    """規劃書的內容：現況、你的優先順序、選定方案的分配與里程碑（以目前的檔案重新試算）。"""
    profile = service.require_profile(profile_id)
    chosen = chosen_scenario(profile_id)
    if chosen is None:
        raise StepError("請先在第 4 步選定一個方案")
    allocation = chosen["allocation"]
    withdrawal = chosen["withdrawal"]
    summary = service.summary(profile).data
    sim = calc.simulate(profile, allocation, _months(), service.rules(), withdrawal=withdrawal,
                        reserved=calc.reserved_amount(profile)).data
    metrics = chosen["metrics"] or {}
    rules = service.rules()
    state = load_state(profile_id)[1]
    return {
        "name": profile.display_name, "client": profile.is_client, "summary": summary, "allocation": allocation.model_dump(),
        "requirements": chosen["requirements"], "reserved": sim["reserved"],
        "reserve_use": reserve_use(client_for(profile)), "scenario_name": chosen["name"], "withdrawal": withdrawal.model_dump(),
        "target_months": target_months(state), "target_custom": target_is_custom(state),
        "reference": (rules.emergency_months_min, rules.emergency_months_target),
        "coverage_after": metrics.get("coverage_after"), "recovery_month": metrics.get("recovery_month"),
        "horizon": metrics.get("horizon"),
        "priorities": [PRIORITY_LABELS[k] for k in profile.priority_ranking],
        "goals": [g.model_dump() for g in profile.goals], "worries": profile.worries,
        "milestones": {"high_interest_free_month": sim["high_interest_free_month"],
                       "emergency_target_month": metrics.get("target_month"),
                       "net_worth_end": sim["net_worth_end"], "interest_paid_total": sim["interest_paid_total"],
                       "goals": metrics.get("goals", [])},
        "months": sim["months"],
    }


def _month_text(month: int | None, empty: str) -> str:
    """「第 n 個月」；None 時回傳 empty。"""
    return empty if month is None else ("現在就已達到" if month == 0 else f"第 {month} 個月")


def _coverage_line(doc: dict, months: float | None) -> str:
    """規劃書「現況」的預備金覆蓋月數，附上使用者的目標與參考範圍（第 18.8 節）。"""
    lo, hi = doc.get("reference", (3, 6))
    target = doc.get("target_months", lo)
    whose = "你的目標" if doc.get("target_custom") and not doc.get("client") else "目標"
    return f"- 預備金覆蓋月數：約 {months or 0:.1f} 個月（{whose} {target:g} 個月；一般常見 {lo:g} 到 {hi:g} 個月）"


def plan_markdown(doc: dict, reason: dict | None = None) -> str:
    """把規劃書排成 Markdown（給使用者下載；決策 D-05）。reason 為結構化理由（reason_struct）。

    doc["client"] 為 True 時是規劃師替客戶寫的：目標與預備金是客戶的，優先順序與理由是規劃師的。
    """
    s = doc["summary"]
    client = bool(doc.get("client"))
    whose = f"{doc['name']}的" if client else "你的"
    lines = [f"# {doc['name']}的理財規劃書", "", "教育用途，非投資建議。數字由理財規劃練習室的計算服務產生。", "",
             "## 現況", f"- 每月收入：{s['income_total']:,} 元", f"- 每月結餘：{s['surplus']:,} 元",
             f"- 結餘率：{calc.pct(s['savings_rate'])}",
             _coverage_line(doc, s["emergency_months"]),
             f"- 高利負債：{s['high_interest_debt']:,} 元", "", f"## {whose}目標"]
    lines += [f"- {g['name']}：{g['amount']:,} 元，{g['months']} 個月內" for g in doc.get("goals", [])] or ["- （沒有）"]
    lines += ["", "## 規劃師排的優先順序" if client else "## 你的優先順序"]
    lines += [f"{i}. {label}" for i, label in enumerate(doc["priorities"], 1)] or ["（沒有）"]
    lines += ["", f"## 每月結餘分配（{doc.get('scenario_name', '選定的方案')}）"]
    lines += [f"- {ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in doc["allocation"].items() if v]
    if doc.get("reserved"):
        lines.append(f"- 留給{doc['reserve_use']}：{doc['reserved']:,} 元（每月會花掉，不算進預備金）")
    if doc.get("requirements"):
        lines += ["", f"## {whose}要求"]
        lines += [f"- {'符合' if c['met'] else '不符合'}：{c['text']}" for c in doc["requirements"]]
    w = doc.get("withdrawal") or {}
    if w.get("amount"):
        after = doc.get("coverage_after")
        after_text = "—" if after is None else f"約 {after:.1f} 個月"
        not_back = f"{doc.get('horizon')} 個月內未回補"
        lines += ["", "## 現有存款的動用", f"- 第 1 個月月初動用 {w['amount']:,} 元，用於{WITHDRAW_USE_LABELS[w['use']]}",
                  f"- 動用後預備金可撐：{after_text}",
                  f"- 回補到動用前：{_month_text(doc.get('recovery_month'), not_back)}"]
    m = doc["milestones"]
    not_cleared = f"{doc['months']} 個月內未還清"
    lines += ["", "## 里程碑",
              f"- 高利負債還清：{_month_text(m['high_interest_free_month'], not_cleared)}",
              f"- 預備金達{whose}目標 {doc.get('target_months', 3):g} 個月："
              f"{_month_text(m.get('emergency_target_month'), '期間內未達成')}"]
    lines += [f"- 目標「{g['name']}」：{_month_text(g['reach_month'], '期間內未達成')}（期限第 {g['deadline']} 個月）"
              for g in m.get("goals", [])]
    lines += [f"- {doc['months']} 個月累計利息：{m['interest_paid_total']:,} 元",
              f"- {doc['months']} 個月後淨資產：{m['net_worth_end']:,} 元"]
    if reason:
        lines += ["", "## 規劃理由" if client else "## 我的理由"]
        if "legacy" in reason and len(reason) == 1:
            lines.append(str(reason["legacy"]))
        else:
            for key, label in REASON_LABELS.items():
                if reason.get(key):
                    lines.append(f"- **{label}**：{reason[key]}")
            if "number_verified" in reason:
                lines.append(f"- 理由中的數字：{'已在報告中找到' if reason['number_verified'] else '沒有在報告中找到'}")
    return "\n".join(lines) + "\n"


def report_values(profile: PlanProfile) -> list[float]:
    """報告與摘要中出現的所有數值（給「引用的數字」比對用）。"""
    rules = service.rules()
    values = numbers.numbers_in_data(calc.summarize(profile, rules).data)
    values += [m["value"] for m in calc.report_metrics(profile, rules) if isinstance(m["value"], (int, float))]
    return values


def verify_number(text: str, profile: PlanProfile) -> bool:
    """理由中的數字是否真的出現在報告中（程式判斷，決策 D-39；Y5 起比對「為什麼選這個方案」，決策 D-87）。"""
    values = report_values(profile)
    return any(numbers.matches(m, v, rel_tol=0.01, money_abs=1.0)
               for m in numbers.extract_numbers(text) for v in values)


def validate_reason(fields: dict[str, Any]) -> list[str]:
    """結構化理由的四欄驗證；回傳錯誤訊息。"""
    errors = []
    for key, (low, high) in REASON_FIELDS.items():
        text = str(fields.get(key) or "").strip()
        if len(text) < low:
            errors.append(f"請填寫「{REASON_LABELS[key]}」")
        elif len(text) > high:
            errors.append(f"「{REASON_LABELS[key]}」最多 {high} 個字")
    return errors


def rule_grade_reason(fields: dict[str, Any], number_verified: bool) -> dict:
    """規則評分（評分員失敗時的備案，決策 D-39）：目標、數字（程式驗證）、取捨各 0–2 分。"""
    goal_text = str(fields.get("goal") or "")
    goal = 2 if (numbers.extract_numbers(goal_text) or "月" in goal_text or "年" in goal_text) else 1
    numbers_score = 2 if number_verified else 0
    tradeoff_text = str(fields.get("tradeoff") or "")
    tradeoff = 2 if any(w in tradeoff_text for w in TRADEOFF_WORDS) else (1 if len(tradeoff_text.strip()) >= 10 else 0)
    scores = {"goal": goal, "numbers": numbers_score, "tradeoff": tradeoff}
    lowest = min(scores, key=lambda k: scores[k])
    feedback = {
        "goal": "目標可以再具體一點，例如寫出金額或希望幾個月內達成。",
        "numbers": "「為什麼選這個方案」可以引用報告中的一個數字，例如預備金可撐幾個月。",
        "tradeoff": "可以再說清楚這個方案放棄了什麼，或遇到突發支出時要承擔什麼風險。",
    }[lowest] if scores[lowest] < 2 else "理由完整：有具體的目標、報告中的數字，也說出了取捨。"
    return {**scores, "feedback": feedback, "by": "rule"}


def apply_risk_cap(grade: dict, tradeoff: str, required: bool) -> dict:
    """需要說明風險而取捨欄沒有風險承擔詞時，取捨最多 1 分（程式強制，決策 D-61）；回傳新的評分。"""
    if not required or any(w in tradeoff for w in RISK_WORDS):
        return grade
    capped = {**grade, "tradeoff": min(int(grade.get("tradeoff", 0)), 1)}
    if min(int(capped.get("goal", 0)), int(capped.get("numbers", 0))) >= capped["tradeoff"]:
        capped["feedback"] = RISK_FEEDBACK
    return capped


def reason_submitted(state: StepState) -> bool:
    """規劃師是否已經送出第 5 步的三欄理由；改版前略過規劃書（或只有舊版的一段理由）時為 False。"""
    return 5 in state.completed and bool((state.reason_struct or {}).get("scenario_why"))


def submit_reason(profile_id: str, fields: dict[str, Any], grade: dict | None = None) -> StepState:
    """步驟 5：送出結構化理由；grade 為評分員的結果，沒有時用規則評分。

    送出前產生的取捨草稿（改版前的舊資料）作廢：AI 的對照只能在送出之後產生。
    """
    _require_unlocked(profile_id)
    errors = validate_reason(fields)
    if errors:
        raise StepError(errors[0])
    version, state = load_state(profile_id)
    _require(profile_id, state, 5)
    chosen = chosen_scenario(profile_id)
    if chosen is None:
        raise StepError("請先在第 4 步選定一個方案")
    profile = service.require_profile(profile_id)
    clean = {key: str(fields[key]).strip()[:REASON_FIELDS[key][1]] for key in REASON_FIELDS}
    verified = verify_number(clean["scenario_why"], profile)
    draft = state.tradeoff_draft or {}
    from_ai = draft.get("scenario_id") == state.chosen_scenario_id and draft.get("text", "").strip() == clean["tradeoff"]
    if not draft.get("after_reason"):
        state.tradeoff_draft = None
    risk_required = bool(risk_note_required(profile_id))
    clean.update({"scenario": chosen["name"], "number_verified": verified, "risk_note_required": risk_required})
    final = dict(grade) if grade else rule_grade_reason(clean, verified)
    if not verified:
        final["numbers"] = 0
    final = apply_risk_cap(final, clean["tradeoff"], risk_required)
    state.reason_struct = clean
    state.reason_grade = final
    state.research = {**state.research, "reason": {"number_verified": verified, "by": final.get("by", "rule"),
                                                   "tradeoff_from_ai": from_ai}}
    _complete(state, 5)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 5：AI 的取捨對照（送出理由之後）


def other_scenario(profile_id: str) -> dict | None:
    """和選定方案比較的另一個方案：第一個沒有選定、可行的方案。"""
    return next((s for s in scenarios(profile_id) if not s["chosen"] and not s["errors"]), None)


def _brief(scenario: dict, base: int) -> dict:
    """取捨草擬用的方案摘要（不含金額）。"""
    m = scenario.get("metrics") or {}
    return {"name": scenario["name"], "shares": calc.allocation_shares(scenario["allocation"], base),
            "high_interest_free_month": m.get("high_interest_free_month"),
            "emergency_target_month": m.get("target_month"),
            "goals": [{"name": g["name"], "reach_month": g["reach_month"], "deadline": g["deadline"]}
                      for g in m.get("goals", [])],
            "shock_emergency_months_after": (m.get("shock") or {}).get("emergency_months_after")}


def _comparisons(chosen: dict, other: dict) -> list[dict]:
    """兩個方案的比較：達成月份（越早越好）與衝擊後預備金；附上程式算好的差距。

    差距一律是正數，方向寫在 difference 文字裡（例如「選定的方案晚 3 個月」）：連線測試中模型把負數的差距
    讀反（早 8 個月寫成延後 8 個月），而數字查核取絕對值、擋不下來。
    """
    items = [("高利負債還清", chosen["high_interest_free_month"], other["high_interest_free_month"]),
             ("預備金達到目標", chosen["emergency_target_month"], other["emergency_target_month"])]
    items += [(f"目標「{a['name']}」達成", a["reach_month"], b["reach_month"])
              for a, b in zip(chosen["goals"], other["goals"])]
    result = []
    for label, a, b in items:
        if a is None and b is None:
            continue
        row: dict = {"item": label, "chosen_month": a, "other_month": b}
        if a is None:
            row["difference"] = "選定的方案在試算期間內沒有達成，另一個方案有"
        elif b is None:
            row["difference"] = "選定的方案有達成，另一個方案在試算期間內沒有"
        elif a > b:
            row.update(later_months=a - b, difference=f"選定的方案晚 {a - b} 個月")
        elif a < b:
            row.update(earlier_months=b - a, difference=f"選定的方案早 {b - a} 個月")
        else:
            row["difference"] = "兩個方案同一個月"
        result.append(row)
    sa, sb = chosen["shock_emergency_months_after"], other["shock_emergency_months_after"]
    if sa is not None and sb is not None:
        gap = round(abs(sb - sa), 1)
        diff = "兩個方案一樣" if gap == 0 else f"選定的方案{'少' if sa < sb else '多'} {gap:g} 個月"
        result.append({"item": "突發支出後預備金（月）", "chosen": sa, "other": sb, "difference": diff})
    return result


def tradeoff_input(profile_id: str) -> dict:
    """給取捨草擬員的輸入（不含金額）：選定方案、另一個方案、比較與 risk_note_required。

    規劃師還沒送出自己的理由時丟出 StepError：AI 的對照不能在他自己想之前出現。
    """
    if not reason_submitted(load_state(profile_id)[1]):
        raise StepError("請先寫完並送出你的理由，再看 AI 的對照")
    chosen = chosen_scenario(profile_id)
    if chosen is None:
        raise StepError("請先在第 4 步選定一個方案")
    base = calc.allocatable(service.require_profile(profile_id), service.rules())
    other = other_scenario(profile_id)
    c = _brief(chosen, base)
    o = _brief(other, base) if other else None
    return {"chosen": c, "other": o, "comparisons": _comparisons(c, o) if o else [],
            "risk_note_required": bool(risk_note_required(profile_id))}


def template_tradeoff(inp: dict, client: bool = False) -> str:
    """程式寫的取捨：選定方案比較晚達成的項目；需要說明風險時加上突發支出的承擔方式。

    client 為 True（替客戶規劃）時以「這個方案」為主詞、描述客戶要接受什麼，不用第一人稱。
    """
    other = (inp.get("other") or {}).get("name", "另一個方案")
    later = [c for c in inp["comparisons"] if c.get("later_months")]
    parts = [f"{c['item']}比「{other}」晚 {c['later_months']} 個月" for c in later[:2]]
    missing = [c["item"] for c in inp["comparisons"] if "chosen_month" in c and c["chosen_month"] is None
               and c["other_month"] is not None]
    parts += [f"{item}在試算期間內沒有達成" for item in missing[:1]]
    if client:
        text = ("這個方案讓客戶要接受" + "、".join(parts) + "。") if parts \
            else "這個方案沒有比另一個方案晚達成的項目，但每月可分配的錢都已分完。"
    else:
        text = ("選這個方案，我接受" + "、".join(parts) + "。") if parts \
            else "這個方案沒有比另一個方案晚達成的項目，但每月結餘都已分完。"
    risk = "，客戶要先想好從哪裡拿錢、之後怎麼補回來。" if client \
        else "，我會先暫停投資和目標儲蓄，把錢補回預備金。"
    shock = next((c for c in inp["comparisons"] if "chosen" in c), None)
    if shock is not None:
        text += f"萬一遇到突發支出，{'客戶的' if client else ''}預備金約剩 {shock['chosen']:.1f} 個月"
        text += risk if inp.get("risk_note_required") else "。"
    elif inp.get("risk_note_required"):
        text += "萬一遇到突發支出，客戶的預備金會比較少" + risk if client else "萬一遇到突發支出" + risk
    return text[:TRADEOFF_MAX]


def check_tradeoff(text: str, inp: dict) -> list[str]:
    """檢查取捨草稿：長度、投資建議用語、數字都出現在輸入中；回傳沒通過的檢查。"""
    text = (text or "").strip()
    if not text or len(text) > TRADEOFF_MAX:
        return ["長度不對"]
    if lexicon.find_advice(text):
        return ["有投資建議用語"]
    values = numbers.numbers_in_data(inp)
    if not all(any(numbers.matches(m, v, rel_tol=0.01) for v in values) for m in numbers.extract_numbers(text)):
        return ["有輸入以外的數字"]
    return []


def current_tradeoff_draft(profile_id: str) -> dict | None:
    """選定方案的 AI 取捨對照；還沒送出理由、換了選定的方案或還沒產生時為 None。"""
    state = load_state(profile_id)[1]
    draft = state.tradeoff_draft
    if not draft or not reason_submitted(state) or draft.get("scenario_id") != state.chosen_scenario_id:
        return None
    return draft


def save_tradeoff_draft(profile_id: str, text: str | None, by: str = "llm", failed: list[str] | None = None) -> dict:
    """存 AI 的取捨對照：text 為 None 或沒通過檢查時用程式的版本。還沒送出理由時丟出 StepError。"""
    inp = tradeoff_input(profile_id)
    failed = list(failed or [])
    if text is not None:
        failed += check_tradeoff(text, inp)
    if text is None or failed:
        text, by = template_tradeoff(inp, service.require_profile(profile_id).is_client), "rule"
    version, state = load_state(profile_id)
    state.tradeoff_draft = {"scenario_id": state.chosen_scenario_id, "text": text.strip(), "by": by, "failed": failed,
                            "after_reason": True}
    _save(profile_id, version, state)
    return state.tradeoff_draft


# ---------------------------------------------------------------- 試算月數


def _months() -> int:
    """規劃書試算的月數（config 的 plan.months；讀不到設定時為 12）。"""
    try:
        from shared.config import load_config

        return load_config().plan.months
    except Exception:  # noqa: BLE001
        return 12
