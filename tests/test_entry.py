"""shared/entry.py 的測試：config 的 system 與 system 參數決定 S1／S2；兩邊都在函式內才 import。"""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import shared.entry as entry
from shared.config import PROJECT_ROOT, load_config
from shared.schemas import AnswerResult, CoachResult, VerifyResult
from tests.fakes import use_temp_config


def _answer(system: str) -> AnswerResult:
    """假的 AnswerResult。"""
    return AnswerResult(text=system, retrieved=[], model="m", prompt_version="p", input_tokens=None,
                        output_tokens=None, latency_ms=0, turn_id=None, error=None, market_codes=[],
                        market_text="", market_error=None, system=system)


def _coach(system: str) -> CoachResult:
    """假的 CoachResult。"""
    return CoachResult(text=system, model="m", prompt_version="p", latency_ms=0, input_tokens=None,
                       output_tokens=None, turn_id=None, error=None)


def _verify(system: str) -> VerifyResult:
    """假的 VerifyResult。"""
    return VerifyResult(text=system, claims=[], tip="", model="m", prompt_version="p", latency_ms=0,
                        input_tokens=None, output_tokens=None, turn_id=None, error=None)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[tuple]]:
    """把 S1 與 S2 的入口換成記錄呼叫的假函式；回傳呼叫紀錄 [(系統, 函式, 參數)]。"""
    import system1.answer
    import system1.coach
    import system1.verify
    import system2.answer

    calls: list[tuple] = []

    def recorder(tag: str, name: str, make):
        """建立記錄參數的假函式。"""
        def fake(*args: object) -> object:
            """記下呼叫並回傳假結果。"""
            calls.append((tag, name, args))
            return make(tag)
        return fake

    monkeypatch.setattr(system1.answer, "answer", recorder("S1", "answer", _answer))
    monkeypatch.setattr(system1.coach, "coach_reply", recorder("S1", "coach_reply", _coach))
    monkeypatch.setattr(system1.verify, "verify_post", recorder("S1", "verify_post", _verify))
    monkeypatch.setattr(system2.answer, "answer", recorder("S2", "answer", _answer))
    monkeypatch.setattr(system2.answer, "coach_reply", recorder("S2", "coach_reply", _coach))
    monkeypatch.setattr(system2.answer, "verify_post", recorder("S2", "verify_post", _verify))
    use_temp_config(monkeypatch, tmp_path)
    yield calls
    load_config.cache_clear()


def _set_system(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str) -> None:
    """改寫暫存設定檔的 system。"""
    use_temp_config(monkeypatch, tmp_path, {"system": system})


def test_config_system_selects_s1_by_default(fakes: list[tuple]) -> None:
    """config 的 system 為 S1（預設）：三個入口都交給 system1。"""
    assert entry.answer("u", "q", [], "s").text == "S1"
    assert entry.coach_reply("u", "s", 1, "chat", "m", []).text == "S1"
    assert entry.verify_post("u", "post", "s").text == "S1"
    assert [c[0] for c in fakes] == ["S1", "S1", "S1"]


def test_config_system_s2(fakes: list[tuple], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """config 的 system 為 S2：三個入口都交給 system2.answer，參數原樣傳遞（不含 system）。"""
    _set_system(monkeypatch, tmp_path, "S2")
    assert entry.answer("u", "q", [], "s", "R01", 2).text == "S2"
    assert entry.coach_reply("u", "s", 7, "pre_trade", "m", [], None, "fee_total", "ex01", 3).text == "S2"
    assert entry.verify_post("u", "post", "s", "P01", 1).text == "S2"
    assert fakes[0] == ("S2", "answer", ("u", "q", [], "s", "R01", 2))
    assert fakes[1] == ("S2", "coach_reply", ("u", "s", 7, "pre_trade", "m", [], None, "fee_total", "ex01", 3))
    assert fakes[2] == ("S2", "verify_post", ("u", "post", "s", "P01", 1))


def test_explicit_argument_overrides_config(fakes: list[tuple], monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Path) -> None:
    """system 參數優先於 config；S1 的教練交給 system1.coach，不再傳 system。"""
    _set_system(monkeypatch, tmp_path, "S2")
    assert entry.answer("u", "q", [], "s", system="S1").text == "S1"
    assert entry.verify_post("u", "p", "s", system="S1").text == "S1"
    assert entry.coach_reply("u", "s", 1, "chat", "m", [], system="S1").text == "S1"
    assert fakes[-1] == ("S1", "coach_reply", ("u", "s", 1, "chat", "m", [], None, None, None, None))
    _set_system(monkeypatch, tmp_path, "S1")
    assert entry.answer("u", "q", [], "s", system="S2").text == "S2"
    assert entry.coach_reply("u", "s", 1, "chat", "m", [], system="S2").text == "S2"


def _loaded_after(code: str) -> str:
    """在新的子行程執行 code，回傳它印出的文字（確認 import 的模組，不連網）。"""
    result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT, capture_output=True, text=True,
                            encoding="utf-8", timeout=120, env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_entry_import_is_lazy() -> None:
    """import shared.entry 不載入 system1 或 system2 的任何模組。"""
    out = _loaded_after("import sys, shared.entry; "
                        "print(sorted(m for m in sys.modules if m.startswith(('system1', 'system2'))))")
    assert out == "[]"


def test_system2_does_not_load_system1() -> None:
    """import system2.answer 不載入 system1（finlit-knowledge 在第一次檢索時才 import retriever）。"""
    out = _loaded_after("import sys, system2.answer; "
                        "print(sorted(m for m in sys.modules if m.startswith('system1')))")
    assert out == "[]"
