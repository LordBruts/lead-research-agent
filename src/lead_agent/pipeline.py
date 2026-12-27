"""The run: brief -> (PLAN queries) -> SEARCH -> pick -> READ -> EXTRACT -> SCORE -> SEND.

Three ways in: search mode (run_pipeline), list mode (qualify_list: a spreadsheet's
websites, no search) and grid mode (run_grid: every search term in every place).

Each stage writes to Postgres as it finishes, so a crash leaves an honest partial
record. The run always ends with the "no silent drops" sweep: any candidate not in a
final state is recorded as skipped / pipeline_error with the reason, and the run is
marked `partial` (or `failed`, if a stage crashed). Error text is scrubbed of secrets
before it is stored or shown.
"""

from __future__ import annotations

import sys
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from . import db, sync
from .checks import scrub
from .crawl import crawl_sites
from .domains import home_url, registrable_domain
from .extract import ExtractError, build_profile
from .grid import Grid, query_key
from .lists import ListFile
from .llm import Budget, ContentFlagged, LLMError, OpenRouter, storable
from .score import (
    QUERY_SCHEMA,
    SCORE_SCHEMA,
    FitScore,
    QueryPlan,
    ask_validated,
    query_messages,
    score_messages,
)
from .search import SearchOutcome, interleave, search_all
from .settings import Settings

# States a candidate may end a run in. "found", "read" or "extracted" left over means
# something was dropped on the floor. pending_score is final for the run: it is an
# honest "not scored yet" (spend cap, out of credit...), resumable with `score RUN_ID`.
FINAL_STATES = {"skipped", "pending_score", "scored", "needs_review"}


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
    queries: list[str] = field(default_factory=list)


def _run_config(settings: Settings, language: str | None = None) -> dict:
    """The config a run records, with a --language override in place of search.language,
    so runs.config says what the run really searched in."""
    config = settings.config.model_dump(mode="json")
    if language:
        config["search"]["language"] = language
    return config


def run_pipeline(
    settings: Settings,
    brief: str,
    queries: list[str],
    limit: int,
    location_hints: list[str] | None = None,
    echo: Callable[[str], None] = print,
    language: str | None = None,
) -> RunReport:
    """Run a brief end to end. With no `queries`, the LLM writes them from the brief.
    `language` overrides search.language for this run's searches."""
    conn = db.connect(settings)  # a failure here has nothing to record yet; the CLI scrubs it
    run_id = db.create_run(conn, brief, queries, _run_config(settings, language))
    db.lock_run(conn, run_id)  # so `score N` can't touch a run that is still going
    echo(f"run {run_id}: {brief!r}")
    status, error, crawl_log = "ok", None, None
    try:
        scorer = Scorer.open(settings, conn, echo)  # spend guard first: may refuse to spend
        if not queries:
            queries, planned_hints = scorer.plan(conn, run_id, brief)
            db.set_queries(conn, run_id, queries)
            location_hints = location_hints or planned_hints
            echo(f"  plan: {len(queries)} queries: " + " | ".join(queries))
        picked = _search_and_pick(settings, conn, run_id, brief, queries, limit, echo, language)
        crawl_log = _read(settings, conn, run_id, picked, echo)
        _extract(settings, conn, run_id, location_hints or [], echo)
        stop = scorer.score_run(conn, run_id, brief)
        stop = _join(stop, _send(settings, conn, run_id, echo))
        if stop:
            status, error = "partial", scrub(stop, settings)
    except StageFailure as exc:
        status, error = "failed", scrub(str(exc), settings)
    except Exception as exc:  # noqa: BLE001 - record, never lose, an unexpected crash
        status, error = "failed", scrub(f"{type(exc).__name__}: {exc}", settings)[:500]
        _try(
            lambda: db.log_error(conn, run_id, "pipeline", scrub(traceback.format_exc(), settings))
        )
    return _finish(settings, conn, run_id, status, error, crawl_log, queries)


