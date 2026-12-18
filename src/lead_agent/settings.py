"""Load and validate settings from two places:

* config.toml - behaviour (models, limits, user agent). Committed. Strictly validated:
  an unknown key is an error, so a typo can't silently fall back to a default.
* .env + the process environment - secrets and local ports. Never committed.
  Real environment variables win over .env, which is how CI injects its own values.

Secrets are held as pydantic SecretStr, so printing or logging a Settings object shows
'**********' instead of the value.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

# Where config.toml and .env live. Checked in this order: $LEAD_AGENT_ROOT, the current
# folder (if it holds a config.toml), then the source checkout this file sits in.
_SOURCE_ROOT = Path(__file__).resolve().parents[2]


def find_root() -> Path:
    if env_root := os.environ.get("LEAD_AGENT_ROOT"):
        return Path(env_root)
    if (Path.cwd() / "config.toml").exists():
        return Path.cwd()
    if (_SOURCE_ROOT / "config.toml").exists():
        return _SOURCE_ROOT
    raise FileNotFoundError(
        "config.toml not found: run from the project folder or set LEAD_AGENT_ROOT"
    )


class _Strict(BaseModel):
    """Base for config sections: unknown keys are rejected, values are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentConfig(_Strict):
    user_agent: str = Field(min_length=10)
    http_timeout_s: float = Field(gt=0, le=120)


class ModelsConfig(_Strict):
    default: str
    quality: str
    use: Literal["default", "quality"]

    @field_validator("default", "quality")
    @classmethod
    def _pinned(cls, model_id: str) -> str:
        # Floating aliases would let OpenRouter swap the model between runs.
        if model_id.startswith("~") or model_id.endswith("-latest") or "/" not in model_id:
            raise ValueError(f"use a pinned 'vendor/model-version' id, not {model_id!r}")
        return model_id

    @property
    def active(self) -> str:
        """The model id the scorer should call."""
        return self.default if self.use == "default" else self.quality


class OpenRouterConfig(_Strict):
    base_url: str
    require_parameters: bool
    data_collection: Literal["allow", "deny"]


class DatabaseConfig(_Strict):
    host: str
    name: str
    user: str


class CheckConfig(_Strict):
    searxng_probe_query: str


class AppConfig(_Strict):
    agent: AgentConfig
    models: ModelsConfig
    openrouter: OpenRouterConfig
    database: DatabaseConfig
    check: CheckConfig


class Settings(BaseModel):
    """Everything the agent needs at runtime. Build it with load_settings()."""

    model_config = ConfigDict(frozen=True)

    root: Path
    config: AppConfig
    searxng_url: str
    twenty_url: str
    db_port: int
    db_password: SecretStr | None
    db_url_override: SecretStr | None
    openrouter_api_key: SecretStr | None
    twenty_api_key: SecretStr | None

    def db_conninfo(self) -> str:
        """libpq connection string for the project database (contains the password).

        Built with psycopg's make_conninfo, which quotes values, so a password with
        spaces or quotes can't break the string apart.
        """
        if self.db_url_override:
            return self.db_url_override.get_secret_value()
        db = self.config.database
        return make_conninfo(
            host=db.host,
            port=self.db_port,
            dbname=db.name,
            user=db.user,
            password=self.db_password.get_secret_value() if self.db_password else "",
            connect_timeout=5,
        )

    def secret_values(self) -> list[str]:
        """Every secret we hold, for scrubbing error text before it is shown.

        For LEAD_DB_URL only the password inside it is secret; host and port are not,
        and scrubbing them would hide useful detail. If the URL can't be parsed, the
        whole URL is treated as secret instead.
        """
        values = [
            f.get_secret_value()
            for f in (self.db_password, self.openrouter_api_key, self.twenty_api_key)
            if f
        ]
        if self.db_url_override:
            url = self.db_url_override.get_secret_value()
            try:
                values.append(conninfo_to_dict(url).get("password") or "")
            except Exception:  # noqa: BLE001 - unparseable: protect all of it
                values.append(url)
        return [v for v in values if v]


def _secret(env: dict[str, str | None], key: str) -> SecretStr | None:
    value = (env.get(key) or "").strip()
    return SecretStr(value) if value else None


def load_settings(root: Path | None = None) -> Settings:
    """Read config.toml and .env under `root` (default: find_root())."""
    root = root or find_root()
    with open(root / "config.toml", "rb") as fh:
        config = AppConfig.model_validate(tomllib.load(fh))

    env_file = root / ".env"
    env: dict[str, str | None] = dict(dotenv_values(env_file)) if env_file.exists() else {}
    env.update(os.environ)  # real environment wins (CI, one-off overrides)

    searxng_port = env.get("SEARXNG_PORT") or "8088"
    twenty_port = env.get("TWENTY_PORT") or "3030"
    return Settings(
        root=root,
        config=config,
        searxng_url=(env.get("SEARXNG_URL") or f"http://127.0.0.1:{searxng_port}").rstrip("/"),
        twenty_url=(env.get("TWENTY_URL") or f"http://127.0.0.1:{twenty_port}").rstrip("/"),
        db_port=int(env.get("LEAD_DB_PORT") or 5434),
        db_password=_secret(env, "LEAD_DB_PASSWORD"),
        db_url_override=_secret(env, "LEAD_DB_URL"),
        openrouter_api_key=_secret(env, "OPENROUTER_API_KEY"),
        twenty_api_key=_secret(env, "TWENTY_API_KEY"),
    )
