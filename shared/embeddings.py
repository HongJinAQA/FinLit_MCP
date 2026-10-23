"""bge-m3 向量：透過 Cloudflare 的 /v1/embeddings 計算。"""

from shared.config import load_config
from shared.llm_client import LLMError, call_with_retry, get_client


def embed(texts: list[str]) -> list[list[float]]:
    """把文字轉成向量，每批最多 batch_size 筆；回傳順序與輸入一致。"""
    if not texts:
        return []

    cfg = load_config()
    client = get_client()
    batch_size = cfg.embedding.batch_size
    vectors: list[list[float]] = []

    for start in range(0, len(texts), batch_size):
        batch = texts[start:start + batch_size]
        response = call_with_retry(
            lambda: client.embeddings.create(model=cfg.embedding.model, input=batch)
        )
        data = sorted(response.data, key=lambda item: item.index)
        if len(data) != len(batch):
            raise LLMError(f"送出 {len(batch)} 筆文字，卻收到 {len(data)} 個向量")
        vectors.extend(item.embedding for item in data)

    return vectors
