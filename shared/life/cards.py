"""卡片：定義、排程、抽卡、金額縮放與效果換算（docs/spec/architecture_life.md 第 8 節）。

金額表示式只允許「±amount」「±amount*係數」或整數，以白名單解析，不使用 eval。
抽卡以 profile_id 與月份為種子，同一位使用者重玩結果相同。
"""

import hashlib
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

from shared.config import PROJECT_ROOT
from shared.life.daily_env import fill_name
from shared.life.market import LifeMarket
from shared.life.models import CardEffect, NewDebt
from shared.plan import calc
from shared.plan.client import ClientTag

DEFAULT_CARDS_FILE = "exercises/life/cards.yaml"
Category = Literal["yearend", "budget", "market", "credit", "tax", "life", "fraud"]
CATEGORY_LABELS: dict[str, str] = {
    "yearend": "年終", "budget": "預算與消費", "market": "投資與市場", "credit": "信用與負債", "tax": "租稅",
    "life": "人生事件", "fraud": "詐騙",
}
EXPRESSION = re.compile(r"^\s*([+-])\s*(?:(amount)(?:\s*\*\s*(\d+(?:\.\d+)?))?|(\d+))\s*$")


class Amount(BaseModel):
    """卡片金額的基準：base × factor，四捨五入到百元。"""

    base: Literal["income", "living", "fixed"]
    factor: float


class CardOption(BaseModel):
    """決策卡的一個選項。"""

    id: str
    label: str
    effects: dict = {}
    over_plan: bool = False
    tags: list[ClientTag] = []      # 客戶在意的事（規則版本 2）


class Card(BaseModel):
    """一張卡片。"""

    id: str
    category: Category
    afp: str
    title: str
    text: str
    amount: Amount
    kind: Literal["event", "decision"]
    effects: dict = {}
    if_insured: dict | None = None
    options: list[CardOption] = []
    ref_code: str | None = None
    ref_offset: int = 0
    months: list[int] = []          # 只在這些月份出現（例如市場卡依真實行情固定月份）；空白代表不限
    topic: str = ""                 # 主題：當年相同主題的重要事件不再出現（規則版本 2）
    default: str = ""               # 決策卡的預設選項（平行人生，第 17.3 節）；載入時檢查


class Deck(BaseModel):
    """cards.yaml 的內容。"""

    schedule: dict[int, Category]
    cards: list[Card]

    def category_cards(self, category: str) -> list[Card]:
        """某一類別的卡片（依檔案順序）。"""
        return [c for c in self.cards if c.category == category]

    def get(self, card_id: str) -> Card:
        """依 id 取卡片；不存在時丟出 KeyError。"""
        for card in self.cards:
            if card.id == card_id:
                return card
        raise KeyError(f"沒有卡片 {card_id}")


class CardView(BaseModel):
    """給畫面與工具的卡片內容：金額與盲測代稱已代入，不含 effects 與 over_plan（不洩漏後果）。"""

    id: str
    category: str
    category_label: str
    afp: str
    title: str
    text: str
    kind: str
    amount: int
    options: list[dict] = []


def _path() -> Path:
    """設定中的卡片檔路徑；讀不到設定時用預設值。"""
    try:
        from shared.config import load_config

        file = load_config().life.cards_file
    except Exception:  # noqa: BLE001 — 純計算的測試不需要 .env
        file = DEFAULT_CARDS_FILE
    p = Path(file)
    return p if p.is_absolute() else PROJECT_ROOT / p


@lru_cache(maxsize=16)
def load_deck(path: str | None = None, name: str | None = None) -> Deck:
    """讀取並快取卡片檔；每個排程類別至少要有一張卡。name 有值時把文字中的 {name} 換成客戶的稱呼（規則版本 2）。"""
    file = Path(path) if path else _path()
    if not file.is_absolute():
        file = PROJECT_ROOT / file
    raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    if name is not None:
        raw = fill_name(raw, name)
    deck = Deck(**raw)
    for month, category in deck.schedule.items():
        cards = deck.category_cards(category)
        if not any(month in c.months for c in cards) and not any(not c.months for c in cards):
            raise ValueError(f"第 {month} 個月的類別 {category} 沒有卡片")
    for card in deck.cards:
        if card.kind == "decision" and card.default not in {o.id for o in card.options}:
            raise ValueError(f"卡片 {card.id} 的 default 必須是自己的選項：{card.default!r}")
    return deck


