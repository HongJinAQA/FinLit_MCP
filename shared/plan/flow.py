"""理財規劃的步驟狀態機與規則評分（docs/spec/architecture_flow.md；原 docs/spec/architecture_plan.md 第 7.1 節）。

- 6 個步驟：界定範圍 → 蒐集資料 → 初步分析報告 → 方案試算與比較 → 我的規劃書 → 模擬財務人生（LIFE_STEP）。
- 不呼叫 LLM：沒有 AI 也能從步驟 1 走到模擬財務人生（報告用範本、理由用規則評分）。
- 只有介面會呼叫這裡會改變狀態的函式（送出答案、選定方案）；它們不是 MCP 工具，LLM 無從呼叫。
- 步驟狀態存在 plan_sessions（樂觀鎖）；同時有兩個操作修改時，後到的丟出 VersionConflict。
- 舊版（7 步）的狀態在讀取時自動轉換（決策 D-49）。
"""

from itertools import combinations
from typing import Any

from pydantic import BaseModel

from shared import db, numbers
from shared.db import VersionConflict
from shared.plan import calc, report, service
from shared.plan.models import ALLOCATION_LABELS, PRIORITY_LABELS, Allocation, PlanProfile
from shared.plan.report import CASHFLOW_KEYWORDS, ITEM_KEYWORDS

STEP_TITLES: dict[int, str] = {
    1: "界定範圍", 2: "蒐集資料", 3: "初步分析報告", 4: "方案試算與比較", 5: "我的規劃書", 6: "模擬財務人生",
}
LIFE_STEP = 6
LAST_STEP = 6
FLOW_VERSION = 2
TOPIC = "cashflow_debt"
TOPIC_LABEL = "現金流與負債管理（含緊急預備金）"
SLOTS = ("1", "2", "3")
NAME_MAX = 12
# 結構化理由的四欄：(最少字數, 最多字數)
REASON_FIELDS: dict[str, tuple[int, int]] = {"goal": (2, 100), "number": (1, 100), "scenario_why": (2, 200),
                                             "tradeoff": (2, 200)}
REASON_LABELS = {"goal": "目標", "number": "引用的數字", "scenario_why": "選擇的方案", "tradeoff": "接受的取捨"}
TRADEOFF_WORDS = ("但是", "不過", "風險", "代價", "犧牲", "延後", "萬一", "突發", "放棄", "少了")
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
    report: dict | None = None
    report_confirmed: bool = False
    chosen_scenario_id: int | None = None
    scenario_saves: int = 0
    reason_struct: dict | None = None
    reason_grade: dict | None = None
    research: dict = {}
    finished: bool = False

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


def _require(state: StepState, step: int) -> None:
    """確認可以操作這一步。"""
    if step > state.max_step:
        raise StepError(f"請先完成第 {state.max_step} 步「{STEP_TITLES[state.max_step]}」")


def go_to(profile_id: str, step: int) -> StepState:
    """切換到某一步（不能跳過還沒完成的步驟）。"""
    version, state = load_state(profile_id)
    if not 1 <= step <= LAST_STEP:
        raise StepError(f"步驟必須介於 1 與 {LAST_STEP}")
    _require(state, step)
    state.step = step
    return _save(profile_id, version, state)


def life_locked(profile_id: str) -> bool:
    """模擬財務人生已開始時，計畫 v1 鎖定（第 4、5 步不能再修改）。"""
    return db.get_life_run(profile_id) is not None


def _require_unlocked(profile_id: str) -> None:
    """計畫 v1 已鎖定時丟出 StepError。"""
    if life_locked(profile_id):
        raise StepError(f"模擬財務人生已經開始，計畫已鎖定；要修改請先在第 {LIFE_STEP} 步重新開始模擬")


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
    """步驟 2：檔案完整度必須為 100%（含目標、優先順序與擔心的事）。"""
    version, state = load_state(profile_id)
    _require(state, 2)
    result = service.validate(service.require_profile(profile_id)).data
    if result["completeness"] < 1:
        raise StepError("資料還不完整：" + "、".join(result["missing"]))
    _complete(state, 2)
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
    """目前有效的報告；沒有或已過期時回傳 None。"""
    _, state = load_state(profile_id)
    profile = service.require_profile(profile_id)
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
    _require(state, 3)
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
    research["worry"] = report.worry_match(profile, service.rules())
    state.research = research
    state.report_confirmed = True
    _complete(state, 3)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 步驟 4：方案試算與比較


