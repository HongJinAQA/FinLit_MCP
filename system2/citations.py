"""引用產生：模型寫的 [n] → 系統產生的 Citation（架構書 v3 第 5.11 節）。

模型只能寫本輪工具結果的 ref 編號；顯示用的標題、網址與日期由這裡依 ToolCallRecord 查出。
不在可引用集合的編號與模型自寫的來源字串會被移除，並回報給 A1 與紀錄。
"""

import re
from typing import Literal

from pydantic import BaseModel

from shared.schemas import Citation, ToolCallRecord

Kind = Literal["kb", "market", "sim", "learner", "plan"]

# 引用標記：[1]、［2］、[1, 3]
MARKER = re.compile(r"[\[［]\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*[\]］]")
# 模型自寫的來源（A1 判定失敗；FINALIZE 一律移除）
SELF_SOURCE_PATTERNS: list[str] = [
    r"[（(]\s*(資料)?來源[:：][^）)]*[）)]",
    r"(資料)?來源[:：][^。\n]*",
    r"【[^】]{2,30}】",
]
_SERVER_KIND: dict[str, Kind] = {
    "finlit-knowledge": "kb", "finlit_knowledge": "kb", "knowledge": "kb",
    "finlit-market": "market", "finlit_market": "market", "market": "market",
    "finlit-sim": "sim", "finlit_sim": "sim", "sim": "sim",
    "finlit-learner": "learner", "finlit_learner": "learner", "learner": "learner",
    # 理財規劃練習室（docs/spec/architecture_plan.md）
    "finlit-profile": "plan", "finlit-plan": "plan", "finlit-practice": "plan",
}
_PLAN_TITLES: dict[str, str] = {
    "get_plan_summary": "你的財務健檢摘要",
    "try_allocation": "方案試算",
    "validate_plan_profile": "資料完整度檢查",
    "get_plan_raw": "你的收支明細",
    "get_plan_scenarios": "你的方案比較",
    "get_plan_step": "規劃進度",
    "get_fact_sheet": "客戶資料表",
    "get_life_month": "模擬財務人生：本月狀況",
    "get_behaviors": "模擬財務人生：行為紀錄",
    "get_life_day": "模擬財務人生：今天的狀況",
    "get_quarter_review": "季度會議：當季摘要",
    "get_life_review": "年終資產盤點",
    "replay_counterfactual": "平行人生：重跑比較",
    "plan_cashflow": "現金流試算",
    "plan_emergency_fund": "緊急預備金試算",
    "plan_debt_payoff": "還款試算",
    "plan_variance": "計畫與實際差異",
}
_MARKET_TITLES: dict[str, str] = {
    "get_quote": "證交所 每日收盤行情",
    "resolve_name": "證交所 每日收盤行情（名稱對照）",
    "get_valuation": "證交所 本益比、殖利率及股價淨值比",
    "get_policy_rate": "中央銀行 政策利率",
}
SIM_TITLE = "模擬引擎試算"
# 說明「查不到」的用語：查詢失敗的市場資料只能引用在這種句子（A1 與 FINALIZE 共用，D-120）
UNAVAILABLE = re.compile("無法(?:取得|查詢|查到|提供|得知)|暫時無法|取得失敗|查不到|查無|不含|不包含"
                         "|不在.{0,12}範圍|沒有.{0,8}資料")
_SENTENCE_END = "。！？!?\n"
# 不可被引用的工具（PREPARE 呼叫 get_profile 只給 A9 與 Context 用）
UNCITABLE_TOOLS = {"get_profile", "update_profile", "log_attempt"}


class Marker(BaseModel):
    """草稿中的一個引用標記。"""

    refs: list[int]
    start: int
    end: int


class FinalizeResult(BaseModel):
    """finalize_detailed() 的結果。"""

    text: str
    citations: list[Citation]
    removed_refs: list[int]        # 不在可引用集合而被移除的編號
    removed_sources: list[str]     # 被移除的自寫來源字串


def record_kind(rec: ToolCallRecord) -> Kind:
    """依 server 名稱（或 source 前綴）判斷工具結果的種類。"""
    kind = _SERVER_KIND.get(rec.server)
    if kind:
        return kind
    source = rec.result.source
    if source.startswith("kb:"):
        return "kb"
    if source.startswith("sim:"):
        return "sim"
    if source.startswith("learner:"):
        return "learner"
    if source.startswith("plan:"):
        return "plan"
    return "market"


