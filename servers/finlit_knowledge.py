"""finlit-knowledge MCP Server：知識庫檢索與說法比對（架構書 v3 第 5.2 節）。

S2 存取向量庫的唯一路徑是 system1/retriever.py 的 retrieve_detailed() 與 get_chunks()；
本模組不 import chromadb。測試以 set_backend() 注入假的檢索器（tests/fakes.py 的 FakeRetriever）。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_knowledge
"""

import re
from typing import Protocol

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, run_stdio, tool_function
from shared.config import load_config
from shared.schemas import ChunkDetail, ToolResult

SERVER_NAME = "finlit-knowledge"
SOURCE = "kb"
MAX_K = 10
CLAIM_UNITS = ("money", "percent")
# check_claim 切句的標點（規格 5.2：以「。！？；\n」切分）
_SENTENCE_SPLIT = re.compile(r"[。！？；\n]")
# 計算字元二元組前移除的字元：數字、空白、標點與符號（\W 不含中文字）
_STRIP = re.compile(r"[\W\d_]+")   # \W 已包含空白


class Retriever(Protocol):
    """finlit-knowledge 需要的檢索介面；system1.retriever 模組符合這個介面。"""

    def retrieve_detailed(self, query: str, k: int) -> list[ChunkDetail]:
        """取與 query 最相近的前 k 段（score 為 cosine 距離）。"""

    def get_chunks(self, chunk_ids: list[str]) -> list[ChunkDetail]:
        """依 chunk_id 取出段落；不存在的略過。"""


_backend: Retriever | None = None


def set_backend(backend: Retriever | None) -> None:
    """替換檢索器（測試用）；傳入 None 恢復使用 system1.retriever。"""
    global _backend
    _backend = backend


def _retriever() -> Retriever:
    """回傳目前的檢索器；預設為 system1.retriever（第一次使用時才 import，避免啟動就載入 Chroma）。"""
    if _backend is not None:
        return _backend
    from system1 import retriever

    return retriever


def _chunk_data(chunk: ChunkDetail) -> dict:
    """段落轉成工具結果的欄位；distance 即 ChunkDetail.score。"""
    return {
        "chunk_id": chunk.chunk_id, "doc_id": chunk.doc_id, "title": chunk.title, "text": chunk.text,
        "distance": chunk.score, "version_date": chunk.version_date, "source_url": chunk.source_url,
        "unit": chunk.unit,
    }


def _source(chunks: list[ChunkDetail]) -> str:
    """kb:<doc_id 以逗號串接>（依出現順序、去重）；沒有段落時為 kb:。"""
    return "kb:" + ",".join(dict.fromkeys(c.doc_id for c in chunks))


def _data_date(chunks: list[ChunkDetail]) -> str | None:
    """多份文件時取最舊的 version_date（保守估計資料時效）；沒有段落時為 None。"""
    dates = [c.version_date for c in chunks if c.version_date]
    return min(dates) if dates else None


def _relevant(query: str, k: int) -> tuple[list[ChunkDetail], int]:
    """檢索前 k 段並只保留 distance ≤ relevance_max_distance 的段落；回傳 (段落, 被濾掉的段數)。"""
    if not query.strip():
        raise ValueError("query 不得為空白")
    if not 1 <= k <= MAX_K:
        raise ValueError(f"k 必須介於 1 與 {MAX_K}：{k}")
    limit = load_config().knowledge.relevance_max_distance
    chunks = _retriever().retrieve_detailed(query, k)
    kept = [c for c in chunks if c.score <= limit]
    return kept, len(chunks) - len(kept)


@tool_function(SOURCE)
def search_docs(query: str, k: int = 3) -> ToolResult:
    """在投資理財知識庫中檢索相關段落；只回傳夠相關的段落，沒有相關段落時 chunks 為空清單。

    Args:
        query: 要查的問題或關鍵字
        k: 最多檢索幾段（1 至 10，預設 3）
    """
    kept, dropped = _relevant(query, k)
    return ok("search_docs", _source(kept), {"chunks": [_chunk_data(c) for c in kept], "dropped": dropped},
              data_date=_data_date(kept))


@tool_function(SOURCE)
def get_chunk(chunk_id: str) -> ToolResult:
    """依段落編號取出知識庫的一個段落。

    Args:
        chunk_id: 段落編號，例如 labor-pension-01#2
    """
    found = _retriever().get_chunks([chunk_id])
    if not found:
        return failed("get_chunk", SOURCE, f"NOT_FOUND: 知識庫沒有段落 {chunk_id}")
    chunk = found[0]
    return ok("get_chunk", _source([chunk]), _chunk_data(chunk), data_date=chunk.version_date or None)


