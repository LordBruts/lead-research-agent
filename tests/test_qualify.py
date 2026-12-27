"""List mode (`lead-agent qualify`): a spreadsheet of websites -> read -> score -> send,
and the Scored copy of the user's file.

What must hold:
  - only the Website column is read: the list's emails and names never reach the
    database, and the user's file is never changed;
  - a website named on several rows is read and scored once, and every row gets the result;
  - every row of the Scored file says what happened to it (no silent drops);
  - a run that stops early (no room to spend, spend cap, crash) is continued by running
    the same command again, without reading a finished site twice.

Firms and emails here are made up. The fake sites run on 127.0.0.1, which has no
registrable domain, so (as in test_pipeline) domains fall back to host:port.
"""

import csv
import re
import shutil
import zipfile

import psycopg
import pytest
from openpyxl import Workbook, load_workbook
from psycopg.rows import dict_row
from typer.testing import CliRunner

from lead_agent import cli, crawl, db, domains, lists, pipeline
from lead_agent.export import export_run
from lead_agent.settings import load_settings

from fakesite import FakeSite, brindlewood_routes
from test_pipeline import FIT, _fast_project, fake_openrouter

BRIEF = "Print shops"
KEEP_OUT = "User-agent: *\nDisallow: /\n"


@pytest.fixture(autouse=True)
def _crm(twenty):
    """A working (fake) Twenty, so good fits are really sent."""
    return twenty


def _project(tmp_path, monkeypatch, test_db, router):
    if (tmp_path / "sql").exists():
        shutil.rmtree(tmp_path / "sql")  # a second go in the same test: copy it afresh
    _fast_project(tmp_path, monkeypatch, router.base)
    monkeypatch.setattr(
        lists,
        "registrable_domain",
        lambda u: domains.registrable_domain(u) or domains.site_key(u),
    )
    monkeypatch.setenv("LEAD_DB_URL", test_db)
    return load_settings(tmp_path)


def _workbook(path, rows, header=("Name", "Website", "Emails"), title="Leads"):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(list(header))
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


def _quiet(_line):
    pass


def _rows(url, sql, *params):
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def _states(url, run_id):
    return [
        (r["state"], r["skip_reason"])
        for r in _rows(
            url,
            "SELECT state, skip_reason FROM candidates WHERE run_id = %s ORDER BY list_row",
            run_id,
        )
    ]


def _scored_sheet(test_db, run_id, out):
    with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn:
        result = export_run(conn, run_id, out)
    rows = list(load_workbook(result.xlsx).worksheets[0].iter_rows(values_only=True))
    return result, rows


# ---------------------------------------------------------------- cleaning


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        (None, lists.NO_WEBSITE),
        ("   ", lists.NO_WEBSITE),
        ("info@loomprint.it", lists.EMAIL_NOT_WEBSITE),
        ("mailto:info@loomprint.it", lists.EMAIL_NOT_WEBSITE),
        ("N/A", lists.NOT_A_WEB_ADDRESS),
        (390212345678, lists.NOT_A_WEB_ADDRESS),
        ("www.loomprint.it", ("loomprint.it", "https://www.loomprint.it/")),
        ("http://loomprint.it/contatti", ("loomprint.it", "http://loomprint.it/")),
        (
            "http://www. drukarnia-testowa.pl",
            ("drukarnia-testowa.pl", "http://www.drukarnia-testowa.pl/"),
        ),
        (
            "www.drukarnia-a.pl www.drukarnia-b.pl",
            ("drukarnia-a.pl", "https://www.drukarnia-a.pl/"),
        ),
        ("info@loomprint.it, www.loomprint.it", ("loomprint.it", "https://www.loomprint.it/")),
        ("(www.loomprint.it)", ("loomprint.it", "https://www.loomprint.it/")),
        ("https://www.facebook.com/loomprint", ("facebook.com", "https://www.facebook.com/")),
        # doubled schemes, as directory scrapers leave them
        ("http://https://loomprint.it/", ("loomprint.it", "https://loomprint.it/")),
        ("http://http://www.loomprint.it", ("loomprint.it", "http://www.loomprint.it/")),
        (
            "http://www.http:drukarnia-testowa.pl",
            ("drukarnia-testowa.pl", "http://drukarnia-testowa.pl/"),
        ),
        ("HTTP://HTTPS://www.loomprint.it", ("loomprint.it", "https://www.loomprint.it/")),
        # one scheme and a name that only starts like one: left alone
        ("http://httpprint.it", ("httpprint.it", "http://httpprint.it/")),
        # a street address is still not a web address
        ("ul. Testowa 1a, apt. 8", lists.NOT_A_WEB_ADDRESS),
    ],
)
def test_website_cells_are_cleaned_as_real_lists_need(cell, expected):
    assert lists.clean_website(cell) == expected


