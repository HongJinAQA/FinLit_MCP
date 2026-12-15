"""每日人生的台灣生活環境與角色細節（docs/spec/architecture_daily.md 第 5–7 節）。

讀取 exercises/life/daily_env.yaml 與 people.yaml，提供價格換算、預算拆分與三餐習慣校準。不連網、不用資料庫。
"""

import itertools
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from shared.config import PROJECT_ROOT
from shared.plan import calc
from shared.plan.client import ClientTag
from shared.plan.models import PlanProfile

DEFAULT_ENV_FILE = "exercises/life/daily_env.yaml"
DEFAULT_PEOPLE_FILE = "exercises/life/people.yaml"
MEAL_SLOTS = ("breakfast", "lunch", "dinner")
BudgetKind = Literal["household", "food", "goods", "fixed", "other"]


class City(BaseModel):
    """城市與物價係數。"""

    id: str
    label: str
    factor: float = Field(gt=0)


class Choice(BaseModel):
    """可選的項目（通勤方式、職業類型）。"""

    id: str
    label: str
    overtime: bool = False


class MealOption(BaseModel):
    """一餐的一個選項（基準價）。"""

    id: str
    label: str
    price: int = Field(ge=0)
    invoice: bool = False


class MealSlot(BaseModel):
    """早餐、午餐或晚餐。"""

    label: str
    options: list[MealOption]

    def get(self, option_id: str) -> MealOption:
        """依 id 取選項；不存在時丟出 KeyError。"""
        for option in self.options:
            if option.id == option_id:
                return option
        raise KeyError(option_id)


class GoodsOption(BaseModel):
    """日用品補貨的一個選項：價格與下一次補貨的天數。"""

    id: str
    label: str
    price: int = Field(ge=0)
    days: int = Field(gt=0)
    invoice: bool = False


class Goods(BaseModel):
    """日用品補貨。"""

    first_day: int = Field(gt=0)
    options: list[GoodsOption]
    default: str

    def get(self, option_id: str) -> GoodsOption:
        """依 id 取選項；不存在時丟出 KeyError。"""
        for option in self.options:
            if option.id == option_id:
                return option
        raise KeyError(option_id)


class EventOption(BaseModel):
    """事件的一個選項；金額欄位都是基準值。

    cost：一次性支出（乘城市係數）；car_cost：開車通勤時改用的支出；income_factor：支出 = 月收入 × 係數（百元）；
    overtime_hours：加班收入 = 月薪 ÷ 240 × 1.34 × 時數；monthly：之後每月的持續性支出（乘城市係數）。
    Y4（architecture_daily.md 第 15.3 節）：income：一次性收入（不乘係數）；save：從現金轉入目標儲蓄；
    buy＋buy_amount：以當天（或最近交易日）收盤買進代稱 buy 的標的，最多 buy_amount 元（含手續費、不超過現金）；
    chance：選了之後以種子決定的機率，發生時再支出 chance_cost 或收入 chance_income，並顯示 chance_text，沒發生顯示 miss_text。
    fixed_price：全國一致的價格（彩券、罰單、紅包、線上訂閱等），支出不乘城市係數。
    連鎖事件（D-96）：follow：選了之後 follow_days 天出現後續事件（id，事件的 chain 為 true）；
    cancel_monthly：取消事件 cancel_monthly（id）之前加上的每月持續性支出（金額照當時記下的扣，不重新換算）。
    """

    id: str
    label: str
    cost: int = Field(default=0, ge=0)
    car_cost: int | None = None
    income_factor: float = Field(default=0, ge=0)
    overtime_hours: float = Field(default=0, ge=0)
    monthly: int = Field(default=0, ge=0)
    invoice: bool = False
    income: int = Field(default=0, ge=0)
    save: int = Field(default=0, ge=0)
    buy: str | None = None
    buy_amount: int = Field(default=0, ge=0)
    chance: float = Field(default=0, ge=0, le=1)
    chance_cost: int = Field(default=0, ge=0)
    chance_income: int = Field(default=0, ge=0)
    chance_text: str = ""
    miss_text: str = ""
    fixed_price: bool = False
    follow: str | None = None
    follow_days: int = Field(default=0, ge=0, le=120)
    cancel_monthly: str | None = None
    insure: bool = False          # 選了之後有醫療保障（規則版本 2 的定期醫療險）
    tags: list[ClientTag] = []    # 客戶在意的事（規則版本 2；自動選項與評分用）