def resume_scoring(
    settings: Settings, run_id: int, echo: Callable[[str], None] = print
) -> RunReport:
    """Score a past run's pending_score companies (after a spend cap, outage...)."""
    conn = db.connect(settings)
    if not db.lock_run(conn, run_id):
        conn.close()
        raise StageFailure(f"run {run_id} is still in progress; wait for it to finish")
    run = db.run_row(conn, run_id)  # read under the lock, so it can't be out of date
    if run is None:
        conn.close()
        raise StageFailure(f"no run {run_id}")
    echo(f"run {run_id}: resuming scoring for {run['brief']!r}")
    status, error = run["status"], run["error"]
    if status == "running":  # we hold its lock, so the process that ran it is gone
        status, error = "failed", "the run was interrupted before it finished"
    try:
        if not _to_score(conn, run_id):
            echo("  score: nothing to score")  # so nothing is repaired: the status stands
        else:
            stop = Scorer.open(settings, conn, echo).score_run(conn, run_id, run["brief"])
            stop = _join(stop, _send(settings, conn, run_id, echo))
            # Scoring can only repair scoring. Companies lost to an earlier crash, or
            # never read because of it, keep the run from becoming ok.
            lost = [
                c
                for c in db.candidates(conn, run_id)
                if c["state"] in ("found", "read") or c["skip_reason"] == "pipeline_error"
            ]
            if stop:
                status, error = "partial", scrub(stop, settings)
            elif lost:
                status, error = "partial", error or f"{len(lost)} company(ies) lost to a crash"
            else:
                status, error = "ok", None
    except Exception as exc:  # noqa: BLE001 - record, never lose, an unexpected crash
        status, error = "failed", scrub(f"{type(exc).__name__}: {exc}", settings)[:500]
        _try(lambda: db.log_error(conn, run_id, "score", scrub(traceback.format_exc(), settings)))
    return _finish(settings, conn, run_id, status, error, None, run["queries"] or [])


def _finish(settings, conn, run_id, status, error, crawl_log, queries) -> RunReport:
    # The ledger may be on a dead connection after a crash: finish on a fresh one if so.
    if conn.closed or conn.broken:
        conn = db.connect(settings)
    # A company already extracted lost nothing: it waits for `score RUN_ID`.
    for c in db.candidates(conn, run_id, "extracted"):
        note = f"not scored: {error or 'the scoring stage did not reach it'}"
        db.set_state(conn, run_id, c["domain"], "pending_score", note=note)
        if status == "ok":
            status, error = "partial", "some companies were not scored"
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

    # Every scored company needs a CRM state, even if SEND never ran (a crash after
    # scoring): queue it now, so `lead-agent sync` sends it and the summary shows it.
    sync.queue_run(settings, conn, run_id)

    summary = db.summary(conn, run_id)
    by_reason = dict(Counter(c["skip_reason"] for c in db.candidates(conn, run_id, "skipped")))
    clean = {k: v for k, v in summary.items() if k not in ("run_id", "status")}
    db.finish_run(conn, run_id, status, {**clean, "skipped_by_reason": by_reason}, error)
    conn.close()
    return RunReport(run_id, status, clean, by_reason, error, crawl_log, list(queries))


def _join(*problems: str | None) -> str | None:
    return "; ".join(p for p in problems if p) or None


def _send(settings, conn, run_id: int, echo) -> str | None:
    """SEND: queue this run's scored companies, then send everything pending_sync
    (earlier runs' leftovers too). Returns why this run's companies didn't all go."""
    sync.queue_run(settings, conn, run_id)
    report = sync.send_pending(settings, conn, echo, log_run=run_id)
    waiting = [
        c for c in db.candidates(conn, run_id) if c["crm_state"] in ("pending_sync", "rejected")
    ]
    if not waiting:
        return None
    pending = sum(c["crm_state"] == "pending_sync" for c in waiting)
    rejected = len(waiting) - pending
    parts = [f"{pending} company(ies) left pending_sync"] if pending else []
    if rejected:
        parts.append(f"{rejected} rejected by Twenty (see `show {run_id}`)")
    return ", ".join(parts) + (f": {report.stop}" if report.stop and pending else "")


