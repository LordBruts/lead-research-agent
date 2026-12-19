"""Pre-flight checks against fake HTTP services (httpx.MockTransport, no network)."""

import shutil
from pathlib import Path

import httpx
import pytest

from lead_agent.checks import _price_range, check_openrouter, check_searxng, check_twenty
from lead_agent.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in ("OPENROUTER_API_KEY", "TWENTY_API_KEY", "SEARXNG_URL", "TWENTY_URL", "LEAD_DB_URL"):
        monkeypatch.delenv(key, raising=False)
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return load_settings(tmp_path)


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_searxng_403_explains_json_format(settings):
    result = check_searxng(settings, client(lambda req: httpx.Response(403)))
    assert result.status == "fail" and "search.formats" in result.detail


def test_searxng_zero_results_fails_loudly(settings):
    empty = {"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}
    result = check_searxng(settings, client(lambda req: httpx.Response(200, json=empty)))
    assert result.status == "fail" and "google (CAPTCHA)" in result.detail


def test_searxng_ok(settings):
    data = {"results": [{"url": "https://example-it.test", "engines": ["brave"]}]}
    result = check_searxng(settings, client(lambda req: httpx.Response(200, json=data)))
    assert result.status == "ok" and "brave" in result.detail


def _models(params):
    return {
        "data": [
            {
                "id": "deepseek/deepseek-v4.1-flash-1214",
                "supported_parameters": params,
                "pricing": {"prompt": "0.00000015", "completion": "0.0000006"},
            },
            {
                "id": "moonshotai/kimi-k3.1-pro",
                "supported_parameters": params,
                "pricing": {"prompt": "0.0000002", "completion": "0.000008"},
            },
        ]
    }


def test_model_without_structured_outputs_fails(settings):
    resp = _models(["response_format"])
    results = check_openrouter(settings, client(lambda req: httpx.Response(200, json=resp)))
    assert [r.status for r in results[:2]] == ["fail", "fail"]
    assert results[-1].status == "warn"  # no key yet


def test_missing_model_fails(settings):
    data = {"data": []}
    results = check_openrouter(settings, client(lambda req: httpx.Response(200, json=data)))
    assert all(r.status == "fail" for r in results[:2])
    assert "no longer listed" in results[0].detail


def test_key_is_sent_but_never_reported(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    s = load_settings(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/key"):
            assert req.headers["Authorization"] == "Bearer sk-or-secret"
            return httpx.Response(200, json={"data": {"usage": 0.0123}})
        return httpx.Response(200, json=_models(["structured_outputs"]))

    results = check_openrouter(s, client(handler))
    assert [r.status for r in results] == ["ok", "ok", "ok"]
    assert all("sk-or-secret" not in r.detail for r in results)
    assert "$0.0123" in results[-1].detail


def test_price_range_shows_time_of_day_overrides():
    pricing = {
        "prompt": "0.00000015",
        "completion": "0.0000006",
        "overrides": [{"prompt": "0.0000003", "completion": "0.0000012"}],
    }
    assert _price_range(pricing) == (
        "$0.15-0.3 in / $0.6-1.2 out per 1M tokens (varies by time of day)"
    )


def test_twenty_healthy_without_key_warns(settings):
    result = check_twenty(settings, client(lambda req: httpx.Response(200)))
    assert result.status == "warn" and "APIs & Webhooks" in result.detail


def test_twenty_down_fails(settings):
    def boom(req):
        raise httpx.ConnectError("refused")

    assert check_twenty(settings, client(boom)).status == "fail"


# ---------------------------------------------------------------- privacy check
# The live stack passes this check; these tests prove it would also catch a problem.


class _Proc:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout, self.returncode = stdout, returncode


GOOD_ENV = (
    "TELEMETRY_ENABLED=false\nANALYTICS_ENABLED=false\n"
    "MARKETPLACE_CATALOG_SYNC_CRON_ENABLED=false\nALLOW_REQUESTS_TO_TWENTY_ICONS=false\n"
)
GOOD_CLIENT_CONFIG = {
    "analyticsEnabled": False,
    "allowRequestsToTwentyIcons": False,
    "isCompanyEnrichmentEnabled": False,
    "sentry": {"release": "v2.73.0"},
}


def _fake_compose(env=None, worker_env=None, overrides="", dns="127.0.0.1  twenty-telemetry.com"):
    """Stand-in for `docker compose exec`. env/worker_env=False means 'not running'."""
    env = GOOD_ENV if env is None else env
    worker_env = env if worker_env is None else worker_env

    def fake(settings, *args):
        service = args[2] if len(args) > 2 else ""
        if "sh" in args:  # the filtered `env | grep` call
            value = worker_env if service == "twenty-worker" else env
            return _Proc(returncode=1) if value is False else _Proc(value)
        if "psql" in args:
            return _Proc(overrides)
        return _Proc(dns)

    return fake


def _privacy(settings, monkeypatch, client_config=None, docker=True, **compose_kwargs):
    from lead_agent import checks

    monkeypatch.setattr(checks.shutil, "which", lambda _: "/usr/bin/docker" if docker else None)
    monkeypatch.setattr(checks, "_compose", _fake_compose(**compose_kwargs))
    cfg = GOOD_CLIENT_CONFIG if client_config is None else client_config
    return checks.check_twenty_privacy(settings, client(lambda req: httpx.Response(200, json=cfg)))


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, None),
        (
            {"env": GOOD_ENV.replace("TELEMETRY_ENABLED=false", "TELEMETRY_ENABLED=true")},
            "twenty-server: TELEMETRY_ENABLED is 'true'",
        ),
        (
            {"worker_env": GOOD_ENV + "PEOPLE_DATA_LABS_API_KEY=pdl-SECRET\n"},
            "twenty-worker: PEOPLE_DATA_LABS_API_KEY is set",
        ),
        ({"worker_env": False}, "twenty-worker not running"),
        ({"overrides": "TELEMETRY_ENABLED\n"}, "TELEMETRY_ENABLED overridden"),
        ({"dns": "104.21.0.1  twenty-telemetry.com"}, "not blocked"),
        (
            {"client_config": {**GOOD_CLIENT_CONFIG, "allowRequestsToTwentyIcons": True}},
            "allowRequestsToTwentyIcons=True",
        ),
        (
            {"client_config": {**GOOD_CLIENT_CONFIG, "sentry": {"dsn": "https://x@sentry"}}},
            "Sentry DSN",
        ),
        ({"docker": False}, "docker not found"),
    ],
)
def test_privacy_check_catches_each_problem(settings, monkeypatch, kwargs, expected):
    result = _privacy(settings, monkeypatch, **kwargs)
    if expected is None:
        assert result.status == "ok"
    else:
        assert result.status == "fail" and expected in result.detail
    assert "SECRET" not in result.detail  # never echo a value from a container


