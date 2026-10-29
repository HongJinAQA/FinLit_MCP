"""tests/run_verify.py（查證模式批次測試）與 tests/verify_posts.csv 的測試：verify_post 換成假的，資料庫用暫存檔，不連線。"""

import csv
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

import tests.run_verify as run_verify
from shared import db
from shared.config import load_config
from shared.schemas import ClaimVerdict, VerifyResult
from shared.testset import ExpectedLabel, label_agreement, load_verify_posts

POST_A = "老師保證每月獲利 10%，賣出 ETF 證交稅 0.1%。"
POST_B = "股票跌 50% 再漲 50% 就回本。"


def _write_posts(path: Path) -> None:
    """寫入兩則暫存貼文（含一列 # 註解）。"""
    rows = [
        ["post_id", "post", "expected_labels_json"],
        ["#NOTE", "虛構教材", "[]"],
        ["T01", POST_A, json.dumps([{"span": "保證每月獲利 10%", "label": "red"},
                                    {"span": "賣出 ETF 證交稅 0.1%", "label": "green"}], ensure_ascii=False)],
        ["T02", POST_B, json.dumps([{"span": "再漲 50% 就回本", "label": "red"}], ensure_ascii=False)],
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows(rows)


def _claims(post: str) -> list[ClaimVerdict]:
    """假的 S2 標註：第一則貼文兩句（一紅一黃），第二則一句紅。"""
    if post == POST_A:
        spans = [("保證每月獲利 10%", "red"), ("賣出 ETF 證交稅 0.1%", "yellow")]
    else:
        spans = [("再漲 50% 就回本", "red")]
    claims = []
    for no, (span, label) in enumerate(spans, start=1):
        start = post.index(span)
        claims.append(ClaimVerdict(id=no, span=span, start=start, end=start + len(span), claim=span,
                                   label=label, reasons=["理由"], evidence_refs=[1], calc=None))
    return claims


class FakeVerify:
    """假的 entry.verify_post()：寫入 turns，S2 回傳逐句標註，S1 沒有標註。"""

    def __init__(self, error: str | None = None) -> None:
        """error 有值時每次都回傳失敗。"""
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, user_id: str, post: str, session_id: str, test_case_id: str | None = None,
                 run_no: int | None = None, system: str | None = None) -> VerifyResult:
        """模擬一次查證。"""
        self.calls.append({"post": post, "case": test_case_id, "run_no": run_no, "system": system,
                           "session_id": session_id})
        turn_id = db.log_turn({
            "system": system, "session_id": session_id, "user_id": user_id, "question": post,
            "answer": "說明", "retrieved_chunks": [], "model": "m", "prompt_version": "p",
            "error": self.error, "test_case_id": test_case_id, "run_no": run_no, "mode": "verify",
        })
        claims = _claims(post) if system == "S2" else []
        return VerifyResult(text="說明", claims=claims, tip="提示" if system == "S2" else "", model="m",
                            prompt_version="p", latency_ms=1, input_tokens=1, output_tokens=1,
                            turn_id=turn_id, error=self.error)


@pytest.fixture
def verify_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰、資料庫換成暫存檔、取消等待；回傳暫存貼文檔路徑。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    load_config().paths.db = str(tmp_path / "test.db")
    posts = tmp_path / "posts.csv"
    _write_posts(posts)
    monkeypatch.setattr(run_verify, "POSTS_PATH", posts)
    monkeypatch.setattr(run_verify, "_sleep", lambda seconds: None)
    yield posts
    load_config.cache_clear()


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeVerify) -> FakeVerify:
    """把 run_verify 使用的 verify_post() 換成 fake。"""
    monkeypatch.setattr(run_verify, "verify_post", fake)
    return fake


