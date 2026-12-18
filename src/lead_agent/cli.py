"""Command-line entry point: `lead-agent <command>`.

Task 1 ships `check`. Later tasks add `db init`, `run`, `sync`, `runs` and `eval`.
"""

from __future__ import annotations

import httpx
import typer

from . import __version__
from .checks import (
    CheckResult,
    check_lead_db,
    check_openrouter,
    check_searxng,
    check_twenty,
    check_twenty_privacy,
    run_check,
)
from .settings import load_settings

app = typer.Typer(
    help="Lead-research agent: brief -> search -> read -> score -> Twenty CRM.",
    no_args_is_help=True,
    add_completion=False,
    # Tracebacks must never print local variables: they can hold keys and passwords.
    pretty_exceptions_show_locals=False,
)

_MARK = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}


@app.callback()
def _main() -> None:
    """Keeps Typer in multi-command mode even while there is only one command."""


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
