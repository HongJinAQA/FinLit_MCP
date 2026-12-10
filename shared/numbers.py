"""數字抽取與比對（System 2 專用；架構書 v3 第 5.8 節）。

Audit（A2、A3、A4、A7、A8）與 finlit-knowledge 的 check_claim 共用這裡的規則。
tests/eval_coach.py 不得引用本模組（評分程式獨立於 Audit）。

已知限制：中文數字（「三年」「五千元」「千分之一」）不解析。
"""

import re
from typing import Literal

from pydantic import BaseModel

Unit = Literal["money", "percent", "shares", "months", "years", "plain"]

# 全形轉半形（逐字替換，長度不變，位置可以直接對回原文）
_FULLWIDTH = str.maketrans({
    **{chr(0xFF10 + i): str(i) for i in range(10)},
    "％": "%",
    "．": ".",
    "−": "-",
    "－": "-",
    "［": "[",
    "］": "]",
    "／": "/",
})

_NUMBER = re.compile(
    r"(?P<sign>-)?(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d+))?\s*"
    r"(?P<mult>千萬|萬|億|千)?\s*(?P<unit>%|個百分點|元|塊|股|個月|年)?"
)

_MULT = {"千萬": 10_000_000.0, "萬": 10_000.0, "億": 100_000_000.0, "千": 1_000.0}
_UNIT = {"%": "percent", "個百分點": "percent", "元": "money", "塊": "money",
         "股": "shares", "個月": "months", "年": "years"}

# 不列入的片段：引用標記、日期、條列編號
_CITATION = re.compile(r"\[\s*\d+(?:\s*[,，、]\s*\d+)*\s*\]")
_DATE_PATTERNS = [
    # 西元 YYYY-MM-DD、YYYY/M/D
    re.compile(r"(?P<y>(?:19|20)\d{2})[-/](?P<m>\d{1,2})(?:[-/](?P<d>\d{1,2}))?"),
    # 西元 YYYY 年 M 月 D 日、YYYY 年 M 月、YYYY 年（只有 19xx、20xx）
    re.compile(r"(?P<y>(?:19|20)\d{2})\s*年(?:\s*(?P<m>\d{1,2})\s*月(?:\s*(?P<d>\d{1,2})\s*日)?)?"),
    # 民國 1xx 年 M 月 D 日（前面有「民國」，或後面接月份）
    re.compile(r"民國\s*(?P<ry>\d{2,3})\s*年(?:\s*(?P<m>\d{1,2})\s*月(?:\s*(?P<d>\d{1,2})\s*日)?)?"),
    re.compile(r"(?P<ry>1\d{2})\s*年\s*(?P<m>\d{1,2})\s*月(?:\s*(?P<d>\d{1,2})\s*日)?"),
    # 民國 1xx/M/D
    re.compile(r"(?<!\d)(?P<ry>1\d{2})/(?P<m>\d{1,2})/(?P<d>\d{1,2})"),
]
_BULLET = re.compile(r"(?m)^[ \t]*\d{1,2}[.、)](?!\d)")
_ORDINAL = re.compile(r"第\s*$")
_MONEY_PREFIX = re.compile(r"(NT\$|\$|新臺幣|新台幣|台幣|臺幣)\s*$")
_NON_MONEY_AFTER = "人張戶次件筆名"
# 數量詞：A3 對 10 以下整數的「2 檔」「3 個步驟」不檢查
_COUNTERS = "個檔支隻次點步項種筆張位家天週周名條題輪期回"
_SENTENCE_END = re.compile(r"[。！？!?；;\n]")
_TRAILING_CITATIONS = re.compile(r"(?:\s*\[\s*\d+(?:\s*[,，、]\s*\d+)*\s*\])+")


class NumberMention(BaseModel):
    """文字中的一個數字。"""

    raw: str
    value: float            # 百分比存成小數：2.28% → 0.0228；「萬」已換算：18.5 萬 → 185000
    unit: Unit
    decimals: int           # 原文的小數位數，用來算顯示精度容許
    scale: float            # 原文的倍率：% 為 0.01、萬為 10000、其他為 1
    start: int
    end: int
    sentence: int           # 所在句子的序號
    counter: str | None = None   # 數字後緊接的量詞（例如「檔」「個」）；沒有時為 None


