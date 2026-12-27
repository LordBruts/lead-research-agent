"""Grid mode (`lead-agent run --terms-file ... --places-file ...`): every term in every
place, a batch of searches per run, the same command again carrying on.

What must hold:
  - the grid is term by term, repeats and comments left out;
  - each run makes the next searches not done yet, in the language asked for;
  - a search is done only when what it found was read; a search that got nothing
    back (blocked engines), or whose sites a run didn't get to read (spend cap, --limit,
    a crash), is made again by the next run, and nothing judged is read or paid twice;
  - engines blocking us stop the searching instead of being pushed through, but one
    engine blocked for good doesn't fail the searches the others answer;
  - a search that keeps getting nothing back while others work is given up after
    db.GRID_TRIES goes, so it can't stall the grid;
  - sites the reader stopped on (crash, time limit) are read again by the next run;
  - no room to spend means nothing is searched, and a dry run touches nothing.

Firms, terms and places here are made up or generic. The fake sites run on 127.0.0.1,
which has no registrable domain, so (as in test_pipeline) domains fall back to host:port.
"""

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from typer.testing import CliRunner

from lead_agent import cli, crawl, db, pipeline
from lead_agent.export import default_out, export_run
from lead_agent.grid import GridError, read_grid
from lead_agent.search import search_all
from lead_agent.settings import load_settings

from fakesite import FakeSite, brindlewood_routes
from test_pipeline import JSON, _fast_project, fake_openrouter

BRIEF = "Print shops in Italy"
BLOCKED = "blocked"  # the fake SearXNG's answer when every engine refuses us
ERROR = "error"  # ... and when SearXNG itself fails (HTTP 500)


@pytest.fixture(autouse=True)
def _crm(twenty):
    """A working (fake) Twenty, so good fits are really sent."""
    return twenty


