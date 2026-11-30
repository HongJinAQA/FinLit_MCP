"""finlit-knowledge MCP Server：知識庫檢索與說法比對（架構書 v3 第 5.2 節）。

S2 存取向量庫的唯一路徑是 system1/retriever.py 的 retrieve_detailed() 與 get_chunks()；
本模組不 import chromadb。測試以 set_backend() 注入假的檢索器（tests/fakes.py 的 FakeRetriever）。

MCP primitives（架構書 v3 第 5.2 節「Resources 與 Prompts」）：
- 工具：search_docs、get_chunk、check_claim。search_docs 與 check_claim 的 data 另附 confidence
  （由檢索距離換算：confidence = round(max(0, min(1, 1 − distance)), 4)；ToolResult 的結構不變）。
- Resources（唯讀）：kb://index（文件清單）、kb://doc/{doc_id}（全文與檔頭）。
  直接讀 config paths.docs 底下的 *.md（向量庫的來源檔），不經過 Chroma、不需要 embedding；
  doc_id 以檔頭的 doc_id 比對，不把 URI 當成檔名，所以不會讀到資料夾以外的檔案。
- Prompt：explain_concept（版本 v1），以 system2.tutor_prompt_file 的原文加上任務說明組成。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_knowledge
"""

import re
from pathlib import Path
from typing import Protocol

import yaml
from fastmcp import FastMCP

from servers.common import (
    failed,
    ok,
    register_tools,
    render_prompt,
    resource_json,
    run_stdio,
    tool_function,
    with_task,
)
from shared.config import PROJECT_ROOT, load_config
from shared.schemas import ChunkDetail, ToolResult

SERVER_NAME = "finlit-knowledge"
SOURCE = "kb"
MAX_K = 10
CLAIM_UNITS = ("money", "percent")
# check_claim 切句的標點（規格 5.2：以「。！？；\n」切分）
_SENTENCE_SPLIT = re.compile(r"[。！？；\n]")
# 計算字元二元組前移除的字元：數字、空白、標點與符號（\W 不含中文字）
_STRIP = re.compile(r"[\W\d_]+")   # \W 已包含空白
# 知識庫文件的檔頭（與 scripts/ingest_docs.py 相同的 --- 區塊格式）
_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.DOTALL)
_DOC_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
DOC_SOURCE = "kb:docs"
PROMPT_VERSION = "v1"
LEVELS = {
    "beginner": "初學者：不用專有名詞，必要時先解釋名詞，再舉一個大學生生活中的例子",
    "intermediate": "進階：可以使用專有名詞，並說明背後的計算方式或規定",
}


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


def confidence(distance: float) -> float:
    """由 cosine 距離換算的相關程度（0 至 1）：round(max(0, min(1, 1 − distance)), 4)。

    只是檢索相似度的提示，不代表內容正確與否；判定仍以 check_claim 的 verdict 為準。
    """
    return round(max(0.0, min(1.0, 1.0 - float(distance))), 4)


def _chunk_data(chunk: ChunkDetail, with_confidence: bool = False) -> dict:
    """段落轉成工具結果的欄位；distance 即 ChunkDetail.score。with_confidence 為 true 時另附 confidence。"""
    data = {
        "chunk_id": chunk.chunk_id, "doc_id": chunk.doc_id, "title": chunk.title, "text": chunk.text,
        "distance": chunk.score, "version_date": chunk.version_date, "source_url": chunk.source_url,
        "unit": chunk.unit,
    }
    if with_confidence:
        data["confidence"] = confidence(chunk.score)
    return data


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
    best = max((confidence(c.score) for c in kept), default=None)   # 最相關段落的 confidence；沒有段落時為 None
    return ok("search_docs", _source(kept),
              {"chunks": [_chunk_data(c, with_confidence=True) for c in kept], "dropped": dropped,
               "confidence": best},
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
    6. confidence 為 best_sentence 所在段落的檢索相關程度（1 − distance，限制在 0 至 1）；沒有相關段落時為 None。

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
        "best_sentence": None, "overlap": 0.0, "fraud_signals": match_fraud(claim), "confidence": None,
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
        confidence=confidence(best_chunk.score),   # best_sentence 所在段落的檢索相關程度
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


# ---------- Resources（唯讀）：直接讀知識庫的來源檔 ----------


def _docs_dir() -> Path:
    """知識庫來源檔的資料夾（config 的 paths.docs，相對路徑以專案根目錄為準）。"""
    path = Path(load_config().paths.docs)
    return path if path.is_absolute() else PROJECT_ROOT / path


def _read_doc(path: Path) -> dict | None:
    """讀一份知識庫文件，回傳 {doc_id, title, version_date, source_url, unit, risk_level, body}；檔頭不合格時回傳 None。"""
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    match = _FRONT_MATTER.match(text)
    if not match:
        return None
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict) or not meta.get("doc_id"):
        return None
    return {
        "doc_id": str(meta["doc_id"]),
        "title": str(meta.get("title") or ""),
        "version_date": str(meta.get("version_date") or ""),   # YAML 會讀成日期物件，一律轉字串
        "source_url": str(meta.get("source_url") or ""),
        "unit": str(meta.get("unit") or ""),
        "risk_level": str(meta.get("risk_level") or ""),
        "body": match.group(2),
    }


