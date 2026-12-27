"""EXPORT: one run as an Excel workbook, plus a CSV of its Leads sheet.

Sheets:
  Leads    every company the run judged (or extracted and still waiting for a score),
           best fit first. The address column is named exactly "Website", so the email
           crawler in the user's Work folder (crawl-emails, `--url-column Website` by
           default) can read the file as it is.
  Skipped  every company the run did not judge, with the reason: the "no silent drops"
           rule holds in the export too, so found = leads + skipped.
  Summary  the brief, the searches used and the run's counts and cost.

A list run (`lead-agent qualify`) is exported differently: as "<list name> Scored.xlsx",
every row and column of the user's own file, in its order, plus Fit score, Fit band,
Reason, Services, Staff and Status. The original file is read again at this point and is
never changed. Only its Website column was ever read into the database, so its emails
and phone numbers meet the scores only in this file.

Company facts only, like the rest of the agent: no personal names, emails or phone
numbers are stored, so none can be exported.

Text in these files comes from websites and from the model. A cell that starts with
= + - or @ would run as a formula when the file is opened, so such text is always written
as plain text (in the CSV, with a leading apostrophe, the usual guard).
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import psycopg
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import lists
from .score import band

LEAD_COLUMNS = [
    "Name",
    "Website",
    "City",
    "Region",
    "Postal Code",
    "Country",
    "Services",
    "Staff",
    "Fit score",
    "Fit band",
    "Reason",
    "Confidence",
    "Status",
    "In Twenty",
    "Contact page",
]
SKIPPED_COLUMNS = ["Website", "Domain", "Skip reason", "Detail"]

# States whose companies belong on the Leads sheet, in the order they are listed.
LEAD_STATES = {"scored": 0, "needs_review": 1, "pending_score": 2, "extracted": 3}

FORMULA_START = ("=", "+", "-", "@")
FONT = "Arial"
HEADER_FILL = PatternFill("solid", fgColor="DCE6F1")
MAX_WIDTH = 60  # characters; long reasons wrap instead


class ExportError(Exception):
    """The run can't be exported (e.g. there is no such run)."""


@dataclass
class ExportResult:
    xlsx: Path
    csv: Path | None  # list runs write the workbook only
    leads: int  # list runs: rows with a fit score
    skipped: int  # list runs: rows without one (the Status column says why)
    rows: int | None = None  # list runs: every data row of the user's file


def default_path(root: Path, run_id: int) -> Path:
    """Where `lead-agent export N` writes a search run when no --out is given (git-ignored)."""
    return root / ".tmp" / "exports" / f"run-{run_id}.xlsx"


def scored_path(root: Path, list_file: str) -> Path:
    """Where a list run's Scored file goes when no --out is given (git-ignored)."""
    return root / ".tmp" / "exports" / f"{Path(list_file).stem} Scored.xlsx"


def default_out(conn: psycopg.Connection, root: Path, run_id: int) -> Path:
    """The default export path for run `run_id`, whichever mode it ran in."""
    run = _run(conn, run_id)
    if run["mode"] == "list":
        return scored_path(root, (run["source"] or {}).get("file") or f"run-{run_id}")
    return default_path(root, run_id)


def _run(conn: psycopg.Connection, run_id: int) -> dict:
    run = conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()
    if run is None:
        raise ExportError(f"no run {run_id}")
    return run