def _empty_kb(rec: ToolCallRecord) -> bool:
    """知識庫結果沒有任何段落（search_docs 的 chunks 為空，或 check_claim 沒有證據）。

    這種結果沒有內容可以佐證任何句子，引用它只會顯示成空的標題「kb:」（D-120）。
    """
    if record_kind(rec) != "kb" or not isinstance(rec.result.data, dict):
        return False
    data = rec.result.data
    if "chunks" in data:
        return not data["chunks"]
    if rec.tool == "check_claim":
        return not data.get("evidence")
    return False


def citable_refs(records: list[ToolCallRecord]) -> set[int]:
    """可引用集合：status 為 ok 或 snapshot、不是學習者檔案工具、且不是沒有段落的知識庫結果。"""
    return {
        r.ref for r in records
        if r.result.status in ("ok", "snapshot") and r.tool not in UNCITABLE_TOOLS
        and record_kind(r) != "learner" and not _empty_kb(r)
    }


def failed_market_refs(records: list[ToolCallRecord]) -> set[int]:
    """查詢失敗的市場資料（不含 resolve_name）：只能用在說明「查不到」的句子（A1 檢查，D-120）。"""
    return {
        r.ref for r in records
        if r.result.status == "failed" and record_kind(r) == "market" and r.tool != "resolve_name" and r.ref > 0
    }


def find_markers(text: str) -> list[Marker]:
    """找出所有引用標記（含全形括號與一個括號內多個編號）。"""
    return [
        Marker(refs=[int(x) for x in re.split(r"\s*[,，、]\s*", m.group(1))], start=m.start(), end=m.end())
        for m in MARKER.finditer(text)
    ]


def find_self_sources(text: str) -> list[str]:
    """找出模型自寫的來源字串，例如「（來源：ETF 入門）」「【市場資料】」。"""
    found: list[str] = []
    taken: list[tuple[int, int]] = []
    for pattern in SELF_SOURCE_PATTERNS:
        for m in re.finditer(pattern, text):
            if any(m.start() < e and s < m.end() for s, e in taken):
                continue
            taken.append(m.span())
            found.append(m.group(0))
    return found


def codes_and_names(records: list[ToolCallRecord]) -> tuple[set[str], list[str]]:
    """從本輪工具結果收集證券代號與名稱（get_quote、get_valuation、resolve_name 等）。"""
    codes: set[str] = set()
    names: list[str] = []

    def take(obj: object) -> None:
        """遞迴收集 code 與 name 欄位。"""
        if isinstance(obj, dict):
            code = obj.get("code")
            if isinstance(code, str) and code:
                codes.add(code)
            name = obj.get("name")
            if isinstance(name, str) and len(name) >= 2 and name not in names:
                names.append(name)
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    take(value)
        elif isinstance(obj, list):
            for item in obj:
                take(item)

    for rec in records:
        if record_kind(rec) != "market":
            continue
        code = rec.args.get("code")
        if isinstance(code, str) and code:
            codes.add(code)
        take(rec.result.data)
    return codes, names


def _primary_chunk(rec: ToolCallRecord) -> dict:
    """kb 結果的代表段落：get_chunk 為 data 本身；search_docs 取 distance 最小的段落。"""
    data = rec.result.data
    chunks = data.get("chunks")
    if isinstance(chunks, list) and chunks:
        valid = [c for c in chunks if isinstance(c, dict)]
        if valid:
            return min(valid, key=lambda c: c.get("distance", 0) if isinstance(c.get("distance"), (int, float)) else 0)
    return data if isinstance(data, dict) else {}