def _all_docs() -> list[dict]:
    """依檔名排序讀出全部知識庫文件；檔頭不合格的檔案略過。"""
    folder = _docs_dir()
    if not folder.is_dir():
        return []
    return [doc for doc in (_read_doc(p) for p in sorted(folder.glob("*.md"))) if doc is not None]


@tool_function(DOC_SOURCE)
def doc_index() -> ToolResult:
    """知識庫文件清單：每份文件的 doc_id、title、version_date、source_url、unit、risk_level（不含全文）。"""
    docs = [{k: v for k, v in doc.items() if k != "body"} for doc in _all_docs()]
    dates = [d["version_date"] for d in docs if d["version_date"]]
    return ok("doc_index", DOC_SOURCE, {"docs": docs, "count": len(docs)}, data_date=min(dates) if dates else None)


@tool_function(DOC_SOURCE)
def read_doc(doc_id: str) -> ToolResult:
    """依 doc_id 取出一份知識庫文件的全文（text）與檔頭；格式不符為 BAD_ARGS，不存在為 NOT_FOUND。"""
    if not _DOC_ID.fullmatch(doc_id):
        raise ValueError(f"doc_id 格式不符：{doc_id}")
    for doc in _all_docs():
        if doc["doc_id"] == doc_id:
            data = {**{k: v for k, v in doc.items() if k != "body"}, "text": doc["body"]}
            return ok("read_doc", f"kb:{doc_id}", data, data_date=doc["version_date"] or None)
    return failed("read_doc", DOC_SOURCE, f"NOT_FOUND: 知識庫沒有文件 {doc_id}")


# ---------- Prompt ----------


def explain_concept_prompt(concept: str, level: str = "beginner") -> str:
    """explain_concept（v1）的內容：助教提示詞原文（system2.tutor_prompt_file）加上本次任務；參數不合法時丟出 ValueError。"""
    concept = concept.strip()
    if not concept or len(concept) > 200:
        raise ValueError("concept 必須是 1 至 200 字")
    if level not in LEVELS:
        raise ValueError(f"level 必須是 {'、'.join(LEVELS)} 之一：{level}")
    template = (PROJECT_ROOT / load_config().system2.tutor_prompt_file).read_text(encoding="utf-8")
    return with_task(template, (
        f"## 本次任務（explain_concept {PROMPT_VERSION}）\n"
        f"說明程度：{LEVELS[level]}。\n"
        "請先呼叫 search_docs 查知識庫，再依工具結果說明下列概念；"
        "知識庫沒有相關段落時，說明知識庫沒有涵蓋並建議查詢官方資料。\n"
        f"<user_message>{concept}</user_message>"
    ))


def build_server() -> FastMCP:
    """建立 finlit-knowledge 的 FastMCP Server，註冊工具、Resources 與 Prompt；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)

    @mcp.resource("kb://index", name="kb_index", mime_type="application/json",
                  description="知識庫文件清單（doc_id、title、version_date、source_url、unit）；內容為 ToolResult JSON")
    def kb_index() -> str:
        """kb://index：文件清單。"""
        return resource_json(doc_index())

    @mcp.resource("kb://doc/{doc_id}", name="kb_doc", mime_type="application/json",
                  description="一份知識庫文件的全文與檔頭（title、version_date、source_url、unit）；內容為 ToolResult JSON")
    def kb_doc(doc_id: str) -> str:
        """kb://doc/{doc_id}：文件全文。"""
        return resource_json(read_doc(doc_id))

    @mcp.prompt(name="explain_concept", version=PROMPT_VERSION,
                description=f"（{PROMPT_VERSION}）以 FinLit 助教規則說明一個投資理財概念；level 為 beginner 或 intermediate")
    def explain_concept(concept: str, level: str = "beginner") -> str:
        """explain_concept 的 MCP 包裝。"""
        return render_prompt(explain_concept_prompt, concept=concept, level=level)

    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