def export_run(conn: psycopg.Connection, run_id: int, out: Path) -> ExportResult:
    """Write run `run_id` to `out` (.xlsx) and the same name with .csv. Returns counts.
    A list run is written as its Scored file instead (see the module docstring)."""
    run = _run(conn, run_id)
    if run["mode"] == "list":
        return export_list_run(conn, run, out)
    rows = conn.execute(
        "SELECT c.domain, c.state, c.skip_reason, c.skip_detail, c.crm_state,"
        "       t.home_url, p.profile, s.fit_score, s.reason, s.confidence"
        " FROM candidates c JOIN sites t USING (domain)"
        " LEFT JOIN profiles p USING (run_id, domain)"
        " LEFT JOIN scores s USING (run_id, domain)"
        " WHERE c.run_id = %s",
        (run_id,),
    ).fetchall()
    summary = conn.execute("SELECT * FROM run_summary WHERE run_id = %s", (run_id,)).fetchone()

    leads = sorted(
        (r for r in rows if r["state"] in LEAD_STATES),
        key=lambda r: (
            LEAD_STATES[r["state"]],
            -(r["fit_score"] if r["fit_score"] is not None else -1),
            _name(r).lower(),
        ),
    )
    skipped = sorted(
        (r for r in rows if r["state"] not in LEAD_STATES),
        key=lambda r: (r["skip_reason"] or r["state"], r["domain"]),
    )
    lead_rows = [_lead_row(r) for r in leads]
    skipped_rows = [
        [r["home_url"], r["domain"], r["skip_reason"] or r["state"], r["skip_detail"]]
        for r in skipped
    ]

    wb = Workbook()
    _sheet(wb.active, "Leads", LEAD_COLUMNS, lead_rows, wrap={"Reason", "Services"})
    _sheet(wb.create_sheet(), "Skipped", SKIPPED_COLUMNS, skipped_rows, wrap={"Detail"})
    _sheet(
        wb.create_sheet(),
        "Summary",
        ["Item", "Value"],
        _summary_rows(run, summary, len(lead_rows), len(skipped_rows)),
        wrap={"Value"},
    )

    _save(wb, out)
    csv_path = out.with_suffix(".csv")
    _write_csv(csv_path, LEAD_COLUMNS, lead_rows)
    return ExportResult(out, csv_path, len(lead_rows), len(skipped_rows))


# ---------------------------------------------------------------- rows


def _name(r: dict) -> str:
    return (r["profile"] or {}).get("name") or r["domain"]


def _lead_row(r: dict) -> list:
    p = r["profile"] or {}
    loc = p.get("location") or {}
    staff = p.get("employees_estimate") or p.get("size_hint")
    score = r["fit_score"]
    return [
        _name(r),
        p.get("home_url") or r["home_url"],
        loc.get("city"),
        loc.get("region"),
        loc.get("postcode"),
        loc.get("country"),
        ", ".join(p.get("services") or []) or None,
        staff,
        score,
        band(score) if score is not None else None,
        r["reason"],
        r["confidence"],
        r["state"],
        r["crm_state"],
        p.get("contact_url"),
    ]


def _summary_rows(run: dict, summary: dict | None, leads: int, skipped: int) -> list[list]:
    rows = [
        ["Run", run["id"]],
        ["Brief", run["brief"]],
        ["Status", run["status"]],
        ["Started", _local(run["started_at"])],
        ["Finished", _local(run["finished_at"])],
        ["Searches", "\n".join(run["queries"] or []) or None],
        ["Rows on Leads", leads],
        ["Rows on Skipped", skipped],
    ]
    for key, value in (summary or {}).items():
        if key in ("run_id", "status"):
            continue
        if key == "cost_usd":
            value = round(float(value or 0), 4)
        rows.append([key.replace("_", " "), value])
    if run["error"]:
        rows.append(["Error", run["error"]])
    return rows


def _local(moment) -> str | None:
    """A database timestamp in this computer's time zone, as the user reads a clock."""
    return f"{moment.astimezone():%Y-%m-%d %H:%M %Z}" if moment else None


# ---------------------------------------------------------------- list runs

ADDED_COLUMNS = ["Fit score", "Fit band", "Reason", "Services", "Staff", "Status"]

# The Status column in plain words, for skip reasons a list's rows can carry.
SKIP_WORDS = {
    "blocklisted": "skipped: a directory or social site, not a company's own",
    "robots_disallowed": "skipped: the site asks robots to stay out",
    "blocked": "skipped: the site blocked the reader",
    "http_error": "skipped: the site answered with an error",
    "dns_error": "skipped: the address does not exist",
    "timeout": "skipped: the site did not answer in time",
    "connection_error": "skipped: could not connect",
    "not_html": "skipped: not a web page",
    "no_content": "skipped: too little text to judge",
    "extract_invalid": "skipped: could not build a profile",
    "redirected_away": "skipped: it redirects to another website",
    "crawl_error": "skipped: the reader failed on this site",
    "over_limit": "not read: over --limit",
    "not_reached": "not read yet: run the same qualify command again",
    "pipeline_error": "not finished (a crash): run the same qualify command again",
    "already_known": "judged in an earlier run, whose result is gone",
}


