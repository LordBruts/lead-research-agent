"""Command-line entry point: `lead-agent <command>`.

check      are all services ready (and private)?
db init    create or upgrade the agent's database tables
run        brief -> plan queries -> search -> read -> extract -> score -> send to Twenty;
           with --terms-file (and --places-file), every term in every place, a batch of
           searches a run, carrying on where the last run stopped
qualify    a spreadsheet of websites -> read -> score -> send; writes "<list> Scored.xlsx"
score N    resume scoring for run N's pending_score companies (then send them)
sync       send every pending_sync company to Twenty (after an outage)
twenty setup   create the custom Company fields the agent writes (once)
eval       compare models on the labelled eval set (made-up firms)
runs       recent runs with their counts
show N     every company in run N, with its state and profile
export N   run N as Excel + CSV (leads best first, skipped sites, summary); a list
           run as its Scored file again
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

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
    limit: int = typer.Option(
        None,
        min=1,
        help="Companies to read (default: run.max_candidates; with --terms-file, all found).",
    ),
    location: list[str] = typer.Option(
        [], "--location", "-l", help="Place names to look for on sites, e.g. Manchester."
    ),
    terms_file: Path = typer.Option(
        None, "--terms-file", help="Grid: search terms, one per line (# for comments)."
    ),
    places_file: Path = typer.Option(
        None, "--places-file", help="Grid: places, one per line; each term is searched in each."
    ),
    language: str = typer.Option(
        None, "--language", help="Search language, e.g. it or pl (default: search.language)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Grid: show the next run's searches and estimates. Spends nothing."
    ),
) -> None:
    """Find, read, score and send companies to Twenty for a brief. Exits 1 unless ok.

    With --terms-file, a grid: every term (in every place of --places-file) is searched,
    search.max_searches_per_run searches a run, and the same command again carries on."""
    from .pipeline import run_pipeline  # imported here so `check` stays fast

    settings = load_settings()
    if terms_file is not None:
        if query:
            typer.echo("use --query or --terms-file, not both", err=True)
            raise typer.Exit(code=2)
        _run_grid(settings, brief, terms_file, places_file, language, limit, location, dry_run)
        return
    if places_file is not None or dry_run:
        typer.echo("--places-file and --dry-run go with --terms-file", err=True)
        raise typer.Exit(code=2)
    try:
        report = run_pipeline(
            settings,
            brief,
            query,
            limit or settings.config.run.max_candidates,
            location,
            echo=typer.echo,
            language=language,
        )
    except Exception as exc:  # noqa: BLE001 - e.g. database unreachable before the run starts
        raise _fail(settings, "run could not start or finish", exc) from None
    _print_report(report)
    raise typer.Exit(code=0 if report.status == "ok" else 1)


def _run_grid(settings, brief, terms_file, places_file, language, limit, location, dry_run):
    from .grid import GridError, read_grid
    from .pipeline import StageFailure, plan_grid, run_grid

    try:
        grid = read_grid(terms_file, places_file, language or settings.config.search.language)
    except GridError as exc:
        raise _fail(settings, "grid", exc) from None
    if dry_run:
        try:
            plan = plan_grid(settings, brief, grid)
        except Exception as exc:  # noqa: BLE001 - e.g. database unreachable
            raise _fail(settings, "dry run", exc) from None
        _print_grid_plan(settings, grid, plan, limit)
        return
    try:
        report = run_grid(settings, brief, grid, limit, location, echo=typer.echo)
    except StageFailure as exc:
        raise _fail(settings, "grid", exc) from None
    except Exception as exc:  # noqa: BLE001
        raise _fail(settings, "grid run could not start or finish", exc) from None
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


@app.command()
def export(
    run_id: int,
    out: Path = typer.Option(
        None,
        "--out",
        help="Where to write the .xlsx (default: .tmp/exports/run-N.xlsx, or for a list run"
        " .tmp/exports/<list> Scored.xlsx).",
    ),
) -> None:
    """Write a run to Excel: a search run as leads, skipped sites and a summary (plus a
    CSV of the leads); a list run as the user's list with the results added."""
    from .export import ExportError, default_out, export_run

    settings = load_settings()
    with _open_db(settings) as conn:
        try:
            target = _xlsx(out) or default_out(conn, settings.root, run_id)
            result = export_run(conn, run_id, target)
        except ExportError as exc:
            raise _fail(settings, "export", exc) from None
    _echo_export(result)


