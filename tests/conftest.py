"""Test-wide guards.

1. No test may reach the real Twenty CRM. The project's .env holds a real
   TWENTY_API_KEY, and environment variables win over .env. So every test starts pointed
   at an address where nothing listens, with a fake key; a test that wants Twenty starts
   a FakeTwenty and points TWENTY_URL at it.
2. With LEAD_AGENT_NO_SKIPS=1 (set in CI) a skipped test fails the session. Locally the
   database and browser tests skip when Postgres or Chromium is missing; in CI that
   would turn a green tick into a lie, because those are the tests that matter most.
"""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from lead_agent import db
from lead_agent.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
_skipped: list[str] = []


def pytest_runtest_logreport(report):
    if report.skipped:
        _skipped.append(report.nodeid)


def pytest_terminal_summary(terminalreporter):
    if os.environ.get("LEAD_AGENT_NO_SKIPS") == "1" and _skipped:
        terminalreporter.write_line(
            f"LEAD_AGENT_NO_SKIPS=1, but {len(_skipped)} test(s) skipped: " + ", ".join(_skipped),
            red=True,
        )


def pytest_sessionfinish(session):
    if os.environ.get("LEAD_AGENT_NO_SKIPS") == "1" and _skipped and session.exitstatus == 0:
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _no_real_twenty(monkeypatch):
    monkeypatch.setenv("TWENTY_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TWENTY_API_KEY", "tk-FAKEKEYFORTESTS0123456789")


@pytest.fixture
def twenty(monkeypatch):
    """A FakeTwenty with the custom fields set up, wired in through TWENTY_URL. Waits
    (pacing, backoff) are recorded in `twenty.sleeps` instead of slept."""
    from lead_agent import twenty as twenty_module

    from faketwenty import FakeTwenty

    with FakeTwenty() as fake:
        fake.sleeps = []
        monkeypatch.setattr(twenty_module, "_sleep", fake.sleeps.append)
        monkeypatch.setenv("TWENTY_URL", fake.base)
        yield fake


@pytest.fixture
def test_db(monkeypatch):
    """Create a throwaway database next to lead_agent, migrate it, drop it afterwards."""
    base = load_settings(ROOT).db_conninfo()
    name = f"lead_agent_test_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(base, autocommit=True)
    except psycopg.OperationalError as exc:
        pytest.skip(f"no Postgres for the pipeline test: {str(exc).splitlines()[0]}")
    admin.execute(f'CREATE DATABASE "{name}"')
    params = conninfo_to_dict(base)
    params["dbname"] = name
    url = make_conninfo(**params)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            db.migrate(conn, ROOT / "sql")
        yield url
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()