def fake_searx(answers: dict):
    """A SearXNG that answers each query from `answers` (read at request time, so a test
    can change it between runs): a list of fake sites, BLOCKED or ERROR. Others: nothing."""

    def search(path):
        params = parse_qs(urlsplit(path).query)
        answer = answers.get(params["q"][0], [])
        if answer == ERROR:
            return 500, JSON, "{}"
        if answer == BLOCKED:
            body = {"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}
        elif params["pageno"][0] != "1":
            body = {"results": []}
        else:
            body = {"results": [{"url": s.base + "/", "engines": ["bing"]} for s in answer]}
        return 200, JSON, json.dumps(body)

    return FakeSite({"/search?*": search})


def _project(tmp_path, monkeypatch, test_db, router, searx, per_run=2):
    if (tmp_path / "sql").exists():
        import shutil

        shutil.rmtree(tmp_path / "sql")  # a second go in the same test: copy it afresh
    _fast_project(tmp_path, monkeypatch, router.base)
    cfg = tmp_path / "config.toml"
    text = cfg.read_text()
    assert "max_searches_per_run = 60" in text
    cfg.write_text(text.replace("max_searches_per_run = 60", f"max_searches_per_run = {per_run}"))
    monkeypatch.setenv("SEARXNG_URL", searx.base)
    monkeypatch.setenv("LEAD_DB_URL", test_db)
    return load_settings(tmp_path)


def _grid(tmp_path, terms, places=None, language="it"):
    (tmp_path / "terms.txt").write_text("\n".join(terms) + "\n")
    places_file = None
    if places is not None:
        places_file = tmp_path / "places.txt"
        places_file.write_text("\n".join(places) + "\n")
    return read_grid(tmp_path / "terms.txt", places_file, language)


def _quiet(_line):
    pass


def _rows(url, sql, *params):
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def _searches(url, run_id):
    return [
        (r["query"], r["outcome"])
        for r in _rows(
            url, "SELECT query, outcome FROM grid_searches WHERE run_id = %s ORDER BY id", run_id
        )
    ]


def _states(url, run_id):
    return sorted(
        (r["state"], r["skip_reason"])
        for r in _rows(url, "SELECT state, skip_reason FROM candidates WHERE run_id = %s", run_id)
    )


# ---------------------------------------------------------------- the grid file


def test_the_grid_is_term_by_term_without_repeats_or_comments(tmp_path):
    (tmp_path / "terms.txt").write_text(
        "\ufeff# printing trade\nstampa\n\n  stampa  digitale \nSTAMPA\ntipografia\n"
    )
    (tmp_path / "places.txt").write_text("Roma\n# the north\nMilano\nroma\n")
    grid = read_grid(tmp_path / "terms.txt", tmp_path / "places.txt", "it")
    assert grid.terms == ["stampa", "stampa digitale", "tipografia"]
    assert grid.places == ["Roma", "Milano"]
    assert grid.queries == [
        "stampa Roma",
        "stampa Milano",
        "stampa digitale Roma",
        "stampa digitale Milano",
        "tipografia Roma",
        "tipografia Milano",
    ]
    assert grid.places_in(["tipografia Milano"]) == ["Milano"]

    alone = read_grid(tmp_path / "terms.txt", None, "it")
    assert alone.queries == ["stampa", "stampa digitale", "tipografia"]


def test_a_missing_or_empty_file_says_so(tmp_path):
    with pytest.raises(GridError, match="no such terms file"):
        read_grid(tmp_path / "nope.txt", None, "it")
    (tmp_path / "empty.txt").write_text("# only a comment\n\n")
    with pytest.raises(GridError, match="has no terms"):
        read_grid(tmp_path / "empty.txt", None, "it")


# ---------------------------------------------------------------- search outcomes


def test_each_search_gets_an_outcome_and_blocking_stops_the_search(tmp_path, monkeypatch):
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    _fast_project(tmp_path, monkeypatch)
    settings = load_settings(tmp_path)
    languages = []

    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params["q"]
        languages.append(req.url.params["language"])
        if q == "found" and req.url.params["pageno"] == "1":
            return httpx.Response(200, json={"results": [{"url": "https://loomprint.it/"}]})
        if q.startswith("blocked"):
            return httpx.Response(
                200, json={"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}
            )
        return httpx.Response(200, json={"results": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    queries = ["found", "empty", "blocked 1", "blocked 2", "found", "blocked 3", "never"]
    out = search_all(
        settings, client, queries, sleep=lambda s: None, language="it", stop_after_failed=2
    )
    assert {q: o.outcome for q, o in out.queries.items()} == {
        "found": "hits",
        "empty": "no_results",
        "blocked 1": "failed",
        "blocked 2": "failed",
    }
    assert "after 2 searches in a row got nothing back" in out.stopped
    assert out.silent_engines == {("google", "CAPTCHA"): 2}
    assert set(languages) == {"it"}


def test_one_engine_blocked_for_good_does_not_fail_quiet_searches(tmp_path, monkeypatch):
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    _fast_project(tmp_path, monkeypatch)
    settings = load_settings(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params["q"]
        silent = [["google", "CAPTCHA"]]  # Google refuses every request
        results = []
        if q == "found" and req.url.params["pageno"] == "1":
            results = [{"url": "https://loomprint.it/", "engines": ["bing"]}]
        if q == "all silent":
            silent.append(["bing", "timeout"])
        return httpx.Response(200, json={"results": results, "unresponsive_engines": silent})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    queries = ["quiet first", "found", "quiet", "all silent", "quiet again"]
    out = search_all(settings, client, queries, sleep=lambda s: None, stop_after_failed=2)
    assert {q: o.outcome for q, o in out.queries.items()} == {
        "quiet first": "failed",  # no engine has worked yet: can't tell quiet from blocked
        "found": "hits",
        "quiet": "no_results",  # Bing works, and answered: there is nothing to find
        "all silent": "failed",
        "quiet again": "no_results",
    }
    assert out.stopped is None


# ---------------------------------------------------------------- grid runs


def test_a_grid_runs_in_batches_and_the_same_command_carries_on(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        FakeSite(brindlewood_routes()) as c,
    ):
        answers = {
            "stampa Roma": [a],
            "stampa Milano": [b, a],  # a again: one company, read once
            "grafica Roma": [],
            "grafica Milano": BLOCKED,
        }
        with fake_searx(answers) as searx:
            settings = _project(tmp_path, monkeypatch, test_db, router, searx)
            grid = _grid(tmp_path, ["stampa", "grafica"], ["Roma", "Milano"])

            first = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
            plan = pipeline.plan_grid(settings, BRIEF, grid)
            second = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
            answers["grafica Milano"] = [c]  # the engines answer again
            third = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
            with pytest.raises(pipeline.StageFailure, match="every search in this grid"):
                pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)

            assert all("language=it" in path for path in searx.requested)
        assert a.requested.count("/") == 1

    assert first.status == "ok", first.error
    assert _searches(test_db, first.run_id) == [("stampa Roma", "hits"), ("stampa Milano", "hits")]
    assert _states(test_db, first.run_id) == [("scored", None)] * 2
    assert (plan.done, plan.batch, plan.left_after) == (2, ["grafica Roma", "grafica Milano"], 0)

    assert second.status == "partial" and "1 search(es) got nothing back" in second.error
    assert _searches(test_db, second.run_id) == [
        ("grafica Roma", "no_results"),
        ("grafica Milano", "failed"),
    ]
    assert third.status == "ok", third.error
    assert _searches(test_db, third.run_id) == [("grafica Milano", "hits")]
    assert _states(test_db, third.run_id) == [("scored", None)]
    run = _rows(
        test_db, "SELECT mode, source, queries, config FROM runs WHERE id = %s", first.run_id
    )[0]
    assert run["mode"] == "grid" and run["queries"] == ["stampa Roma", "stampa Milano"]
    assert run["config"]["search"]["language"] == "it"  # what it searched in, not config.toml's
    assert (run["source"]["searches_in_grid"], run["source"]["done_before"]) == (4, 0)

    # A grid run exports like any search run: leads best first.
    with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn:
        out = default_out(conn, tmp_path, first.run_id)
        result = export_run(conn, first.run_id, out)
    assert out.name == f"run-{first.run_id}.xlsx" and result.leads == 2


def test_blocked_engines_stop_the_search_and_the_rest_wait(tmp_path, monkeypatch, test_db):
    terms = [f"term{n}" for n in range(1, 6)]
    with fake_openrouter() as router, fake_searx(dict.fromkeys(terms, BLOCKED)) as searx:
        settings = _project(tmp_path, monkeypatch, test_db, router, searx, per_run=5)
        grid = _grid(tmp_path, terms)
        report = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
        asked = {parse_qs(urlsplit(p).query)["q"][0] for p in searx.requested}
        plan = pipeline.plan_grid(settings, BRIEF, grid)

    assert asked == {"term1", "term2", "term3"}  # stopped: term4 and term5 never sent
    assert report.status == "partial" and "stopped searching after 3" in report.error
    assert _searches(test_db, report.run_id) == [(t, "failed") for t in terms[:3]]
    assert (plan.done, plan.batch) == (0, terms)


def test_no_room_to_spend_searches_nothing(tmp_path, monkeypatch, test_db):
    with FakeSite(brindlewood_routes()) as a, fake_searx({"stampa": [a]}) as searx:
        with fake_openrouter(usage=1.0) as router:  # the $1 total is reached
            settings = _project(tmp_path, monkeypatch, test_db, router, searx)
            report = pipeline.run_grid(settings, BRIEF, _grid(tmp_path, ["stampa"]), echo=_quiet)
        assert searx.requested == [] and a.requested == []

    assert report.status == "partial" and "nothing searched" in report.error
    assert _searches(test_db, report.run_id) == []


def test_a_spend_cap_leaves_the_search_to_be_made_again(tmp_path, monkeypatch, test_db):
    monkeypatch.setattr(pipeline, "LIST_BATCH", 1)  # one site per round
    with (
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        fake_searx({"stampa Roma": [a, b]}) as searx,
    ):
        grid = _grid(tmp_path, ["stampa"], ["Roma"])
        # $0.0001 of room: the first scoring call already meets the cap.
        with fake_openrouter(usage=0.9999) as router:
            settings = _project(tmp_path, monkeypatch, test_db, router, searx)
            first = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
        assert first.status == "partial" and "spend cap" in first.error
        assert _states(test_db, first.run_id) == [
            ("pending_score", None),  # read, then scoring stopped: `score N` finishes it
            ("skipped", "not_reached"),
        ]
        assert _searches(test_db, first.run_id) == [("stampa Roma", "failed")]
        assert sorted([a.requested.count("/"), b.requested.count("/")]) == [0, 1]

        with fake_openrouter(usage=0.1) as router:
            settings = _project(tmp_path, monkeypatch, test_db, router, searx)
            again = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
        # The unread site is read now; the one waiting in run 1 is not read again.
        assert a.requested.count("/") == 1 and b.requested.count("/") == 1

    assert again.status == "ok", again.error
    assert _states(test_db, again.run_id) == [("scored", None), ("skipped", "already_known")]
    assert _searches(test_db, again.run_id) == [("stampa Roma", "hits")]


def test_a_crash_leaves_the_searches_to_be_made_again(tmp_path, monkeypatch, test_db):
    real_extract, calls = pipeline._extract, []

    def breaks_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("extractor broke")
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_extract", breaks_once)
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        fake_searx({"stampa": [a]}) as searx,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router, searx)
        grid = _grid(tmp_path, ["stampa"])
        first = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
        again = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)

    assert first.status == "failed" and "extractor broke" in first.error
    assert _searches(test_db, first.run_id) == [("stampa", "failed")]
    assert again.status == "ok", again.error
    assert _states(test_db, again.run_id) == [("scored", None)]


def test_a_search_that_keeps_getting_nothing_back_is_given_up(tmp_path, monkeypatch, test_db):
    answers = {"dud": ERROR, "t1": ERROR, "t2": None, "t3": None}
    with fake_openrouter() as router, FakeSite(brindlewood_routes()) as a:
        answers.update(t2=[a], t3=[a])
        with fake_searx(answers) as searx:
            settings = _project(tmp_path, monkeypatch, test_db, router, searx)
            grid = _grid(tmp_path, list(answers))
            blocked = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
            answers["t1"] = [a]
            runs = [pipeline.run_grid(settings, BRIEF, grid, echo=_quiet) for _ in range(3)]
            plan = pipeline.plan_grid(settings, BRIEF, grid)
            with pytest.raises(pipeline.StageFailure, match="every search in this grid"):
                pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
            args = ["run", BRIEF, "--terms-file", str(tmp_path / "terms.txt")]
            args += ["--language", "it", "--dry-run"]  # the grid's memory is per language
            result = CliRunner().invoke(cli.app, args, env=_cli_env(tmp_path))

    # A run where nothing at all came back says nothing about the query: not a go.
    assert _searches(test_db, blocked.run_id) == [("dud", "failed"), ("t1", "failed")]
    assert [_searches(test_db, r.run_id) for r in runs] == [
        [("dud", "failed"), ("t1", "hits")],
        [("dud", "failed"), ("t2", "hits")],
        [("dud", "failed"), ("t3", "hits")],
    ]
    assert db.GRID_TRIES == 3
    assert (plan.done, plan.given_up, plan.batch) == (4, 1, [])
    assert result.exit_code == 0, result.output
    assert "1 given up: they got nothing back 3 times" in result.output
    # Every search made counts in the estimate, the empty ones too: 1 website a run
    # from 2 searches (counting only searches with hits would say 1.0).
    assert plan.sites_per_search == 0.5


def test_the_reader_stopping_leaves_the_search_to_be_made_again(tmp_path, monkeypatch, test_db):
    real_timeout = crawl.batch_timeout
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        fake_searx({"stampa": [a]}) as searx,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router, searx)
        grid = _grid(tmp_path, ["stampa"])
        monkeypatch.setattr(crawl, "batch_timeout", lambda *args: 0.01)  # it runs out of time
        first = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)
        monkeypatch.setattr(crawl, "batch_timeout", real_timeout)
        again = pipeline.run_grid(settings, BRIEF, grid, echo=_quiet)

    assert first.status == "partial" and "1 site(s) not read: the reader stopped" in first.error
    assert _states(test_db, first.run_id) == [("skipped", "not_reached")]
    assert _searches(test_db, first.run_id) == [("stampa", "failed")]
    assert again.status == "ok", again.error
    assert _states(test_db, again.run_id) == [("scored", None)]
    assert _searches(test_db, again.run_id) == [("stampa", "hits")]


