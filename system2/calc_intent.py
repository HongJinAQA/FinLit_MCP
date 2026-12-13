"""計算題辨識：從學生訊息抽出計算工具的參數，讓 Coordinator 在生成前先算好答案卷（決策 D-119）。

只用規則（正規表示式），不呼叫 LLM。抽不到完整參數時回傳空清單，交給 Agent 自己選工具；
參數範圍由 finlit-sim 的工具檢查（不合理時工具回傳 failed，照樣放進答案卷）。

另外提供「這筆錢」的抽取（docs/spec/architecture_profile.md 第 3.3 節）：invest_amounts、is_invest_question。

目前支援：
- fv_monthly：每月定額存入的期末金額（「每月存 5,000 元、年利率 2%、存 3 年」）
- recovery_gain：下跌後回本需要的漲幅（「跌 20% 要漲多少才回本」）
"""

import re

_NUM = r"(\d+(?:\.\d+)?)"
_PAYMENT = re.compile(r"(?:每個?月|月)[^0-9，。,；;？?]{0,8}?" + _NUM + r"\s*(萬)?\s*(?:元|塊)")
_RATE = re.compile(r"(?:年利率|年化報酬率?|年報酬率?|年息|利率|報酬率)\s*(?:為|是|約|大約)?\s*" + _NUM + r"\s*[%％]")
_YEARS = re.compile(_NUM + r"\s*年(?!利率|報酬|化|息|起|度|級)")
_MONTHS = re.compile(r"(\d+)\s*個月")
_FV_WORDS = ("本利和", "期末", "累積", "存到", "會有多少", "變成多少", "總共有多少", "大約是多少", "有多少錢")
_RATE_QUESTION = ("需要多少報酬", "要多少報酬", "報酬率要多少", "需要多少利率", "目標")
_DROP = re.compile(r"(?:跌|下跌|虧損|賠|虧)\s*了?\s*" + _NUM + r"\s*[%％]")
_RECOVERY_WORDS = ("回本", "回到原點", "漲回", "回到原本")
MAX_YEARS = 60
# 「這筆錢」：數字＋萬（元可省略）或數字＋元／塊
_AMOUNT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:(萬)\s*(?:元|塊)?|(?:元|塊))")
INVEST_WORDS = ("買", "投入", "投資", "單筆", "定期定額", "ETF", "股票", "存股", "進場", "梭哈")


def _plain(message: str) -> str:
    """去掉千分位逗號（只去數字之間的逗號），全形百分號照舊。"""
    return re.sub(r"(?<=\d),(?=\d{3})", "", message)


def _fv_monthly(text: str) -> dict | None:
    """fv_monthly 的參數；缺任何一項時回傳 None。"""
    if not any(w in text for w in _FV_WORDS) or any(w in text for w in _RATE_QUESTION):
        return None
    payment = _PAYMENT.search(text)
    rate = _RATE.search(text)
    if payment is None or rate is None:
        return None
    years: float | None = None
    for m in _YEARS.finditer(text):
        value = float(m.group(1))
        if 0 < value <= MAX_YEARS:
            years = value
            break
    if years is None:
        months = _MONTHS.search(text)
        if months is None or int(months.group(1)) <= 0:
            return None
        years = int(months.group(1)) / 12
    amount = float(payment.group(1)) * (10_000 if payment.group(2) else 1)
    args: dict = {"payment": int(round(amount)), "annual_rate": round(float(rate.group(1)) / 100, 6),
                  "years": int(years) if years == int(years) else years}
    if "月初" in text or "期初" in text:
        args["timing"] = "begin"
    return args


def _recovery_gain(text: str) -> dict | None:
    """recovery_gain 的參數；缺跌幅或沒有問回本時回傳 None。"""
    if not any(w in text for w in _RECOVERY_WORDS):
        return None
    drop = _DROP.search(text)
    if drop is None:
        return None
    pct = float(drop.group(1))
    if not 0 < pct < 100:
        return None
    return {"drawdown": round(-pct / 100, 6)}


def detect_calcs(message: str) -> list[tuple[str, dict]]:
    """回傳 [(工具名稱, 參數)]；不是計算題或參數不完整時回傳空清單。"""
    text = _plain(message)
    found: list[tuple[str, dict]] = []
    fv = _fv_monthly(text)
    if fv is not None:
        found.append(("fv_monthly", fv))
    recovery = _recovery_gain(text)
    if recovery is not None:
        found.append(("recovery_gain", recovery))
    return found


def invest_amounts(message: str) -> list[int]:
    """訊息中所有「數字＋（萬）＋元／塊」的金額（元），去重後依出現順序回傳。"""
    found: list[int] = []
    for m in _AMOUNT.finditer(_plain(message)):
        value = int(round(float(m.group(1)) * (10_000 if m.group(2) else 1)))
        if value > 0 and value not in found:
            found.append(value)
    return found


def is_invest_question(message: str, codes: list[str]) -> bool:
    """訊息是否與投資有關：含投資詞，或 codes（Coordinator 找到的代號）不為空。"""
    return bool(codes) or any(w in message for w in INVEST_WORDS)
