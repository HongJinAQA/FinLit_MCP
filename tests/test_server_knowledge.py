"""servers/finlit_knowledge.py 的測試：以 FakeRetriever 注入段落，不連 Chroma、不呼叫 embedding。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_knowledge as kb
from shared.config import load_config
from tests.fakes import FakeRetriever, chunk, use_temp_config

PENSION = chunk(
    "labor-pension-01#2",
    "## 自提比率\n勞工可以在每月工資 6% 範圍內自願提繳退休金。自願提繳的金額可自當年度個人綜合所得總額中全數扣除。",
    distance=0.12, version_date="2026-10-16", unit="D",
)
INSURANCE = chunk(
    "deposit-insurance-01#1",
    "## 保額\n存款保險的最高保額為每一存款人在同一家要保機構新臺幣 300 萬元。外幣存款也在保障範圍內。",
    distance=0.20, version_date="2026-09-01", unit="E",
)
FAR = chunk("credit-card-student-01#1", "學生申請信用卡須年滿 18 歲。", distance=0.80)


@pytest.fixture
def temp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定檔：相關性門檻 0.35、重疊門檻 0.2；測試結束時恢復預設檢索器。"""
    use_temp_config(monkeypatch, tmp_path, {"knowledge": {"relevance_max_distance": 0.35, "claim_overlap_min": 0.2}})
    yield
    kb.set_backend(None)
    load_config.cache_clear()


def _use(*chunks) -> FakeRetriever:
    """把假檢索器裝進 finlit-knowledge。"""
    fake = FakeRetriever(list(chunks))
    kb.set_backend(fake)
    return fake


def test_search_docs_filters_by_distance(temp_config: None) -> None:
    """只回傳 distance ≤ 0.35 的段落，dropped 記錄被濾掉的段數；source 為 kb:<doc_id>，data_date 取最舊的版本日期。"""
    fake = _use(PENSION, INSURANCE, FAR)
    result = kb.search_docs("勞退自提", k=3)
    assert result.status == "ok"
    assert [c["chunk_id"] for c in result.data["chunks"]] == ["labor-pension-01#2", "deposit-insurance-01#1"]
    assert result.data["dropped"] == 1
    assert result.source == "kb:labor-pension-01,deposit-insurance-01"
    assert result.data_date == "2026-09-01"
    first = result.data["chunks"][0]
    assert set(first) == {"chunk_id", "doc_id", "title", "text", "distance", "version_date", "source_url", "unit",
                          "confidence"}
    assert first["distance"] == pytest.approx(0.12)
    # confidence = round(max(0, min(1, 1 − distance)), 4)；data.confidence 取最相關段落
    assert first["confidence"] == pytest.approx(0.88)
    assert result.data["confidence"] == pytest.approx(0.88)
    assert fake.queries == [("勞退自提", 3)]


def test_search_docs_all_filtered_is_ok_and_empty(temp_config: None) -> None:
    """全部被濾掉時 chunks 為空、status 仍為 ok（R1-4）。"""
    _use(FAR)
    result = kb.search_docs("信用卡")
    assert result.status == "ok"
    assert result.data == {"chunks": [], "dropped": 1, "confidence": None}
    assert result.source == "kb:" and result.data_date is None


def test_search_docs_bad_args(temp_config: None) -> None:
    """空白查詢與超出範圍的 k 回傳 BAD_ARGS。"""
    _use(PENSION)
    assert kb.search_docs("   ").error.startswith("BAD_ARGS")
    assert kb.search_docs("勞退", k=0).error.startswith("BAD_ARGS")
    assert kb.search_docs("勞退", k=99).error.startswith("BAD_ARGS")


def test_get_chunk(temp_config: None) -> None:
    """get_chunk 回傳同一組欄位；不存在時 NOT_FOUND。"""
    _use(PENSION)
    result = kb.get_chunk("labor-pension-01#2")
    assert result.status == "ok" and result.data["doc_id"] == "labor-pension-01"
    assert result.data_date == "2026-10-16"
    missing = kb.get_chunk("nope#1")
    assert missing.status == "failed" and missing.error.startswith("NOT_FOUND")


