"""The run: brief -> SEARCH -> pick candidates -> READ -> EXTRACT (-> SCORE -> SEND later).

Each stage writes to Postgres as it finishes, so a crash leaves an honest partial
record. The run always ends with the "no silent drops" sweep: any candidate not in a
final state is recorded as skipped / pipeline_error with the reason, and the run is
marked `partial` (or `failed`, if a stage crashed). Error text is scrubbed of secrets
before it is stored or shown.
"""

from __future__ import annotations

import sys
import traceback
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from . import db
from .checks import scrub
from .crawl import crawl_sites
from .domains import home_url, registrable_domain
from .extract import ExtractError, build_profile
from .search import interleave, search_all
from .settings import Settings

# States a candidate may end a run in. "found" or "read" left over means something
# was dropped on the floor.
# TODO(task 3): drop "extracted" once scoring exists. Until then extraction is the last
# stage, so it is final; afterwards it must not be, or unscored runs would pass.
FINAL_STATES = {"skipped", "extracted", "pending_score", "scored", "needs_review"}


class StageFailure(Exception):
    """A stage failed for the whole run (e.g. search returned nothing at all)."""


@dataclass
class RunReport:
    run_id: int
    status: str
    summary: dict
    skipped_by_reason: dict = field(default_factory=dict)
    error: str | None = None
    crawl_log: str | None = None


def run_pipeline(
    settings: Settings,
    brief: str,
    queries: list[str],
    limit: int,
    location_hints: list[str] | None = None,
    echo: Callable[[str], None] = print,
) -> RunReport:
    conn = db.connect(settings)  # a failure here has nothing to record yet; the CLI scrubs it
    run_id = db.create_run(conn, brief, queries, settings.config.model_dump(mode="json"))
    echo(f"run {run_id}: {brief!r}")
    status, error, crawl_log = "ok", None, None
    try:
        picked = _search_and_pick(settings, conn, run_id, queries, limit, echo)
        crawl_log = _read(settings, conn, run_id, picked, echo)
        _extract(settings, conn, run_id, location_hints or [], echo)
    except StageFailure as exc:
        status, error = "failed", scrub(str(exc), settings)
    except Exception as exc:  # noqa: BLE001 - record, never lose, an unexpected crash
        status, error = "failed", scrub(f"{type(exc).__name__}: {exc}", settings)[:500]
        _try(
            lambda: db.log_error(conn, run_id, "pipeline", scrub(traceback.format_exc(), settings))
        )

    # The ledger may be on a dead connection after a crash: finish on a fresh one if so.
    if conn.closed or conn.broken:
        conn = db.connect(settings)
    leftovers = [c for c in db.candidates(conn, run_id) if c["state"] not in FINAL_STATES]
    if leftovers:
        why = error or "not finished by any stage (pipeline bug)"
        for c in leftovers:
            db.set_state(
                conn, run_id, c["domain"], "skipped", "pipeline_error", f"was {c['state']}: {why}"
            )
        if status == "ok":
            status, error = "partial", f"{len(leftovers)} candidate(s) not in a final state"
        db.log_error(
            conn,
            run_id,
            "invariant",
            f"{len(leftovers)} unfinished candidate(s) recorded as pipeline_error: "
            + ", ".join(c["domain"] for c in leftovers),
        )

    summary = db.summary(conn, run_id)
    by_reason = dict(Counter(c["skip_reason"] for c in db.candidates(conn, run_id, "skipped")))
    clean = {k: v for k, v in summary.items() if k not in ("run_id", "status")}
    db.finish_run(conn, run_id, status, {**clean, "skipped_by_reason": by_reason}, error)
    conn.close()
    return RunReport(run_id, status, clean, by_reason, error, crawl_log)


def _try(fn: Callable[[], object]) -> None:
    """Best-effort logging inside an error handler: never let it mask the real error."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        print(f"(could not record error: {type(exc).__name__})", file=sys.stderr)


# ---------------------------------------------------------------- stages


def _search_and_pick(settings, conn, run_id, queries, limit, echo) -> list[dict]:
    with httpx.Client(
        timeout=settings.config.agent.http_timeout_s,
        headers={"User-Agent": settings.config.agent.user_agent},
    ) as client:
        outcome = search_all(settings, client, queries)
    db.add_search_results(
        conn,
        run_id,
        [
            {
                "query": h.query,
                "page": h.page,
                "rank": h.rank,
                "url": h.url,
                "domain": registrable_domain(h.url),
                "title": h.title,
                "snippet": h.snippet,
                "engines": h.engines,
            }
            for h in outcome.hits
        ],
    )
    for message in outcome.errors:
        db.log_error(conn, run_id, "search", message)
    echo(
        f"  search: {len(outcome.hits)} hits from {len(queries)} queries"
        + (f", {len(outcome.errors)} warnings (see run_errors)" if outcome.errors else "")
    )
    if not outcome.hits:
        raise StageFailure("search returned no results at all; see run_errors")

    blocklist = settings.config.blocklist
    picked: list[dict] = []
    seen: set[str] = set()
    for hit in interleave(outcome.hits):
        domain = registrable_domain(hit.url)
        if not domain or domain in seen:
            continue
        seen.add(domain)
        home = home_url(hit.url)
        if category := blocklist.category(domain):
            db.add_candidate(
                conn, run_id, domain, home, hit.url, "skipped", "blocklisted", category
            )
        elif len(picked) >= limit:
            db.add_candidate(
                conn,
                run_id,
                domain,
                home,
                hit.url,
                "skipped",
                "over_limit",
                f"limit of {limit} reached",
            )
        else:
            db.add_candidate(conn, run_id, domain, home, hit.url)
            picked.append({"domain": domain, "home_url": home})
    echo(f"  picked: {len(picked)} companies to read ({len(seen)} unique domains found)")
    return picked


def _read(settings, conn, run_id, picked, echo) -> str | None:
    result = crawl_sites(settings, picked, label=f"run{run_id}")
    for page in result.pages:
        db.add_page(conn, run_id, page)
    read = 0
    for domain, outcome in result.outcomes.items():
        if outcome["state"] == "read":
            db.set_state(conn, run_id, domain, "read")
            read += 1
            if outcome.get("detail"):
                db.log_error(conn, run_id, "crawl", outcome["detail"], domain)
        else:
            db.set_state(conn, run_id, domain, "skipped", outcome["reason"], outcome["detail"])
        for message in outcome.get("page_errors", []):
            db.log_error(conn, run_id, "crawl", message, domain)
    echo(
        f"  read: {read} sites, {len(result.pages)} pages"
        f" ({len(picked) - read} skipped; log: {result.log_file})"
    )
    return str(result.log_file) if result.log_file else None


def _extract(settings, conn, run_id, location_hints, echo) -> None:
    ok = 0
    for cand in db.candidates(conn, run_id, "read"):
        domain = cand["domain"]
        pages = db.pages_for(conn, run_id, domain)
        try:
            profile = build_profile(
                settings, domain, db.home_url_of(conn, domain), pages, location_hints
            )
        except ExtractError as exc:
            db.set_state(conn, run_id, domain, "skipped", exc.reason, exc.detail)
            continue
        db.save_profile(conn, run_id, domain, profile.model_dump(mode="json"))
        db.set_state(conn, run_id, domain, "extracted")
        ok += 1
    echo(f"  extract: {ok} valid profiles")
