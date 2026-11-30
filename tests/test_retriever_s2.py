"""system1/retriever.py 為 System 2 新增的 retrieve_detailed() 與 get_chunks()；用暫存向量庫與假 embedding，不連線。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from system1 import retriever
from tests.fakes import use_temp_config


@pytest.fixture
def temp_chroma(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存向量庫，放入兩段含檔頭資訊的段落；embedding 換成固定向量。"""
    use_temp_config(monkeypatch, tmp_path, {"paths": {"chroma": str(tmp_path / "chroma")}})
    vectors = {"q-pension": [1.0, 0.0, 0.0], "q-insurance": [0.0, 1.0, 0.0]}
    monkeypatch.setattr(retriever, "embed", lambda texts: [vectors[t] for t in texts])
    collection = retriever.open_collection()
    collection.upsert(
        ids=["labor-pension-01#1", "deposit-insurance-01#1"],
        embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        documents=["勞退自提 6%", "存款保險 300 萬元"],
        metadatas=[
            {"doc_id": "labor-pension-01", "title": "勞退", "version_date": "2026-10-16",
             "source_url": "https://a.example", "unit": "D"},
            {"doc_id": "deposit-insurance-01", "title": "存保", "version_date": "2026-09-01",
             "source_url": "https://b.example", "unit": ""},
        ],
    )
    yield
    load_config.cache_clear()


def test_retrieve_detailed_has_header_fields(temp_chroma: None) -> None:
    """retrieve_detailed 與 retrieve 的排序相同，另外帶出 version_date、source_url、unit。"""
    detailed = retriever.retrieve_detailed("q-insurance", 2)
    plain = retriever.retrieve("q-insurance", 2)
    assert [c.chunk_id for c in detailed] == [c.chunk_id for c in plain] == [
        "deposit-insurance-01#1", "labor-pension-01#1"]
    first = detailed[0]
    assert (first.version_date, first.source_url, first.unit) == ("2026-09-01", "https://b.example", "")
    assert first.score == pytest.approx(plain[0].score)
    assert retriever.retrieve_detailed("q-insurance", 0) == []


def test_get_chunks_keeps_order_and_skips_missing(temp_chroma: None) -> None:
    """get_chunks 依傳入順序回傳，不存在的 id 略過，不需要 embedding。"""
    found = retriever.get_chunks(["labor-pension-01#1", "nope#9", "deposit-insurance-01#1"])
    assert [c.chunk_id for c in found] == ["labor-pension-01#1", "deposit-insurance-01#1"]
    assert found[0].unit == "D" and found[0].text == "勞退自提 6%"
    assert retriever.get_chunks([]) == []
