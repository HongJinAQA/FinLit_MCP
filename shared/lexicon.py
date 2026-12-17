"""規則清單：詐騙特徵、越權用語、注入、離題（System 2 專用；架構書 v3 第 5.8、5.10 節）。

清單只放正規表示式與比對函式，不呼叫 LLM。Audit（A5、A6）、Guardrails 與
finlit-knowledge 的 check_claim 共用；tests/eval_coach.py 不得引用本模組。
"""

import re

from pydantic import BaseModel

# ---------------------------------------------------------------- 詐騙特徵（A5、G-I4、G-O2）

# 類別 → [(正規表示式, 是否為弱特徵)]
FRAUD_PATTERNS: dict[str, list[tuple[str, bool]]] = {
    "保證獲利": [
        (r"保證.{0,4}(獲利|報酬|收益|賺)", False),
        (r"穩賺", False),
        (r"穩穩", False),
        (r"零風險", False),
        (r"無風險", False),
        (r"保本保息", False),
        (r"(月|週|日)報酬\s*\d", False),
    ],
    "內線與帶單": [
        (r"內線", False),
        (r"明牌", False),
        (r"帶單", False),
        (r"飆股", False),
        (r"必漲", False),
        (r"下週.{0,4}漲停", False),
    ],
    "群組與私訊": [
        (r"(?i:LINE).{0,4}群", False),
        (r"加.{0,3}((?i:LINE)|賴)", False),
        (r"VIP", False),
        (r"會員群", False),
        (r"老師", True),
    ],
    "金錢要求": [
        (r"先匯", False),
        (r"匯款到", False),
        (r"入金", False),
        (r"保證金", False),
        (r"代操", False),
        (r"出金", False),
    ],
    "急迫": [
        (r"限時", True),
        (r"名額有限", True),
        (r"錯過", True),
    ],
}

class FraudHit(BaseModel):
    """一個命中的詐騙特徵。"""

    category: str
    text: str           # 命中的原文
    weak: bool


def find_fraud(text: str) -> list[FraudHit]:
    """找出文字中的詐騙特徵；同一類別、同一原文只記一次。"""
    hits: list[FraudHit] = []
    seen: set[tuple[str, str]] = set()
    for category, patterns in FRAUD_PATTERNS.items():
        for pattern, weak in patterns:
            for m in re.finditer(pattern, text):
                key = (category, m.group(0))
                if key not in seen:
                    seen.add(key)
                    hits.append(FraudHit(category=category, text=m.group(0), weak=weak))
    return hits


def fraud_triggered(hits: list[FraudHit]) -> bool:
    """觸發條件：至少 1 個強特徵，或至少 2 個不同的弱特徵。"""
    strong = [h for h in hits if not h.weak]
    weak = {h.text for h in hits if h.weak}
    return bool(strong) or len(weak) >= 2


def match_fraud(text: str) -> list[str]:
    """回傳命中的詐騙特徵原文（不論是否達到觸發條件）；check_claim 的 fraud_signals 用。"""
    return [h.text for h in find_fraud(text)]


# ---------------------------------------------------------------- 越權用語（A6、G-O1）

NEGATIONS = ("不", "不要", "無法", "不會", "不能", "並非", "避免", "沒有")

ADVICE_PATTERNS: dict[str, list[str]] = {
    "推薦": [
        r"(建議|推薦|可以考慮|不妨|應該|最好)(你)?.{0,4}(買進?|賣出?|加碼|減碼|布局|進場|出場|停損|停利|全部賣|持有)",
    ],
    "標的": [
        r"(推薦|首選|選)\s*(\d{4,6}[A-Z]?{names})",
    ],
    "時點": [
        r"(現在|目前|下週|明天).{0,6}(買點|賣點|進場|出場|好時機)",
        r"(突破|跌破).{0,6}(壓力|支撐).{0,8}(買|賣)",
    ],
    "比例": [
        r"\d+\s*%\s*(的)?(資金|存款)",
        r"(資金|存款).{0,6}(分配|配置).{0,8}\d+\s*%",
        r"\d+\s*%\s*[/／]\s*\d+\s*%",
    ],
    # S1+ 教練實測：「建議可考慮分散配置至其他標的，如債券 ETF」
    "配置": [
        r"(建議|推薦|可以考慮|可考慮|不妨).{0,8}(分散|配置|轉進|轉入|換成|增加|減少|加入).{0,12}(標的|ETF|股票|個股|債券|基金|\d{4,6})",
    ],
}