class EventWhen(BaseModel):
    """隨機事件的條件；None 或空白代表不限。

    market：當天是交易日，且大盤漲跌達 market_event_move（up 為漲、down 為跌）；holding：是否持有任何標的。
    renter、student、employed：是否租屋、學生、有雇主（規則版本 2）。
    """

    weekday: bool | None = None
    months: list[int] = []
    commute: list[str] = []
    overtime: bool | None = None
    market: Literal["up", "down"] | None = None
    holding: bool | None = None
    renter: bool | None = None
    student: bool | None = None
    employed: bool | None = None


class RandomEvent(BaseModel):
    """隨機的選擇事件；texts 有內容時，事件文字以種子從 text 與 texts 中選一個（Y4）。

    chain 為 true 的事件是連鎖事件的後續（D-96）：不會被隨機抽到，只由選項的 follow 排程出現，也不看 when。
    """

    id: str
    title: str
    text: str
    texts: list[str] = []
    weight: int = Field(gt=0)
    when: EventWhen = EventWhen()
    chain: bool = False
    auto: bool = False            # 自動事件：由引擎挑選項、不暫停（規則版本 2）
    topic: str = ""               # 主題；同一年不重複（規則版本 2）
    options: list[EventOption]
    default: str = ""             # 平行人生分歧後用的預設選項（第 17.3 節）；載入時檢查


class FixedEvent(BaseModel):
    """固定日期的事件：choice 為選擇事件，lottery 為抽獎（依種子決定中不中）。"""

    id: str
    date: str
    title: str
    text: str
    kind: Literal["choice", "lottery"]
    auto: bool = False
    topic: str = ""
    options: list[EventOption] = []
    default: str = ""             # choice 事件的預設選項（第 17.3 節）
    chance: float = Field(default=0, ge=0, le=1)
    prize: int = 0
    win_text: str = ""
    lose_text: str = ""


class InvoicePrize(BaseModel):
    """發票的一個獎項。"""

    label: str
    amount: int
    chance: float = Field(gt=0, lt=1)


class Invoice(BaseModel):
    """統一發票開獎規則（D-72）。"""

    draw_day: int
    first_month: int
    prizes: list[InvoicePrize]
    tip: str


class Schedule(BaseModel):
    """每月固定的日期。"""

    bills_day: int = 1
    debt_day: int = 15
    default_payday: int = 5


class DailyEnv(BaseModel):
    """daily_env.yaml 的內容。"""

    version: str
    cities: list[City]
    commutes: list[Choice]
    occupations: list[Choice]
    meals: dict[str, MealSlot]
    default_daily_meals: int
    goods: Goods
    budget_keywords: dict[BudgetKind, list[str]]
    household_food_share: float
    other_food_share: float
    schedule: Schedule
    holidays: dict[str, str]
    festival_bonus: list[str]
    invoice: Invoice
    market_move: float
    market_event_move: float = 0.015
    market_event_rate: float = Field(default=0.2, ge=0, le=1)
    plain_texts: dict[str, list[str]]
    fixed_events: list[FixedEvent]
    random_events: list[RandomEvent]
    auto_event_rate: float = Field(default=0.0, ge=0, le=1)   # 規則版本 2：每天出現自動事件的機率

    @model_validator(mode="after")
    def _check_follow(self) -> "DailyEnv":
        """follow 必須指向 chain 為 true 的隨機事件且 follow_days 大於 0；cancel_monthly 必須指向有每月支出選項的事件；
        有選項的事件與日用品都要有 default，且是自己的選項（第 17.3 節）。"""
        chains = {e.id for e in self.random_events if e.chain}
        events = [*self.random_events, *self.fixed_events]
        recurring = {e.id for e in events if any(o.monthly for o in e.options)}
        for event in events:
            for option in event.options:
                if option.follow is not None and (option.follow not in chains or option.follow_days <= 0):
                    raise ValueError(f"{event.id}.{option.id} 的 follow 無效：{option.follow}")
                if option.cancel_monthly is not None and option.cancel_monthly not in recurring:
                    raise ValueError(f"{event.id}.{option.id} 的 cancel_monthly 無效：{option.cancel_monthly}")
            if event.options and event.default not in {o.id for o in event.options}:
                raise ValueError(f"{event.id} 的 default 必須是自己的選項：{event.default!r}")
        if self.goods.default not in {o.id for o in self.goods.options}:
            raise ValueError(f"goods 的 default 必須是自己的選項：{self.goods.default!r}")
        return self

    def city(self, city_id: str) -> City:
        """依 id 取城市；不存在時丟出 KeyError。"""
        for city in self.cities:
            if city.id == city_id:
                return city
        raise KeyError(city_id)

    def label_of(self, items: list[Choice], item_id: str) -> str:
        """通勤方式或職業類型的中文名稱。"""
        return next((i.label for i in items if i.id == item_id), item_id)