def _try(fn: Callable[[], object]) -> None:
    """Best-effort logging inside an error handler: never let it mask the real error."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        print(f"(could not record error: {type(exc).__name__})", file=sys.stderr)


# ---------------------------------------------------------------- stages


def _search_and_pick(
    settings, conn, run_id, brief, queries, limit, echo, language=None
) -> list[dict]:
    outcome = _search(settings, conn, run_id, queries, echo, language)
    if not outcome.hits:
        raise StageFailure("search returned no results at all; see run_errors")
    return _pick(settings, conn, run_id, brief, outcome.hits, limit, echo)


def _search(
    settings, conn, run_id, queries, echo, language=None, stop_after_failed=None
) -> SearchOutcome:
    """SEARCH: every query, its hits and problems recorded (search_results, run_errors)."""
    with httpx.Client(
        timeout=settings.config.agent.http_timeout_s,
        headers={"User-Agent": settings.config.agent.user_agent},
    ) as client:
        outcome = search_all(
            settings, client, queries, language=language, stop_after_failed=stop_after_failed
        )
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
        f"  search: {len(outcome.hits)} hits from {len(outcome.queries)} queries"
        + (f", {len(outcome.errors)} warnings (see run_errors)" if outcome.errors else "")
    )
    if outcome.silent_engines:
        echo(
            "  engines that did not answer: "
            + ", ".join(
                f"{engine} ({reason}) {n}x"
                for (engine, reason), n in outcome.silent_engines.most_common()
            )
        )
    if outcome.stopped:
        echo(f"  {outcome.stopped}")
        db.log_error(conn, run_id, "search", outcome.stopped)
    return outcome


def _pick(settings, conn, run_id, brief, hits, limit: int | None, echo) -> list[dict]:
    """Each company once, best-ranked hit first: to read, or skipped with the reason.
    `limit` None reads every new company found (grid mode)."""
    blocklist = settings.config.blocklist
    known = db.known_domains(conn, brief, run_id, settings.config.run.known_for_days)
    picked: list[dict] = []
    seen: set[str] = set()
    for hit in interleave(hits):
        domain = registrable_domain(hit.url)
        if not domain or domain in seen:
            continue
        seen.add(domain)
        home = home_url(hit.url)
        if category := blocklist.category(domain):
            db.add_candidate(
                conn, run_id, domain, home, hit.url, "skipped", "blocklisted", category
            )
        elif domain in known:  # judged already: no re-read, no re-spend, limit kept for new
            db.add_candidate(
                conn,
                run_id,
                domain,
                home,
                hit.url,
                "skipped",
                "already_known",
                f"judged for this brief in run {known[domain]}",
            )
        elif limit is not None and len(picked) >= limit:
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
    echo(
        f"  picked: {len(picked)} companies to read ({len(seen)} unique domains found"
        + (f", {sum(d in known for d in seen)} already known" if known else "")
        + ")"
    )
    return picked


# Goes a site gets when the reader stops (crashes, or runs out of time) on its batch.
# One bad site takes its whole batch down with it, so the others deserve another go.
READER_TRIES = 2


def _read(settings, conn, run_id, picked, echo, again: str | None = None) -> str | None:
    """READ `picked`. With `again` (list and grid runs, which a rerun carries on), a
    site lost because the reader stopped is left not_reached for the next run to read,
    up to READER_TRIES goes; search runs, and the last go, record it as crawl_error."""
    result = crawl_sites(settings, picked, label=f"run{run_id}")
    for page in result.pages:
        db.add_page(conn, run_id, page)
    read = later = 0
    for domain, outcome in result.outcomes.items():
        if outcome["state"] == "read":
            db.set_state(conn, run_id, domain, "read")
            read += 1
            if outcome.get("detail"):
                db.log_error(conn, run_id, "crawl", outcome["detail"], domain)
        elif again and outcome.get("stopped"):
            later += _reader_stopped(conn, run_id, domain, outcome["detail"], again)
        else:
            db.set_state(conn, run_id, domain, "skipped", outcome["reason"], outcome["detail"])
        for message in outcome.get("page_errors", []):
            db.log_error(conn, run_id, "crawl", message, domain)
    echo(
        f"  read: {read} sites, {len(result.pages)} pages"
        f" ({len(picked) - read} skipped; log: {result.log_file})"
    )
    if later:
        echo(f"  the reader stopped before finishing {later} site(s): the next run reads them")
    return str(result.log_file) if result.log_file else None


def _reader_stopped(conn, run_id: int, domain: str, why: str, again: str) -> int:
    """Record the reader stopping on `domain`'s batch. 1 if the site waits for another
    go (not_reached), 0 if it has had its READER_TRIES and is a crawl_error for good."""
    goes = db.reader_stops(conn, domain) + 1
    db.log_error(conn, run_id, "crawl", f"{db.READER_STOPPED}: {why}", domain)
    if goes < READER_TRIES:
        detail = f"{db.READ_AGAIN} ({why}); {again}"
        db.set_state(conn, run_id, domain, "skipped", "not_reached", detail)
        return 1
    detail = f"{why}; the reader stopped {goes} times with this site in its batch"
    db.set_state(conn, run_id, domain, "skipped", "crawl_error", detail)
    return 0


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


# ---------------------------------------------------------------- scoring


# This many companies in a row failing means the service is down, not the companies.
MAX_FAILURES_IN_A_ROW = 2


def _to_score(conn, run_id: int) -> list[dict]:
    return db.candidates(conn, run_id, "extracted") + db.candidates(conn, run_id, "pending_score")


class Scorer:
    """The LLM side of a run: query planning and fit scoring, under one budget.

    open() applies the user's spending rule before anything is spent: this run may
    spend at most min(max_spend_usd_per_run, total_spend_alert_usd - lifetime spend).
    If the key's lifetime spend can't be read, nothing is spent (no silent fallback).
    Lifetime spend is the larger of OpenRouter's figure for the key and our own records,
    so a new key doesn't reset it. One process spends at a time: the lock is held until
    the connection closes.
    """

    def __init__(self, settings: Settings, router: OpenRouter | None, refusal: str | None, echo):
        self.settings, self.router, self.refusal, self.echo = settings, router, refusal, echo
        self.model = settings.config.models.active
        # Why scoring stopped for the whole stage (spend cap, out of credit, outage), once
        # it has. List mode reads no more sites after this: they couldn't be scored.
        self.halted: str | None = None

    @classmethod
    def open(cls, settings: Settings, conn, echo) -> Scorer:
        cfg = settings.config.scoring
        if not settings.openrouter_api_key:
            return cls(settings, None, "OPENROUTER_API_KEY is not set in .env", echo)
        if not db.lock_spending(conn):
            return cls(settings, None, "another run or eval is spending; try again after it", echo)
        router = OpenRouter(settings, Budget(cap_usd=cfg.max_spend_usd_per_run))
        lifetime = router.lifetime_spend()
        if lifetime is None:
            return cls(settings, None, "could not read the key's total spend; not spending", echo)
        lifetime = max(lifetime, db.recorded_spend(conn))
        room = cfg.total_spend_alert_usd - lifetime
        if room <= 0:
            return cls(
                settings,
                None,
                f"total OpenRouter spend ${lifetime:.4f} has reached the "
                f"${cfg.total_spend_alert_usd:.2f} limit: ask the user before raising "
                "scoring.total_spend_alert_usd",
                echo,
            )
        router.budget.cap_usd = min(cfg.max_spend_usd_per_run, room)
        return cls(settings, router, None, echo)

    def _log(self, conn, run_id, domain, purpose):
        return lambda record, valid: db.add_llm_call(conn, run_id, domain, purpose, record, valid)

    def plan(self, conn, run_id: int, brief: str) -> tuple[list[str], list[str]]:
        """Brief -> search queries. Without them the run can't start, so failures fail it."""
        if self.router is None:
            raise StageFailure(f"can't plan queries: {self.refusal} (or pass -q)")
        try:
            judged = ask_validated(
                self.router,
                self.model,
                query_messages(brief),
                "search_plan",
                QUERY_SCHEMA,
                QueryPlan,
                self.settings.config.scoring.invalid_output_retries,
                on_attempt=self._log(conn, run_id, None, "queries"),
            )
        except LLMError as exc:
            raise StageFailure(f"can't plan queries: {exc.kind}: {exc} (or pass -q)") from exc
        if judged.value is None:
            raise StageFailure(
                "the model gave no valid query plan: "
                + " | ".join(judged.problems)
                + " (or pass -q)"
            )
        return judged.value.queries, judged.value.location_hints

    def score_run(self, conn, run_id: int, brief: str) -> str | None:
        """Score every extracted (or pending) company. Returns why it stopped early, if so."""
        todo = _to_score(conn, run_id)
        if not todo:
            self.echo("  score: nothing to score")
            return None
        stop = None if self.router else f"not scored: {self.refusal}"
        counts = Counter()
        failed: list[tuple[str, str]] = []  # companies that failed on their own, and why
        in_a_row = 0

        def pend(domain: str, note: str) -> None:
            db.set_state(conn, run_id, domain, "pending_score", note=note)

        for cand in todo:
            domain = cand["domain"]
            if stop:
                pend(domain, stop)
                continue
            try:
                outcome = self._score_one(conn, run_id, brief, domain)
            except Exception as exc:  # noqa: BLE001 - one company must not sink the rest
                if conn.closed or conn.broken:
                    raise  # nothing can be recorded; run_pipeline finishes on a new connection
                kind = exc.kind if isinstance(exc, LLMError) else type(exc).__name__
                why = scrub(f"{kind}: {exc}", self.settings)
                db.log_error(conn, run_id, "score", why, domain)
                in_a_row += 1
                failed.append((domain, why))
                if getattr(exc, "stage_wide", False):
                    stop = f"scoring stopped ({why})"
                elif in_a_row >= MAX_FAILURES_IN_A_ROW:
                    stop = f"scoring stopped after {in_a_row} failures in a row ({why})"
                continue
            in_a_row = 0
            counts[outcome] += 1
        # Written last, so a resume tries every other waiting company before these.
        for domain, why in failed:
            pend(domain, why)
        self.halted = stop

        pending = len(_to_score(conn, run_id))
        budget = self.router.budget if self.router else None
        self.echo(
            f"  score: {counts['scored']} scored, {counts['needs_review']} needs_review, "
            f"{pending} pending_score with {self.model} "
            f"(${budget.spent_usd if budget else 0:.4f})" + (f"\n  {stop}" if stop else "")
        )
        if budget and (over := budget.over_cap()):
            self.echo(f"  WARNING: {over}")
            db.log_error(conn, run_id, "score", over)
        if pending:
            why = stop or "; ".join(f"{d}: {w}" for d, w in failed)[:400]
            return f"{pending} company(ies) left pending_score: {why}"
        return None

    def _score_one(self, conn, run_id: int, brief: str, domain: str) -> str:
        """Judge one company and store the outcome. Returns its new state."""
        try:
            judged = ask_validated(
                self.router,
                self.model,
                score_messages(brief, db.profile_of(conn, run_id, domain)),
                "fit_score",
                SCORE_SCHEMA,
                FitScore,
                self.settings.config.scoring.invalid_output_retries,
                on_attempt=self._log(conn, run_id, domain, "score"),
            )
        except ContentFlagged as exc:  # asking again won't help: a person should look
            note = scrub(str(exc), self.settings)
        else:
            if judged.value is not None:
                score = judged.value.model_dump()
                db.save_score(conn, run_id, domain, self.model, score, judged.accepted_call_id)
                db.set_state(conn, run_id, domain, "scored")
                return "scored"
            note = scrub("invalid replies: " + " | ".join(judged.problems), self.settings)
            note = storable(note)
        db.set_state(conn, run_id, domain, "needs_review", note=note)
        db.log_error(conn, run_id, "score", note, domain)
        return "needs_review"


