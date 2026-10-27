"""scripts/ingest_docs.py 的檔頭解析與匯入測試；embedding 與向量庫都用替身，不連線。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

import scripts.ingest_docs as ingest_docs
from scripts.ingest_docs import ingest, parse_doc
from shared.config import load_config

HEADER = """---
doc_id: {doc_id}
title: ETF 入門
source_url: https://www.twse.com.tw/
{extra}version_date: 2026-01-01
risk_level: low
---

# ETF 入門

## 什麼是 ETF
ETF 是在證券交易所掛牌交易的基金。
"""


def _write(folder: Path, name: str, doc_id: str, extra: str = "") -> Path:
    """在 folder 寫一份測試文件並回傳路徑；extra 是插在檔頭中間的額外欄位。"""
    path = folder / name
    path.write_text(HEADER.format(doc_id=doc_id, extra=extra), encoding="utf-8")
    return path


class FakeCollection:
    """假的 Chroma collection，只記下 upsert 的內容。"""

    def __init__(self) -> None:
        """一開始是空的。"""
        self.ids: list[str] = []
        self.metadatas: list[dict] = []

    def upsert(self, ids: list[str], embeddings: list, documents: list[str], metadatas: list[dict]) -> None:
        """記下寫入的 id 與 metadata。"""
        self.ids, self.metadatas = ids, metadatas

    def get(self, include: list[str]) -> dict:
        """回傳目前的 id。"""
        return {"ids": self.ids}

    def delete(self, ids: list[str]) -> None:
        """測試中不會有舊段落。"""

    def count(self) -> int:
        """回傳段落數。"""
        return len(self.ids)


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCollection]:
    """填入假金鑰，並以假的 embedding 與 collection 取代連線。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    collection = FakeCollection()
    monkeypatch.setattr(ingest_docs, "embed", lambda texts: [[0.0, 1.0] for _ in texts])
    monkeypatch.setattr(ingest_docs, "open_collection", lambda: collection)
    yield collection
    load_config.cache_clear()


def test_parse_doc_reads_other_sources_and_unit(tmp_path: Path) -> None:
    """檔頭的 other_sources 讀成清單，unit 讀成字串。"""
    extra = "other_sources:\n  - https://a.example\n  - https://b.example\nunit: C\n"
    doc = parse_doc(_write(tmp_path, "etf.md", "etf-01", extra))

    assert doc.other_sources == ["https://a.example", "https://b.example"]
    assert doc.unit == "C"


def test_parse_doc_without_new_fields_uses_defaults(tmp_path: Path) -> None:
    """沒有 other_sources 與 unit 時分別為空清單與空字串，不會失敗。"""
    doc = parse_doc(_write(tmp_path, "etf.md", "etf-01"))

    assert (doc.other_sources, doc.unit) == ([], "")


def test_ingest_stores_new_fields_in_metadata_and_skips_bad_files(
    fake_store: FakeCollection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """metadata 的 other_sources 以換行分隔、unit 照存；檔頭有問題的檔案印出檔名與原因後跳過。"""
    _write(tmp_path, "a-good.md", "good-01", "other_sources:\n  - https://a.example\n  - https://b.example\nunit: C\n")
    _write(tmp_path, "b-no-unit.md", "no-unit-01")
    _write(tmp_path, "c-bad-sources.md", "bad-01", "other_sources: https://not-a-list.example\n")
    (tmp_path / "d-bad-yaml.md").write_text("---\ndoc_id: [未關閉\n---\n內文\n", encoding="utf-8")

    stats = ingest(tmp_path)

    assert stats.docs == 2
    by_doc = {meta["doc_id"]: meta for meta in fake_store.metadatas}
    assert by_doc["good-01"]["other_sources"] == "https://a.example\nhttps://b.example"
    assert by_doc["good-01"]["unit"] == "C"
    assert (by_doc["no-unit-01"]["other_sources"], by_doc["no-unit-01"]["unit"]) == ("", "")
    err = capsys.readouterr().err
    assert "跳過 c-bad-sources.md：other_sources 必須是網址清單" in err
    assert "跳過 d-bad-yaml.md：檔頭不是合法的 YAML" in err