def test_reading_keeps_true_row_numbers_and_only_the_website_column(tmp_path):
    path = _workbook(
        tmp_path / "list.xlsx",
        [
            ("Loom Print", "www.loomprint.it", "canary-a@loomprint.it"),
            (None, None, None),  # an empty row: not a company, but it keeps its number
            ("Loom Print", "https://loomprint.it/chi-siamo", "canary-b@loomprint.it"),
            ("Inkwell", "inkwell-stampa.it", None),
            ("Blank", None, "canary-c@blank.it"),
        ],
    )
    listing = lists.read_list(path, column="website")  # case doesn't matter

    assert listing.column == "Website" and listing.sheet == "Leads"
    assert [(r.number, r.domain or r.problem) for r in listing.rows] == [
        (2, "loomprint.it"),
        (4, "loomprint.it"),
        (5, "inkwell-stampa.it"),
        (6, lists.NO_WEBSITE),
    ]
    assert [(s.domain, s.first_row) for s in listing.sites()] == [
        ("loomprint.it", 2),
        ("inkwell-stampa.it", 5),
    ]
    assert "canary" not in repr(listing) and "Loom Print" not in repr(listing)


def test_a_wrong_sheet_size_in_the_file_hides_no_rows(tmp_path):
    rows = [("A", "a-print.it", None), ("B", "b-print.it", None), ("C", "c-print.it", None)]
    path = _workbook(tmp_path / "L.xlsx", rows)
    # Some tools write a wrong <dimension>; this one says the sheet is only A1:A2.
    with zipfile.ZipFile(path) as z:
        parts = {name: z.read(name) for name in z.namelist()}
    sheet = parts["xl/worksheets/sheet1.xml"].decode()
    assert "<dimension " in sheet
    sheet = re.sub(r'<dimension ref="[^"]*"/>', '<dimension ref="A1:A2"/>', sheet)
    parts["xl/worksheets/sheet1.xml"] = sheet.encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)

    listing = lists.read_list(path)
    assert [(r.number, r.domain) for r in listing.rows] == [
        (2, "a-print.it"),
        (3, "b-print.it"),
        (4, "c-print.it"),
    ]


def test_a_semicolon_csv_reads_too(tmp_path):
    path = tmp_path / "list.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        csv.writer(fh, delimiter=";").writerows(
            [["Nazwa", "Strona", "Email"], ["Drukarnia", "drukarnia-testowa.pl", "x@y.pl"]]
        )
    listing = lists.read_list(path, column="Strona")
    assert listing.sheet is None and [s.domain for s in listing.sites()] == ["drukarnia-testowa.pl"]


def test_a_missing_column_or_sheet_says_what_is_there(tmp_path):
    path = _workbook(tmp_path / "list.xlsx", [("A", "a.it", None)])
    with pytest.raises(lists.ListError, match=r'no "Site" column.*Name, Website, Emails'):
        lists.read_list(path, column="Site")
    with pytest.raises(lists.ListError, match=r'no sheet "Italy".*sheets: Leads'):
        lists.read_list(path, sheet="Italy")


# ---------------------------------------------------------------- end to end