# ---------------------------------------------------------------- list mode (qualify)

# Sites read, then scored and sent, per round. The crawler saves pages only when its
# crawl ends, so without rounds a crash at hour three of a 10,000-site list would lose
# everything; with them it loses one round at most.
LIST_BATCH = 200


def qualify_list(
    settings: Settings,
    brief: str,
    listing: ListFile,
    limit: int | None = None,
    echo: Callable[[str], None] = print,
) -> RunReport:
    """Score a list of websites against a brief: READ -> EXTRACT -> SCORE -> SEND, in
    rounds of LIST_BATCH sites. Running the same command again continues an unfinished
    run of the same brief over the same list (file, sheet, column and limit)."""
    conn = db.connect(settings)
    source = listing.source(limit)
    earlier = db.latest_list_run(conn, brief, source["key"])
    if earlier and earlier["unfinished"]:
        run_id = earlier["id"]
        if not db.lock_run(conn, run_id):
            conn.close()
            raise StageFailure(f"run {run_id} is already working on this list; let it finish")
        db.requeue_unread(conn, run_id)
        db.reopen_run(conn, run_id)
        left = db.remaining(conn, run_id)
        echo(f"run {run_id}: continuing {listing.name} for {brief!r}: {left} site(s) to go")
    else:
        config = settings.config.model_dump(mode="json")
        run_id = db.create_run(conn, brief, [], config, mode="list", source=source)
        db.lock_run(conn, run_id)
        echo(f"run {run_id}: {listing.name} for {brief!r}")
        earlier = None

    status, error, halted = "ok", None, None
    try:
        if earlier is None:  # a new run: one transaction registers every site, or none
            _register_list(settings, conn, run_id, brief, listing, limit, echo)
        scorer = Scorer.open(settings, conn, echo)
        if scorer.router is None:
            # Sites read now couldn't be scored, so read none: the rerun reads them fresh.
            status, error = "partial", f"nothing read: {scorer.refusal}"
        else:
            error = _read_in_rounds(settings, conn, run_id, brief, scorer, echo, db.QUALIFY_AGAIN)
            halted = scorer.halted
            status = "partial" if error else "ok"
    except KeyboardInterrupt:
        status, error = "partial", "stopped with Ctrl-C"
    except StageFailure as exc:
        status, error = "failed", scrub(str(exc), settings)
    except Exception as exc:  # noqa: BLE001 - record, never lose, an unexpected crash
        status, error = "failed", scrub(f"{type(exc).__name__}: {exc}", settings)[:500]
        _try(
            lambda: db.log_error(conn, run_id, "pipeline", scrub(traceback.format_exc(), settings))
        )
    if not (conn.closed or conn.broken):
        why = halted or error or "the run stopped before reading it"
        _try(lambda: db.park_unread(conn, run_id, why))
    return _finish(settings, conn, run_id, status, error, None, [])


