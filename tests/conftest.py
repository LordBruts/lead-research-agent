"""Test-wide guard: no test may reach the real Twenty CRM.

The project's .env holds a real TWENTY_API_KEY, and environment variables win over
.env. So every test starts pointed at an address where nothing listens, with a fake
key; a test that wants Twenty starts a FakeTwenty and points TWENTY_URL at it.
"""

import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from lead_agent import db
from lead_agent.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]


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
