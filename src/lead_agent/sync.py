"""SEND: upsert scored companies into Twenty, and retry the ones that couldn't go.

    queue_run(run)   scored companies -> pending_sync (or below_threshold)
    send_pending()   every pending_sync company, from any run -> Twenty

A company waits as pending_sync until Twenty takes it, so an outage loses nothing: the
next run's SEND stage, or `lead-agent sync`, sends it. Per batch of domains:

1. Look the domains up in Twenty, live and binned (one call each).
2. Binned only -> deleted_in_crm: the user deleted it, so we don't bring it back.
3. Already live -> send only our own fields, so the user's edits to name, address and
   the rest are kept. New -> send the profile too.
4. One upsert call for the batch. If Twenty rejects the batch (HTTP 400), each record
   is sent alone, so one bad record can't hold back the others.

Errors about the whole service (down, bad key, missing fields) stop sending; every
company not yet sent stays pending_sync with the reason in crm_note.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from . import db
from .checks import scrub
from .score import band
from .settings import Settings
from .twenty import BANDS, CONFIDENCE, Rejected, Twenty, TwentyError, norm_domain

# Twenty's TEXT field has no small limit, but keep the CRM tidy.
MAX_RUN_LABEL = 200


@dataclass
class SyncReport:
    sent: int = 0
    created: int = 0
    updated: int = 0
    pending: int = 0
    counts: Counter = field(default_factory=Counter)  # deleted_in_crm, rejected, superseded
    stop: str | None = None  # why sending stopped early, if it did
    calls: int = 0

    def line(self) -> str:
        extra = ", ".join(f"{n} {k}" for k, n in sorted(self.counts.items()))
        return (
            f"  send: {self.sent} sent to Twenty ({self.created} new, {self.updated} updated), "
            f"{self.pending} pending_sync" + (f", {extra}" if extra else "")
        )


def queue_run(settings: Settings, conn, run_id: int) -> None:
    db.queue_for_crm(conn, run_id, settings.config.twenty.min_fit_score)


def our_fields(row: dict) -> dict:
    """The agent's own fields: safe to overwrite on a company the user already has."""
    brief = " ".join(row["brief"].split())
    return {
        "fitScore": row["fit_score"],
        "fitBand": BANDS[band(row["fit_score"])],
        "fitReason": row["reason"],
        "fitConfidence": CONFIDENCE[row["confidence"]],
        "leadRun": f"run {row['run_id']}: {brief}"[:MAX_RUN_LABEL],
        "lastScoredAt": row["scored_at"].isoformat(),
    }


def new_company(row: dict) -> dict:
    """A company Twenty doesn't have yet: our fields plus the profile."""
    profile = row["profile"]
    record = {"name": profile["name"], **our_fields(row)}
    # Only a staff count the firm publishes in its own structured data goes to the CRM;
    # figures in page text are too often about clients ("we support 500 users").
    if (
        profile.get("employees_estimate")
        and (profile.get("sources") or {}).get("employees_estimate") == "json-ld"
    ):
        record["staffCount"] = profile["employees_estimate"]
    loc = profile.get("location") or {}
    address = {
        "addressCity": loc.get("city"),
        "addressState": loc.get("region"),
        "addressCountry": loc.get("country"),
        "addressPostcode": loc.get("postcode"),
    }
    if address := {k: v for k, v in address.items() if v}:
        record["address"] = address
    return record


def send_pending(
    settings: Settings,
    conn,
    echo: Callable[[str], None] = print,
    client=None,
    log_run: int | None = None,
) -> SyncReport:
    """Send every pending_sync company. `log_run`: the run to log a stop against."""
    report = SyncReport()
    if not db.lock_sending(conn):
        report.stop = "another sync is running; companies stay pending_sync for the next one"
        report.pending = len(db.pending_sync(conn))
        if log_run:
            db.log_error(conn, log_run, "send", report.stop)
        echo(report.line() + f"\n  {report.stop}")
        return report
    try:
        _send(settings, conn, report, client, log_run)
    finally:
        db.unlock_sending(conn)
    echo(report.line() + (f"\n  {report.stop}" if report.stop else ""))
    return report


def _send(settings, conn, report: SyncReport, client, log_run) -> None:
    # A run that crashed after scoring (or a `score RUN_ID` resume) may have left scored
    # companies with no CRM state: queue them here so no sync can pass them by.
    db.queue_for_crm(conn, None, settings.config.twenty.min_fit_score)
    newest: dict[str, dict] = {}
    for row in db.pending_sync(conn):  # newest run first within each domain
        if row["domain"] in newest:
            db.set_crm(
                conn,
                row["run_id"],
                row["domain"],
                "superseded",
                f"run {newest[row['domain']]['run_id']} has fresher data and is sent instead",
            )
            report.counts["superseded"] += 1
        else:
            newest[row["domain"]] = row
    todo = list(newest.values())
    if not todo:
        return

    twenty = None
    try:
        twenty = Twenty(settings, client)
        twenty.require_fields()
        size = settings.config.twenty.batch_size
        for start in range(0, len(todo), size):
            _send_batch(settings, conn, twenty, todo[start : start + size], report)
    except TwentyError as exc:
        why = scrub(f"{exc.kind}: {exc}", settings)
        report.stop = f"sending stopped ({why})"
        left = [r for r in todo if _still_pending(conn, r)]
        for row in left:
            db.set_crm(conn, row["run_id"], row["domain"], "pending_sync", why, attempted=True)
        for run_id in sorted({r["run_id"] for r in left} | ({log_run} if log_run else set())):
            db.log_error(conn, run_id, "send", f"{len(left)} company(ies) left pending_sync: {why}")
    finally:
        if twenty:
            report.calls = twenty.calls
            if client is None:
                twenty.close()
    report.pending = len(db.pending_sync(conn))