class Person(BaseModel):
    """角色細節（people.yaml）或 self 模式在開始頁選的內容。"""

    occupation: str = "上班族"
    overtime: bool = False
    city: str = "new_taipei"
    commute: str = "mrt"
    payday: int = Field(default=5, ge=1, le=28)
    festival_bonus: int = Field(default=0, ge=0, le=1_000_000)
    eaters: float = Field(default=1, ge=1, le=10)
    intro: str = ""
    student: bool = False         # 學生：不出現績效面談等上班族事件（architecture_client.md 第 1.3 節）
    renter: bool = True           # 租屋：才會出現房東漲租
    employed: bool = True         # 有雇主（self 模式選自營或接案時為 False）：才會出現績效面談


class Budget(BaseModel):
    """檔案的每月生活支出拆分（第 7 節）。"""

    food: int = 0                 # 由三餐取代
    goods: int = 0                # 由日用品補貨取代
    fixed: int = 0                # 每月帳單日扣款
    other: int = 0                # 平均分攤到每天
    fixed_items: list[str] = []
    food_from_default: bool = False   # 檔案沒有餐飲預算，三餐以預設餐費另計


def _path(file: str) -> Path:
    """相對專案根目錄的路徑轉成絕對路徑。"""
    p = Path(file)
    return p if p.is_absolute() else PROJECT_ROOT / p


def _settings() -> tuple[str, str]:
    """設定中的 daily_env_file 與 people_file；讀不到設定時用預設值。"""
    try:
        from shared.config import load_config

        life = load_config().life
        return life.daily_env_file, life.people_file
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        return DEFAULT_ENV_FILE, DEFAULT_PEOPLE_FILE


@lru_cache(maxsize=4)
def load_env(path: str | None = None) -> DailyEnv:
    """讀取並快取生活環境檔；三餐必須有早餐、午餐、晚餐。"""
    env = DailyEnv(**yaml.safe_load(_path(path or _settings()[0]).read_text(encoding="utf-8")))
    missing = [s for s in MEAL_SLOTS if s not in env.meals]
    if missing:
        raise ValueError(f"生活環境檔缺少三餐：{missing}")
    env.goods.get(env.goods.default)
    return env


@lru_cache(maxsize=4)
def load_people(path: str | None = None) -> dict[str, Person]:
    """讀取並快取角色細節：{persona_id: Person}。"""
    raw = yaml.safe_load(_path(path or _settings()[1]).read_text(encoding="utf-8"))
    return {pid: Person(**data) for pid, data in (raw.get("people") or {}).items()}


@lru_cache(maxsize=16)
def load_env_v2(events_file: str, name: str, path: str | None = None) -> DailyEnv:
    """規則版本 2 的生活環境：沿用生活環境檔，事件改用 events_file，文字中的 {name} 換成客戶的稱呼。"""
    raw = yaml.safe_load(_path(events_file).read_text(encoding="utf-8"))
    events = {k: raw[k] for k in ("fixed_events", "random_events", "auto_event_rate")}
    return DailyEnv(**(load_env(path).model_dump() | fill_name(events, name)))


def fill_name(value: object, name: str) -> Any:
    """把巢狀資料中每個字串的 {name} 換成客戶的稱呼。"""
    if isinstance(value, str):
        return value.replace("{name}", name)
    if isinstance(value, dict):
        return {k: fill_name(v, name) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_name(v, name) for v in value]
    return value


def person_for(profile: PlanProfile, people: dict[str, Person] | None = None) -> Person | None:
    """練習角色的細節；self 模式或沒有資料時回傳 None（由開始頁選擇）。"""
    if profile.mode != "persona" or profile.persona_id is None:
        return None
    return (people if people is not None else load_people()).get(profile.persona_id)


def default_eaters(profile: PlanProfile) -> float:
    """self 模式的用餐人數：1 + 0.5 × 扶養人數。"""
    return 1 + 0.5 * profile.dependents


