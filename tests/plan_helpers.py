"""理財規劃測試共用的資料：小陳的檔案（docs/spec/architecture_plan.md 第 5.5 節的驗證值）與規則。"""

from shared.plan.models import AssetItem, DebtItem, ExpenseItem, GoalItem, IncomeItem, Insurance, PlanProfile
from shared.plan.rules import PlanRules, load_rules

RULES_FILE = "rules/plan_rules_2026.yaml"


def rules() -> PlanRules:
    """測試用的規則（直接讀規則檔，不需要 .env）。"""
    return load_rules(RULES_FILE)


def xiaochen(profile_id: str = "p-test") -> PlanProfile:
    """小陳：收入 36,000、生活支出 23,500、卡債 40,000（15%）、學貸 300,000（1.75%）、存款 50,000。"""
    return PlanProfile(
        profile_id=profile_id, mode="persona", persona_id="plan_xiaochen", display_name="小陳", age=24,
        incomes=[IncomeItem(name="薪資", monthly=36000)],
        expenses=[ExpenseItem(name="房租", monthly=9000), ExpenseItem(name="餐飲", monthly=8000),
                  ExpenseItem(name="交通", monthly=2500), ExpenseItem(name="通訊娛樂", monthly=4000, essential=False)],
        assets=[AssetItem(name="活存", value=50000)],
        debts=[DebtItem(name="卡債", balance=40000, annual_rate=0.15, min_payment=2000, kind="credit_card"),
               DebtItem(name="學貸", balance=300000, annual_rate=0.0175, min_payment=2500, kind="student_loan")],
        insurance=Insurance(medical=False, accident=False, life=False),
        goal_invest_monthly=10000,
    )


RANKING = ["high_interest_debt", "emergency_fund", "goal_saving", "insurance", "investing"]


def xiaochen_full(profile_id: str = "p-test") -> PlanProfile:
    """小陳加上第 2 步的質化資料：目標（出國旅遊 60,000 元、12 個月）、排序與擔心的事。"""
    return xiaochen(profile_id).model_copy(update={
        "goals": [GoalItem(name="出國旅遊", amount=60000, months=12)], "priority_ranking": list(RANKING),
        "worries": "卡債的利息好像很高"})


def finish_data(pid: str, ranking: list[str] | None = None, worries: str = "卡債利息太高，預備金也不夠",
                risks: tuple[str, ...] = ("high_interest_debt",)) -> None:
    """完成第 2 步；需要暫存資料庫。客戶：存規劃師的排序與有問題的項目（risks）；自己的數字：存排序與擔心的事（worries）。"""
    from shared.plan import flow, service

    profile = service.require_profile(pid)
    order = list(ranking or RANKING)
    if profile.is_client:
        flow.save_judgment(pid, order, list(risks))
    else:
        service.save_profile(profile.model_copy(update={"priority_ranking": order, "worries": worries}))
    flow.complete_data(pid)


def self_xiaochen() -> str:
    """「用自己的數字」建立和小陳相同的資料（可以修改的檔案），回傳 profile_id；需要暫存資料庫。"""
    from shared.plan import service

    pid = service.create_profile("self").profile_id
    service.save_profile(xiaochen_full(pid).model_copy(update={
        "mode": "self", "persona_id": None, "priority_ranking": [], "worries": ""}))
    service.set_consent(pid, service.CONSENT_RAW, True)
    return pid


def self_ready(values: list[str] | None = None) -> str:
    """「用自己的數字」（和小陳相同的資料）走完第 1–5 步，回傳 profile_id；values 為第 2 步勾的「我在意的事」。"""
    from shared.plan import flow, service

    pid = self_xiaochen()
    if values is not None:
        service.save_profile(service.require_profile(pid).model_copy(update={"values": values}))
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    flow.choose_scenario(pid, two_scenarios(pid))
    flow.submit_reason(pid, REASON)
    return pid


