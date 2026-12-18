"""End to end: brief -> fake SearXNG -> fake firms -> real Postgres (throwaway database).

Proves the "no silent drops" ledger: every company found ends in exactly one final
state with a reason, and the run summary adds up. Needs a reachable Postgres (the
project's lead-db locally, a service container in CI); skipped with a reason if none.
"""

import json
import shutil
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from lead_agent import db, domains, pipeline
from lead_agent.settings import load_settings

from fakesite import FakeSite, brindlewood_routes, html, page, text

ROOT = Path(__file__).resolve().parents[1]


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


def _fast_project(tmp_path, monkeypatch):
    """A test copy of the project: browser-free, cache-free, fast crawl settings."""
    # Fast, browser-free, cache-free crawl settings for the test copy of config.toml.
    cfg = (ROOT / "config.toml").read_text()
    for old, new in [
        ("download_delay_s = 1.5", "download_delay_s = 0.5"),
        ("http_cache_hours = 24", "http_cache_hours = 0"),
        ("use_playwright = true", "use_playwright = false"),
        ("delay_between_requests_s = 1.0", "delay_between_requests_s = 0"),
    ]:
        assert old in cfg
        cfg = cfg.replace(old, new)
    (tmp_path / "config.toml").write_text(cfg)
    shutil.copytree(ROOT / "sql", tmp_path / "sql")

    # Local fake sites have no registrable domain, so key them by host:port, as the
    # crawler does. Everything else in the pipeline is the production code path.
    monkeypatch.setattr(
        pipeline,
        "registrable_domain",
        lambda u: domains.registrable_domain(u) or domains.site_key(u),
    )


def test_run_ledger_adds_up(tmp_path, monkeypatch, test_db):
    _fast_project(tmp_path, monkeypatch)
    with (
        FakeSite(brindlewood_routes()) as polite,
        FakeSite(brindlewood_routes(robots="User-agent: *\nDisallow: /\n")) as keep_out,
        FakeSite({"/robots.txt": text(""), "/": page(html("Hi", "<p>Hi.</p>"))}) as thin,
        FakeSite(brindlewood_routes()) as extra,
    ):
        results = [
            {"url": "https://clutch.co/it-services/manchester", "engines": ["brave"]},
            {"url": polite.base + "/blog/post", "engines": ["brave"]},
            {"url": keep_out.base + "/", "engines": ["bing"]},
            {"url": polite.base + "/about", "engines": ["bing"]},  # same firm again
            {"url": thin.base + "/", "engines": ["duckduckgo"]},
            {"url": extra.base + "/", "engines": ["duckduckgo"]},  # beyond the limit
        ]
        searx_json = json.dumps(
            {"results": results, "unresponsive_engines": [["google", "CAPTCHA"]]}
        )
        with FakeSite(
            {
                "/search?*": (200, {"Content-Type": "application/json"}, searx_json),
            }
        ) as searx:
            monkeypatch.setenv("SEARXNG_URL", searx.base)
            monkeypatch.setenv("LEAD_DB_URL", test_db)
            settings = load_settings(tmp_path)
            report = pipeline.run_pipeline(
                settings,
                "IT support firms in Manchester",
                ["it support manchester"],
                limit=3,
                location_hints=["Manchester"],
                echo=lambda s: None,
            )

        assert "/contact" not in polite.requested  # robots.txt honoured end to end
        assert extra.requested == []  # over the limit: never contacted

    assert report.status == "ok", report.error
    with psycopg.connect(test_db, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT domain, state, skip_reason FROM candidates WHERE run_id = %s", (report.run_id,)
        ).fetchall()
        states = {d: (s, r) for d, s, r in rows}
        profile = conn.execute(
            "SELECT profile FROM profiles WHERE run_id = %s AND domain = %s",
            (report.run_id, polite.key),
        ).fetchone()[0]
        errors = [
            m
            for (m,) in conn.execute(
                "SELECT message FROM run_errors WHERE run_id = %s", (report.run_id,)
            )
        ]

    assert states == {
        "clutch.co": ("skipped", "blocklisted"),
        polite.key: ("extracted", None),
        keep_out.key: ("skipped", "robots_disallowed"),
        thin.key: ("skipped", "no_content"),
        extra.key: ("skipped", "over_limit"),
    }
    s = report.summary
    assert s["found"] == 5 == s["skipped"] + s["extracted"]  # nothing unaccounted for
    assert s["unfinished"] == 0
    assert profile["name"] == "Brindlewood IT Support Ltd"
    assert profile["location"]["city"] == "Manchester"
    assert any("google did not answer" in e for e in errors)  # engine trouble is recorded


def test_crash_mid_run_still_records_every_candidate(tmp_path, monkeypatch, test_db):
    """A stage that raises must not leave companies in found/read, nor leak secrets."""
    _fast_project(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-FAKESECRET123")

    def explode(*args, **kwargs):
        raise RuntimeError("extractor broke near sk-or-FAKESECRET123")

    monkeypatch.setattr(pipeline, "_extract", explode)
    with FakeSite(brindlewood_routes()) as firm:
        searx_json = json.dumps({"results": [{"url": firm.base + "/", "engines": ["bing"]}]})
        with FakeSite({"/search?*": (200, {"Content-Type": "application/json"}, searx_json)}) as sx:
            monkeypatch.setenv("SEARXNG_URL", sx.base)
            monkeypatch.setenv("LEAD_DB_URL", test_db)
            report = pipeline.run_pipeline(
                load_settings(tmp_path), "brief", ["q"], limit=3, echo=lambda s: None
            )

    assert report.status == "failed"
    assert "FAKESECRET" not in report.error and "RuntimeError" in report.error
    with psycopg.connect(test_db, autocommit=True) as conn:
        [(state, reason, detail)] = conn.execute(
            "SELECT state, skip_reason, skip_detail FROM candidates WHERE run_id = %s",
            (report.run_id,),
        ).fetchall()
        stored = " ".join(
            m
            for (m,) in conn.execute(
                "SELECT message FROM run_errors WHERE run_id = %s", (report.run_id,)
            )
        )
        run_error = conn.execute(
            "SELECT error FROM runs WHERE id = %s", (report.run_id,)
        ).fetchone()[0]
    assert (state, reason) == ("skipped", "pipeline_error")
    assert detail.startswith("was read:")
    assert report.summary["unfinished"] == 0
    for text_ in (detail, stored, run_error):
        assert "FAKESECRET" not in text_
