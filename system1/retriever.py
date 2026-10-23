"""System 1 的 naive 檢索：用 bge-m3 算問題向量，從 Chroma 取前 k 段。"""

from functools import lru_cache

import chromadb
from chromadb.api import ClientAPI
from chromadb.api.models.Collection import Collection
from chromadb.config import Settings

from shared.config import PROJECT_ROOT, load_config
from shared.embeddings import embed
from shared.schemas import Chunk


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