def citation_for(rec: ToolCallRecord, no: int) -> Citation:
    """把一筆工具結果轉成顯示用的 Citation。"""
    kind = record_kind(rec)
    result = rec.result
    if kind == "kb":
        chunk = _primary_chunk(rec)
        title = str(chunk.get("title") or result.source)
        version = chunk.get("version_date") or result.data_date
        return Citation(no=no, ref=rec.ref, kind="kb", title=title,
                        chunk_id=chunk.get("chunk_id"), source_url=chunk.get("source_url"),
                        version_date=version, data_date=result.data_date)
    if kind == "sim":
        return Citation(no=no, ref=rec.ref, kind="sim", title=SIM_TITLE, chunk_id=None,
                        source_url=None, version_date=None, data_date=result.data_date)
    if kind == "plan":
        version = result.data.get("rule_version") if isinstance(result.data, dict) else None
        title = _PLAN_TITLES.get(rec.tool, rec.tool) + "（理財規劃計算" + (f"，規則 {version}" if version else "") + "）"
        return Citation(no=no, ref=rec.ref, kind="plan", title=title, chunk_id=None,
                        source_url=None, version_date=None, data_date=result.data_date)
    base = _MARKET_TITLES.get(rec.tool, f"市場資料 {rec.tool}")
    code = rec.args.get("code")
    if isinstance(code, str) and code and rec.tool in ("get_quote", "get_valuation"):
        base = f"{base} {code}"
    note = []
    if result.data_date:
        note.append(f"資料日期 {result.data_date}")
    if result.status == "snapshot":
        note.append("離線快照")
    if result.status == "failed":
        note.append("查無資料")
    title = f"{base}（{'，'.join(note)}）" if note else base
    return Citation(no=no, ref=rec.ref, kind="market", title=title, chunk_id=None,
                    source_url=None, version_date=None, data_date=result.data_date)


def _sentence_at(text: str, pos: int) -> str:
    """pos 所在的句子（以句號、問號、驚嘆號與換行分句；標記緊接在句號後時算前一句）。"""
    start = max(text.rfind(ch, 0, max(pos - 1, 0)) for ch in _SENTENCE_END) + 1
    ends = [i for i in (text.find(ch, pos) for ch in _SENTENCE_END) if i >= 0]
    return text[start:min(ends) if ends else len(text)]


def _merge_key(rec: ToolCallRecord) -> tuple:
    """合併用的鍵：kb 以代表段落的 doc_id 合併；其他每筆結果各自一個編號。"""
    if record_kind(rec) == "kb":
        doc = _primary_chunk(rec).get("doc_id")
        if doc:
            return ("kb", doc)
    return ("ref", rec.ref)


def _tidy(text: str) -> str:
    """移除標記後的空白整理：標點前的空白、連續空白。"""
    text = re.sub(r"[ \t]+([，。！？；：、,.!?;:）)])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return text.strip()


def finalize_detailed(text: str, records: list[ToolCallRecord]) -> FinalizeResult:
    """移除未知編號與自寫來源，依第一次出現的順序重新編號，產生 Citation 清單。"""
    by_ref = {r.ref: r for r in records}
    citable = citable_refs(records)
    failed = failed_market_refs(records)
    removed_sources = find_self_sources(text)
    for source in removed_sources:
        text = text.replace(source, "", 1)
    source_text = text

    removed_refs: list[int] = []
    key_to_no: dict[tuple, int] = {}
    citations: list[Citation] = []

    def renumber(m: re.Match[str]) -> str:
        """把一個標記換成新的顯示編號；全部未知時整個移除。"""
        nos: list[int] = []
        for raw in re.split(r"\s*[,，、]\s*", m.group(1)):
            ref = int(raw)
            # 查詢失敗的結果只在說明查不到的句子保留（D-120）
            usable = ref in citable or (ref in failed and UNAVAILABLE.search(_sentence_at(source_text, m.start())))
            if not usable:
                if ref not in removed_refs:
                    removed_refs.append(ref)
                continue
            key = _merge_key(by_ref[ref])
            if key not in key_to_no:
                key_to_no[key] = len(key_to_no) + 1
                citations.append(citation_for(by_ref[ref], key_to_no[key]))
            if key_to_no[key] not in nos:
                nos.append(key_to_no[key])
        return "".join(f"[{n}]" for n in nos)

    text = MARKER.sub(renumber, text)
    # 合併後相鄰重複的標記：[1][1] → [1]
    text = re.sub(r"(\[\d+\])(\s*\1)+", r"\1", text)
    return FinalizeResult(text=_tidy(text), citations=citations,
                          removed_refs=removed_refs, removed_sources=removed_sources)


def finalize(text: str, records: list[ToolCallRecord]) -> tuple[str, list[Citation]]:
    """架構書 v3 5.11 的介面：回傳整理後的文字與引用清單。"""
    result = finalize_detailed(text, records)
    return result.text, result.citations
