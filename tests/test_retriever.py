"""system1/retriever.py 與文件切段的測試；只有標記 live 的測試會連線 Cloudflare。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.ingest_docs import Doc, chunk_doc, ingest, split_long
from shared import llm_client
from shared.config import Config, load_config
from system1 import retriever
from system1.retriever import retrieve


def _with_chroma_dir(cfg: Config, chroma_dir: Path) -> Config:
    """回傳一份把向量庫路徑換成 chroma_dir 的設定，避免動到 data/chroma/。"""
    return cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"chroma": str(chroma_dir)})})


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰，讓單元測試不需要 .env。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def _doc(body: str) -> Doc:
    """建立一份只有內文的測試文件。"""
    return Doc(
        doc_id="test-01",
        title="測試文件",
        source_url="https://example.com",
        version_date="2026-01-01",
        risk_level="low",
        body=body,
    )


def test_empty_collection_returns_empty_list(
    fake_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """向量庫是空的就回傳空清單，而且不會呼叫 embedding。"""
    monkeypatch.setattr(retriever, "load_config", lambda: _with_chroma_dir(load_config(), tmp_path))

    def fail_embed(texts: list[str]) -> list[list[float]]:
        """被呼叫就讓測試失敗。"""
        raise AssertionError("空向量庫不應該呼叫 embedding")

    monkeypatch.setattr(retriever, "embed", fail_embed)

    assert retrieve("勞退自提", 3) == []


def test_chunk_doc_splits_by_heading_and_drops_heading_only() -> None:
    """依標題切段；只有標題、沒有內文的 H1 不會成為段落。"""
    body = "# 標題\n\n## 自提比率\n最高 6%。\n\n## 稅務\n可自當年度所得扣除。\n"
    assert chunk_doc(_doc(body), 500) == ["## 自提比率\n最高 6%。", "## 稅務\n可自當年度所得扣除。"]


def test_split_long_respects_limit() -> None:
    """超過上限的段落依空行再切，單一過長段落硬切；每段都不超過上限，內容不遺失。"""
    section = "## 標題\n" + "甲" * 8 + "\n\n" + "乙" * 25 + "\n\n" + "丙" * 5
    pieces = split_long(section, 10)

    assert all(len(piece) <= 10 for piece in pieces)
    assert "".join(pieces).replace("\n", "") == section.replace("\n", "")


@pytest.mark.live
def test_live_ingest_then_retrieve_labor_pension(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """實際連線：把 data/docs/ 匯入暫存向量庫後查「勞退自提」，第 1 段來自 labor-pension-01。"""
    load_config.cache_clear()
    llm_client.get_client.cache_clear()
    cfg = _with_chroma_dir(load_config(), tmp_path)
    monkeypatch.setattr(retriever, "load_config", lambda: cfg)

    first = ingest()
    second = ingest()
    chunks = retrieve("勞退自提", cfg.retrieval.top_k)

    print(f"\n匯入：文件數 {first.docs}，段落數 {first.chunks}；再匯入一次向量庫共 {second.total} 段")
    for chunk in chunks:
        print(f"  {chunk.chunk_id}  距離 {chunk.score:.4f}  {chunk.title}")
    assert first.docs == 3
    assert second.total == first.total == first.chunks
    assert len(chunks) == cfg.retrieval.top_k
    assert chunks[0].doc_id == "labor-pension-01"