def normalize(text: str) -> str:
    """全形數字、％、全形括號等轉半形；數字之間的全形逗號轉半形。長度不變。"""
    out = text.translate(_FULLWIDTH)
    return re.sub(r"(?<=\d)，(?=\d{3}(?!\d))", ",", out)


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """回傳每個句子在原文的 [start, end)；句末標點後緊接的引用標記 [n] 歸屬前一句。"""
    norm = normalize(text)
    spans: list[tuple[int, int]] = []
    start = 0
    pos = 0
    while pos < len(norm):
        match = _SENTENCE_END.search(norm, pos)
        if not match:
            break
        end = match.end()
        tail = _TRAILING_CITATIONS.match(norm, end)
        if tail:
            end = tail.end()
        spans.append((start, end))
        start = pos = end
    if start < len(norm):
        spans.append((start, len(norm)))
    return [(s, e) for s, e in spans if norm[s:e].strip()]


def split_sentences(text: str) -> list[str]:
    """以「。！？；」與換行切句；句末標點後的引用標記 [n] 歸屬前一句。"""
    return [text[s:e] for s, e in _sentence_spans(text)]


def sentence_index(text: str, pos: int) -> int:
    """回傳位置 pos 所在句子的序號（從 0 開始）；不在任何句子內時回傳最接近的前一句。"""
    index = 0
    for i, (s, e) in enumerate(_sentence_spans(text)):
        if s <= pos:
            index = i
        if s <= pos < e:
            return i
    return index


def _date_matches(norm: str) -> list[tuple[int, int, str]]:
    """抽出日期片段，回傳 (start, end, 正規化日期)；正規化為 YYYY、YYYY-MM 或 YYYY-MM-DD。"""
    found: list[tuple[int, int, str]] = []
    taken: list[tuple[int, int]] = []
    for pattern in _DATE_PATTERNS:
        for m in pattern.finditer(norm):
            s, e = m.span()
            if any(s < te and ts < e for ts, te in taken):
                continue
            if s > 0 and norm[s - 1].isdigit():
                continue
            if e < len(norm) and norm[e].isdigit():
                continue
            groups = m.groupdict()
            if groups.get("ry"):
                year = int(groups["ry"]) + 1911
            else:
                year = int(groups["y"])
            month = groups.get("m")
            day = groups.get("d")
            if month and not 1 <= int(month) <= 12:
                continue
            if day and not 1 <= int(day) <= 31:
                continue
            value = f"{year:04d}"
            if month:
                value += f"-{int(month):02d}"
                if day:
                    value += f"-{int(day):02d}"
            found.append((s, e, value))
            taken.append((s, e))
    found.sort()
    return found


def extract_dates(text: str) -> list[str]:
    """抽出文字中的日期，正規化為 YYYY、YYYY-MM 或 YYYY-MM-DD（民國年加 1911）。"""
    return [value for _, _, value in _date_matches(normalize(text))]


def date_matches(mentioned: str, source: str) -> bool:
    """草稿中的日期（可能只有年或年月）是否與來源日期一致：來源日期以它開頭即算一致。"""
    return bool(mentioned) and (source == mentioned or source.startswith(mentioned + "-"))


