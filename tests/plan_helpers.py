"""理財規劃測試共用的資料：小陳的檔案（docs/spec/architecture_plan.md 第 5.5 節的驗證值）與規則。"""

from shared.plan.models import AssetItem, DebtItem, ExpenseItem, IncomeItem, Insurance, PlanProfile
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


def ready_for_life(persona_id: str = "plan_xiaochen") -> str:
    """建立練習角色並完成第 1–6 步（選定預設分配），回傳 profile_id；需要暫存資料庫。"""
    from shared.plan import flow, service

    pid = service.create_profile("persona", persona_id).profile_id
    flow.complete_scope(pid, True)
    flow.complete_data(pid)
    flow.submit_problem(pid, "卡債利息太高，預備金也不夠")
    recommended = service.priorities(service.require_profile(pid)).data["recommended"]
    flow.submit_ranking(pid, list(recommended))
    scenario = flow.save_scenario(pid, "A", flow.default_allocation(service.require_profile(pid)))
    flow.choose_scenario(pid, scenario["id"])
    flow.submit_reason(pid, "先還高利率的卡債，再把預備金存到三個月，最後才開始投資，因為利息比報酬確定。")
    return pid