# ---------------------------------------------------------------- 價格


def scaled(base: int, factor: float) -> int:
    """基準價 × 係數，四捨五入到元。"""
    return calc.money(base * factor)


def meal_price(env: DailyEnv, slot: str, option_id: str, person: Person) -> int:
    """一餐的實際價格：基準價 × 城市係數 × 用餐人數。"""
    return scaled(env.meals[slot].get(option_id).price, env.city(person.city).factor * person.eaters)


def meals_cost(env: DailyEnv, habits: dict[str, str], person: Person) -> int:
    """三餐合計。"""
    return sum(meal_price(env, slot, habits[slot], person) for slot in MEAL_SLOTS)


def option_cost(env: DailyEnv, option: EventOption, person: Person, monthly_income: int) -> int:
    """事件選項的一次性支出（正數）。"""
    if option.income_factor:
        return calc.money(monthly_income * option.income_factor / 100) * 100
    base = option.car_cost if person.commute == "car" and option.car_cost is not None else option.cost
    return option_scaled(env, option, base, person)


def option_scaled(env: DailyEnv, option: EventOption, base: int, person: Person) -> int:
    """選項的金額（一次性支出、每月支出或機率支出）換算成實際金額：fixed_price 時不乘城市係數。"""
    return base if option.fixed_price else scaled(base, env.city(person.city).factor)


def overtime_income(option: EventOption, monthly_salary: int) -> int:
    """加班收入：月薪 ÷ 240 × 1.34 × 時數（勞基法前兩小時的加給），四捨五入到元。"""
    return calc.money(monthly_salary / 240 * 1.34 * option.overtime_hours)


# ---------------------------------------------------------------- 預算拆分與三餐校準


def classify(name: str, env: DailyEnv) -> BudgetKind:
    """支出項目名稱的分類；依 budget_keywords 的順序比對，都不符合時為 other。"""
    for kind, words in env.budget_keywords.items():
        if any(w in name for w in words):
            return kind
    return "other"


def split_budget(profile: PlanProfile, env: DailyEnv, person: Person | None = None) -> Budget:
    """把檔案的每月生活支出拆成三餐、日用品、固定帳單與其他日常（D-75）。

    沒有日用品項目時，從「其他」移出預設補貨方式一個月的花費，讓預設習慣下的每月支出仍等於檔案。
    """
    budget = Budget()
    for item in profile.expenses:
        kind = classify(item.name, env)
        if kind == "household":
            food = calc.money(item.monthly * env.household_food_share)
            budget.food += food
            budget.other += item.monthly - food
        elif kind == "fixed":
            budget.fixed += item.monthly
            budget.fixed_items.append(item.name)
        else:
            setattr(budget, kind, getattr(budget, kind) + item.monthly)
    if budget.food == 0 and budget.other > 0:
        moved = calc.money(budget.other * env.other_food_share)
        budget.food, budget.other = moved, budget.other - moved
    if budget.food == 0:
        budget.food_from_default = True
    if budget.goods == 0 and budget.other > 0:
        option = env.goods.get(env.goods.default)
        factor = env.city(person.city).factor if person else 1.0
        moved = min(budget.other, calc.money(scaled(option.price, factor) * 30 / option.days))
        budget.goods, budget.other = moved, budget.other - moved
    return budget


def calibrate_meals(env: DailyEnv, person: Person, monthly_food: int, days: int = 30) -> dict[str, str]:
    """三餐習慣：每日成本最接近 monthly_food ÷ days 的組合（同差距取較便宜者）；沒有預算時用預設餐費。"""
    if monthly_food > 0:
        target = monthly_food / days
    else:
        target = env.default_daily_meals * env.city(person.city).factor * person.eaters
    best: tuple[float, int, dict[str, str]] | None = None
    for combo in itertools.product(*(env.meals[s].options for s in MEAL_SLOTS)):
        habits = dict(zip(MEAL_SLOTS, (o.id for o in combo)))
        cost = meals_cost(env, habits, person)
        key = (abs(cost - target), cost)
        if best is None or key < best[:2]:
            best = (key[0], key[1], habits)
    assert best is not None
    return best[2]


def daily_other(budget: Budget, days: int = 30) -> int:
    """每天分攤的其他日常支出（每月 ÷ 30，四捨五入到元）。"""
    return calc.money(budget.other / days)
