"""Pre-flight checks: is every service up, configured as we expect, and private?

`lead-agent check` runs all of them before a real run, so a broken dependency fails
fast with a plain reason instead of halfway through a crawl. Each check returns
CheckResults with one of three states:

* ok   - ready
* warn - works, but something is not set up yet (e.g. an API key not added yet)
* fail - the agent cannot run like this; the CLI exits non-zero

Rules every check follows:
* No exception escapes: run_check() turns any crash into a FAIL row.
* No secret is ever shown: error text is scrubbed of every secret we hold.
* "Couldn't verify" is a failure, never a pass.

Network checks take an httpx.Client so tests can hand in a fake transport. The privacy
check also shells out to `docker compose exec`, because part of Twenty's config lives
inside its containers and its database.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx
import psycopg

from .settings import Settings

Status = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str


_MIN_FRAGMENT = 6  # this many characters copied from a secret count as a leak


def scrub(text: str, settings: Settings) -> str:
    """Hide secrets in error text, including partial copies.

    Exact replacement isn't enough: libpq quotes only the *fragment* of a connection
    string it couldn't parse (seen 2026-12-18), so any run of 6+ characters that also
    appears inside a secret is replaced with ***. Over-hiding is the safe direction.
    """
    secrets = [s for s in settings.secret_values() if s]
    out: list[str] = []
    i = 0
    while i < len(text):
        longest = 0
        for secret in secrets:
            j = i
            while j < len(text) and text[i : j + 1] in secret:
                j += 1
            if j - i >= min(_MIN_FRAGMENT, len(secret)):
                longest = max(longest, j - i)
        if longest:
            out.append("***")
            i += longest
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def run_check(
    name: str, settings: Settings, fn: Callable[..., CheckResult | list[CheckResult]], *args
) -> list[CheckResult]:
    """Run one check; any unexpected exception becomes a scrubbed FAIL row."""
    try:
        result = fn(settings, *args)
    except Exception as exc:  # noqa: BLE001 - a check must report, never crash the CLI
        detail = scrub(f"{type(exc).__name__}: {str(exc).strip()}"[:300], settings)
        return [CheckResult(name, "fail", detail)]
    return result if isinstance(result, list) else [result]


# ---------------------------------------------------------------- project Postgres


def check_lead_db(settings: Settings) -> CheckResult:
    """Connect to the agent's own database and report its version."""
    try:
        with psycopg.connect(settings.db_conninfo()) as conn:
            version = conn.execute("SHOW server_version").fetchone()[0]
        return CheckResult("lead-db", "ok", f"PostgreSQL {version}")
    except psycopg.Error as exc:
        # libpq can quote parts of the connection string (password included) in its
        # parse errors, so the message is scrubbed before it is shown.
        return CheckResult(
            "lead-db", "fail", "cannot connect: " + scrub(str(exc).strip(), settings)
        )


# ---------------------------------------------------------------- SearXNG


def check_searxng(settings: Settings, client: httpx.Client) -> CheckResult:
    """Run one real JSON search and report which upstream engines answered."""
    url = f"{settings.searxng_url}/search"
    params = {"q": settings.config.check.searxng_probe_query, "format": "json"}
    try:
        resp = client.get(url, params=params)
    except httpx.HTTPError as exc:
        return CheckResult("searxng", "fail", f"not reachable at {settings.searxng_url}: {exc}")
    if resp.status_code == 403:
        return CheckResult("searxng", "fail", "403: 'json' is missing from search.formats")
    if resp.status_code != 200:
        return CheckResult("searxng", "fail", f"HTTP {resp.status_code}")

    data = resp.json()
    results = data.get("results", [])
    answered = sorted({e for r in results for e in r.get("engines", [r.get("engine")]) if e})
    # unresponsive_engines is a list of [engine, reason] pairs
    silent = [f"{e[0]} ({e[1]})" for e in data.get("unresponsive_engines", []) if e]
    detail = f"{len(results)} results from {', '.join(answered) or 'no engine'}"
    if silent:
        detail += f"; not answering: {', '.join(silent)}"
    if not results:
        return CheckResult("searxng", "fail", detail)
    return CheckResult("searxng", "warn" if silent else "ok", detail)


# ---------------------------------------------------------------- Twenty