def default_allocation(profile: PlanProfile) -> Allocation:
    """滑桿起點：依使用者的排序試算（不是推薦；決策 D-38）。"""
    return calc.default_allocation(profile, service.rules())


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


def save_scenario(profile_id: str, slot: int | str, allocation: Allocation, name: str | None = None) -> dict:
    """把一個方案存進方案槽（同一槽只留最新的）；不可行時丟出 StepError，訊息說明修正方式。"""
    _require_unlocked(profile_id)
    label = _slot(slot)
    version, state = load_state(profile_id)
    _require(state, 4)
    profile = service.require_profile(profile_id)
    errors = calc.validate_allocation(profile, allocation, service.rules())
    if errors:
        raise StepError(errors[0])
    metrics = calc.scenario_metrics(profile, allocation, service.rules(), _horizon())
    sid = db.add_plan_scenario(profile_id, label, allocation.model_dump(), metrics.data, _name(name, label))
    state.scenario_saves += 1
    if state.chosen_scenario_id is not None and not any(
            s["id"] == state.chosen_scenario_id for s in db.list_plan_scenarios(profile_id)):
        state.chosen_scenario_id = None
    _save(profile_id, version, state)
    return {"id": sid, "slot": label, "name": _name(name, label), "metrics": metrics.data}


def rename_scenario(profile_id: str, slot: int | str, name: str) -> None:
    """替方案改名（1–12 字）。"""
    label = _slot(slot)
    try:
        db.rename_plan_scenario(profile_id, label, _name(name, label))
    except KeyError as exc:
        raise StepError(f"方案 {label} 還沒有存") from exc


def delete_scenario(profile_id: str, slot: int | str) -> None:
    """刪除一個方案槽；刪掉的是選定的方案時取消選定，並把第 4 步改回未完成。"""
    _require_unlocked(profile_id)
    label = _slot(slot)
    version, state = load_state(profile_id)
    chosen = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    db.delete_plan_scenario(profile_id, label)
    if chosen is not None and chosen["label"] == label:
        state.chosen_scenario_id = None
        state.completed = [s for s in state.completed if s < 4]
        state.step = min(state.step, 4)
        _save(profile_id, version, state)


def scenarios(profile_id: str) -> list[dict]:
    """已存的方案（依方案槽排序），附上以目前檔案重新計算的比較指標；不可行時 errors 有值、metrics 為 None。"""
    profile = service.require_profile(profile_id)
    rules = service.rules()
    result = []
    for s in db.list_plan_scenarios(profile_id):
        allocation = Allocation(**s["allocation"])
        errors = calc.validate_allocation(profile, allocation, rules)
        metrics = None if errors else calc.scenario_metrics(profile, allocation, rules, _horizon()).data
        result.append({"id": s["id"], "slot": s["label"], "name": s.get("name") or f"方案 {s['label']}",
                       "chosen": s["chosen"], "allocation": allocation, "metrics": metrics, "errors": errors})
    return result


def scenario_warnings(profile_id: str) -> list[str]:
    """兩兩比較：沒有真正取捨（每個用途的差距都小於門檻）的方案組合。"""
    profile = service.require_profile(profile_id)
    rules = service.rules()
    surplus = service.summary(profile).data["surplus"]
    items = scenarios(profile_id)
    warnings = []
    for a, b in combinations(items, 2):
        if not calc.scenario_distinct(a["allocation"], b["allocation"], surplus, rules):
            warnings.append(f"{a['name']}和{b['name']}幾乎相同：每個用途的差距都小於每月結餘的 "
                            f"{rules.scenario_diff_min * 100:g}%")
    return warnings


