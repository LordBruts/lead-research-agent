"""EXPORT: a run as Excel + CSV. Made-up firms only, written straight into a throwaway
database (no crawling or scoring needed to test what the export writes)."""

import shutil
import uuid
from pathlib import Path

import psycopg
import pytest
from openpyxl import load_workbook
from psycopg.rows import dict_row
from typer.testing import CliRunner

from lead_agent import cli, db
from lead_agent.export import LEAD_COLUMNS, ExportError, export_run

ROOT = Path(__file__).resolve().parents[1]
BRIEF = "Print shops in Leeds"


def _profile(domain: str, name: str, **extra) -> dict:
    return {
        "domain": domain,
        "name": name,
        "home_url": f"https://{domain}/",
        "services": ["digital printing", "large format"],
        "location": {"city": "Leeds", "region": "ENG", "country": "GB", "postcode": "LS1 4AP"},
        "contact_url": f"https://{domain}/contact",
        "size_hint": None,
        "employees_estimate": None,
        "description": None,
        "text_excerpt": "We print.",
        "pages_read": 2,
        "sources": {},
        **extra,
    }


def _scored(conn, run_id, domain, name, fit, crm, **extra):
    db.add_candidate(conn, run_id, domain, f"https://{domain}/", f"https://{domain}/")
    db.save_profile(conn, run_id, domain, _profile(domain, name, **extra))
    reason = f"{name} fits.\nSecond line."
    db.save_score(
        conn, run_id, domain, "m", {"fit_score": fit, "reason": reason, "confidence": "high"}, None
    )
    db.set_state(conn, run_id, domain, "scored")
    if crm == "sent":  # the database insists a sent company has its Twenty id
        db.set_crm(conn, run_id, domain, crm, twenty_id=str(uuid.uuid4()), action="created")
    else:
        db.set_crm(conn, run_id, domain, crm)


@pytest.fixture
def run(test_db):
    """One finished run: 3 scored (one with a formula-like name), 1 for review, 2 skipped."""
    with psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn:
        run_id = db.create_run(conn, BRIEF, ["print shop leeds"], {})
        _scored(conn, run_id, "inkwell-print.example", "Inkwell Print", 64, "sent")
        _scored(
            conn, run_id, "loomprint.example", "Loom Print Co", 88, "sent", employees_estimate=12
        )
        _scored(
            conn, run_id, "evil.example", '=HYPERLINK("http://x","hi")\x07', 30, "below_threshold"
        )
        db.add_candidate(
            conn, run_id, "odd.example", "https://odd.example/", "https://odd.example/"
        )
        db.save_profile(conn, run_id, "odd.example", _profile("odd.example", "Odd Ltd"))
        db.set_state(conn, run_id, "odd.example", "needs_review", note="invalid replies")
        db.add_candidate(
            conn,
            run_id,
            "yell.com",
            "https://yell.com/",
            "https://yell.com/x",
            "skipped",
            "blocklisted",
            "directories",
        )
        db.add_candidate(
            conn,
            run_id,
            "keepout.example",
            "https://keepout.example/",
            "https://keepout.example/",
            "skipped",
            "robots_disallowed",
            "/",
        )
        db.finish_run(conn, run_id, "ok", {})
        yield conn, run_id


def test_every_company_is_on_exactly_one_sheet_best_fit_first(run, tmp_path):
    conn, run_id = run
    result = export_run(conn, run_id, tmp_path / "out.xlsx")
    wb = load_workbook(result.xlsx)

    assert wb.sheetnames == ["Leads", "Skipped", "Summary"]
    leads = [[c.value for c in r] for r in wb["Leads"].iter_rows()]
    assert leads[0] == LEAD_COLUMNS
    assert "Website" in leads[0]  # the email crawler's default --url-column
    assert [r[8] for r in leads[1:]] == [88, 64, 30, None]  # best first, review last
    assert [r[12] for r in leads[1:]] == ["scored", "scored", "scored", "needs_review"]
    assert leads[1][:2] == ["Loom Print Co", "https://loomprint.example/"]
    assert leads[1][7] == 12 and leads[1][9] == "good" and leads[2][9] == "partial"
    assert leads[1][13] == "sent" and leads[3][13] == "below_threshold"

    skipped = [[c.value for c in r] for r in wb["Skipped"].iter_rows(min_row=2)]
    assert sorted(r[2] for r in skipped) == ["blocklisted", "robots_disallowed"]
    assert (result.leads, result.skipped) == (4, 2)  # 6 found = 4 + 2: no silent drops

    summary = {r[0].value: r[1].value for r in wb["Summary"].iter_rows(min_row=2)}
    assert summary["Brief"] == BRIEF and summary["found"] == 6 and summary["scored"] == 3


def test_text_from_websites_never_becomes_a_formula(run, tmp_path):
    conn, run_id = run
    result = export_run(conn, run_id, tmp_path / "out.xlsx")
    ws = load_workbook(result.xlsx)["Leads"]
    [cell] = [r[0] for r in ws.iter_rows(min_row=2) if str(r[0].value).startswith("=")]
    assert cell.data_type == "s"  # stored as text
    assert cell.value == '=HYPERLINK("http://x","hi")'  # the bell character (\x07) is gone

    raw = result.csv.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM: Excel reads it as UTF-8
    assert b"'=HYPERLINK" in raw  # the CSV guard
    assert not list(tmp_path.glob("*.partial.*"))  # written, then renamed into place


def test_unknown_run_is_an_error_and_writes_nothing(test_db, tmp_path):
    with (
        psycopg.connect(test_db, autocommit=True, row_factory=dict_row) as conn,
        pytest.raises(ExportError, match="no run 999"),
    ):
        export_run(conn, 999, tmp_path / "out.xlsx")
    assert not list(tmp_path.iterdir())


def test_cli_writes_to_tmp_exports_by_default(run, tmp_path, monkeypatch, test_db):
    _, run_id = run
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    monkeypatch.setenv("LEAD_AGENT_ROOT", str(tmp_path))
    monkeypatch.setenv("LEAD_DB_URL", test_db)

    result = CliRunner().invoke(cli.app, ["export", str(run_id)])

    assert result.exit_code == 0, result.output
    assert (tmp_path / ".tmp" / "exports" / f"run-{run_id}.xlsx").exists()
    assert (tmp_path / ".tmp" / "exports" / f"run-{run_id}.csv").exists()
    assert "4 leads, 2 skipped" in result.output

    missing = CliRunner().invoke(cli.app, ["export", "999"])
    assert missing.exit_code == 1 and "no run 999" in missing.output