def check_twenty(settings: Settings, client: httpx.Client) -> CheckResult:
    """Health endpoint, then (if a key is set) one authenticated read."""
    try:
        health = client.get(f"{settings.twenty_url}/healthz")
    except httpx.HTTPError as exc:
        return CheckResult("twenty", "fail", f"not reachable at {settings.twenty_url}: {exc}")
    if health.status_code != 200:
        return CheckResult("twenty", "fail", f"/healthz returned HTTP {health.status_code}")
    if not settings.twenty_api_key:
        return CheckResult(
            "twenty",
            "warn",
            "server healthy; TWENTY_API_KEY not set yet (Twenty: Settings > APIs & Webhooks)",
        )
    resp = client.get(
        f"{settings.twenty_url}/rest/companies",
        params={"limit": 1},
        headers={"Authorization": f"Bearer {settings.twenty_api_key.get_secret_value()}"},
    )
    if resp.status_code == 200:
        return CheckResult("twenty", "ok", "server healthy; API key accepted")
    return CheckResult("twenty", "fail", f"API key rejected: HTTP {resp.status_code}")


# ---------------------------------------------------------------- OpenRouter


def _price_range(pricing: dict) -> str:
    """'$in / $out per 1M tokens', as a range when the model has time-of-day prices.

    OpenRouter can list `overrides` (e.g. weekday peak hours at 2x). Seen on
    2026-12-18, when DeepSeek's price changed within the hour, so real costs must come
    from each response's usage.cost, never from this list.
    """
    tiers = [pricing, *pricing.get("overrides", [])]

    def per_m(key: str) -> str:
        values = sorted({round(float(t[key]) * 1e6, 3) for t in tiers if key in t})
        return f"${values[0]}" if len(values) == 1 else f"${values[0]}-{values[-1]}"

    note = " (varies by time of day)" if len(tiers) > 1 else ""
    return f"{per_m('prompt')} in / {per_m('completion')} out per 1M tokens{note}"


