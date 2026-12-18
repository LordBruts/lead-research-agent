"""config.toml is strictly validated; secrets never show in repr; real env beats .env."""

import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from lead_agent.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
ENV_KEYS = (
    "OPENROUTER_API_KEY",
    "TWENTY_API_KEY",
    "LEAD_DB_PASSWORD",
    "LEAD_DB_URL",
    "LEAD_DB_PORT",
    "SEARXNG_PORT",
    "SEARXNG_URL",
    "TWENTY_PORT",
    "TWENTY_URL",
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A temp project folder with the real config.toml and a clean environment."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return tmp_path


def test_real_config_loads(project):
    s = load_settings(project)
    assert s.config.models.active == s.config.models.default
    assert s.config.openrouter.require_parameters is True
    assert s.config.openrouter.data_collection == "deny"
    assert s.searxng_url == "http://127.0.0.1:8088"


def test_unknown_key_is_rejected(project):
    cfg = project / "config.toml"
    cfg.write_text(cfg.read_text().replace("[agent]", "[agent]\nuser_agnet = 'typo'"))
    with pytest.raises(ValidationError, match="user_agnet"):
        load_settings(project)


@pytest.mark.parametrize("alias", ["~deepseek/deepseek-flash", "deepseek/deepseek-latest"])
def test_floating_model_alias_is_rejected(project, alias):
    cfg = project / "config.toml"
    text = cfg.read_text().replace('"deepseek/deepseek-v4.1-flash-1214"', f'"{alias}"')
    cfg.write_text(text)
    with pytest.raises(ValidationError, match="pinned"):
        load_settings(project)


def test_secrets_hidden_and_env_wins(project, monkeypatch):
    (project / ".env").write_text("OPENROUTER_API_KEY=from-dotenv\nLEAD_DB_PASSWORD=pw123\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    s = load_settings(project)
    assert s.openrouter_api_key.get_secret_value() == "from-env"
    assert "from-env" not in repr(s) and "pw123" not in repr(s)
    assert "password=pw123" in s.db_conninfo()