def choose_scenario(profile_id: str, scenario_id: int) -> StepState:
    """步驟 4：選定一個方案；已存方案至少 scenario_min 個、兩兩都有差異且都可行才可以選定。"""
    _require_unlocked(profile_id)
    version, state = load_state(profile_id)
    _require(state, 4)
    rules = service.rules()
    items = scenarios(profile_id)
    target = next((s for s in items if s["id"] == scenario_id), None)
    if target is None:
        raise StepError("找不到這個方案，請重新儲存")
    if len(items) < rules.scenario_min:
        raise StepError(f"至少要存 {rules.scenario_min} 個方案，比較之後再選定")
    bad = [s["name"] for s in items if s["errors"]]
    if bad:
        raise StepError("、".join(bad) + " 已經不可行（資料改過），請重新調整後再存")
    warnings = scenario_warnings(profile_id)
    if warnings:
        raise StepError(warnings[0] + "；請調整讓方案之間有真正的取捨")
    db.choose_plan_scenario(profile_id, scenario_id)
    surplus = service.summary(service.require_profile(profile_id)).data["surplus"]
    state.research = {**state.research, "scenarios": {
        "saved": len(items), "saves": state.scenario_saves, "chosen_slot": target["slot"],
        "pairwise": {f"{a['slot']}-{b['slot']}": calc.allocation_diff(a["allocation"], b["allocation"], surplus)
                     for a, b in combinations(items, 2)}}}
    state.chosen_scenario_id = scenario_id
    _complete(state, 4)
    return _save(profile_id, version, state)


def chosen_scenario(profile_id: str) -> dict | None:
    """目前選定的方案（含名稱與指標）；還沒選定時為 None。"""
    return next((s for s in scenarios(profile_id) if s["chosen"]), None)


def chosen_allocation(profile_id: str) -> Allocation | None:
    """目前選定方案的分配；還沒選定時為 None。"""
    scenario = next((s for s in db.list_plan_scenarios(profile_id) if s["chosen"]), None)
    return None if scenario is None else Allocation(**scenario["allocation"])


# ---------------------------------------------------------------- 步驟 5：規劃書與結構化理由


def plan_document(profile_id: str) -> dict:
    """規劃書的內容：現況、你的優先順序、選定方案的分配與里程碑（以目前的檔案重新試算）。"""
    profile = service.require_profile(profile_id)
    chosen = chosen_scenario(profile_id)
    if chosen is None:
        raise StepError("請先在第 4 步選定一個方案")
    allocation = chosen["allocation"]
    summary = service.summary(profile).data
    sim = calc.simulate(profile, allocation, _months(), service.rules()).data
    metrics = chosen["metrics"] or {}
    return {
        "name": profile.display_name, "summary": summary, "allocation": allocation.model_dump(),
        "scenario_name": chosen["name"],
        "priorities": [PRIORITY_LABELS[k] for k in profile.priority_ranking],
        "goals": [g.model_dump() for g in profile.goals], "worries": profile.worries,
        "milestones": {"high_interest_free_month": sim["high_interest_free_month"],
                       "emergency_3_month": metrics.get("emergency_min_month"),
                       "net_worth_end": sim["net_worth_end"], "interest_paid_total": sim["interest_paid_total"],
                       "goals": metrics.get("goals", [])},
        "months": sim["months"],
    }


def _month_text(month: int | None, empty: str) -> str:
    """「第 n 個月」；None 時回傳 empty。"""
    return empty if month is None else ("現在就已達到" if month == 0 else f"第 {month} 個月")


