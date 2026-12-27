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


class ScoringConfig(_Strict):
    max_spend_usd_per_run: float = Field(gt=0, le=50)
    total_spend_alert_usd: float = Field(gt=0)
    max_output_tokens: int = Field(ge=200, le=32_000)
    temperature: float = Field(ge=0, le=2)
    request_timeout_s: float = Field(gt=0, le=600)
    max_attempts_per_call: int = Field(ge=1, le=10)
    max_backoff_s: float = Field(ge=0, le=600)
    invalid_output_retries: int = Field(ge=0, le=3)


class DatabaseConfig(_Strict):
    host: str
    name: str
    user: str


class CheckConfig(_Strict):
    searxng_probe_query: str


class RunConfig(_Strict):
    max_candidates: int = Field(ge=1, le=1000)
    known_for_days: int = Field(ge=0, le=3650)


class TwentyConfig(_Strict):
    min_fit_score: int = Field(ge=0, le=100)
    batch_size: int = Field(ge=1, le=100)  # Twenty: at most 100 records per mutation
    min_interval_s: float = Field(ge=0.6, le=60)  # Twenty: 100 calls a minute
    max_attempts_per_call: int = Field(ge=1, le=10)
    max_backoff_s: float = Field(ge=0, le=600)


class SearchConfig(_Strict):
    pages_per_query: int = Field(ge=1, le=5)
    delay_between_requests_s: float = Field(ge=0, le=30)
    language: str
    # Grid mode: searches (term x place) one run makes; the next run carries on.
    max_searches_per_run: int = Field(default=60, ge=1, le=1000)


class FollowLinksConfig(_Strict):
    contact: list[str]
    about: list[str]
    services: list[str]


class CrawlConfig(_Strict):
    max_pages_per_site: int = Field(ge=1, le=10)
    # Floor of 0.5 s between requests to the same site: politeness is not optional.
    download_delay_s: float = Field(ge=0.5, le=30)
    download_timeout_s: float = Field(gt=0, le=120)
    concurrent_sites: int = Field(ge=1, le=32)
    max_page_bytes: int = Field(ge=100_000)
    max_text_chars_per_page: int = Field(ge=1000)
    http_cache_hours: float = Field(ge=0)
    use_playwright: bool
    playwright_min_text_chars: int = Field(ge=0)
    follow_links: FollowLinksConfig


class ExtractConfig(_Strict):
    min_text_chars: int = Field(ge=0)
    text_excerpt_chars: int = Field(ge=500, le=50_000)


class NicheConfig(_Strict):
    name: str
    services: dict[str, list[str]]


class BlocklistConfig(_Strict):
    directories: list[str]
    social_and_jobs: list[str]
    media_and_platforms: list[str]
    suffixes: list[str]

    def category(self, domain: str) -> str | None:
        """Why this registrable domain is never a lead, or None if it may be one."""
        for name in ("directories", "social_and_jobs", "media_and_platforms"):
            if domain in getattr(self, name):
                return name
        if any(domain.endswith(s) or domain == s.lstrip(".") for s in self.suffixes):
            return "public_sector_or_education"
        return None


class AppConfig(_Strict):
    agent: AgentConfig
    models: ModelsConfig
    openrouter: OpenRouterConfig
    scoring: ScoringConfig
    twenty: TwentyConfig
    database: DatabaseConfig
    check: CheckConfig
    run: RunConfig
    search: SearchConfig
    crawl: CrawlConfig
    extract: ExtractConfig
    niche: NicheConfig
    blocklist: BlocklistConfig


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