def _classify_list(settings: Settings, listing: ListFile, known: dict, limit: int | None):
    """One candidate row per different website: to read, or skipped with the reason.
    Like search mode, sites already judged for this brief are not read again (their
    results are reused) and don't count towards the limit."""
    blocklist = settings.config.blocklist
    rows, new = [], 0
    for site in listing.sites():
        row = {
            "domain": site.domain,
            "home_url": site.home_url,
            "source_url": f"list:{listing.name}#row{site.first_row}",
            "list_row": site.first_row,
            "state": "skipped",
            "skip_reason": None,
            "skip_detail": None,
        }
        if category := blocklist.category(site.domain):
            row.update(skip_reason="blocklisted", skip_detail=category)
        elif site.domain in known:
            detail = f"judged for this brief in run {known[site.domain]}"
            row.update(skip_reason="already_known", skip_detail=detail)
        elif limit and new >= limit:
            row.update(skip_reason="over_limit", skip_detail=f"--limit {limit} reached")
        else:
            row["state"] = "found"
            new += 1
        rows.append(row)
    return rows


def _register_list(settings, conn, run_id, brief, listing, limit, echo) -> None:
    known = db.known_domains(conn, brief, run_id, settings.config.run.known_for_days)
    rows = _classify_list(settings, listing, known, limit)
    db.add_list_candidates(conn, run_id, rows)
    c = listing.counts()
    why = Counter(r["skip_reason"] for r in rows if r["skip_reason"])
    echo(
        f"  list: {c['rows']} rows, {c['different_websites']} different websites"
        f" ({c['no_website']} blank, {c['email_not_website']} emails,"
        f" {c['not_a_web_address']} not web addresses)"
    )
    echo(
        f"  to read: {sum(r['state'] == 'found' for r in rows)}"
        f" ({why['blocklisted']} directory or social sites skipped,"
        f" {why['already_known']} already judged for this brief, {why['over_limit']} over --limit)"
    )