def write_profile(profile: PlanProfile) -> PlanProfile:
    """直接寫入資料庫：模擬改版前玩家改過數字的客戶檔案（service.save_profile 現在會拒絕）。"""
    from shared import db
    from shared.plan import service

    db.save_plan_profile(profile.profile_id, profile.mode, profile.persona_id, profile.model_dump(mode="json"),
                         profile.version)
    return service.require_profile(profile.profile_id)


def two_scenarios(pid: str) -> int:
    """存兩個有差異的方案（方案 1 為排序起點、方案 2 全部存預備金），回傳方案 1 的 id。"""
    from shared.plan import flow, service
    from shared.plan.models import Allocation

    profile = service.require_profile(pid)
    first = flow.save_scenario(pid, 1, flow.default_allocation(profile))
    surplus = service.summary(profile).data["surplus"]
    flow.save_scenario(pid, 2, Allocation(emergency=surplus))
    return first["id"]


def legacy_choose(pid: str, scenario_id: int) -> None:
    """模擬 K9 之前的進度：直接選定任一方案槽（包含現在不能選的對照方案槽 2），研究紀錄照當時的寫法。

    K9 起 flow.choose_scenario 只接受方案槽 1（architecture_client.md 第 11.2 節）；舊進度仍要能讀取（D-207）。
    """
    from shared import db
    from shared.plan import flow

    version, state = flow.load_state(pid)
    slot = next(s["label"] for s in db.list_plan_scenarios(pid) if s["id"] == scenario_id)
    db.choose_plan_scenario(pid, scenario_id)
    state.research = {**state.research, "scenarios": {**state.research.get("scenarios", {}), "chosen_slot": slot}}
    if state.chosen_scenario_id != scenario_id:
        state.completed = [s for s in state.completed if s != 5]
        state.research.pop("reason", None)
    state.chosen_scenario_id = scenario_id
    flow._complete(state, 4)
    flow._save(pid, version, state)


REASON = {"goal": "出國旅遊，12 個月內存到 60,000 元",
          "scenario_why": "預備金只能撐 1.8 個月，所以先降低卡債的利息，同時慢慢補預備金",
          "tradeoff": "出國要延後，萬一有突發支出預備金還是不太夠"}


def ready_for_life(persona_id: str = "plan_xiaochen", profile_id: str | None = None) -> str:
    """建立練習角色並完成第 1–5 步（選定依排序的起點方案），回傳 profile_id；需要暫存資料庫。

    profile_id 決定這一年的事件；測試需要固定的一年時傳入固定的值。
    """
    from shared.plan import flow, service

    pid = service.create_profile("persona", persona_id, profile_id).profile_id
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    chosen = two_scenarios(pid)
    flow.choose_scenario(pid, chosen)
    flow.submit_reason(pid, REASON)
    return pid


def client_at_step4(persona_id: str) -> str:
    """建立某位客戶並走到第 4 步（還沒存方案），回傳 profile_id；需要暫存資料庫。"""
    from shared.plan import flow, service

    pid = service.create_profile("persona", persona_id).profile_id
    flow.complete_scope(pid, True)
    finish_data(pid)
    flow.ensure_report(pid)
    flow.confirm_report(pid, True)
    return pid


def xiaochen_at(step: int, own: bool = False) -> str:
    """建立小陳並走到第 step 步（之前的步驟都完成）；回傳 profile_id；需要暫存資料庫。

    own 為 True 時改成「用自己的數字」填同樣的資料（可以修改的檔案）。
    """
    from shared.plan import flow, service

    pid = self_xiaochen() if own else service.create_profile("persona", "plan_xiaochen").profile_id
    if step > 1:
        flow.complete_scope(pid, True)
    if step > 2:
        finish_data(pid)
    if step > 3:
        flow.ensure_report(pid)
        flow.confirm_report(pid, True)
    if step > 4:
        flow.choose_scenario(pid, two_scenarios(pid))
    if step > 5:
        flow.submit_reason(pid, REASON)
    return pid