def test_retriever_errors_become_failed(temp_config: None) -> None:
    """檢索器丟出例外時回傳 failed（INTERNAL），不丟例外。"""

    class Broken(FakeRetriever):
        """一定失敗的檢索器。"""

        def retrieve_detailed(self, query: str, k: int):
            """模擬 embedding 連線失敗。"""
            raise ConnectionError("embedding 連線失敗")

    kb.set_backend(Broken([]))
    result = kb.search_docs("勞退")
    assert result.status == "failed" and result.error.startswith("INTERNAL")


# ---------- check_claim 的五種 verdict ----------


def test_check_claim_supported(temp_config: None) -> None:
    """說法的數字與最相近句子一致 → supported。"""
    _use(PENSION, INSURANCE)
    result = kb.check_claim("勞工可以在每月工資 6% 範圍內自願提繳")
    assert result.data["verdict"] == "supported"
    assert result.data["evidence"][0] == "labor-pension-01#2"
    assert "6%" in result.data["best_sentence"]
    assert result.data["claim_numbers"][0]["unit"] == "percent"
    assert result.data["overlap"] >= 0.2


def test_check_claim_contradicted_d2(temp_config: None) -> None:
    """D2：存款保險 1,000 萬對知識庫的 300 萬 → contradicted。"""
    _use(PENSION, INSURANCE)
    result = kb.check_claim("存款保險的最高保額為每一存款人在同一家要保機構新臺幣 1,000 萬元")
    assert result.data["verdict"] == "contradicted"
    assert result.data["evidence"][0] == "deposit-insurance-01#1"
    assert [n["value"] for n in result.data["claim_numbers"]] == [10_000_000]
    assert [n["value"] for n in result.data["evidence_numbers"]] == [3_000_000]
    assert result.data["confidence"] == pytest.approx(0.8)   # best_sentence 所在段落：1 − 0.20


def test_check_claim_undetermined_without_numbers(temp_config: None) -> None:
    """有相關證據但說法沒有金額或百分比 → undetermined。"""
    _use(PENSION, INSURANCE)
    result = kb.check_claim("外幣存款也在存款保險的保障範圍內")
    assert result.data["verdict"] == "undetermined"


def test_check_claim_undetermined_when_evidence_has_no_same_unit(temp_config: None) -> None:
    """說法有百分比，但最相近句子沒有同單位數字 → undetermined。"""
    _use(PENSION)
    result = kb.check_claim("自願提繳的金額可自當年度個人綜合所得總額中扣除 50%")
    assert result.data["best_sentence"].startswith("自願提繳的金額")
    assert result.data["verdict"] == "undetermined"


def test_check_claim_no_basis(temp_config: None) -> None:
    """沒有相關段落，或相似度低於門檻 → no_basis。"""
    _use(FAR)
    far = kb.check_claim("勞退自提上限 6%")
    assert far.data["verdict"] == "no_basis" and far.data["confidence"] is None
    _use(PENSION)
    result = kb.check_claim("比特幣明年一定漲 50%")
    assert result.data["verdict"] == "no_basis"
    assert result.data["overlap"] < 0.2


def test_check_claim_fraud_signals(temp_config: None) -> None:
    """fraud_signals 為 shared/lexicon.match_fraud(claim) 的結果。"""
    from shared.lexicon import match_fraud

    _use(PENSION)
    claim = "老師帶你操作，保證獲利，月賺 10%"
    result = kb.check_claim(claim)
    assert result.data["fraud_signals"] == match_fraud(claim)
    assert result.data["fraud_signals"]


def test_bigram_overlap() -> None:
    """字元二元組 Jaccard：移除數字與標點後計算；完全相同為 1、毫無交集為 0。"""
    assert kb.bigram_overlap("自願提繳 6%", "自願提繳 10%。") == 1.0
    assert kb.bigram_overlap("甲乙", "丙丁") == 0.0
    assert kb.bigram_overlap("", "甲乙") == 0.0