def check_openrouter(settings: Settings, client: httpx.Client) -> list[CheckResult]:
    """Both configured models must be live with structured_outputs; the key must work."""
    base = settings.config.openrouter.base_url.rstrip("/")
    out: list[CheckResult] = []
    try:
        resp = client.get(f"{base}/models")
        resp.raise_for_status()
        listed = {m["id"]: m for m in resp.json()["data"]}
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        return [CheckResult("openrouter models", "fail", f"model list unavailable: {exc}")]

    models = settings.config.models
    for role, model_id in (("default", models.default), ("quality", models.quality)):
        name = f"model {role}" + (" (active)" if model_id == models.active else "")
        model = listed.get(model_id)
        if model is None:
            out.append(CheckResult(name, "fail", f"{model_id} is no longer listed"))
            continue
        params = model.get("supported_parameters") or []
        if "structured_outputs" not in params:
            out.append(CheckResult(name, "fail", f"{model_id} lacks structured_outputs"))
            continue
        out.append(CheckResult(name, "ok", f"{model_id}: {_price_range(model.get('pricing', {}))}"))

    if not settings.openrouter_api_key:
        out.append(CheckResult("openrouter key", "warn", "OPENROUTER_API_KEY not set in .env yet"))
        return out
    key = settings.openrouter_api_key.get_secret_value()
    try:
        resp = client.get(f"{base}/key", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        out.append(CheckResult("openrouter key", "fail", scrub(f"not reachable: {exc}", settings)))
        return out
    if resp.status_code != 200:
        out.append(CheckResult("openrouter key", "fail", f"key rejected: HTTP {resp.status_code}"))
        return out
    usage = resp.json().get("data", {}).get("usage")
    spent = f"${usage:.4f} spent so far" if isinstance(usage, int | float) else "usage unknown"
    out.append(CheckResult("openrouter key", "ok", f"key valid; {spent}"))
    return out


# ---------------------------------------------------------------- Twenty privacy

# Env vars both Twenty containers must see, with the value we require.
# None = must be unset or empty.
TWENTY_PRIVACY_ENV: dict[str, str | None] = {
    "TELEMETRY_ENABLED": "false",  # default true: posts sign-up events to twenty-telemetry.com
    "ANALYTICS_ENABLED": "false",
    "MARKETPLACE_CATALOG_SYNC_CRON_ENABLED": "false",
    "ALLOW_REQUESTS_TO_TWENTY_ICONS": "false",  # default true: browser sends domains out
    "PEOPLE_DATA_LABS_API_KEY": None,  # set => Twenty sends company domains to PDL
    "SENTRY_DSN": None,  # set => errors go to Sentry
}

# What Twenty's public /client-config must report. This is the value Twenty actually
# uses (env vars plus any database override), so it is the strongest single proof.
CLIENT_CONFIG_REQUIRED = {
    "analyticsEnabled": False,
    "allowRequestsToTwentyIcons": False,
    "isCompanyEnrichmentEnabled": False,
}

TWENTY_CONTAINERS = ("twenty-server", "twenty-worker")


def _compose(settings: Settings, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=settings.root,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _container_env(settings: Settings, service: str) -> dict[str, str] | None:
    """The privacy-related env vars a container sees, or None if it isn't running.

    The filtering runs inside the container, so only these names (never secrets like
    ENCRYPTION_KEY or the database URL) come back to us.
    """
    pattern = "^(" + "|".join(TWENTY_PRIVACY_ENV) + ")="
    proc = _compose(
        settings, "exec", "-T", service, "sh", "-c", f"env | grep -E '{pattern}' || true"
    )
    if proc.returncode != 0:
        return None
    return dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)


def check_twenty_privacy(settings: Settings, client: httpx.Client) -> CheckResult:
    """Prove Twenty's telemetry and data-sharing features are off, four ways:

    1. /client-config: the effective values Twenty serves to the browser;
    2. the env vars the server AND worker containers actually received;
    3. Twenty's database overrides (core."keyValuePair", type CONFIG_VARIABLE), which
       win over env vars when IS_CONFIG_VARIABLES_IN_DB_ENABLED is on (the default);
    4. the telemetry host resolving to 127.0.0.1 inside both containers (extra_hosts).
    """
    name = "twenty privacy"
    problems: list[str] = []

    resp = client.get(f"{settings.twenty_url}/client-config")
    if resp.status_code != 200:
        problems.append(f"/client-config returned HTTP {resp.status_code}")
    else:
        cfg = resp.json()
        for key, wanted in CLIENT_CONFIG_REQUIRED.items():
            if cfg.get(key) is not wanted:
                problems.append(f"Twenty reports {key}={cfg.get(key)!r}")
        if (cfg.get("sentry") or {}).get("dsn"):
            problems.append("Twenty reports a Sentry DSN")

    if not shutil.which("docker"):
        problems.append("docker not found, so container settings could not be verified")
        return CheckResult(name, "fail", "; ".join(problems))

    for service in TWENTY_CONTAINERS:
        env = _container_env(settings, service)
        if env is None:
            problems.append(f"{service} not running (docker compose up -d)")
            continue
        for key, wanted in TWENTY_PRIVACY_ENV.items():
            got = env.get(key) or None
            if got != wanted:
                # Name only: the value of an unexpected key could be a secret.
                problems.append(f"{service}: {key} is {'set' if wanted is None else repr(got)}")
        dns = _compose(settings, "exec", "-T", service, "getent", "hosts", "twenty-telemetry.com")
        if not dns.stdout.startswith("127.0.0.1"):
            problems.append(f"{service}: twenty-telemetry.com is not blocked in extra_hosts")

    keys = ",".join(f"'{k}'" for k in TWENTY_PRIVACY_ENV)
    sql = (
        f"SELECT key FROM core.\"keyValuePair\" WHERE type = 'CONFIG_VARIABLE' AND key IN ({keys})"
    )
    db = _compose(
        settings, "exec", "-T", "twenty-db", "psql", "-U", "twenty", "-d", "twenty", "-tAc", sql
    )
    if db.returncode != 0:
        problems.append("could not read Twenty's config overrides")
    else:
        problems += [f"{k} overridden in Twenty's database" for k in db.stdout.split() if k]

    if problems:
        return CheckResult(name, "fail", "; ".join(problems))
    return CheckResult(
        name,
        "ok",
        "telemetry, analytics, icon lookups, enrichment, marketplace sync and Sentry off "
        "(client-config, server+worker env, DB overrides and DNS checked)",
    )
