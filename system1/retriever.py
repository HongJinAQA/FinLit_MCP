"""System 1 的 naive 檢索：用 bge-m3 算問題向量，從 Chroma 取前 k 段。"""

from functools import lru_cache

import chromadb
from chromadb.api import ClientAPI
from chromadb.api.models.Collection import Collection
from chromadb.config import Settings

from shared.config import PROJECT_ROOT, load_config
from shared.embeddings import embed
from shared.schemas import Chunk, ChunkDetail


@lru_cache(maxsize=None)
def _client(path: str) -> ClientAPI:
    """依路徑建立並快取 Chroma 本機持久化 client，關閉匿名統計。"""
    return chromadb.PersistentClient(path=path, settings=Settings(anonymized_telemetry=False))


def open_collection() -> Collection:
    """開啟知識庫 collection（不存在就建立）；向量由程式算好再放入，距離用 cosine。"""
    cfg = load_config()
    path = PROJECT_ROOT / cfg.paths.chroma
    return _client(str(path)).get_or_create_collection(
        cfg.retrieval.collection,
        configuration={"hnsw": {"space": "cosine"}},
        embedding_function=None,
    )


def retrieve(query: str, k: int) -> list[Chunk]:
    """取與問題最相近的前 k 段；不篩選、不重排序，向量庫是空的就回傳空清單。

    Chunk.score 是 cosine 距離，越小越相近。
    """
    collection = open_collection()
    if k <= 0 or collection.count() == 0:
        return []

    result = collection.query(
        query_embeddings=embed([query]),
        n_results=k,
        include=["documents", "metadatas", "distances"],
    )
    return [
        Chunk(
            chunk_id=chunk_id,
            doc_id=str(metadata["doc_id"]),
            title=str(metadata["title"]),
            text=text,
            score=distance,
        )
        for chunk_id, text, metadata, distance in zip(
            result["ids"][0],
            result["documents"][0],
            result["metadatas"][0],
            result["distances"][0],
        )
    ]


# ---------- System 2 使用（架構書 v3 第 5.2 節）；System 1 的 retrieve() 不變 ----------


def _detail(chunk_id: str, text: str, metadata: dict, distance: float) -> ChunkDetail:
    """把 Chroma 的一筆結果轉成含檔頭資訊的 ChunkDetail；缺少的檔頭欄位為空字串。"""
    return ChunkDetail(
        chunk_id=chunk_id,
        doc_id=str(metadata.get("doc_id", "")),
        title=str(metadata.get("title", "")),
        text=text,
        score=distance,
        version_date=str(metadata.get("version_date") or ""),
        source_url=str(metadata.get("source_url") or ""),
        unit=str(metadata.get("unit") or ""),
    )


def retrieve_detailed(query: str, k: int) -> list[ChunkDetail]:
    """與 retrieve() 相同的檢索（前 k 段、不篩選），另外帶出 version_date、source_url、unit；finlit-knowledge 使用。

    ChunkDetail.score 是 cosine 距離，越小越相近。
    """
    collection = open_collection()
    if k <= 0 or collection.count() == 0:
        return []

    result = collection.query(
        query_embeddings=embed([query]),
        n_results=k,
        include=["documents", "metadatas", "distances"],
    )
    return [
        _detail(chunk_id, text, metadata or {}, distance)
        for chunk_id, text, metadata, distance in zip(
            result["ids"][0],
            result["documents"][0],
            result["metadatas"][0],
            result["distances"][0],
        )
    ]


def get_chunks(chunk_ids: list[str]) -> list[ChunkDetail]:
    """依 chunk_id 取出段落（不需要 embedding），依傳入順序回傳；不存在的 id 略過。score 固定為 0.0。"""
    if not chunk_ids:
        return []
    result = open_collection().get(ids=list(chunk_ids), include=["documents", "metadatas"])
    found = {
        chunk_id: _detail(chunk_id, text, metadata or {}, 0.0)
        for chunk_id, text, metadata in zip(result["ids"], result["documents"], result["metadatas"])
    }
    return [found[chunk_id] for chunk_id in chunk_ids if chunk_id in found]