def _bigrams(text: str) -> set[str]:
    """移除數字、空白與標點後的字元二元組集合；剩一個字時以該字為唯一元素。"""
    cleaned = _STRIP.sub("", text)
    if len(cleaned) == 1:
        return {cleaned}
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def bigram_overlap(a: str, b: str) -> float:
    """兩段文字的字元二元組 Jaccard 相似度（0 至 1）；任一方沒有二元組時為 0。"""
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def _sentences(text: str) -> list[str]:
    """以「。！？；」與換行切句，去掉空白句。"""
    return [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]


def _number_data(mentions: list) -> list[dict]:
    """NumberMention 清單轉成 {raw, value, unit}。"""
    return [{"raw": m.raw, "value": m.value, "unit": m.unit} for m in mentions]


@tool_function(SOURCE)
def check_claim(claim: str, k: int = 3) -> ToolResult:
    """把一個說法和知識庫比對，由程式判定 supported、contradicted、undetermined 或 no_basis（不呼叫 LLM）。

    判定步驟（架構書 v3 第 5.2 節）：
    1. 以 claim 檢索相關段落（門檻同 search_docs）；沒有相關段落 → no_basis。
    2. 相關段落切句，計算每句與 claim 的字元二元組 Jaccard 相似度（先移除數字、空白與標點），
       取最高的一句為 best_sentence。
    3. 用 shared/numbers.py 抽出 claim 與 best_sentence 中單位為 money 或 percent 的數字。
    4. overlap < claim_overlap_min → no_basis；claim 沒有 money／percent 數字 → undetermined；
       claim 每個數字都能在 best_sentence 找到同單位、誤差內的數字 → supported；
       best_sentence 有同單位數字但 claim 至少一個對不上 → contradicted；
       best_sentence 沒有同單位數字 → undetermined。
    5. fraud_signals 為 shared/lexicon.py 的 match_fraud(claim)。

    Args:
        claim: 要比對的一句說法，例如「勞退自提上限是 10%」
        k: 最多檢索幾段（1 至 10，預設 3）
    """
    from shared.lexicon import match_fraud
    from shared.numbers import extract_numbers, matches

    cfg = load_config()
    kept, _ = _relevant(claim, k)
    data: dict = {
        "verdict": "no_basis", "evidence": [], "claim_numbers": [], "evidence_numbers": [],
        "best_sentence": None, "overlap": 0.0, "fraud_signals": match_fraud(claim),
    }
    claim_numbers = [m for m in extract_numbers(claim) if m.unit in CLAIM_UNITS]
    data["claim_numbers"] = _number_data(claim_numbers)
    if not kept:
        return ok("check_claim", _source(kept), data)

    best_sentence, best_chunk, best_overlap = "", kept[0], -1.0
    for chunk in kept:
        for sentence in _sentences(chunk.text):
            overlap = bigram_overlap(claim, sentence)
            if overlap > best_overlap:
                best_sentence, best_chunk, best_overlap = sentence, chunk, overlap
    evidence_numbers = [m for m in extract_numbers(best_sentence) if m.unit in CLAIM_UNITS]
    data.update(
        best_sentence=best_sentence,
        overlap=round(max(best_overlap, 0.0), 4),
        evidence=[best_chunk.chunk_id, *(c.chunk_id for c in kept if c.chunk_id != best_chunk.chunk_id)],
        evidence_numbers=_number_data(evidence_numbers),
    )

    unmatched = [
        m for m in claim_numbers
        if not any(e.unit == m.unit and matches(m, e.value, cfg.audit.rel_tol, cfg.audit.money_abs_tol)
                   for e in evidence_numbers)
    ]
    if best_overlap < cfg.knowledge.claim_overlap_min:
        verdict = "no_basis"
    elif not claim_numbers:
        verdict = "undetermined"
    elif not unmatched:
        verdict = "supported"
    elif any(e.unit == m.unit for m in unmatched for e in evidence_numbers):
        # 對不上的數字在 best_sentence 有同單位的數字可比 → 與知識庫矛盾
        verdict = "contradicted"
    else:
        verdict = "undetermined"
    data["verdict"] = verdict
    return ok("check_claim", _source(kept), data, data_date=_data_date(kept))


TOOLS = [search_docs, get_chunk, check_claim]


def build_server() -> FastMCP:
    """建立 finlit-knowledge 的 FastMCP Server 並註冊全部工具；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)
    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
