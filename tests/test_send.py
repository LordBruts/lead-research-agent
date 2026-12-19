"""SEND end to end: brief -> ... -> scored -> FakeTwenty, on a throwaway Postgres.

The "done when" checks for task 4 live here: a second run creates 0 duplicates, and a
Twenty failure is logged, kept as pending_sync, and sent by the next sync.
"""

import psycopg
import pytest
from psycopg.rows import dict_row

from lead_agent import pipeline, sync
from lead_agent.settings import load_settings
from lead_agent.twenty import FIELDS

from fakesite import FakeSite, brindlewood_routes
from test_pipeline import DEAD, FIT, _fast_project, fake_openrouter, fake_searx

BRIEF = "IT support companies in Manchester"


def go(tmp_path, monkeypatch, test_db, router, sites, brief=BRIEF):
    """One run of `brief` over `sites`. Returns (settings, report)."""
    if (tmp_path / "sql").exists():  # a later run in the same test: same project copy
        cfg = (tmp_path / "config.toml").read_text()
        start = cfg.index('base_url = "') + len('base_url = "')
        end = cfg.index("/api/v1", start)
        (tmp_path / "config.toml").write_text(cfg[:start] + router.base + cfg[end:])
    else:
        _fast_project(tmp_path, monkeypatch, router.base)
    with fake_searx(*sites) as searx:
        monkeypatch.setenv("SEARXNG_URL", searx.base)
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        settings = load_settings(tmp_path)
        report = pipeline.run_pipeline(settings, brief, ["q"], limit=5, echo=lambda s: None)
    return settings, report


def _rows(url, sql, *params):
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def crm(url, run_id):
    return {
        r["domain"]: r
        for r in _rows(
            url,
            "SELECT domain, crm_state, crm_action, crm_note, crm_attempts, twenty_id"
            " FROM candidates WHERE run_id = %s",
            run_id,
        )
    }


@pytest.fixture
def firms():
    with FakeSite(brindlewood_routes()) as a, FakeSite(brindlewood_routes()) as b:
        yield a, b