def test_each_website_is_read_once_and_every_row_gets_a_result(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as firm,
        FakeSite(brindlewood_routes(robots=KEEP_OUT)) as keep_out,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router)
        original = [
            ("Loom Print", firm.base, "canary-1@loomprint.it"),
            ("Loom Print", firm.base + "/about", "canary-2@loomprint.it"),  # same firm
            ("Keepout Signs", keep_out.base, "canary-3@keepout.it"),
            ("Blank Ltd", None, "canary-4@blank.it"),
            ("Mail Only", "canary-5@mailonly.it", None),
            ("Social Only", "https://www.facebook.com/socialonly", None),
            ("Nonsense", "N/A", None),
        ]
        path = _workbook(tmp_path / "Leads.xlsx", original)
        before = path.read_bytes()
        report = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert firm.requested.count("/") == 1  # two rows, one read

    assert report.status == "ok", report.error
    assert report.summary["found"] == 3  # firm, keep_out, facebook.com
    assert report.skipped_by_reason == {"robots_disallowed": 1, "blocklisted": 1}

    result, rows = _scored_sheet(test_db, report.run_id, tmp_path / "out" / "Leads Scored.xlsx")
    assert path.read_bytes() == before  # the user's file is never changed
    assert rows[0] == (
        "Name", "Website", "Emails",
        "Fit score", "Fit band", "Reason", "Services", "Staff", "Status",
    )  # fmt: skip
    assert [r[:3] for r in rows[1:]] == [tuple(r) for r in original]  # every row, in order
    assert [r[8] for r in rows[1:]] == [
        "scored",
        "scored",
        "skipped: the site asks robots to stay out",
        lists.NO_WEBSITE,
        lists.EMAIL_NOT_WEBSITE,
        "skipped: a directory or social site, not a company's own",
        lists.NOT_A_WEB_ADDRESS,
    ]
    assert [r[3:6] for r in rows[1:3]] == [(91, "good", FIT["reason"])] * 2
    assert (result.rows, result.leads, result.skipped) == (7, 2, 5)

    # Nothing from the list's other columns reached the database.
    dump = " ".join(
        r["t"]
        for table in ("runs", "candidates", "sites", "pages", "profiles", "llm_calls")
        for r in _rows(test_db, f"SELECT row_to_json(x)::text AS t FROM {table} x")
    )
    assert "canary" not in dump and "Loom Print" not in dump


def test_no_room_to_spend_reads_nothing_and_the_same_command_continues(
    tmp_path, monkeypatch, test_db
):
    with FakeSite(brindlewood_routes()) as a, FakeSite(brindlewood_routes()) as b:
        path = _workbook(tmp_path / "L.xlsx", [("A", a.base, None), ("B", b.base, None)])
        with fake_openrouter(usage=1.0) as router:  # the $1 total is reached
            settings = _project(tmp_path, monkeypatch, test_db, router)
            first = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert a.requested == [] and b.requested == [] and router.posted == []
        assert first.status == "partial" and "nothing read" in first.error
        assert _states(test_db, first.run_id) == [("skipped", "not_reached")] * 2

        with fake_openrouter(usage=0.1) as router:
            settings = _project(tmp_path, monkeypatch, test_db, router)
            again = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)

    assert again.run_id == first.run_id and (again.status, again.error) == ("ok", None)
    assert _states(test_db, first.run_id) == [("scored", None)] * 2


def test_a_spend_cap_mid_list_stops_reading_and_a_rerun_finishes(tmp_path, monkeypatch, test_db):
    monkeypatch.setattr(pipeline, "LIST_BATCH", 1)  # one site per round
    with (
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
        FakeSite(brindlewood_routes()) as c,
    ):
        rows = [(name, site.base, None) for name, site in zip("ABC", (a, b, c), strict=True)]
        path = _workbook(tmp_path / "L.xlsx", rows)
        # $0.0001 of room: the first scoring call already meets the cap.
        with fake_openrouter(usage=0.9999) as router:
            settings = _project(tmp_path, monkeypatch, test_db, router)
            first = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert first.status == "partial" and "spend cap" in first.error
        assert _states(test_db, first.run_id) == [
            ("pending_score", None),  # read in round one, then scoring stopped
            ("skipped", "not_reached"),
            ("skipped", "not_reached"),
        ]
        assert b.requested == [] and c.requested == []
        read_once = list(a.requested)
        plan = pipeline.plan_list(settings, BRIEF, lists.read_list(path), None)
        assert (plan.continues_run, plan.to_read) == (first.run_id, 3)
        assert plan.skipped["already_known"] == 0  # A is this run's own, not an earlier one's

        with fake_openrouter(usage=0.1) as router:
            settings = _project(tmp_path, monkeypatch, test_db, router)
            again = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert a.requested == read_once  # scored from what was already read

    assert again.run_id == first.run_id and again.status == "ok", again.error
    assert _states(test_db, first.run_id) == [("scored", None)] * 3