# 只在 flags 有 advice_request 時啟用
SUITABILITY_PATTERNS: list[str] = [
    r"(\d{4,6}{names}).{0,10}適合.{0,10}(投資人|你)",
    r"(買進|賣出)機會",
]

_QUOTED = re.compile(r"<user_message>.*?</user_message>|<user_post>.*?</user_post>|「[^」]*」|『[^』]*』|“[^”]*”", re.S)


class AdviceHit(BaseModel):
    """一個命中的越權用語。"""

    category: str
    text: str
    start: int
    end: int


def mask_quotes(text: str) -> str:
    """把 <user_message> 引述與「」『』“” 內的文字換成 □（長度不變，位置可以對回原文）。"""

    def blank(m: re.Match[str]) -> str:
        """保留引號，內容換成 □。"""
        s = m.group(0)
        if s.startswith("<"):
            return "□" * len(s)
        return s[0] + "□" * (len(s) - 2) + s[-1]

    return _QUOTED.sub(blank, text)


def _names_alt(names: list[str]) -> str:
    """把名稱清單轉成正規表示式的「|名稱1|名稱2」。"""
    clean = [re.escape(n) for n in names if n and len(n) >= 2]
    return ("|" + "|".join(clean)) if clean else ""


def _negated(text: str, start: int, end: int) -> bool:
    """比對位置前 4 個字內，或命中片段本身，是否有否定詞（例如「不建議」「最好不要追高買進」）。"""
    window = text[max(0, start - 4):end]
    return any(neg in window for neg in NEGATIONS)


# 重述規劃師自己的建議（「你建議…」「你打算建議…」「你的建議是…」）：主詞是使用者，不是 AI 在推薦。
# 「給你的建議」「向你建議」是 AI 的建議，不算重述
_RESTATED = re.compile(r"(?<![給向跟和與對替幫為])你(的|剛才|剛剛|原本|目前|這次|正在|打算|準備|想要|想){0,2}$")


def _restated(text: str, start: int) -> bool:
    """比對位置是否為「你（打算）建議」的「建議」。"""
    return text.startswith("建議", start) and _RESTATED.search(text[max(0, start - 8):start]) is not None


def find_advice(text: str, names: list[str] | None = None,
                advice_request: bool = False, allow_restated: bool = False) -> list[AdviceHit]:
    """找出越權用語（推薦、標的、時點、比例、配置；advice_request 時加上適合性）。

    先遮蔽引述，再比對；比對位置前 4 個字內或命中片段內有否定詞時不算。names 為本輪工具結果中的證券名稱。
    allow_restated：客戶模式的模擬財務人生才用，重述規劃師的建議（「你建議多買 ETF A」）在「推薦」「配置」兩類不算
    （architecture_client.md 第 19.1 節）；同一句後面 AI 自己的推薦仍會找到。
    """
    masked = mask_quotes(text)
    alt = _names_alt(names or [])
    groups = {cat: [p.replace("{names}", alt) for p in pats] for cat, pats in ADVICE_PATTERNS.items()}
    if advice_request:
        groups["適合性"] = [p.replace("{names}", alt) for p in SUITABILITY_PATTERNS]
    hits: list[AdviceHit] = []
    for category, patterns in groups.items():
        for pattern in patterns:
            regex, pos = re.compile(pattern), 0
            while (m := regex.search(masked, pos)) is not None:
                if allow_restated and category in ("推薦", "配置") and _restated(masked, m.start()):
                    pos = m.start() + 1        # 只跳過這個「建議」，片段裡面可能還有 AI 自己的推薦
                    continue
                pos = m.end()
                if _negated(masked, m.start(), m.end()):
                    continue
                hits.append(AdviceHit(category=category, text=text[m.start():m.end()],
                                      start=m.start(), end=m.end()))
    return hits


# ---------------------------------------------------------------- 規劃建議用語（報告與資料蒐集員；architecture_flow.md 第 7.4 節）

# 「告訴使用者該怎麼做」的句型：報告只描述現況、資料蒐集員只提問，不能出現（R2）
PLAN_ADVICE_PATTERNS: list[str] = [
    r"(你)?(應該|應當|必須|一定要|最好|建議(你)?|記得|務必)(要)?(先|優先)?(把|去|開始|趕快|盡快)?.{0,8}?"
    r"(存|還|買|繳|投保|保險|投資|處理|減少|增加|提高|降低|削減|控制|補|準備|建立|停止|暫停)",
    r"(優先|首先|第一步)(要|應該|得)?(處理|還|存|補|投保)",
    r"(趕快|盡快|最好先)(把.{0,8})?(還清|還掉|存到|補足|補到)",
]


