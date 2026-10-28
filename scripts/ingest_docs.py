"""把 data/docs/*.md 切段、算 bge-m3 向量後寫入 Chroma。

執行方式（專案根目錄）：.venv\\Scripts\\python.exe scripts/ingest_docs.py
重複執行不會重複寫入；向量庫會和 data/docs/ 的內容保持一致。
"""

import re
import sys
from pathlib import Path

# 直接以 python scripts/ingest_docs.py 執行時，讓 shared、system1 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml
from pydantic import BaseModel

from shared.config import PROJECT_ROOT, ConfigError, load_config
from shared.embeddings import embed
from shared.llm_client import LLMError
from system1.retriever import open_collection

REQUIRED_FIELDS = ("doc_id", "title", "source_url", "version_date", "risk_level")

_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.DOTALL)
_HEADING = re.compile(r"^#{1,6}[ \t]", re.MULTILINE)
_BLANK_LINES = re.compile(r"\n\s*\n")


class Doc(BaseModel):
    """一份知識庫文件：檔頭資訊與 Markdown 內文。"""

    doc_id: str
    title: str
    source_url: str
    version_date: str
    risk_level: str
    other_sources: list[str] = []   # 其他參考網址，可以沒有
    unit: str = ""                  # 學習單元 A 至 F，缺少時為空字串
    body: str


class IngestStats(BaseModel):
    """一次匯入的結果。"""

    docs: int       # 讀到的文件數
    chunks: int     # 這些文件切出的段落數
    removed: int    # 從向量庫移除的舊段落數
    total: int      # 匯入後向量庫內的段落總數


def parse_doc(path: Path) -> Doc:
    """讀取一份 Markdown 文件，解析 --- 包住的檔頭；檔頭格式錯誤或缺欄位時丟出 ValueError。"""
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    match = _FRONT_MATTER.match(text)
    if not match:
        raise ValueError(f"{path.name}：開頭缺少以 --- 包住的檔頭資訊")

    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{path.name}：檔頭不是合法的 YAML（{exc}）") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"{path.name}：檔頭必須是「欄位: 值」的格式")

    missing = [field for field in REQUIRED_FIELDS if not meta.get(field)]
    if missing:
        raise ValueError(f"{path.name}：檔頭缺少 {'、'.join(missing)}")

    other_sources = meta.get("other_sources") or []
    if not isinstance(other_sources, list) or not all(isinstance(url, str) for url in other_sources):
        raise ValueError(f"{path.name}：other_sources 必須是網址清單")

    # version_date 會被 YAML 讀成日期物件，一律轉成字串存放
    return Doc(
        **{field: str(meta[field]) for field in REQUIRED_FIELDS},
        other_sources=other_sources,
        unit=str(meta.get("unit") or ""),
        body=match.group(2),
    )


def load_docs(docs_dir: Path) -> list[Doc]:
    """讀取資料夾內所有 .md 文件；檔頭有問題的檔案印出檔名與原因後跳過，不中斷匯入。"""
    docs: list[Doc] = []
    for path in sorted(docs_dir.glob("*.md")):
        try:
            docs.append(parse_doc(path))
        except ValueError as exc:
            print(f"跳過 {exc}", file=sys.stderr)
    return docs


def split_sections(body: str) -> list[str]:
    """依 Markdown 標題切段；只有標題、底下沒有內文的段落會被捨棄。"""
    starts = [match.start() for match in _HEADING.finditer(body)]
    bounds = sorted({0, *starts, len(body)})
    sections = [body[start:end].strip() for start, end in zip(bounds, bounds[1:])]

    kept = []
    for section in sections:
        lines = section.split("\n", 1)
        is_heading_only = _HEADING.match(section) and (len(lines) == 1 or not lines[1].strip())
        if section and not is_heading_only:
            kept.append(section)
    return kept


def split_long(section: str, limit: int) -> list[str]:
    """段落超過 limit 字時，依空行合併成不超過 limit 的小段；單一段落仍太長就硬切。"""
    if len(section) <= limit:
        return [section]

    pieces: list[str] = []
    current = ""
    for paragraph in _BLANK_LINES.split(section):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            pieces.append(current)
        while len(paragraph) > limit:
            pieces.append(paragraph[:limit])
            paragraph = paragraph[limit:]
        current = paragraph
    if current:
        pieces.append(current)
    return pieces


def chunk_doc(doc: Doc, chunk_chars: int) -> list[str]:
    """把一份文件切成段落：先依標題切，每段超過 chunk_chars 再切。"""
    return [piece for section in split_sections(doc.body) for piece in split_long(section, chunk_chars)]


def ingest(docs_dir: Path | None = None) -> IngestStats:
    """匯入資料夾內所有 .md 文件；以 doc_id#序號 upsert，並移除已不存在的舊段落。"""
    cfg = load_config()
    docs_dir = docs_dir or PROJECT_ROOT / cfg.paths.docs
    docs = load_docs(docs_dir)

    seen: dict[str, str] = {}
    for doc in docs:
        if doc.doc_id in seen:
            raise ValueError(f"doc_id 重複：{doc.doc_id}（{seen[doc.doc_id]} 與 {doc.title}）")
        seen[doc.doc_id] = doc.title

    ids: list[str] = []
    texts: list[str] = []
    metadatas: list[dict[str, str]] = []
    for doc in docs:
        pieces = chunk_doc(doc, cfg.retrieval.chunk_chars)
        ids.extend(f"{doc.doc_id}#{number}" for number in range(1, len(pieces) + 1))
        texts.extend(pieces)
        metadatas.extend(
            {
                "doc_id": doc.doc_id,
                "title": doc.title,
                "version_date": doc.version_date,
                "risk_level": doc.risk_level,
                "source_url": doc.source_url,
                # Chroma metadata 不接受清單，以換行分隔存成字串；System 1 檢索不使用這兩個欄位
                "other_sources": "\n".join(doc.other_sources),
                "unit": doc.unit,
            }
            for _ in pieces
        )

    collection = open_collection()
    if texts:
        collection.upsert(ids=ids, embeddings=embed(texts), documents=texts, metadatas=metadatas)

    current = set(ids)
    stale = [chunk_id for chunk_id in collection.get(include=[])["ids"] if chunk_id not in current]
    if stale:
        collection.delete(ids=stale)

    return IngestStats(docs=len(docs), chunks=len(texts), removed=len(stale), total=collection.count())


def main() -> int:
    """命令列入口：匯入文件並印出文件數與段落數；失敗時印出原因並回傳 1。"""
    try:
        stats = ingest()
    except (ConfigError, LLMError, ValueError) as exc:
        print(f"匯入失敗：{exc}", file=sys.stderr)
        return 1

    print(f"文件數：{stats.docs}，段落數：{stats.chunks}")
    print(f"向量庫共 {stats.total} 段；移除舊段落 {stats.removed} 段")
    return 0


if __name__ == "__main__":
    sys.exit(main())
