"""shared/config.py 的測試：System 2 的新區段與 FINLIT_CONFIG_PATH；不連網。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import CONFIG_PATH, ConfigError, config_path, load_config
from tests.fakes import write_config


@pytest.fixture
def fake_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """填入假金鑰並在前後清除設定快取。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    monkeypatch.delenv("FINLIT_CONFIG_PATH", raising=False)
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def test_default_config_has_system2_sections(fake_keys: None) -> None:
    """config.yaml 有 v3 第 4 節的區段，預設系統為 S1、transport 為 stdio。"""
    cfg = load_config()
    assert config_path() == CONFIG_PATH
    assert cfg.system == "S1"
    assert cfg.system2.max_llm_calls == 5 and cfg.system2.max_tool_rounds == 1
    assert cfg.mcp.transport == "stdio"
    assert cfg.knowledge.relevance_max_distance == 0.35
    assert cfg.market2.offline_fixture_dir == ""
    assert cfg.audit.enabled_rules == [f"A{i}" for i in range(1, 10)]
    assert cfg.guardrails.window_user_turns == 3
    assert cfg.context.max_tokens == 32768
    assert "completed_exercises" in cfg.learner.fields
    assert (cfg.usage.neurons_per_m_input, cfg.usage.neurons_per_m_output) == (5500, 36364)


def test_finlit_config_path_override(fake_keys: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FINLIT_CONFIG_PATH 有值時改讀該檔案；檔案不存在時丟出 ConfigError。"""
    path = write_config(tmp_path / "alt.yaml", {"system": "S2", "mcp": {"transport": "inprocess"},
                                                "paths": {"db": str(tmp_path / "alt.db")}})
    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(path))
    load_config.cache_clear()
    cfg = load_config()
    assert config_path() == path
    assert (cfg.system, cfg.mcp.transport, cfg.paths.db) == ("S2", "inprocess", str(tmp_path / "alt.db"))

    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    load_config.cache_clear()
    with pytest.raises(ConfigError):
        load_config()