def test_a_limit_leaves_the_rest_for_the_next_run(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        fake_searx({"stampa": [a, b]}) as searx,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router, searx)
        grid = _grid(tmp_path, ["stampa"])
        first = pipeline.run_grid(settings, BRIEF, grid, limit=1, echo=_quiet)
        again = pipeline.run_grid(settings, BRIEF, grid, limit=1, echo=_quiet)
        assert a.requested.count("/") == 1 and b.requested.count("/") == 1

    assert _states(test_db, first.run_id) == [("scored", None), ("skipped", "over_limit")]
    assert _searches(test_db, first.run_id) == [("stampa", "failed")]
    assert _states(test_db, again.run_id) == [("scored", None), ("skipped", "already_known")]
    assert _searches(test_db, again.run_id) == [("stampa", "hits")]


# ---------------------------------------------------------------- the command line


def test_dry_run_searches_reads_and_records_nothing(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router, fake_searx({}) as searx:
        _project(tmp_path, monkeypatch, test_db, router, searx)
        _grid(tmp_path, ["stampa", "grafica"], ["Roma", "Milano", "Napoli"])
        args = ["run", BRIEF, "--terms-file", str(tmp_path / "terms.txt")]
        args += ["--places-file", str(tmp_path / "places.txt"), "--language", "it"]
        result = CliRunner().invoke(cli.app, [*args, "--dry-run"], env=_cli_env(tmp_path))
        assert searx.requested == [] and router.posted == []

    assert result.exit_code == 0, result.output
    assert "dry run: nothing searched, read or spent" in result.output
    assert "2 terms (terms.txt) x 3 places (places.txt) = 6 searches" in result.output
    assert "next run: 2 searches, 'stampa Roma' ... 'stampa Milano'" in result.output
    assert "about 2 more runs of the same command" in result.output
    assert _rows(test_db, "SELECT id FROM runs") == []


@pytest.mark.parametrize(
    ("extra", "code", "says"),
    [
        (["--query", "stampa"], 2, "use --query or --terms-file, not both"),
        (["--terms-file", "missing.txt"], 1, "no such terms file"),
    ],
)
def test_cli_refuses_what_it_cannot_do(tmp_path, monkeypatch, test_db, extra, code, says):
    with fake_openrouter() as router, fake_searx({}) as searx:
        _project(tmp_path, monkeypatch, test_db, router, searx)
        _grid(tmp_path, ["stampa"])
        args = ["run", BRIEF]
        if "--query" in extra:
            args += ["--terms-file", str(tmp_path / "terms.txt")]
        result = CliRunner().invoke(cli.app, [*args, *extra], env=_cli_env(tmp_path))
    assert result.exit_code == code, result.output
    assert says in result.output


def test_dry_run_alone_is_refused(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router, fake_searx({}) as searx:
        _project(tmp_path, monkeypatch, test_db, router, searx)
        result = CliRunner().invoke(cli.app, ["run", BRIEF, "--dry-run"], env=_cli_env(tmp_path))
    assert result.exit_code == 2
    assert "go with --terms-file" in result.output


def _cli_env(tmp_path):
    return {"LEAD_AGENT_ROOT": str(tmp_path)}