def _read_in_rounds(
    settings, conn, run_id, brief, scorer: Scorer, echo, again: str, hints=None
) -> str | None:
    """Read the run's unread sites LIST_BATCH at a time, judging and sending each round.
    Stops early once scoring has stopped for the stage. Returns why the run isn't ok.
    `again` tells the user how to carry on (the list or grid command run again)."""
    to_read = len(db.candidates(conn, run_id, "found"))
    done = 0
    problem = _judge_and_send(settings, conn, run_id, brief, scorer, echo, hints)  # leftovers
    while not scorer.halted:
        batch = db.next_to_read(conn, run_id, LIST_BATCH)
        if not batch:
            break
        echo(f"  round: sites {done + 1}-{done + len(batch)} of {to_read}")
        _read(settings, conn, run_id, batch, echo, again)
        done += len(batch)
        problem = _judge_and_send(settings, conn, run_id, brief, scorer, echo, hints)
    if later := db.read_again(conn, run_id):
        stopped = f"{later} site(s) not read: the reader stopped on their batch; {again}"
        problem = _join(stopped, problem)
    return problem


def _judge_and_send(settings, conn, run_id, brief, scorer: Scorer, echo, hints=None) -> str | None:
    """EXTRACT what has been read, SCORE what is waiting, SEND what scored well enough."""
    if db.candidates(conn, run_id, "read"):
        _extract(settings, conn, run_id, hints or [], echo)
    stop = scorer.score_run(conn, run_id, brief) if _to_score(conn, run_id) else None
    return _join(stop, _send(settings, conn, run_id, echo))


@dataclass
class ListPlan:
    """What `qualify --dry-run` reports. Nothing is read and nothing is spent."""

    counts: dict
    skipped: Counter  # blocklisted / already_known / over_limit -> sites
    to_read: int
    continues_run: int | None  # the unfinished run this command would carry on
    companies_scored: int  # scoring history the estimates rest on
    usd_per_company: float | None
    score_s: float | None  # mean seconds per scored company
    read_s: float  # rough seconds per site read
    spent_usd: float  # recorded so far, every run