def test_scored_companies_land_in_twenty_and_a_rerun_adds_none(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    with fake_openrouter() as router:
        _, first = go(tmp_path, monkeypatch, test_db, router, firms)
        assert first.status == "ok", first.error
        assert (first.summary["sent"], first.summary["crm_created"]) == (2, 2)
        company = twenty.live(firms[0].key)
        assert company["name"] == "Brindlewood IT Support Ltd"
        assert company["fitScore"] == FIT["fit_score"]
        assert company["fitBand"] == "FIT_GOOD"
        assert company["fitConfidence"] == "CONF_HIGH"
        assert company["fitReason"] == FIT["reason"]
        assert company["staffCount"] == 22  # published in its JSON-LD
        assert company["address"]["addressCity"] == "Manchester"
        assert company["leadRun"] == f"run {first.run_id}: {BRIEF}"

        # This rerun is the same brief, so it skips both firms as already_known before
        # reading them; test_a_new_brief_updates_the_same_companies proves the upsert dedupe.
        reads_before = len(firms[0].requested)
        _, second = go(tmp_path, monkeypatch, test_db, router, firms, brief=f"  {BRIEF.upper()} ")
    assert second.status == "ok", second.error
    assert second.skipped_by_reason == {"already_known": 2}  # same brief, any case/spacing
    assert len(firms[0].requested) == reads_before  # not even read again
    assert len(twenty.companies) == 2  # 0 duplicates


def test_a_new_brief_updates_the_same_companies(tmp_path, monkeypatch, test_db, twenty, firms):
    with fake_openrouter() as router:
        go(tmp_path, monkeypatch, test_db, router, firms)
        _, other = go(tmp_path, monkeypatch, test_db, router, firms, brief="Managed IT in Salford")
    assert other.status == "ok", other.error
    assert (other.summary["crm_created"], other.summary["crm_updated"]) == (0, 2)
    assert len(twenty.companies) == 2
    assert twenty.live(firms[1].key)["leadRun"].startswith(f"run {other.run_id}:")


def test_twenty_down_keeps_leads_pending_and_the_next_sync_sends_them(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    up = twenty.base
    monkeypatch.setenv("TWENTY_URL", DEAD)
    with fake_openrouter() as router:
        settings, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "partial"
    assert "2 company(ies) left pending_sync" in report.error
    assert "unavailable" in report.error
    assert report.summary["pending_sync"] == 2 and report.summary["scored"] == 2
    errors = _rows(
        test_db, "SELECT stage, message FROM run_errors WHERE run_id = %s", report.run_id
    )
    assert any(e["stage"] == "send" and "pending_sync" in e["message"] for e in errors)

    monkeypatch.setenv("TWENTY_URL", up)  # Twenty is back
    settings = load_settings(tmp_path)
    with pipeline.db.connect(settings) as conn:
        result = sync.send_pending(settings, conn, echo=lambda s: None)
    assert (result.sent, result.pending, result.stop) == (2, 0, None)
    rows = crm(test_db, report.run_id)
    assert all(r["crm_state"] == "sent" and r["crm_attempts"] == 2 for r in rows.values())
    assert len(twenty.companies) == 2


def test_the_users_own_edits_are_kept(tmp_path, monkeypatch, test_db, twenty, firms):
    mine = twenty.add(
        firms[0].key, name="Brindlewood (our client!)", address={"addressCity": "Bolton"}
    )
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "ok", report.error
    assert twenty.live(firms[0].key) is mine
    assert mine["name"] == "Brindlewood (our client!)"
    assert mine["address"] == {"addressCity": "Bolton"}
    assert mine["fitScore"] == FIT["fit_score"]
    assert "staffCount" not in mine  # not one of the AI fields: left to the user
    assert crm(test_db, report.run_id)[firms[0].key]["crm_action"] == "updated"


def test_a_company_the_user_deleted_is_not_brought_back(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    twenty.add(firms[0].key, name="Brindlewood")
    twenty.bin(firms[0].key)
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "ok", report.error
    assert crm(test_db, report.run_id)[firms[0].key]["crm_state"] == "deleted_in_crm"
    assert twenty.live(firms[0].key) is None
    assert twenty.live(firms[1].key) is not None


def test_one_rejected_record_does_not_hold_back_the_rest(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    twenty.reject_domains = {firms[0].key}
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "partial"
    assert "1 rejected by Twenty" in report.error
    rows = crm(test_db, report.run_id)
    assert rows[firms[0].key]["crm_state"] == "rejected"
    assert "Invalid value" in rows[firms[0].key]["crm_note"]
    assert rows[firms[1].key]["crm_state"] == "sent"


def test_poor_fits_stay_out_of_the_crm(tmp_path, monkeypatch, test_db, twenty, firms):
    poor = {**FIT, "fit_score": 30}
    with fake_openrouter(score=poor) as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "ok", report.error
    assert {r["crm_state"] for r in crm(test_db, report.run_id).values()} == {"below_threshold"}
    assert twenty.companies == []
    assert twenty.calls == []  # nothing to send: Twenty isn't even asked


def test_needs_review_is_never_sent(tmp_path, monkeypatch, test_db, twenty, firms):
    with fake_openrouter(score="not json") as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.summary["needs_review"] == 2
    assert {r["crm_state"] for r in crm(test_db, report.run_id).values()} == {None}
    assert twenty.companies == []


def test_missing_custom_fields_keep_leads_pending(tmp_path, monkeypatch, test_db, twenty, firms):
    for spec in FIELDS:
        del twenty.fields[spec.name]
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "partial"
    assert "lead-agent twenty setup" in report.error
    assert report.summary["pending_sync"] == 2
    assert not twenty.upserts


def test_the_newest_run_wins_when_both_are_pending(tmp_path, monkeypatch, test_db, twenty, firms):
    up = twenty.base
    monkeypatch.setenv("TWENTY_URL", DEAD)
    with fake_openrouter() as router:
        _, old = go(tmp_path, monkeypatch, test_db, router, firms)
    with fake_openrouter(score={**FIT, "fit_score": 75}) as router:
        _, new = go(tmp_path, monkeypatch, test_db, router, firms, brief="Managed IT in Salford")
    monkeypatch.setenv("TWENTY_URL", up)
    settings = load_settings(tmp_path)
    with pipeline.db.connect(settings) as conn:
        result = sync.send_pending(settings, conn, echo=lambda s: None)
    # Run 2's own SEND stage already set run 1's copies aside, before Twenty failed.
    assert (result.sent, result.pending) == (2, 0)
    assert {r["crm_state"] for r in crm(test_db, old.run_id).values()} == {"superseded"}
    assert {r["crm_state"] for r in crm(test_db, new.run_id).values()} == {"sent"}
    assert twenty.live(firms[0].key)["fitScore"] == 75
    assert len(twenty.upserts) == 1 and len(twenty.upserts[0]) == 2


def test_a_company_typed_in_by_hand_is_updated_not_overwritten(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    mine = twenty.add(f"https://www.{firms[0].key}/", name="Brindlewood (typed by hand)")
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "ok", report.error
    assert mine["name"] == "Brindlewood (typed by hand)"  # only AI fields were sent
    assert crm(test_db, report.run_id)[firms[0].key]["crm_action"] == "updated"
    assert len(twenty.companies) == 2


def test_a_bad_lookup_rejects_one_firm_not_the_batch(tmp_path, monkeypatch, test_db, twenty, firms):
    twenty.reject_lookups = {firms[0].key}
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert report.status == "partial"
    rows = crm(test_db, report.run_id)
    assert rows[firms[0].key]["crm_state"] == "rejected"
    assert "lookup" in rows[firms[0].key]["crm_note"]
    assert rows[firms[1].key]["crm_state"] == "sent"


def test_left_out_of_twentys_reply_twice_stops_retrying(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    twenty.drop_from_reply = {firms[0].key}
    with fake_openrouter() as router:
        settings, report = go(tmp_path, monkeypatch, test_db, router, firms)
    assert crm(test_db, report.run_id)[firms[0].key]["crm_state"] == "pending_sync"
    settings = load_settings(tmp_path)
    with pipeline.db.connect(settings) as conn:
        sync.send_pending(settings, conn, echo=lambda s: None)
    row = crm(test_db, report.run_id)[firms[0].key]
    assert row["crm_state"] == "rejected" and "twice" in row["crm_note"]


def test_binned_during_the_sync_is_reported_not_called_an_update(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    old = twenty.add(firms[0].key, name="Brindlewood")
    twenty.bin_on_lookup = {firms[0].key}
    with fake_openrouter() as router:
        _, report = go(tmp_path, monkeypatch, test_db, router, firms)
    row = crm(test_db, report.run_id)[firms[0].key]
    assert row["crm_state"] == "sent" and row["crm_action"] == "created"
    assert "binned during the sync" in row["crm_note"] and old["id"] in row["crm_note"]


def test_scored_but_never_queued_is_picked_up_by_sync(
    tmp_path, monkeypatch, test_db, twenty, firms
):
    with fake_openrouter() as router:
        settings, report = go(tmp_path, monkeypatch, test_db, router, firms)
    # As if SEND never ran for this run (a crash, or a run from before migration 006).
    _rows(
        test_db,
        "UPDATE candidates SET crm_state = NULL, crm_action = NULL, twenty_id = NULL RETURNING 1",
    )
    twenty.companies.clear()
    settings = load_settings(tmp_path)
    with pipeline.db.connect(settings) as conn:
        result = sync.send_pending(settings, conn, echo=lambda s: None)
    assert result.sent == 2
    assert {r["crm_state"] for r in crm(test_db, report.run_id).values()} == {"sent"}


def test_a_busy_sync_lock_is_logged(tmp_path, monkeypatch, test_db, twenty, firms):
    with fake_openrouter() as router:
        settings, report = go(tmp_path, monkeypatch, test_db, router, firms)
    settings = load_settings(tmp_path)
    with pipeline.db.connect(settings) as holder, pipeline.db.connect(settings) as conn:
        assert pipeline.db.lock_sending(holder)
        result = sync.send_pending(settings, conn, echo=lambda s: None, log_run=report.run_id)
    assert result.stop and "another sync" in result.stop
    errors = _rows(test_db, "SELECT message FROM run_errors WHERE run_id = %s", report.run_id)
    assert any("another sync" in e["message"] for e in errors)