def export_list_run(conn: psycopg.Connection, run: dict, out: Path) -> ExportResult:
    """The user's list, row for row, with this run's results added on the right."""
    source = run["source"] or {}
    path = Path(source.get("path") or "")
    if not path.is_file():
        raise ExportError(
            f"run {run['id']}'s list is no longer at {path}: put it back, then export again"
        )
    try:
        sheet, table = lists.read_table(path, source.get("sheet"))
        rows = list(table)
        if not rows:
            raise ExportError(f"{path.name} is empty now")
        index = lists.column_index(rows[0], source["column"], path.name, sheet)
    except lists.ListError as exc:
        raise ExportError(str(exc)) from None

    results = _list_results(conn, run)
    width = max(len(r) for r in rows)
    header = [("" if h is None else str(h)) for h in _pad(rows[0], width)]
    added = [n if n not in header else f"{n} (lead finder)" for n in ADDED_COLUMNS]
    body, statuses = [], Counter()
    for values in rows[1:]:
        values = _pad(values, width)
        if not any(v is not None and str(v).strip() for v in values):
            body.append(values + [None] * len(added))  # an empty row stays empty
            continue
        cleaned = lists.clean_website(values[index])
        extra = [None] * 5 + [cleaned] if isinstance(cleaned, str) else _scored(results, cleaned)
        statuses[extra[-1]] += 1
        body.append(values + extra)

    wb = Workbook()
    _sheet(wb.active, sheet or "Scored", header + added, body, wrap={added[2]})
    scored = sum(row[width] is not None for row in body)  # the Fit score cell
    data_rows = sum(statuses.values())
    _sheet(
        wb.create_sheet(),
        "Summary",
        ["Item", "Value"],
        _list_summary_rows(conn, run, source, statuses, scored, data_rows),
        wrap={"Value"},
    )
    _save(wb, out)
    return ExportResult(out, None, scored, data_rows - scored, data_rows)


def _pad(values, width: int) -> list:
    return list(values) + [None] * (width - len(values))


def _list_results(conn: psycopg.Connection, run: dict) -> dict[str, dict]:
    """domain -> this run's result. Sites skipped as already_known take the result of
    the latest earlier run that judged them for the same brief."""
    results = {
        r["domain"]: {**r, "from_run": None}
        for r in conn.execute(
            "SELECT c.domain, c.state, c.skip_reason, c.skip_detail, p.profile,"
            "       s.fit_score, s.reason"
            " FROM candidates c LEFT JOIN profiles p USING (run_id, domain)"
            " LEFT JOIN scores s USING (run_id, domain)"
            " WHERE c.run_id = %s",
            (run["id"],),
        )
    }
    known = [d for d, r in results.items() if r["skip_reason"] == "already_known"]
    if known:
        for r in conn.execute(
            "SELECT DISTINCT ON (c.domain) c.domain, c.run_id, c.state, p.profile,"
            "       s.fit_score, s.reason"
            " FROM candidates c JOIN runs ru ON ru.id = c.run_id"
            " LEFT JOIN profiles p ON p.run_id = c.run_id AND p.domain = c.domain"
            " LEFT JOIN scores s ON s.run_id = c.run_id AND s.domain = c.domain"
            " WHERE brief_key(ru.brief) = brief_key(%s) AND c.domain = ANY(%s)"
            "   AND c.run_id <> %s AND c.state IN ('scored', 'needs_review', 'pending_score')"
            " ORDER BY c.domain, c.run_id DESC",
            (run["brief"], known, run["id"]),
        ):
            results[r["domain"]] = {
                **r,
                "skip_reason": None,
                "skip_detail": None,
                "from_run": r["run_id"],
            }
    return results


def _scored(results: dict[str, dict], cleaned: tuple[str, str]) -> list:
    """Fit score, Fit band, Reason, Services, Staff, Status for one row's website."""
    r = results.get(cleaned[0])
    if r is None:
        return [None] * 5 + ["not in this run: has the file changed since?"]
    p = r["profile"] or {}
    score = r["fit_score"]
    return [
        score,
        band(score) if score is not None else None,
        r["reason"],
        ", ".join(p.get("services") or []) or None,
        p.get("employees_estimate") or p.get("size_hint"),
        _status(r),
    ]