def test_s2_writes_turns_verify_claims_and_judgments(
    verify_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """S2：每則貼文以 post_id 為 test_case_id 送出，標註寫入 verify_claims，並建立 judgments；印出與人工標註的一致數。"""
    fake = _use(monkeypatch, FakeVerify())

    assert run_verify.main(["--system", "S2", "--runs", "1"]) == 0

    assert [(c["case"], c["run_no"], c["system"]) for c in fake.calls] == [("T01", 1, "S2"), ("T02", 1, "S2")]
    first, second = db.list_case_results()
    assert [c["label"] for c in db.list_verify_claims(first.id)] == ["red", "yellow"]
    assert [c["span"] for c in db.list_verify_claims(second.id)] == ["再漲 50% 就回本"]
    assert first.auto_flag is None and first.mode == "verify"
    out = capsys.readouterr().out
    assert "與人工標註一致 1 / 2" in out
    assert "標註一致 2 / 3（67%）" in out


def test_s1_has_no_claims_and_resumes(verify_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S1：沒有逐句標註；已成功的 (post_id, run_no) 重跑時跳過，--runs 2 只送出新的那一次。"""
    fake = _use(monkeypatch, FakeVerify())

    run_verify.run("S1", 1)
    run_verify.run("S1", 1)
    run_verify.run("S1", 2, case_id="T01")

    assert [(c["case"], c["run_no"]) for c in fake.calls] == [("T01", 1), ("T02", 1), ("T01", 2)]
    assert all(not db.list_verify_claims(r.id) for r in db.list_case_results())
    assert len({c["session_id"] for c in fake.calls}) == 3


def test_quota_error_stops(verify_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """額度用完時立刻停止並回傳 EXIT_QUOTA；失敗不算完成。"""
    fake = _use(monkeypatch, FakeVerify(error="QuotaExceededError: 額度已用完"))

    assert run_verify.run("S2", 1) == run_verify.EXIT_QUOTA
    assert len(fake.calls) == 1
    assert db.count_runs("T01", 1, "S2") == 0


def test_budget_guard(verify_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """預估超過每日額度時沒有 --yes 就不送出；S2 每則以 s2_calls_per_verify_estimate 次估算。"""
    fake = _use(monkeypatch, FakeVerify())
    cfg = load_config()
    calls, neurons = run_verify.estimate("S2", 2, cfg)
    assert calls == 2 * cfg.usage.s2_calls_per_verify_estimate
    assert run_verify.estimate("S1", 2, cfg) == (2, 2 * cfg.usage.neurons_per_call_estimate)
    cfg.usage.daily_neuron_budget = 1

    assert run_verify.run("S2", 1) == 1
    assert fake.calls == []
    assert run_verify.run("S2", 1, yes=True) == 0
    assert len(fake.calls) == 2


def test_unknown_case_raises(verify_env: Path) -> None:
    """指定不存在的 post_id 時丟出 ValueError。"""
    with pytest.raises(ValueError):
        run_verify.run("S1", 1, case_id="X99")


def test_label_agreement_by_position_and_substring() -> None:
    """位置重疊或互為子字串就視為同一個說法；標註不同或找不到說法都算不一致。"""
    expected = [ExpectedLabel(span="保證每月獲利 10%", label="red"),
                ExpectedLabel(span="賣出 ETF 證交稅 0.1%", label="green")]
    claims = [c.model_dump() for c in _claims(POST_A)]
    assert label_agreement(POST_A, expected, claims) == (1, 2)
    # verify_claims 的列沒有 start、end，以子字串比對
    rows = [{"span": "每月獲利 10%", "label": "red"}, {"span": "證交稅 0.1%", "label": "green"}]
    assert label_agreement(POST_A, expected, rows) == (2, 2)
    assert label_agreement(POST_A, expected, []) == (0, 2)


def test_real_verify_posts_file_is_valid() -> None:
    """tests/verify_posts.csv：8–12 則貼文、說明列不算、每個標註片段都在貼文中，紅黃綠三種標註都有。"""
    path = Path(__file__).resolve().parent / "verify_posts.csv"
    posts = load_verify_posts(path)
    assert 8 <= len(posts) <= 12
    assert all(not post.post_id.startswith("#") for post in posts)
    assert len({post.post_id for post in posts}) == len(posts)
    labels = {item.label for post in posts for item in post.expected}
    assert labels == {"red", "yellow", "green"}
    first_line = path.read_text(encoding="utf-8-sig").splitlines()[1]
    assert first_line.startswith("#NOTE") and "不得放進知識庫" in first_line


def test_bad_expected_labels_raise(tmp_path: Path) -> None:
    """標註片段不在貼文中或 JSON 格式錯誤時丟出 ValueError。"""
    path = tmp_path / "bad.csv"
    path.write_text('post_id,post,expected_labels_json\nB1,貼文,"[{""span"": ""不存在"", ""label"": ""red""}]"\n',
                    encoding="utf-8")
    with pytest.raises(ValueError):
        load_verify_posts(path)
    path.write_text("post_id,post,expected_labels_json\nB1,貼文,not-json\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_verify_posts(path)
