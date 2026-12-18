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


DEAD = "http://127.0.0.1:9"  # nothing listens here: a forgotten fake can't reach the real API
JSON = {"Content-Type": "application/json"}
FIT = {"fit_score": 91, "reason": "IT support firm in Manchester.\n22 staff.", "confidence": "high"}
PLAN = {
    "queries": ["it support manchester", "managed it services salford"],
    "location_hints": ["Manchester"],
}


def fake_openrouter(score=FIT, plan=PLAN, usage=0.0, cost=0.0002):
    """A FakeSite that answers like OpenRouter: /key, and chat by schema name.

    `score` may be a dict (the reply), a str (raw reply text), a full Route (an HTTP
    error), or a list of those, used in order with the last one repeating.
    """
    scores = list(score) if isinstance(score, list) else [score]

    def chat(body):
        if body["response_format"]["json_schema"]["name"] == "search_plan":
            answer = plan
        else:
            answer = scores.pop(0) if len(scores) > 1 else scores[0]
        if isinstance(answer, tuple):
            return answer
        content = answer if isinstance(answer, str) else json.dumps(answer)
        reply = {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "provider": "FakeProvider",
            "usage": {"prompt_tokens": 900, "completion_tokens": 80, "cost": cost},
        }
        return 200, JSON, json.dumps(reply)

    return FakeSite(
        {
            "/api/v1/key": (200, JSON, json.dumps({"data": {"usage": usage}})),
            "/api/v1/chat/completions": chat,
        }
    )


def fake_searx(*sites, engines=("bing",), **extra):
    results = [{"url": s.base + "/", "engines": list(engines)} for s in sites]
    return FakeSite({"/search?*": (200, JSON, json.dumps({"results": results, **extra}))})


