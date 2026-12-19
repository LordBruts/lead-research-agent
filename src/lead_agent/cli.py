"""Command-line entry point: `lead-agent <command>`.

check      are all services ready (and private)?
db init    create or upgrade the agent's database tables
run        brief -> plan queries -> search -> read -> extract -> score -> send to Twenty
score N    resume scoring for run N's pending_score companies (then send them)
sync       send every pending_sync company to Twenty (after an outage)
twenty setup   create the custom Company fields the agent writes (once)
eval       compare models on the labelled eval set (made-up firms)
runs       recent runs with their counts
show N     every company in run N, with its state and profile
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import typer

from . import __version__, db
from .checks import (
    CheckResult,
    check_lead_db,
    check_openrouter,
    check_searxng,
    check_twenty,
    check_twenty_privacy,
    run_check,
    scrub,
)
from .settings import Settings, load_settings

app = typer.Typer(
    help="Lead-research agent: brief -> search -> read -> score -> Twenty CRM.",
    no_args_is_help=True,
    add_completion=False,
    # Tracebacks must never print local variables: they can hold keys and passwords.
    pretty_exceptions_show_locals=False,
)

_MARK = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}


def _fail(settings: Settings, what: str, exc: Exception) -> typer.Exit:
    """Print an error with secrets scrubbed (libpq can echo parts of the password)."""
    typer.echo(f"{what}: {scrub(f'{type(exc).__name__}: {exc}', settings)}", err=True)
    return typer.Exit(code=1)


@contextmanager
def _open_db(settings: Settings) -> Iterator:
    try:
        conn = db.connect(settings)
    except Exception as exc:  # noqa: BLE001 - shown scrubbed, never as a raw traceback
        raise _fail(settings, "database", exc) from None
    with conn:
        yield conn


db_app = typer.Typer(help="Database commands.", no_args_is_help=True)
app.add_typer(db_app, name="db")


@db_app.command("init")
def db_init() -> None:
    """Create or upgrade the agent's tables (safe to run again)."""
    settings = load_settings()
    with _open_db(settings) as conn:
        applied = db.migrate(conn, settings.root / "sql")
    typer.echo("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))


@app.command()
def run(
    brief: str = typer.Argument(..., help='e.g. "IT support companies in Manchester, UK"'),
    query: list[str] = typer.Option(
        [], "--query", "-q", help="Search query (repeat for more). Default: the LLM writes them."
    ),
    limit: int = typer.Option(None, help="Companies to read (default: run.max_candidates)."),
    location: list[str] = typer.Option(
        [], "--location", "-l", help="Place names to look for on sites, e.g. Manchester."
    ),
) -> None:
    """Find, read, extract and score companies for a brief. Exits 1 unless the run is ok."""
    from .pipeline import run_pipeline  # imported here so `check` stays fast

    settings = load_settings()
    try:
        report = run_pipeline(
            settings,
            brief,
            query,
            limit or settings.config.run.max_candidates,
            location,
            echo=typer.echo,
        )
    except Exception as exc:  # noqa: BLE001 - e.g. database unreachable before the run starts
        raise _fail(settings, "run could not start or finish", exc) from None
    _print_report(report)
    raise typer.Exit(code=0 if report.status == "ok" else 1)


def _print_report(report) -> None:
    s = report.summary
    typer.echo(
        f"\nrun {report.run_id}: {report.status.upper()}  found {s.get('found', 0)} / "
        f"read {s.get('read', 0)} / skipped {s.get('skipped', 0)} / "
        f"extracted {s.get('extracted', 0)} / scored {s.get('scored', 0)} / "
        f"needs_review {s.get('needs_review', 0)} / pending_score {s.get('pending_score', 0)} / "
        f"sent {s.get('sent', 0)} ({s.get('crm_created', 0)} new, "
        f"{s.get('crm_updated', 0)} updated) / pending_sync {s.get('pending_sync', 0)}"
        f"  (LLM cost ${s.get('cost_usd') or 0:.4f})"
    )
    if report.skipped_by_reason:
        reasons = ", ".join(f"{k} {v}" for k, v in sorted(report.skipped_by_reason.items()))
        typer.echo(f"skipped because: {reasons}")
    if report.error:
        typer.echo(f"error: {report.error}")


@app.command()
def score(run_id: int) -> None:
    """Resume scoring a run's pending_score companies. Exits 1 unless the run ends ok."""
    from .pipeline import StageFailure, resume_scoring

    settings = load_settings()
    try:
        report = resume_scoring(settings, run_id, echo=typer.echo)
    except StageFailure as exc:
        raise _fail(settings, "score", exc) from None
    except Exception as exc:  # noqa: BLE001
        raise _fail(settings, "score could not run", exc) from None
    _print_report(report)
    raise typer.Exit(code=0 if report.status == "ok" else 1)


@app.command("eval")
def eval_(
    model: str = typer.Option("both", help="default, quality or both (ids from config.toml)."),
    labels: bool = typer.Option(False, "--labels", help="Only print the labels. Spends nothing."),
) -> None:
    """Score the 20 made-up eval firms and compare with their labels. Spends credit."""
    from .evaluate import evaluate, load_eval_set
    from .pipeline import StageFailure

    settings = load_settings()
    evalset = load_eval_set(settings.root)
    if labels:
        for f in evalset.firm:
            typer.echo(f"{f.brief:<4} {f.label:<8} {f.name:<32} {f.why}")
        return
    ids = {"default": settings.config.models.default, "quality": settings.config.models.quality}
    if model != "both" and model not in ids:
        raise typer.BadParameter("use default, quality or both", param_hint="--model")
    complete = True
    for name in ids if model == "both" else [model]:
        typer.echo(f"\n{name}: {ids[name]}")
        try:
            report = evaluate(settings, ids[name], evalset, echo=typer.echo)
        except StageFailure as exc:
            raise _fail(settings, "eval", exc) from None
        except Exception as exc:  # noqa: BLE001
            raise _fail(settings, "eval could not run", exc) from None
        m = report.metrics()
        typer.echo(
            f"  valid {m['valid']}/{m['judged']} (first try {m['valid_first_try']}) | "
            f"right band {m['band_correct']}/{m['judged']} | "
            f"serious misses {m['serious_misses']} | cost ${m['cost_usd']:.4f}"
        )
        if m["judged"]:
            typer.echo(
                f"  ${m['cost_per_1000']:.2f} per 1,000 firms | "
                f"median {m['median_latency_s']:.1f} s per firm | {report.report_file}"
            )
        if report.stopped:
            complete = False
            typer.echo(
                f"  INCOMPLETE, {m['judged']} of {m['total']} judged: "
                + scrub(report.stopped, settings)
            )
    raise typer.Exit(code=0 if complete else 1)


@app.command()
def runs(n: int = typer.Option(10, help="How many recent runs.")) -> None:
    """Recent runs with their counts."""
    with _open_db(load_settings()) as conn:
        rows = conn.execute(
            "SELECT r.id, r.status, r.started_at, r.brief, s.found, s.read, s.skipped,"
            " s.extracted, s.scored, s.sent, s.pending_sync, s.cost_usd"
            " FROM runs r JOIN run_summary s ON s.run_id = r.id"
            " ORDER BY r.id DESC LIMIT %s",
            (n,),
        ).fetchall()
    for r in rows:
        typer.echo(
            f"{r['id']:>4}  {r['status']:<8} {r['started_at']:%Y-%m-%d %H:%M}  "
            f"found {r['found']:>3} read {r['read']:>3} skipped {r['skipped']:>3} "
            f"extracted {r['extracted']:>3} scored {r['scored']:>3} sent {r['sent']:>3} "
            f"pending_sync {r['pending_sync']:>3} ${r['cost_usd']:.4f}  "
            f"{r['brief'][:50]}"
        )


@app.command()
def show(run_id: int) -> None:
    """Every company in a run: state, skip reason, and the extracted profile."""
    with _open_db(load_settings()) as conn:
        rows = conn.execute(
            "SELECT c.domain, c.state, c.skip_reason, c.skip_detail, c.note, p.profile,"
            " c.crm_state, c.crm_action, c.crm_note,"
            " s.fit_score, s.reason, s.confidence"
            " FROM candidates c LEFT JOIN profiles p USING (run_id, domain)"
            " LEFT JOIN scores s USING (run_id, domain)"
            " WHERE c.run_id = %s ORDER BY c.state, s.fit_score DESC NULLS LAST, c.domain",
            (run_id,),
        ).fetchall()
        errors = conn.execute(
            "SELECT stage, domain, message FROM run_errors WHERE run_id = %s ORDER BY id",
            (run_id,),
        ).fetchall()
    for r in rows:
        line = f"{r['state']:<13} {r['domain']}"
        if r["fit_score"] is not None:
            line += f"  fit {r['fit_score']} ({r['confidence']})"
        if r["skip_reason"]:
            line += f"  [{r['skip_reason']}] {r['skip_detail'] or ''}"[:160]
        typer.echo(line)
        if r["reason"]:
            for reason_line in r["reason"].splitlines():
                typer.echo(f"              > {reason_line}")
        if r["note"]:
            typer.echo(f"              note: {r['note'][:200]}")
        if r["crm_state"]:
            crm = r["crm_state"] + (f" ({r['crm_action']})" if r["crm_action"] else "")
            if r["crm_note"]:
                crm += f": {r['crm_note'][:160]}"
            typer.echo(f"              crm: {crm}")
        if p := r["profile"]:
            loc = p.get("location") or {}
            place = ", ".join(filter(None, [loc.get("city"), loc.get("country")])) or "?"
            typer.echo(
                f"              {p['name']} | {place} | {', '.join(p['services']) or '-'} | "
                f"size: {p.get('size_hint') or '?'} | contact: {p.get('contact_url') or '-'}"
            )
    if errors:
        typer.echo(f"\n{len(errors)} run error(s)/warning(s):")
        for e in errors:
            typer.echo(f"  {e['stage']:<8} {e['domain'] or '':<28} {e['message'][:140]}")


@app.command("sync")
def sync_cmd() -> None:
    """Send every pending_sync company to Twenty. Exits 1 if any are still waiting."""
    from .sync import send_pending

    settings = load_settings()
    with _open_db(settings) as conn:
        try:
            report = send_pending(settings, conn, echo=typer.echo)
        except Exception as exc:  # noqa: BLE001
            raise _fail(settings, "sync", exc) from None
    raise typer.Exit(code=1 if report.pending or report.stop else 0)


twenty_app = typer.Typer(help="Twenty CRM commands.", no_args_is_help=True)
app.add_typer(twenty_app, name="twenty")


@twenty_app.command("setup")
def twenty_setup() -> None:
    """Create the custom Company fields the agent writes. Safe to run again; it never
    changes or deletes an existing field."""
    from .twenty import FIELDS, Twenty, TwentyError

    settings = load_settings()
    try:
        twenty = Twenty(settings)
        try:
            created = twenty.setup_fields()
        finally:
            twenty.close()
    except TwentyError as exc:
        raise _fail(settings, "twenty setup", exc) from None
    names = ", ".join(f.name for f in FIELDS)
    typer.echo(
        f"created: {', '.join(created)}" if created else f"all fields already there: {names}"
    )


@app.callback()
def _main() -> None:
    """Lead-research agent."""


@app.command()
def version() -> None:
    """Print the agent's version."""
    typer.echo(__version__)


@app.command()
def check(
    privacy: bool = typer.Option(True, help="Also verify Twenty's telemetry is off."),
) -> None:
    """Check every service the agent needs. Exits 1 if anything fails."""
    settings = load_settings()
    results: list[CheckResult] = run_check("lead-db", settings, check_lead_db)
    with httpx.Client(
        timeout=settings.config.agent.http_timeout_s,
        headers={"User-Agent": settings.config.agent.user_agent},
    ) as client:
        results += run_check("searxng", settings, check_searxng, client)
        results += run_check("twenty", settings, check_twenty, client)
        results += run_check("openrouter", settings, check_openrouter, client)
        if privacy:
            results += run_check("twenty privacy", settings, check_twenty_privacy, client)
        else:
            results.append(CheckResult("twenty privacy", "warn", "NOT verified (--no-privacy)"))

    width = max(len(r.name) for r in results)
    for r in results:
        typer.echo(f"{_MARK[r.status]}  {r.name:<{width}}  {r.detail}")
    failed = sum(r.status == "fail" for r in results)
    warned = sum(r.status == "warn" for r in results)
    typer.echo(f"\n{len(results) - failed - warned} ok, {warned} warning(s), {failed} failure(s)")
    raise typer.Exit(code=1 if failed else 0)


if __name__ == "__main__":
    app()