def _xlsx(path: Path | None) -> Path | None:
    if path is not None and path.suffix.lower() != ".xlsx":
        return path.with_suffix(".xlsx")
    return path


def _echo_export(result) -> None:
    if result.rows is not None:
        typer.echo(
            f"wrote {result.xlsx}\n  {result.rows} rows: {result.leads} with a fit score,"
            f" {result.skipped} without (the Status column says why)"
        )
    else:
        typer.echo(
            f"wrote {result.xlsx} ({result.leads} leads, {result.skipped} skipped)"
            f"\n  and {result.csv.name} (the Leads sheet)"
        )


@app.command()
def qualify(
    brief: str = typer.Argument(..., help='The kind of company wanted, e.g. "Commercial printers"'),
    list_file: Path = typer.Option(..., "--list", help="The .xlsx, .xlsm or .csv lead list."),
    website_column: str = typer.Option(
        "Website", "--website-column", help="The column with each company's website."
    ),
    sheet: str = typer.Option(None, "--sheet", help="The Excel sheet (default: the first)."),
    limit: int = typer.Option(
        None, "--limit", min=1, help="Read only the first N different websites."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Count the sites and estimate cost and time. Reads nothing."
    ),
    out: Path = typer.Option(
        None, "--out", help="Where to write the Scored file (default: .tmp/exports/)."
    ),
) -> None:
    """Read and score every website in a lead list against a brief, send good fits to
    Twenty, and write "<list> Scored.xlsx": the list with Fit score, Fit band, Reason,
    Services, Staff and Status added. Only the Website column is read; the file is never
    changed. Running the same command again continues where it stopped. Exits 1 unless ok."""
    from .export import ExportError, export_run, scored_path
    from .lists import ListError, read_list
    from .pipeline import StageFailure, plan_list, qualify_list

    settings = load_settings()
    try:
        listing = read_list(list_file, sheet, website_column)
    except ListError as exc:
        raise _fail(settings, "list", exc) from None
    if dry_run:
        try:
            plan = plan_list(settings, brief, listing, limit)
        except Exception as exc:  # noqa: BLE001 - e.g. database unreachable
            raise _fail(settings, "dry run", exc) from None
        _print_plan(settings, listing, plan)
        return
    try:
        report = qualify_list(settings, brief, listing, limit, echo=typer.echo)
    except StageFailure as exc:
        raise _fail(settings, "qualify", exc) from None
    except Exception as exc:  # noqa: BLE001
        raise _fail(settings, "qualify could not start or finish", exc) from None
    _print_report(report)
    with _open_db(settings) as conn:
        try:
            result = export_run(
                conn, report.run_id, _xlsx(out) or scored_path(settings.root, listing.name)
            )
        except ExportError as exc:
            raise _fail(settings, "export", exc) from None
    _echo_export(result)
    raise typer.Exit(code=0 if report.status == "ok" else 1)


def _print_plan(settings: Settings, listing, plan) -> None:
    c, skip, n = plan.counts, plan.skipped, plan.to_read
    typer.echo("dry run: nothing read, nothing spent\n")
    where = f'sheet "{listing.sheet}", ' if listing.sheet else ""
    typer.echo(f'list: {listing.path}\n  {where}column "{listing.column}"')
    typer.echo(
        f"  {c['rows']:,} rows: {c['with_website']:,} with a website, {c['no_website']:,} blank,"
        f" {c['email_not_website']:,} emails, {c['not_a_web_address']:,} not web addresses"
    )
    typer.echo(
        f"  {c['different_websites']:,} different websites (rows sharing one get the same result)"
    )
    typer.echo(
        f"  skipped: {skip['blocklisted']:,} directory or social sites,"
        f" {skip['already_known']:,} already judged for this brief (results reused),"
        f" {skip['over_limit']:,} over --limit"
    )
    if plan.continues_run:
        typer.echo(f"\nthis continues run {plan.continues_run}: {n:,} site(s) left to do")
    else:
        typer.echo(f"\nto read and score: {n:,} sites")
    if not n:
        return
    seconds = n * (plan.read_s + (plan.score_s or 0))
    if plan.usd_per_company is None:
        typer.echo("\nno scoring cost recorded yet, so no cost estimate")
        typer.echo(f"  time  reading alone about {_duration(n * plan.read_s)}")
        return
    each = plan.usd_per_company
    typer.echo(f"\nestimate, from the {plan.companies_scored:,} companies scored so far:")
    typer.echo(f"  cost  about ${n * each:,.2f} (${each:.5f} a company)")
    typer.echo(
        f"  time  about {_duration(seconds)} (reading ~{plan.read_s:.1f} s"
        f" and scoring ~{plan.score_s or 0:.1f} s a site)"
    )
    _print_limits(settings, plan, n, "this list needs more", goes=True)