def test_a_crash_mid_round_is_retried_by_the_rerun(tmp_path, monkeypatch, test_db):
    monkeypatch.setattr(pipeline, "LIST_BATCH", 1)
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
        FakeSite(brindlewood_routes()) as b,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router)
        path = _workbook(tmp_path / "L.xlsx", [("A", a.base, None), ("B", b.base, None)])
        first = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert first.status == "failed" and "extractor broke" in first.error
        assert _states(test_db, first.run_id) == [
            ("skipped", "pipeline_error"),
            ("skipped", "not_reached"),
        ]
        again = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)

    assert again.run_id == first.run_id and again.status == "ok", again.error
    assert _states(test_db, first.run_id) == [("scored", None)] * 2
    pages = _rows(
        test_db,
        "SELECT url, count(*) AS n FROM pages WHERE run_id = %s GROUP BY url HAVING count(*) > 1",
        first.run_id,
    )
    assert pages == []


def test_the_reader_stopping_leaves_its_batch_for_the_rerun(tmp_path, monkeypatch, test_db):
    real_timeout = crawl.batch_timeout
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router)
        path = _workbook(tmp_path / "L.xlsx", [("A", a.base, None), ("B", b.base, None)])
        monkeypatch.setattr(crawl, "batch_timeout", lambda *args: 0.01)  # it runs out of time
        first = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert first.status == "partial"
        assert "2 site(s) not read: the reader stopped" in first.error
        assert _states(test_db, first.run_id) == [("skipped", "not_reached")] * 2
        monkeypatch.setattr(crawl, "batch_timeout", real_timeout)
        again = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)

    assert again.run_id == first.run_id and again.status == "ok", again.error
    assert _states(test_db, first.run_id) == [("scored", None)] * 2


def test_a_batch_the_reader_stops_on_twice_is_given_up(tmp_path, monkeypatch, test_db):
    monkeypatch.setattr(crawl, "batch_timeout", lambda *args: 0.01)  # it always runs out
    with fake_openrouter() as router, FakeSite(brindlewood_routes()) as a:
        settings = _project(tmp_path, monkeypatch, test_db, router)
        path = _workbook(tmp_path / "L.xlsx", [("A", a.base, None)])
        first = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        again = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)

    assert pipeline.READER_TRIES == 2
    assert again.run_id == first.run_id and again.status == "ok", again.error
    site = _rows(test_db, "SELECT state, skip_reason, skip_detail FROM candidates")[0]
    assert (site["state"], site["skip_reason"]) == ("skipped", "crawl_error")
    assert "the reader stopped 2 times with this site in its batch" in site["skip_detail"]


def test_a_new_limit_is_a_new_run_that_reuses_earlier_results(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter() as router,
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router)
        path = _workbook(tmp_path / "L.xlsx", [("A", a.base, None), ("B", b.base, None)])
        trial = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), 1, echo=_quiet)
        assert _states(test_db, trial.run_id) == [("scored", None), ("skipped", "over_limit")]
        full = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
        assert a.requested.count("/") == 1  # judged in the trial: not read again

    assert full.run_id != trial.run_id and full.status == "ok", full.error
    assert _states(test_db, full.run_id) == [("skipped", "already_known"), ("scored", None)]
    _, rows = _scored_sheet(test_db, full.run_id, tmp_path / "S.xlsx")
    assert [(r[3], r[8]) for r in rows[1:]] == [
        (91, f"scored (in run {trial.run_id})"),
        (91, "scored"),
    ]