def _still_pending(conn, row: dict) -> bool:
    found = conn.execute(
        "SELECT crm_state FROM candidates WHERE run_id = %s AND domain = %s",
        (row["run_id"], row["domain"]),
    ).fetchone()
    return bool(found) and found["crm_state"] == "pending_sync"


def _send_batch(settings, conn, twenty: Twenty, rows: list[dict], report: SyncReport) -> None:
    keys = {norm_domain(r["domain"]): r for r in rows}
    live, binned = _look_up(settings, conn, twenty, keys, report)

    records, sending = [], []
    for key, row in keys.items():
        if key in binned:
            db.set_crm(
                conn,
                row["run_id"],
                row["domain"],
                "deleted_in_crm",
                f"in Twenty's bin (id {binned[key]['id']}): not brought back",
            )
            report.counts["deleted_in_crm"] += 1
            continue
        fields = our_fields(row) if key in live else new_company(row)
        records.append({"domainName": {"primaryLinkUrl": key, "primaryLinkLabel": ""}, **fields})
        sending.append((key, row))
    if not records:
        return

    try:
        ids = twenty.upsert(records)
    except Rejected:
        # One bad record fails the whole batch: send them one at a time to find it.
        for record, (key, row) in zip(records, sending, strict=True):
            try:
                one = twenty.upsert([record])
            except Rejected as exc:
                note = scrub(f"Twenty rejected it: {exc}", settings)
                db.set_crm(conn, row["run_id"], row["domain"], "rejected", note, attempted=True)
                db.log_error(conn, row["run_id"], "send", note, row["domain"])
                report.counts["rejected"] += 1
                continue
            _mark_sent(conn, key, row, one, live.get(key), report)
        return
    for key, row in sending:
        _mark_sent(conn, key, row, ids, live.get(key), report)


def _look_up(settings, conn, twenty: Twenty, keys: dict, report: SyncReport):
    """Live and binned companies for these domains. A 400 on the batch lookup means one
    domain upset Twenty's filter parser: look each up alone, and record the bad one as
    rejected (and drop it from `keys`) instead of stalling every later batch."""
    try:
        live = twenty.find(list(keys))
        return live, twenty.find([k for k in keys if k not in live], binned=True)
    except Rejected:
        pass
    live, binned = {}, {}
    for key in list(keys):
        try:
            live |= twenty.find([key])
            if key not in live:
                binned |= twenty.find([key], binned=True)
        except Rejected as exc:
            row = keys.pop(key)
            note = scrub(f"Twenty rejected the lookup: {exc}", settings)
            db.set_crm(conn, row["run_id"], row["domain"], "rejected", note, attempted=True)
            db.log_error(conn, row["run_id"], "send", note, row["domain"])
            report.counts["rejected"] += 1
    return live, binned


MISSING_NOTE = "Twenty's reply did not include this company"


def _mark_sent(conn, key: str, row: dict, ids: dict, found: dict | None, report) -> None:
    """`found`: the live company the lookup saw, if any (so this was an update)."""
    if key not in ids:  # Twenty's reply left it out: we can't claim it was sent
        if (row.get("crm_note") or "").startswith(MISSING_NOTE):  # twice: stop retrying
            note = f"{MISSING_NOTE}, twice; check it in Twenty by hand"
            db.set_crm(conn, row["run_id"], row["domain"], "rejected", note, attempted=True)
            db.log_error(conn, row["run_id"], "send", note, row["domain"])
            report.counts["rejected"] += 1
        else:
            note = f"{MISSING_NOTE}; will retry"
            db.set_crm(conn, row["run_id"], row["domain"], "pending_sync", note, attempted=True)
        return
    note = None
    existed = found is not None
    if existed and ids[key] != found["id"]:
        # Binned between our lookup and the upsert: Twenty made a new company holding only
        # the AI fields (no name). Say so rather than call it an update.
        existed = False
        note = (
            f"company {found['id']} was binned during the sync; Twenty created {ids[key]} "
            "with only the AI fields: add its name in Twenty or bin it"
        )
    action = "updated" if existed else "created"
    db.set_crm(conn, row["run_id"], row["domain"], "sent", note, ids[key], action, attempted=True)
    report.sent += 1
    report.created += not existed
    report.updated += existed