def _print_limits(settings: Settings, plan, n: int, needs_more: str, goes: bool) -> None:
    """The spending limits against `n` companies at the plan's cost a company."""
    cfg, each = settings.config.scoring, plan.usd_per_company
    per_run = max(1, int(cfg.max_spend_usd_per_run / each))
    room = max(0.0, cfg.total_spend_alert_usd - plan.spent_usd)
    typer.echo("\nyour spending limits (config.toml, [scoring]):")
    times = math.ceil(n / per_run)
    runs_needed = f": about {times} goes of the same command" if goes and times > 1 else ""
    typer.echo(
        f"  ${cfg.max_spend_usd_per_run:.2f} a run, about {per_run:,} companies{runs_needed}"
    )
    typer.echo(
        f"  ${cfg.total_spend_alert_usd:.2f} in total, ${plan.spent_usd:.4f} recorded so far:"
        f" room for about {int(room / each):,} more companies"
    )
    if n * each > room:
        typer.echo(
            f"  {needs_more}: scoring stops at that limit, and only you raise total_spend_alert_usd"
        )
    elif not goes and n > per_run:
        typer.echo(
            "  a run this size may reach the per-run limit: reading stops there, and the next"
            " run makes those searches again (or lower search.max_searches_per_run)"
        )


def _print_grid_plan(settings: Settings, grid, plan, limit: int | None) -> None:
    typer.echo("dry run: nothing searched, read or spent\n")
    places = f" x {len(grid.places):,} places ({grid.places_file.name})" if grid.places else ""
    typer.echo(
        f"grid: {len(grid.terms):,} terms ({grid.terms_file.name}){places}"
        f" = {plan.searches:,} searches, language {grid.language}"
    )
    if plan.remembered_days:
        typer.echo(f"  done for this brief in the last {plan.remembered_days} days: {plan.done:,}")
        if plan.given_up:
            typer.echo(
                f"  of those, {plan.given_up:,} given up: they got nothing back"
                f" {db.GRID_TRIES} times while other searches worked"
            )
    else:
        typer.echo(
            "  run.known_for_days is 0: searches aren't remembered, so runs start at the top"
        )
    if not plan.batch:
        typer.echo("\nnothing left to search: every search in this grid is done")
        return
    first, last = plan.batch[0], plan.batch[-1]
    typer.echo(
        f"\nnext run: {len(plan.batch):,} searches, {first!r}"
        + (f" ... {last!r}" if len(plan.batch) > 1 else "")
    )
    delay = settings.config.search.delay_between_requests_s
    typer.echo(
        f"  up to {plan.requests:,} requests to SearXNG, {delay:g} s apart:"
        f" at least {_duration(plan.requests * delay)} of searching"
    )
    if plan.left_after:
        typer.echo(
            f"  then {plan.left_after:,} left: about"
            f" {math.ceil(plan.left_after / len(plan.batch)):,} more runs of the same command"
        )
    if plan.sites_per_search is None:
        typer.echo("\nno search history yet: the number of companies is unknown until it runs")
        return
    sites = round(len(plan.batch) * plan.sites_per_search)
    if limit:
        sites = min(sites, limit)
    typer.echo(
        f"\nestimate: up to about {sites:,} different websites"
        f" ({plan.sites_per_search:.1f} a search in {plan.yield_from});"
        " fewer as the grid repeats itself, and sites judged before are skipped"
    )
    if plan.usd_per_company is None:
        typer.echo(
            f"  reading them: about {_duration(sites * plan.read_s)}; no scoring cost recorded yet"
        )
        return
    seconds = sites * (plan.read_s + (plan.score_s or 0))
    typer.echo(
        f"  cost  about ${sites * plan.usd_per_company:,.2f}"
        f" (${plan.usd_per_company:.5f} a company, from {plan.companies_scored:,} scored)"
    )
    typer.echo(f"  time  about {_duration(seconds)} after searching")
    _print_limits(settings, plan, sites, "a run this size needs more", goes=False)


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{max(1, minutes)} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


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