def test_dry_run_reads_spends_and_records_nothing(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router, FakeSite(brindlewood_routes()) as firm:
        settings = _project(tmp_path, monkeypatch, test_db, router)
        path = _workbook(
            tmp_path / "L.xlsx",
            [("A", firm.base, None), ("A", firm.base, None), ("F", "facebook.com/f", None)],
        )
        plan = pipeline.plan_list(settings, BRIEF, lists.read_list(path), None)
        assert firm.requested == [] and router.posted == []

        result = CliRunner().invoke(
            cli.app, ["qualify", BRIEF, "--list", str(path), "--dry-run"], env=_cli_env(tmp_path)
        )
        assert firm.requested == []

    assert (plan.to_read, plan.skipped["blocklisted"], plan.continues_run) == (1, 1, None)
    assert plan.counts["rows"] == 3 and plan.counts["different_websites"] == 2
    assert _rows(test_db, "SELECT id FROM runs") == []
    assert result.exit_code == 0, result.output
    assert "dry run: nothing read, nothing spent" in result.output
    assert "to read and score: 1 sites" in result.output


def test_free_scoring_gives_no_cost_estimate_instead_of_a_crash(tmp_path, monkeypatch, test_db):
    with (
        fake_openrouter(cost=0.0) as router,  # a free model: every call costs $0
        FakeSite(brindlewood_routes()) as a,
        FakeSite(brindlewood_routes()) as b,
    ):
        settings = _project(tmp_path, monkeypatch, test_db, router)
        done = _workbook(tmp_path / "Done.xlsx", [("A", a.base, None)])
        pipeline.qualify_list(settings, BRIEF, lists.read_list(done), echo=_quiet)
        path = _workbook(tmp_path / "L.xlsx", [("B", b.base, None)])
        plan = pipeline.plan_list(settings, BRIEF, lists.read_list(path), None)
        result = CliRunner().invoke(
            cli.app, ["qualify", BRIEF, "--list", str(path), "--dry-run"], env=_cli_env(tmp_path)
        )

    assert (plan.companies_scored, plan.usd_per_company) == (1, None)
    assert result.exit_code == 0, result.output
    assert "no scoring cost recorded yet, so no cost estimate" in result.output


def test_scoring_history_is_per_company_not_per_call(test_db):
    with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn:
        run_id = db.create_run(conn, BRIEF, [], {})
        calls = [("a-print.it", 1000, 0.0001), ("a-print.it", 1000, 0.0001)]  # retried once
        calls.append(("b-print.it", 1000, 0.0001))
        for domain, ms, usd in calls:
            conn.execute(
                "INSERT INTO llm_calls (run_id, domain, purpose, model, attempt, request,"
                " latency_ms, cost_usd) VALUES (%s, %s, 'score', 'm', 1, '{}', %s, %s)",
                (run_id, domain, ms, usd),
            )
        history = db.scoring_history(conn)

    assert history["companies"] == 2
    assert history["usd"] == pytest.approx(0.0003)
    assert history["mean_ms"] == 1500  # (2000 + 1000) / 2 companies, not 1000 a call
    assert history["median_ms"] == 1500


def test_a_formula_in_the_lists_header_stays_text(tmp_path, monkeypatch, test_db):
    path = tmp_path / "L.csv"
    path.write_text("=1+1,Website\nA,\n", encoding="utf-8")
    with fake_openrouter() as router:
        settings = _project(tmp_path, monkeypatch, test_db, router)
        report = pipeline.qualify_list(settings, BRIEF, lists.read_list(path), echo=_quiet)
    with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn:
        result = export_run(conn, report.run_id, tmp_path / "S.xlsx")
    first = load_workbook(result.xlsx).worksheets[0]["A1"]
    assert (first.value, first.data_type) == ("=1+1", "s")  # text, never run as a formula


def test_cli_names_the_columns_when_the_website_column_is_missing(tmp_path, monkeypatch, test_db):
    with fake_openrouter() as router:
        _project(tmp_path, monkeypatch, test_db, router)
    path = _workbook(tmp_path / "L.xlsx", [("A", "a.it", None)])
    result = CliRunner().invoke(
        cli.app,
        ["qualify", BRIEF, "--list", str(path), "--website-column", "Site"],
        env=_cli_env(tmp_path),
    )
    assert result.exit_code == 1
    assert 'no "Site" column' in result.output and "Name, Website, Emails" in result.output


def _cli_env(tmp_path):
    return {"LEAD_AGENT_ROOT": str(tmp_path)}