def plan_list(settings: Settings, brief: str, listing: ListFile, limit: int | None) -> ListPlan:
    conn = db.connect(settings)
    try:
        earlier = db.latest_list_run(conn, brief, listing.source(limit)["key"])
        continues = earlier["id"] if earlier and earlier["unfinished"] else None
        known = db.known_domains(conn, brief, continues or 0, settings.config.run.known_for_days)
        rows = _classify_list(settings, listing, known, limit)
        to_read = db.remaining(conn, continues) if continues else None
        history = _history(settings, conn)
    finally:
        conn.close()
    return ListPlan(
        counts=listing.counts(),
        skipped=Counter(r["skip_reason"] for r in rows if r["skip_reason"]),
        to_read=to_read if to_read is not None else sum(r["state"] == "found" for r in rows),
        continues_run=continues,
        **history,
    )


def _history(settings: Settings, conn) -> dict:
    """What the dry runs' estimates rest on: scoring so far, and a reading rate."""
    c = settings.config.crawl
    # Each site: up to max_pages_per_site pages, download_delay_s apart, plus about a
    # second to fetch each; concurrent_sites at once. The 50-site printing test read at
    # about 1.1 s a site against this formula's 1.25 s.
    read_s = c.max_pages_per_site * (c.download_delay_s + 1.0) / max(1, c.concurrent_sites)
    history = db.scoring_history(conn)
    n, usd = history["companies"], history["usd"]
    return {
        "companies_scored": n,
        # None without a recorded cost: a free model, or costs not reported. An estimate
        # of $0 would be wrong, and the limits below divide by it.
        "usd_per_company": usd / n if n and usd > 0 else None,
        "score_s": history["mean_ms"] / 1000 if history["mean_ms"] else None,
        "read_s": read_s,
        "spent_usd": db.recorded_spend(conn),
    }


# ---------------------------------------------------------------- grid mode

# Searches in a row that may get nothing back (an engine blocking us, SearXNG down)
# before a grid run stops searching. The rest wait for the next run: no pushing on.
GRID_STOP_AFTER_FAILED = 3
GRID_AGAIN = "run the same command again: the searches that found it are made again"


def run_grid(
    settings: Settings,
    brief: str,
    grid: Grid,
    limit: int | None = None,
    location_hints: list[str] | None = None,
    echo: Callable[[str], None] = print,
) -> RunReport:
    """Make the grid's next search.max_searches_per_run searches not done yet, then
    READ -> EXTRACT -> SCORE -> SEND what they find, in rounds of LIST_BATCH sites.
    Every new company found is read unless `limit` says otherwise; the spending limits
    apply as always. Running the same command again carries on with the grid."""
    conn = db.connect(settings)
    if not db.lock_grid(conn, brief, grid.language):
        conn.close()
        raise StageFailure("another grid run for this brief is going; let it finish")
    days = settings.config.run.known_for_days
    todo, _ = _grid_todo(conn, brief, grid, days)
    batch = todo[: settings.config.search.max_searches_per_run]
    if not batch:
        conn.close()
        raise StageFailure(
            f"every search in this grid was done for this brief in the last {days} days"
        )
    source = grid.source(batch, len(grid.queries) - len(todo))
    config = _run_config(settings, grid.language)
    run_id = db.create_run(conn, brief, batch, config, mode="grid", source=source)
    db.lock_run(conn, run_id)
    echo(f"run {run_id}: {brief!r}")
    echo(
        f"  grid: {len(grid.queries)} searches ({len(grid.terms)} terms x"
        f" {max(1, len(grid.places))} places, language {grid.language}),"
        f" {source['done_before']} done before; this run: {len(batch)},"
        f" then {len(todo) - len(batch)} left"
    )
    status, error, found = "ok", None, None
    try:
        scorer = Scorer.open(settings, conn, echo)
        if scorer.router is None:
            # Sites found now couldn't be scored, so search for none: the grid waits.
            status, error = "partial", f"nothing searched: {scorer.refusal}"
        else:
            found = _search(
                settings, conn, run_id, batch, echo, grid.language, GRID_STOP_AFTER_FAILED
            )
            _pick(settings, conn, run_id, brief, found.hits, limit, echo)
            hints = [*(location_hints or []), *grid.places_in(batch)]
            problem = _read_in_rounds(
                settings, conn, run_id, brief, scorer, echo, GRID_AGAIN, hints
            )
            empty = sum(q.outcome == "failed" for q in found.queries.values())
            if empty and not found.stopped:
                problem = _join(
                    f"{empty} search(es) got nothing back (see run_errors); the next run"
                    " makes them again",
                    problem,
                )
            if waiting := len(_to_score(conn, run_id)):
                echo(f"  {waiting} company(ies) wait to be scored: `lead-agent score {run_id}`")
            error = _join(found.stopped, problem)
            status = "partial" if error else "ok"
    except KeyboardInterrupt:
        status, error = "partial", "stopped with Ctrl-C"
    except StageFailure as exc:
        status, error = "failed", scrub(str(exc), settings)
    except Exception as exc:  # noqa: BLE001 - record, never lose, an unexpected crash
        status, error = "failed", scrub(f"{type(exc).__name__}: {exc}", settings)[:500]
        _try(
            lambda: db.log_error(conn, run_id, "pipeline", scrub(traceback.format_exc(), settings))
        )
    if not (conn.closed or conn.broken):
        why = error or "the run stopped before reading it"
        _try(lambda: db.park_unread(conn, run_id, why, again=GRID_AGAIN))
        if found is not None:
            _try(lambda: _record_grid(conn, run_id, grid.language, found, status, error))
    return _finish(settings, conn, run_id, status, error, None, batch)