def draw(deck: Deck, profile_id: str, month: int) -> Card:
    """依排程與種子抽出第 month 個月的卡片。

    有指定 months 的卡片只在那些月份出現；同一類別在一輪中出現多次時，依種子排列輪流抽出，不會重複。
    """
    category = deck.schedule[month]
    pinned = [c for c in deck.category_cards(category) if month in c.months]
    if pinned:
        return pinned[0]
    candidates = [c for c in deck.category_cards(category) if not c.months]
    digest = hashlib.sha256(f"{profile_id}:{category}".encode()).digest()
    order = sorted(range(len(candidates)), key=lambda i: hashlib.sha256(digest + bytes([i])).digest())
    occurrence = sum(1 for m, c in deck.schedule.items() if c == category and m < month)
    return candidates[order[occurrence % len(order)]]


def scaled_amount(card: Card, income: int, living: int) -> int:
    """卡片金額：base × factor，四捨五入到百元。"""
    base = {"income": income, "living": living, "fixed": 1}[card.amount.base]
    return calc.money(base * card.amount.factor / 100) * 100


def evaluate(expr: str | int | float, amount: int) -> int:
    """金額表示式：「±amount」「±amount*係數」或整數（白名單解析）。"""
    if isinstance(expr, (int, float)):
        return int(expr)
    match = EXPRESSION.match(str(expr))
    if match is None:
        raise ValueError(f"不支援的金額表示式：{expr!r}")
    sign = -1 if match.group(1) == "-" else 1
    if match.group(2):
        factor = float(match.group(3)) if match.group(3) else 1.0
        return sign * calc.money(amount * factor)
    return sign * int(match.group(4))


def _fill(text: str, card: Card, amount: int, market: LifeMarket, month: int) -> str:
    """把文字中的 {amount}、{alias}、{change}、{market_change} 換成數值與代稱。"""
    values = {"amount": f"{amount:,}"}
    if card.ref_code:
        values["alias"] = market.alias(card.ref_code)
        values["change"] = f"{market.change(card.ref_code, month + card.ref_offset) * 100:+.1f}%"
    if "{market_change}" in text:
        values["market_change"] = f"{abs(market.benchmark_change(month)) * 100:.1f}%"
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


HIDDEN_AMOUNT = "（金額見畫面）"


def view(card: Card, amount: int, market: LifeMarket, month: int, hide_amount: bool = False) -> CardView:
    """畫面與工具用的卡片內容（不含效果）。hide_amount 為 True 時金額換成「（金額見畫面）」（沒有 R 權限的工具結果）。"""
    def fill(text: str) -> str:
        filled = _fill(text, card, amount, market, month)
        return filled.replace(f"{amount:,} 元", HIDDEN_AMOUNT) if hide_amount and amount else filled

    return CardView(id=card.id, category=card.category, category_label=CATEGORY_LABELS[card.category], afp=card.afp,
                    title=card.title, text=fill(card.text), kind=card.kind, amount=0 if hide_amount else amount,
                    options=[{"id": o.id, "label": fill(o.label)} for o in card.options])


def effect(card: Card, option_id: str | None, amount: int, insured: bool) -> CardEffect:
    """把卡片（與選項）換算成 CardEffect；決策卡必須選一個存在的選項。"""
    over_plan = False
    if card.kind == "decision":
        option = next((o for o in card.options if o.id == option_id), None)
        if option is None:
            raise ValueError(f"卡片 {card.id} 沒有選項 {option_id!r}")
        raw, over_plan = option.effects, option.over_plan
    else:
        raw = card.if_insured if insured and card.if_insured is not None else card.effects
    result = CardEffect(over_plan=over_plan)
    for key, value in raw.items():
        if key in ("cash", "income", "living_delta"):
            setattr(result, key, evaluate(value, amount))
        elif key == "debt":
            result.debt = NewDebt(name=value["name"], principal=evaluate(value["principal"], amount),
                                  annual_rate=float(value["annual_rate"]), months=int(value["months"]))
        elif key == "order":
            result.order_code = str(value["code"])
            result.order_amount = evaluate(value["amount"], amount)
        elif key == "insure":
            result.insure = bool(value)
        elif key == "fraud":
            result.fraud = value
        else:
            raise ValueError(f"卡片 {card.id} 有不支援的效果：{key}")
    return result
