"""Command-line entry point: `lead-agent <command>`.

check      are all services ready (and private)?
db init    create or upgrade the agent's database tables
run        brief -> search -> read -> extract (scoring and CRM arrive in tasks 3-4)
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
        ..., "--query", "-q", help="Search query (repeat for more). AI query writing: task 3."
    ),
    limit: int = typer.Option(None, help="Companies to read (default: run.max_candidates)."),
    location: list[str] = typer.Option(
        [], "--location", "-l", help="Place names to look for on sites, e.g. Manchester."
    ),
) -> None:
    """Search, read and extract companies for a brief. Exits 1 unless the run is ok."""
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
    s = report.summary
    typer.echo(
        f"\nrun {report.run_id}: {report.status.upper()}  found {s.get('found', 0)} / "
        f"read {s.get('read', 0)} / skipped {s.get('skipped', 0)} / "
        f"extracted {s.get('extracted', 0)} / scored {s.get('scored', 0)} / "
        f"needs_review {s.get('needs_review', 0)}"
    )
    if report.skipped_by_reason:
        reasons = ", ".join(f"{k} {v}" for k, v in sorted(report.skipped_by_reason.items()))
        typer.echo(f"skipped because: {reasons}")
    if report.error:
        typer.echo(f"error: {report.error}")
    raise typer.Exit(code=0 if report.status == "ok" else 1)


@app.command()
def runs(n: int = typer.Option(10, help="How many recent runs.")) -> None:
    """Recent runs with their counts."""
    with _open_db(load_settings()) as conn:
        rows = conn.execute(
            "SELECT r.id, r.status, r.started_at, r.brief, s.found, s.read, s.skipped,"
            " s.extracted FROM runs r JOIN run_summary s ON s.run_id = r.id"
            " ORDER BY r.id DESC LIMIT %s",
            (n,),
        ).fetchall()
    for r in rows:
        typer.echo(
            f"{r['id']:>4}  {r['status']:<8} {r['started_at']:%Y-%m-%d %H:%M}  "
            f"found {r['found']:>3} read {r['read']:>3} skipped {r['skipped']:>3} "
            f"extracted {r['extracted']:>3}  {r['brief'][:50]}"
        )


@app.command()
def show(run_id: int) -> None:
    """Every company in a run: state, skip reason, and the extracted profile."""
    with _open_db(load_settings()) as conn:
        rows = conn.execute(
            "SELECT c.domain, c.state, c.skip_reason, c.skip_detail, p.profile"
            " FROM candidates c LEFT JOIN profiles p USING (run_id, domain)"
            " WHERE c.run_id = %s ORDER BY c.state, c.domain",
            (run_id,),
        ).fetchall()
        errors = conn.execute(
            "SELECT stage, domain, message FROM run_errors WHERE run_id = %s ORDER BY id",
            (run_id,),
        ).fetchall()
    for r in rows:
        line = f"{r['state']:<10} {r['domain']}"
        if r["skip_reason"]:
            line += f"  [{r['skip_reason']}] {r['skip_detail'] or ''}"[:160]
        typer.echo(line)
        if p := r["profile"]:
            loc = p.get("location") or {}
            place = ", ".join(filter(None, [loc.get("city"), loc.get("country")])) or "?"
            typer.echo(
                f"           {p['name']} | {place} | {', '.join(p['services']) or '-'} | "
                f"size: {p.get('size_hint') or '?'} | contact: {p.get('contact_url') or '-'}"
            )
    if errors:
        typer.echo(f"\n{len(errors)} run error(s)/warning(s):")
        for e in errors:
            typer.echo(f"  {e['stage']:<8} {e['domain'] or '':<28} {e['message'][:140]}")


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