def plan_markdown(doc: dict, reason: dict | None = None) -> str:
    """把規劃書排成 Markdown（給使用者下載；決策 D-05）。reason 為結構化理由（reason_struct）。"""
    s = doc["summary"]
    lines = [f"# {doc['name']}的理財規劃書", "", "教育用途，非投資建議。數字由理財規劃練習室的計算服務產生。", "",
             "## 現況", f"- 每月收入：{s['income_total']:,} 元", f"- 每月結餘：{s['surplus']:,} 元",
             f"- 結餘率：{calc.pct(s['savings_rate'])}",
             f"- 緊急預備金：約 {s['emergency_months'] or 0:.1f} 個月",
             f"- 高利負債：{s['high_interest_debt']:,} 元", "", "## 你的目標"]
    lines += [f"- {g['name']}：{g['amount']:,} 元，{g['months']} 個月內" for g in doc.get("goals", [])] or ["- （沒有）"]
    lines += ["", "## 你的優先順序"]
    lines += [f"{i}. {label}" for i, label in enumerate(doc["priorities"], 1)] or ["（沒有）"]
    lines += ["", f"## 每月結餘分配（{doc.get('scenario_name', '選定的方案')}）"]
    lines += [f"- {ALLOCATION_LABELS[k]}：{v:,} 元" for k, v in doc["allocation"].items() if v]
    m = doc["milestones"]
    not_cleared = f"{doc['months']} 個月內未還清"
    lines += ["", "## 里程碑",
              f"- 高利負債還清：{_month_text(m['high_interest_free_month'], not_cleared)}",
              f"- 預備金達 3 個月：{_month_text(m['emergency_3_month'], '期間內未達成')}"]
    lines += [f"- 目標「{g['name']}」：{_month_text(g['reach_month'], '期間內未達成')}（期限第 {g['deadline']} 個月）"
              for g in m.get("goals", [])]
    lines += [f"- {doc['months']} 個月累計利息：{m['interest_paid_total']:,} 元",
              f"- {doc['months']} 個月後淨資產：{m['net_worth_end']:,} 元"]
    if reason:
        lines += ["", "## 我的理由"]
        if "legacy" in reason and len(reason) == 1:
            lines.append(str(reason["legacy"]))
        else:
            for key, label in REASON_LABELS.items():
                if reason.get(key):
                    lines.append(f"- **{label}**：{reason[key]}")
            if "number_verified" in reason:
                lines.append(f"- 引用的數字：{'已在報告中找到' if reason['number_verified'] else '沒有在報告中找到'}")
    return "\n".join(lines) + "\n"


def report_values(profile: PlanProfile) -> list[float]:
    """報告與摘要中出現的所有數值（給「引用的數字」比對用）。"""
    rules = service.rules()
    values = numbers.numbers_in_data(calc.summarize(profile, rules).data)
    values += [m["value"] for m in calc.report_metrics(profile, rules) if isinstance(m["value"], (int, float))]
    return values


def verify_number(text: str, profile: PlanProfile) -> bool:
    """結構化理由的「引用的數字」是否真的出現在報告中（程式判斷，決策 D-39）。"""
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
    if str(fields.get("number") or "").strip() and not numbers.extract_numbers(str(fields["number"])):
        errors.append("「引用的數字」裡要有一個數字，例如「預備金只能撐 1.8 個月」")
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
        "numbers": "「引用的數字」沒有在報告中找到，可以回第 3 步找一個和你的選擇有關的數字。",
        "tradeoff": "可以再說清楚這個方案放棄了什麼，或遇到突發支出時要承擔什麼風險。",
    }[lowest] if scores[lowest] < 2 else "理由完整：有具體的目標、報告中的數字，也說出了取捨。"
    return {**scores, "feedback": feedback, "by": "rule"}


def submit_reason(profile_id: str, fields: dict[str, Any], grade: dict | None = None) -> StepState:
    """步驟 5：送出結構化理由；grade 為評分員的結果，沒有時用規則評分。"""
    _require_unlocked(profile_id)
    errors = validate_reason(fields)
    if errors:
        raise StepError(errors[0])
    version, state = load_state(profile_id)
    _require(state, 5)
    chosen = chosen_scenario(profile_id)
    if chosen is None:
        raise StepError("請先在第 4 步選定一個方案")
    profile = service.require_profile(profile_id)
    clean = {key: str(fields[key]).strip()[:REASON_FIELDS[key][1]] for key in REASON_FIELDS}
    verified = verify_number(clean["number"], profile)
    clean.update({"scenario": chosen["name"], "number_verified": verified})
    final = dict(grade) if grade else rule_grade_reason(clean, verified)
    if not verified:
        final["numbers"] = 0
    state.reason_struct = clean
    state.reason_grade = final
    state.research = {**state.research, "reason": {"number_verified": verified, "by": final.get("by", "rule")}}
    _complete(state, 5)
    return _save(profile_id, version, state)


# ---------------------------------------------------------------- 試算月數


def _months() -> int:
    """規劃書試算的月數（config 的 plan.months；讀不到設定時為 12）。"""
    try:
        from shared.config import load_config

        return load_config().plan.months
    except Exception:  # noqa: BLE001
        return 12