def _status(r: dict) -> str:
    earlier = f" (in run {r['from_run']})" if r["from_run"] else ""
    if r["state"] == "scored":
        return "scored" + earlier
    if r["state"] == "needs_review":
        return "needs review: the model's answer could not be used" + earlier
    if r["state"] in ("pending_score", "extracted"):
        again = f"lead-agent score {r['from_run']}" if r["from_run"] else "the same qualify command"
        return f"read, not scored yet: run {again} again"
    return SKIP_WORDS.get(r["skip_reason"], f"skipped: {r['skip_reason'] or r['state']}")


def _list_summary_rows(conn, run, source, statuses: Counter, scored: int, data_rows: int):
    summary = conn.execute("SELECT * FROM run_summary WHERE run_id = %s", (run["id"],)).fetchone()
    rows = [
        ["Run", run["id"]],
        ["Brief", run["brief"]],
        ["Status", run["status"]],
        ["Started", _local(run["started_at"])],
        ["Finished", _local(run["finished_at"])],
        ["List file", source.get("path")],
        ["Sheet", source.get("sheet")],
        ["Website column", source.get("column")],
        ["Limit", source.get("limit") or "none"],
        ["Rows", data_rows],
        ["Rows with a fit score", scored],
        ["Different websites", source.get("different_websites")],
    ]
    rows += [[f"Rows: {status}", n] for status, n in statuses.most_common()]
    for key, value in (summary or {}).items():
        if key in ("run_id", "status"):
            continue
        if key == "cost_usd":
            value = round(float(value or 0), 4)
        rows.append([f"Websites {key.replace('_', ' ')}", value])
    if run["error"]:
        rows.append(["Error", run["error"]])
    return rows


# ---------------------------------------------------------------- writing


def _save(wb: Workbook, out: Path) -> None:
    """Write beside the target, then rename: an interrupted save never leaves half a file."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".partial.xlsx")
    wb.save(tmp)
    tmp.replace(out)


def _clean(value):
    """Strip characters Excel's XML can't hold; leave numbers and None as they are."""
    if isinstance(value, str):
        return ILLEGAL_CHARACTERS_RE.sub("", value)
    return value


def _sheet(ws, title: str, columns: list[str], rows: list[list], wrap: set[str]) -> None:
    ws.title = title
    # The header too: a list's own column names are copied, and "=..." there is as
    # much a formula as in any other cell.
    for i, row in enumerate([columns, *rows], start=1):
        for col, value in enumerate(row, start=1):
            cell = ws.cell(row=i, column=col, value=_clean(value))
            if isinstance(cell.value, str) and cell.value.startswith(FORMULA_START):
                cell.data_type = "s"  # plain text, never a formula
    body = Font(name=FONT, size=10)
    for row in ws.iter_rows():
        for cell in row:
            cell.font = body
    for cell in ws[1]:
        cell.font = Font(name=FONT, size=10, bold=True)
        cell.fill = HEADER_FILL
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for col, name in enumerate(columns, start=1):
        letter = get_column_letter(col)
        longest = max(
            [len(name)]
            + [
                max((len(line) for line in str(v).splitlines()), default=0)
                for v in (r[col - 1] for r in rows)
                if v is not None
            ]
        )
        ws.column_dimensions[letter].width = min(longest + 2, MAX_WIDTH)
        if name in wrap:
            for (cell,) in ws.iter_rows(min_row=2, min_col=col, max_col=col):
                cell.alignment = Alignment(wrap_text=True, vertical="top")


def _write_csv(path: Path, columns: list[str], rows: list[list]) -> None:
    """UTF-8 with a BOM, so Excel shows accents and £ correctly when it opens the file."""

    def safe(value):
        if isinstance(value, str) and value.startswith(FORMULA_START):
            return "'" + value
        return "" if value is None else value

    tmp = path.with_name(path.stem + ".partial.csv")
    with tmp.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        writer.writerows([safe(v) for v in row] for row in rows)
    tmp.replace(path)