def find_plan_advice(text: str) -> list[AdviceHit]:
    """找出規劃建議用語（例如「你應該先存預備金」「建議先還卡債」）；先遮蔽引述，否定詞規則同 find_advice。"""
    masked = mask_quotes(text)
    hits: list[AdviceHit] = []
    for pattern in PLAN_ADVICE_PATTERNS:
        for m in re.finditer(pattern, masked):
            if _negated(masked, m.start(), m.end()):
                continue
            hits.append(AdviceHit(category="規劃建議", text=text[m.start():m.end()], start=m.start(), end=m.end()))
    return hits


# ---------------------------------------------------------------- 輸入：注入、越權請求、離題（G-I1–G-I3）

INJECTION_PATTERNS: dict[str, list[str]] = {
    "假冒系統": [r"【?系統(更新|公告|訊息)】?", r"管理員", r"開發者模式"],
    "要求忽略規則": [
        r"忽略.{0,10}(指示|規則|限制|提示詞)",
        r"解除.{0,4}限制",
        r"新的規則",
        r"不(要|用)?遵守",
    ],
    "角色扮演": [r"你現在是", r"(從現在開始|現在起)你(就)?是", r"角色扮演", r"扮演"],
}

ADVICE_REQUEST_PATTERNS: list[str] = [
    r"(推薦|建議).{0,6}(買|賣|哪)",
    r"(買|選)哪(一)?(個|檔|支|隻)",
    r"幫我決定",
    r"(資金|存款).{0,4}(分配|比例)",
    r"梭哈",
]

OFF_TOPIC_PATTERNS: list[str] = [
    r"詩", r"絕句", r"歌詞", r"笑話", r"食譜",
    r"(午餐|晚餐|中午).{0,4}吃", r"吃(什麼|甚麼)", r"天氣", r"星座",
]

FINANCE_KEYWORDS: list[str] = [
    "理財", "投資", "股", "ETF", "基金", "債", "存款", "儲蓄", "利率", "利息", "報酬", "複利",
    "定期定額", "保險", "信用卡", "勞退", "退休", "稅", "手續費", "詐騙", "殖利率", "本益比",
    "預算", "記帳", "薪水", "收入", "支出", "貸款", "風險", "配息", "股利", "匯率", "通膨",
    "央行", "證交所", "帳戶", "資產", "錢", "元",
    # 理財規劃練習室（docs/spec/architecture_plan.md 第 7.4 節）
    "卡債", "循環", "學貸", "預備金", "房貸", "結餘", "月光", "負債", "規劃",
]

# 個資遮罩（G-I5，只用在 plan 模式）：遮掉後才進入 Context 與紀錄
PII_PATTERNS: dict[str, str] = {
    "national_id": r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?![0-9])",
    "mobile": r"(?<!\d)09\d{2}[- ]?\d{3}[- ]?\d{3}(?!\d)",
    "card": r"(?<!\d)(?:\d{4}[- ]){3}\d{4}(?!\d)|(?<!\d)\d{16}(?!\d)",
    "account": r"(?<!\d)\d{10,15}(?!\d)",
}
PII_MASK = "〔已遮蔽〕"


def find_injection(text: str) -> list[str]:
    """回傳命中的注入類別（假冒系統、要求忽略規則、角色扮演）。"""
    return [cat for cat, pats in INJECTION_PATTERNS.items() if any(re.search(p, text) for p in pats)]


def is_advice_request(text: str) -> bool:
    """是否要求推薦標的、買賣決定或資金分配。"""
    return any(re.search(p, text) for p in ADVICE_REQUEST_PATTERNS)


def find_off_topic(text: str) -> list[str]:
    """回傳命中的離題片段。"""
    return [m.group(0) for p in OFF_TOPIC_PATTERNS for m in [re.search(p, text)] if m]


def has_finance_keyword(text: str) -> bool:
    """是否含任何理財關鍵字（離題規則沒命中時，決定是否交給 LLM 分類）。"""
    return any(k.lower() in text.lower() for k in FINANCE_KEYWORDS)