# ---------------------------------------------------------------- secrets in errors


def test_db_error_text_never_shows_the_password(tmp_path, monkeypatch):
    """libpq quotes a malformed URL fragment in its error; scrub() must hide it."""
    from lead_agent.checks import check_lead_db

    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    monkeypatch.setenv("LEAD_DB_URL", "postgresql://u:pa%zzsword-SECRET@127.0.0.1:1/db")
    result = check_lead_db(load_settings(tmp_path))
    assert result.status == "fail"
    assert "SECRET" not in result.detail and "***" in result.detail


def test_password_with_spaces_is_quoted(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAD_DB_PASSWORD", "two words 'quoted'")
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    from psycopg.conninfo import conninfo_to_dict

    parsed = conninfo_to_dict(load_settings(tmp_path).db_conninfo())
    assert parsed["password"] == "two words 'quoted'"


def test_run_check_turns_crashes_into_scrubbed_fail_rows(tmp_path, monkeypatch):
    from lead_agent.checks import run_check

    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-SECRET")
    s = load_settings(tmp_path)

    def crashes(settings):
        raise RuntimeError("boom with sk-or-SECRET inside")

    [row] = run_check("x", s, crashes)
    assert row.status == "fail" and "RuntimeError" in row.detail and "SECRET" not in row.detail


# ---------------------------------------------------------------- CLI exit codes


def _cli_with(monkeypatch, status):
    from typer.testing import CliRunner

    from lead_agent import cli
    from lead_agent.checks import CheckResult

    monkeypatch.setattr(cli, "load_settings", lambda: load_settings(ROOT))
    fake = lambda name, settings, fn, *a: [CheckResult(name, status, "stub")]  # noqa: E731
    monkeypatch.setattr(cli, "run_check", fake)
    return CliRunner().invoke(cli.app, ["check"])


def test_cli_exits_1_on_failure(monkeypatch):
    result = _cli_with(monkeypatch, "fail")
    assert result.exit_code == 1 and "FAIL" in result.output


def test_cli_exits_0_on_warnings_only(monkeypatch):
    result = _cli_with(monkeypatch, "warn")
    assert result.exit_code == 0 and "0 failure(s)" in result.output


def test_cli_no_privacy_is_loud(monkeypatch):
    from typer.testing import CliRunner

    from lead_agent import cli
    from lead_agent.checks import CheckResult

    monkeypatch.setattr(cli, "load_settings", lambda: load_settings(ROOT))
    monkeypatch.setattr(cli, "run_check", lambda n, s, f, *a: [CheckResult(n, "ok", "stub")])
    result = CliRunner().invoke(cli.app, ["check", "--no-privacy"])
    assert "NOT verified" in result.output


def test_scrub_hides_fragments_but_keeps_host(tmp_path, monkeypatch):
    from lead_agent.checks import scrub

    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    monkeypatch.setenv("LEAD_DB_URL", "postgresql://u:hunter2-SECRET@db.example.test:5434/x")
    s = load_settings(tmp_path)
    text = 'bad token "er2-SECRET" while connecting to db.example.test'
    cleaned = scrub(text, s)
    assert "SECRET" not in cleaned
    assert "db.example.test" in cleaned  # host is not a secret, stays readable


@pytest.mark.parametrize("command", [["db", "init"], ["runs"], ["show", "1"]])
def test_cli_db_errors_are_scrubbed(monkeypatch, tmp_path, command):
    """A malformed LEAD_DB_URL: libpq echoes a fragment of it; the CLI must hide it."""
    from typer.testing import CliRunner

    from lead_agent import cli

    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    url = "postgresql://u:FakeSecret99@127.0.0.1:1/db?sslmode=FakeSecret99x"
    monkeypatch.setenv("LEAD_DB_URL", url)
    monkeypatch.setattr(cli, "load_settings", lambda: load_settings(tmp_path))
    result = CliRunner().invoke(cli.app, command)
    assert result.exit_code == 1
    assert "FakeSecret" not in result.output and "***" in result.output