def _grid_todo(conn, brief: str, grid: Grid, days: int) -> tuple[list[str], int]:
    """The grid's searches not done yet for this brief and language, in grid order, and
    how many of the grid's searches were given up after GRID_TRIES empty tries."""
    done = db.grid_done(conn, brief, grid.language, days)
    todo = [q for q in grid.queries if query_key(q) not in done.done]
    return todo, sum(query_key(q) in done.given_up for q in grid.queries)


def _record_grid(conn, run_id, language, found: SearchOutcome, status, error) -> None:
    """One grid_searches row per search made. A search is done only if the run read
    every site it found; otherwise it is recorded failed and the next run makes it again
    (sites judged by then are skipped as already_known, so they cost nothing more)."""
    unread = {
        c["domain"]
        for c in db.candidates(conn, run_id)
        if c["state"] == "read" or c["skip_reason"] in ("not_reached", "over_limit")
    }
    found_by: dict[str, set[str]] = defaultdict(set)
    for hit in found.hits:
        if domain := registrable_domain(hit.url):
            found_by[hit.query].add(domain)
    rows = []
    for query, searched in found.queries.items():
        outcome = searched.outcome
        detail = "; ".join(searched.problems)[:500] or None
        if status == "failed":
            outcome, detail = "failed", f"the run failed: {error}"[:500]
        elif missed := found_by[query] & unread:
            outcome = "failed"
            detail = f"{len(missed)} site(s) it found were not read: {error or 'see the run'}"
        rows.append({"query": query, "outcome": outcome, "hits": searched.hits, "detail": detail})
    db.add_grid_searches(conn, run_id, language, rows)


@dataclass
class GridPlan:
    """What `run --terms-file ... --dry-run` reports. Nothing is searched or spent."""

    searches: int  # in the whole grid
    done: int  # done for this brief and language within known_for_days
    given_up: int  # of those, searches that got nothing back db.GRID_TRIES times
    batch: list[str]  # what the next run would search
    left_after: int
    remembered_days: int
    requests: int  # SearXNG requests the batch makes at most
    sites_per_search: float | None  # different websites per search in earlier runs
    yield_from: str  # which runs that figure comes from
    companies_scored: int
    usd_per_company: float | None
    score_s: float | None
    read_s: float
    spent_usd: float


def plan_grid(settings: Settings, brief: str, grid: Grid) -> GridPlan:
    days = settings.config.run.known_for_days
    conn = db.connect(settings)
    try:
        todo, given_up = _grid_todo(conn, brief, grid, days)
        grid_yield = db.search_yield(conn, "grid")
        if grid_yield["runs"]:
            found, source = grid_yield, f"{grid_yield['runs']} earlier grid run(s)"
        else:
            found = db.search_yield(conn)
            source = f"{found['runs']} earlier search run(s); a grid's searches overlap more"
        history = _history(settings, conn)
    finally:
        conn.close()
    batch = todo[: settings.config.search.max_searches_per_run]
    return GridPlan(
        searches=len(grid.queries),
        done=len(grid.queries) - len(todo),
        given_up=given_up,
        batch=batch,
        left_after=len(todo) - len(batch),
        remembered_days=days,
        requests=len(batch) * settings.config.search.pages_per_query,
        sites_per_search=found["per_search"],
        yield_from=source,
        **history,
    )