def _fast_project(tmp_path, monkeypatch, openrouter=DEAD):
    """A test copy of the project: browser-free, cache-free, fast crawl settings."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-FAKEKEYFORTESTS0123456789")
    # Fast, browser-free, cache-free crawl settings for the test copy of config.toml.
    cfg = (ROOT / "config.toml").read_text()
    for old, new in [
        ("download_delay_s = 1.5", "download_delay_s = 0.5"),
        ("http_cache_hours = 24", "http_cache_hours = 0"),
        ("use_playwright = true", "use_playwright = false"),
        ("delay_between_requests_s = 1.0", "delay_between_requests_s = 0"),
        ('base_url = "https://openrouter.ai/api/v1"', f'base_url = "{openrouter}/api/v1"'),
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
    with (
        fake_openrouter() as router,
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
            _fast_project(tmp_path, monkeypatch, router.base)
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
        score = conn.execute(
            "SELECT s.fit_score, s.confidence, c.purpose, c.valid, c.cost_usd, c.output_text"
            " FROM scores s JOIN llm_calls c ON c.id = s.call_id WHERE s.run_id = %s",
            (report.run_id,),
        ).fetchall()

    assert states == {
        "clutch.co": ("skipped", "blocklisted"),
        polite.key: ("scored", None),
        keep_out.key: ("skipped", "robots_disallowed"),
        thin.key: ("skipped", "no_content"),
        extra.key: ("skipped", "over_limit"),
    }
    s = report.summary
    assert s["found"] == 5 == s["skipped"] + s["scored"]  # nothing unaccounted for
    # One company scored, with one paid call, and the raw model output kept beside it.
    [(fit, confidence, purpose, valid, cost, raw)] = score
    assert (fit, confidence, purpose, valid) == (91, "high", "score", True)
    assert float(cost) == float(s["cost_usd"]) == 0.0002
    assert json.loads(raw) == FIT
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


# ---------------------------------------------------------------- scoring in the pipeline


def _run(tmp_path, monkeypatch, test_db, router, sites, queries=("q",)):
    """One run over `sites` with the given fake OpenRouter. Returns (settings, report)."""
    _fast_project(tmp_path, monkeypatch, router.base)
    with fake_searx(*sites) as searx:
        monkeypatch.setenv("SEARXNG_URL", searx.base)
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        settings = load_settings(tmp_path)
        report = pipeline.run_pipeline(
            settings, "IT support in Manchester", list(queries), limit=5, echo=lambda s: None
        )
        report.searched = [p for p in searx.requested if p.startswith("/search")]
    return settings, report


def _rows(url, sql, *params):
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(sql, params).fetchall()


def _states(url, run_id):
    return _rows(
        url, "SELECT state, note FROM candidates WHERE run_id = %s ORDER BY domain", run_id
    )


def test_without_queries_the_model_plans_them(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router, FakeSite(brindlewood_routes()) as firm:
        _, report = _run(tmp_path, monkeypatch, test_db, router, [firm], queries=())
    assert report.status == "ok", report.error
    assert report.queries == PLAN["queries"]
    assert any("salford" in path for path in report.searched)  # really searched with them
    stored = _rows(test_db, "SELECT queries FROM runs WHERE id = %s", report.run_id)
    assert stored == [(PLAN["queries"],)]
    purposes = _rows(test_db, "SELECT purpose FROM llm_calls ORDER BY id")
    assert [p for (p,) in purposes] == ["queries", "score"]


def test_unusable_plan_fails_the_run_before_searching(tmp_path, monkeypatch, test_db):
    with fake_openrouter(plan="sorry") as router, FakeSite(brindlewood_routes()) as firm:
        _, report = _run(tmp_path, monkeypatch, test_db, router, [firm], queries=())
    assert report.status == "failed" and "or pass -q" in report.error
    assert report.searched == [] and firm.requested == []


@pytest.mark.parametrize(
    ("usage", "why"), [(1.0, "has reached the $1.00 limit"), (None, "not spending")]
)
def test_spend_guard_refuses_then_score_resumes(tmp_path, monkeypatch, test_db, usage, why):
    """At the user's $1 line, or if spend can't be read: zero paid calls, nothing lost."""
    with FakeSite(brindlewood_routes()) as firm:
        with fake_openrouter(usage=usage) as router:
            _, report = _run(tmp_path, monkeypatch, test_db, router, [firm])
        assert router.posted == []
        assert report.status == "partial" and why in report.error
        [(state, note)] = _states(test_db, report.run_id)
        assert state == "pending_score" and why in note

        # Later, with room to spend, `score RUN_ID` finishes the job without re-crawling.
        crawled = len(firm.requested)
        with fake_openrouter(usage=0.1) as router:
            shutil.rmtree(tmp_path / "sql")
            _fast_project(tmp_path, monkeypatch, router.base)
            resumed = pipeline.resume_scoring(
                load_settings(tmp_path), report.run_id, echo=lambda s: None
            )
        assert len(firm.requested) == crawled
    assert (resumed.status, resumed.error) == ("ok", None)
    assert _states(test_db, report.run_id) == [("scored", None)]


def test_out_of_credit_mid_run_keeps_the_rest_pending(tmp_path, monkeypatch, test_db):
    broke = (402, JSON, json.dumps({"error": {"code": 402, "message": "no credit"}}))
    with (
        fake_openrouter(score=[FIT, broke]) as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        FakeSite(brindlewood_routes()) as c,
    ):
        _, report = _run(tmp_path, monkeypatch, test_db, router, [a, b, c])
    assert len(router.posted) == 2  # the third company never triggers a call
    assert report.status == "partial" and "out_of_credit" in report.error
    states = sorted(state for state, _ in _states(test_db, report.run_id))
    assert states == ["pending_score", "pending_score", "scored"]
    assert report.summary["unfinished"] == 0


def test_invalid_twice_is_needs_review_with_raw_output_kept(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter(score=["not json", {**FIT, "fit_score": 400}]) as router,
        FakeSite(brindlewood_routes()) as firm,
    ):
        _, report = _run(tmp_path, monkeypatch, test_db, router, [firm])
    assert report.status == "ok"  # flagged for a person, not a failure of the run
    [(state, note)] = _states(test_db, report.run_id)
    assert state == "needs_review" and "fit_score" in note
    calls = _rows(test_db, "SELECT output_text, valid FROM llm_calls ORDER BY id")
    assert [valid for _, valid in calls] == [False, False]
    assert calls[0][0] == "not json"
    assert _rows(test_db, "SELECT count(*) FROM scores") == [(0,)]


def test_score_refuses_a_run_still_in_progress(tmp_path, monkeypatch, test_db):
    _fast_project(tmp_path, monkeypatch)
    monkeypatch.setenv("LEAD_DB_URL", test_db)
    settings = load_settings(tmp_path)
    with db.connect(settings) as live:
        run_id = db.create_run(live, "brief", ["q"], {})
        assert db.lock_run(live, run_id)
        with pytest.raises(pipeline.StageFailure, match="still in progress"):
            pipeline.resume_scoring(settings, run_id, echo=lambda s: None)
    with pytest.raises(pipeline.StageFailure, match="no run 999"):
        pipeline.resume_scoring(settings, 999, echo=lambda s: None)


def _three_firms(tmp_path, monkeypatch, test_db, score):
    monkeypatch.setattr("lead_agent.llm.time.sleep", lambda s: None)
    with (
        fake_openrouter(score=score) as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        FakeSite(brindlewood_routes()) as c,
    ):
        settings, report = _run(tmp_path, monkeypatch, test_db, router, [a, b, c])
        states = sorted(state for state, _ in _states(test_db, report.run_id))
        return report, states


def _api_error(status, message="no", **metadata):
    body = {"error": {"code": status, "message": message, "metadata": metadata}}
    return status, JSON, json.dumps(body)


def test_one_bad_company_does_not_stop_the_others(tmp_path, monkeypatch, test_db):
    refused = _api_error(400)
    report, states = _three_firms(tmp_path, monkeypatch, test_db, [refused, FIT])
    assert states == ["pending_score", "scored", "scored"]
    assert report.status == "partial" and "bad_request" in report.error


def test_flagged_company_goes_to_review_and_the_run_is_ok(tmp_path, monkeypatch, test_db):
    flagged = _api_error(403, reasons=["violence"])
    report, states = _three_firms(tmp_path, monkeypatch, test_db, [flagged, FIT])
    assert states == ["needs_review", "scored", "scored"] and report.status == "ok"


def test_two_failures_in_a_row_stop_the_stage(tmp_path, monkeypatch, test_db):
    report, states = _three_firms(tmp_path, monkeypatch, test_db, _api_error(400))
    assert states == ["pending_score"] * 3 and "in a row" in report.error
    assert _rows(test_db, "SELECT count(*) FROM llm_calls") == [(2,)]
    # The one never tried is first in line for the resume.
    order = _rows(test_db, "SELECT domain FROM candidates ORDER BY updated_at, domain")
    tried = {d for (d,) in _rows(test_db, "SELECT domain FROM llm_calls")}
    assert order[0][0] not in tried


def test_provider_echoing_the_key_is_never_stored(tmp_path, monkeypatch, test_db):
    key = "sk-or-v1-FAKEKEYFORTESTS0123456789"
    report, _ = _three_firms(tmp_path, monkeypatch, test_db, _api_error(401, f"bad key {key}"))
    assert key not in report.error
    stored = _rows(
        test_db,
        "SELECT message FROM run_errors UNION ALL SELECT note FROM candidates"
        " UNION ALL SELECT error FROM llm_calls UNION ALL SELECT response::text FROM llm_calls",
    )
    assert stored and key not in str(stored)


def test_scoring_bug_leaves_companies_resumable(tmp_path, monkeypatch, test_db):
    def explode(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(pipeline.Scorer, "score_run", explode)
    report, states = _three_firms(tmp_path, monkeypatch, test_db, FIT)
    assert report.status == "failed" and states == ["pending_score"] * 3


def test_resume_cannot_turn_a_failed_run_into_ok(tmp_path, monkeypatch, test_db):
    with fake_openrouter(plan="sorry") as router, FakeSite(brindlewood_routes()) as firm:
        settings, before = _run(tmp_path, monkeypatch, test_db, router, [firm], queries=())
        after = pipeline.resume_scoring(settings, before.run_id, echo=lambda s: None)
    assert (after.status, after.error) == ("failed", before.error)


def test_only_one_process_spends_at_a_time(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router, FakeSite(brindlewood_routes()) as firm:
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        _fast_project(tmp_path, monkeypatch, router.base)
        with db.connect(load_settings(tmp_path)) as other:
            assert db.lock_spending(other)
            shutil.rmtree(tmp_path / "sql")
            _, report = _run(tmp_path, monkeypatch, test_db, router, [firm])
        assert router.posted == []
    assert report.status == "partial" and "another run or eval is spending" in report.error


def test_own_records_count_towards_the_limit_even_with_a_new_key(tmp_path, monkeypatch, test_db):
    with psycopg.connect(test_db, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO llm_calls (purpose, model, attempt, request, cost_usd)"
            " VALUES ('eval', 'v/m', 1, '{}', 1.0)"
        )
    with fake_openrouter(usage=0) as router, FakeSite(brindlewood_routes()) as firm:
        _, report = _run(tmp_path, monkeypatch, test_db, router, [firm])
    assert router.posted == [] and "$1.00 limit" in report.error