def extract_numbers(text: str, codes: set[str] | frozenset[str] = frozenset()) -> list[NumberMention]:
    """抽出文字中的數字（不含引用標記、日期、代號、條列編號、「第 n」與 165）。

    codes 為本輪工具結果中的證券代號，出現時不列入。
    """
    norm = normalize(text)
    skip: list[tuple[int, int]] = []
    skip += [m.span() for m in _CITATION.finditer(norm)]
    skip += [(s, e) for s, e, _ in _date_matches(norm)]
    skip += [m.span() for m in _BULLET.finditer(norm)]
    spans = _sentence_spans(text)

    mentions: list[NumberMention] = []
    for m in _NUMBER.finditer(norm):
        sign = m.group("sign")
        start = m.start("int")
        if sign and (m.start() == 0 or not (norm[m.start() - 1].isalnum())):
            start = m.start()
        else:
            sign = None
        end = m.end()
        int_part = m.group("int")
        dec = m.group("dec")
        mult = m.group("mult")
        unit_raw = m.group("unit")
        # 去掉結尾的空白（\s* 可能吃到空白但沒有單位）
        while end > start and norm[end - 1].isspace():
            end -= 1
        first = m.start("int")
        if any(s < end and first < e for s, e in skip):
            continue
        before = norm[first - 1] if first > 0 else ""
        num_end = m.end("dec") if dec else m.end("int")
        after = norm[num_end] if num_end < len(norm) else ""
        if before.isascii() and before.isalpha():
            continue
        if after.isascii() and after.isalpha() and not mult and not unit_raw:
            continue
        if _ORDINAL.search(norm[max(0, first - 3):first]):
            continue
        digits = int_part.replace(",", "")
        if dec is None and not mult and not unit_raw:
            if digits == "165":
                continue
            if 4 <= len(digits) <= 6 and digits.startswith("0"):
                continue
        if dec is None and digits in codes:
            continue

        number = float(digits + ("." + dec if dec else ""))
        scale = _MULT[mult] if mult else 1.0
        unit: Unit = "plain"
        if unit_raw:
            unit = _UNIT[unit_raw]  # type: ignore[assignment]
            if unit == "percent":
                scale = 0.01
        elif mult:
            nxt = norm[end] if end < len(norm) else ""
            unit = "plain" if nxt and nxt in _NON_MONEY_AFTER else "money"
        if unit == "plain" and _MONEY_PREFIX.search(norm[max(0, first - 4):first]):
            unit = "money"
        value = number * scale
        if sign:
            value = -value
        counter = None
        if unit == "plain" and end < len(norm):
            rest = norm[end:end + 2].lstrip()
            if rest and rest[0] in _COUNTERS and not rest.startswith("個月"):
                counter = rest[0]
        sentence = 0
        for i, (s, e) in enumerate(spans):
            if s <= first:
                sentence = i
            if s <= first < e:
                break
        mentions.append(NumberMention(
            raw=text[start:end], value=value, unit=unit,
            decimals=len(dec) if dec else 0, scale=scale,
            start=start, end=end, sentence=sentence, counter=counter,
        ))
    return mentions


def numbers_in_data(data: object) -> list[float]:
    """走訪 dict／list 的所有數值；字串欄位也用 extract_numbers() 抽數字。布林值不算。"""
    values: list[float] = []

    def walk(obj: object) -> None:
        """遞迴收集數值。"""
        if isinstance(obj, bool) or obj is None:
            return
        if isinstance(obj, (int, float)):
            values.append(float(obj))
        elif isinstance(obj, str):
            values.extend(m.value for m in extract_numbers(obj))
        elif isinstance(obj, dict):
            for item in obj.values():
                walk(item)
        elif isinstance(obj, (list, tuple, set)):
            for item in obj:
                walk(item)

    walk(data)
    return values


def tolerance(m: NumberMention, v: float, rel_tol: float, money_abs: float) -> float:
    """容許誤差 = max(rel_tol × |v|, 顯示精度容許, money 時為 money_abs)。"""
    display = 0.5 * 10 ** (-m.decimals) * m.scale
    tol = max(rel_tol * abs(v), display)
    if m.unit == "money":
        tol = max(tol, money_abs)
    return tol


def matches(m: NumberMention, v: float, rel_tol: float = 0.001, money_abs: float = 1.0) -> bool:
    """數字 m 是否等於數值 v（在容許誤差內）。

    比對時取絕對值（「跌了 2.28%」對 −0.02277）；percent 同時比對 v 與 v ÷ 100
    （API 的殖利率以 % 為單位）。
    """
    candidates = [v]
    if m.unit == "percent":
        candidates.append(v / 100)
    target = abs(m.value)
    return any(abs(target - abs(c)) <= tolerance(m, c, rel_tol, money_abs) for c in candidates)


_BARE_INT = re.compile(r"(?<![\d,.])(\d{4,})(?![\d,]|\.\d)")


def group_digits(text: str) -> str:
    """畫面顯示用：4 位以上、沒有千分位的整數加上逗號（第 16.2 節）。

    小數、已有逗號的數字與「19xx／20xx 年」不改；查核仍以原文進行。
    """
    def repl(m: re.Match) -> str:
        """一個整數加上千分位。"""
        digits = m.group(1)
        rest = text[m.end():m.end() + 2].lstrip()
        if len(digits) == 4 and digits[:2] in ("19", "20") and rest.startswith("年"):
            return digits
        return f"{int(digits):,}"

    return _BARE_INT.sub(repl, text)
