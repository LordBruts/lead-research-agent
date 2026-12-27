"""Database access for the agent's own Postgres.

Small, explicit functions over plain SQL (psycopg 3). Each pipeline stage writes its
results here as it goes, so a crash mid-run still leaves an honest record of what
happened up to that point.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .grid import query_key
from .settings import Settings


def connect(settings: Settings) -> psycopg.Connection:
    """Autocommit connection: every write is kept even if a later stage fails."""
    return psycopg.connect(settings.db_conninfo(), autocommit=True, row_factory=dict_row)


# ---------------------------------------------------------------- migrations


def migrate(conn: psycopg.Connection, sql_dir: Path) -> list[str]:
    """Apply sql/NNN_*.sql files that haven't run yet, in order. Returns the new ones."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    done = {r["filename"] for r in conn.execute("SELECT filename FROM schema_migrations")}
    applied = []
    for path in sorted(sql_dir.glob("[0-9][0-9][0-9]_*.sql")):
        if path.name in done:
            continue
        with conn.transaction():  # a half-applied migration rolls back as a whole
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
        applied.append(path.name)
    return applied


# ---------------------------------------------------------------- runs


def create_run(
    conn: psycopg.Connection,
    brief: str,
    queries: list[str],
    config: dict,
    mode: str = "search",
    source: dict | None = None,
) -> int:
    row = conn.execute(
        "INSERT INTO runs (brief, queries, config, mode, source) VALUES (%s, %s, %s, %s, %s)"
        " RETURNING id",
        (brief, Jsonb(queries), Jsonb(config), mode, Jsonb(source) if source else None),
    ).fetchone()
    return row["id"]


def reopen_run(conn: psycopg.Connection, run_id: int) -> None:
    """A list run being continued is running again until it finishes."""
    conn.execute(
        "UPDATE runs SET status = 'running', error = NULL, finished_at = NULL WHERE id = %s",
        (run_id,),
    )


def finish_run(
    conn: psycopg.Connection, run_id: int, status: str, summary: dict, error: str | None = None
) -> None:
    conn.execute(
        "UPDATE runs SET status = %s, summary = %s, error = %s, finished_at = now() WHERE id = %s",
        (status, Jsonb(summary), error, run_id),
    )


def log_error(
    conn: psycopg.Connection, run_id: int, stage: str, message: str, domain: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO run_errors (run_id, stage, domain, message) VALUES (%s, %s, %s, %s)",
        (run_id, stage, domain, message[:2000]),
    )


def summary(conn: psycopg.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM run_summary WHERE run_id = %s", (run_id,)).fetchone()
    return dict(row) if row else {}


# ---------------------------------------------------------------- search + candidates


def add_search_results(conn: psycopg.Connection, run_id: int, rows: Iterable[dict]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO search_results"
            " (run_id, query, page, rank, url, domain, title, snippet, engines)"
            " VALUES (%(run_id)s, %(query)s, %(page)s, %(rank)s, %(url)s, %(domain)s,"
            "         %(title)s, %(snippet)s, %(engines)s)",
            [{**r, "run_id": run_id} for r in rows],
        )


def add_candidate(
    conn: psycopg.Connection,
    run_id: int,
    domain: str,
    home: str,
    source_url: str,
    state: str = "found",
    skip_reason: str | None = None,
    skip_detail: str | None = None,
) -> None:
    """Register a company for this run (and in `sites`, the cross-run dedupe table)."""
    conn.execute(
        "INSERT INTO sites (domain, home_url, first_seen_run_id, last_seen_run_id)"
        " VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (domain) DO UPDATE SET last_seen_run_id = EXCLUDED.last_seen_run_id,"
        "   updated_at = now()",
        (domain, home, run_id, run_id),
    )
    conn.execute(
        "INSERT INTO candidates (run_id, domain, source_url, state, skip_reason, skip_detail)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (run_id, domain, source_url, state, skip_reason, skip_detail),
    )


def set_state(
    conn: psycopg.Connection,
    run_id: int,
    domain: str,
    state: str,
    skip_reason: str | None = None,
    skip_detail: str | None = None,
    note: str | None = None,
) -> None:
    conn.execute(
        "UPDATE candidates SET state = %s, skip_reason = %s, skip_detail = %s, note = %s,"
        " updated_at = now() WHERE run_id = %s AND domain = %s",
        (
            state,
            skip_reason,
            (skip_detail or "")[:1000] or None,
            (note or "")[:1000] or None,
            run_id,
            domain,
        ),
    )


# ---------------------------------------------------------------- list mode

# A list run with any of these still has work a rerun of the same command would do.
UNFINISHED_SQL = (
    "c.state IN ('found', 'read', 'extracted', 'pending_score')"
    " OR c.skip_reason IN ('not_reached', 'pipeline_error')"
)


def add_list_candidates(conn: psycopg.Connection, run_id: int, rows: list[dict]) -> None:
    """Register a list's sites in one transaction: thousands of rows, one commit.

    Each row: domain, home_url, source_url, list_row, state, skip_reason, skip_detail.
    """
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO sites (domain, home_url, first_seen_run_id, last_seen_run_id)"
            " VALUES (%(domain)s, %(home_url)s, %(run_id)s, %(run_id)s)"
            " ON CONFLICT (domain) DO UPDATE SET last_seen_run_id = EXCLUDED.last_seen_run_id,"
            "   updated_at = now()",
            [{**r, "run_id": run_id} for r in rows],
        )
        cur.executemany(
            "INSERT INTO candidates"
            " (run_id, domain, source_url, list_row, state, skip_reason, skip_detail)"
            " VALUES (%(run_id)s, %(domain)s, %(source_url)s, %(list_row)s, %(state)s,"
            "         %(skip_reason)s, %(skip_detail)s)",
            [{**r, "run_id": run_id} for r in rows],
        )


def latest_list_run(conn: psycopg.Connection, brief: str, key: str) -> dict | None:
    """The newest list run of this brief over this list (file, sheet, column, limit),
    with `unfinished`: whether it still has work that running it again would do."""
    return conn.execute(
        "SELECT r.id, r.status, EXISTS (SELECT 1 FROM candidates c WHERE c.run_id = r.id"
        f"   AND ({UNFINISHED_SQL})) AS unfinished"
        " FROM runs r WHERE r.mode = 'list' AND r.source->>'key' = %s"
        "   AND brief_key(r.brief) = brief_key(%s)"
        " ORDER BY r.id DESC LIMIT 1",
        (key, brief),
    ).fetchone()


def remaining(conn: psycopg.Connection, run_id: int) -> int:
    """Sites of a list run that running it again would still work on."""
    return conn.execute(
        f"SELECT count(*) AS n FROM candidates c WHERE c.run_id = %s AND ({UNFINISHED_SQL})",
        (run_id,),
    ).fetchone()["n"]


def requeue_unread(conn: psycopg.Connection, run_id: int) -> int:
    """Set a continued run's not_reached and pipeline_error sites back to found, with
    any half-read pages dropped, so they are read afresh. Returns how many."""
    with conn.transaction():
        args = (run_id, run_id)
        stuck = (
            "domain IN (SELECT domain FROM candidates WHERE run_id = %s"
            " AND skip_reason IN ('not_reached', 'pipeline_error'))"
        )
        conn.execute(f"DELETE FROM pages WHERE run_id = %s AND {stuck}", args)
        conn.execute(f"DELETE FROM profiles WHERE run_id = %s AND {stuck}", args)
        rows = conn.execute(
            "UPDATE candidates SET state = 'found', skip_reason = NULL, skip_detail = NULL,"
            " note = NULL, updated_at = now()"
            " WHERE run_id = %s AND skip_reason IN ('not_reached', 'pipeline_error')"
            " RETURNING domain",
            (run_id,),
        ).fetchall()
    return len(rows)


QUALIFY_AGAIN = "run the same qualify command again to continue"


def park_unread(conn: psycopg.Connection, run_id: int, why: str, again: str = QUALIFY_AGAIN) -> int:
    """A list or grid run stopping early: its unread sites become skipped / not_reached."""
    detail = f"not read: {why}"[:900] + f"; {again}"
    rows = conn.execute(
        "UPDATE candidates SET state = 'skipped', skip_reason = 'not_reached',"
        " skip_detail = %s, updated_at = now()"
        " WHERE run_id = %s AND state = 'found' RETURNING domain",
        (detail, run_id),
    ).fetchall()
    return len(rows)


# run_errors messages that start so mark the reader stopping (crash or time limit) on a
# batch with this site in it; candidates' skip_detail starts so while it waits to be read.
READER_STOPPED = "reader stopped"
READ_AGAIN = "not read: the reader stopped before finishing this site's batch"


def reader_stops(conn: psycopg.Connection, domain: str, days: int = 30) -> int:
    """Times the reader stopped with `domain` in its batch in the last `days` days, by
    any run: a site that keeps stopping it is given up on, not tried for ever."""
    return conn.execute(
        "SELECT count(*) AS n FROM run_errors WHERE stage = 'crawl' AND domain = %s"
        "   AND message LIKE %s AND created_at > now() - make_interval(days => %s)",
        (domain, READER_STOPPED + ":%", days),
    ).fetchone()["n"]


def read_again(conn: psycopg.Connection, run_id: int) -> int:
    """Sites of this run waiting to be read again because the reader stopped."""
    return conn.execute(
        "SELECT count(*) AS n FROM candidates WHERE run_id = %s"
        "   AND skip_reason = 'not_reached' AND skip_detail LIKE %s",
        (run_id, READ_AGAIN + "%"),
    ).fetchone()["n"]


def next_to_read(conn: psycopg.Connection, run_id: int, n: int) -> list[dict]:
    """The next `n` unread sites of a list run, in the list's own row order (a grid
    run's sites have no row: by domain)."""
    return conn.execute(
        "SELECT c.domain, s.home_url FROM candidates c JOIN sites s USING (domain)"
        " WHERE c.run_id = %s AND c.state = 'found' ORDER BY c.list_row, c.domain LIMIT %s",
        (run_id, n),
    ).fetchall()


def scoring_history(conn: psycopg.Connection) -> dict:
    """What scoring has cost and taken so far, for the dry runs' estimates. Times are
    per company: a company retried after a bad reply took all its calls' time."""
    return conn.execute(
        "SELECT count(*) AS companies, coalesce(sum(usd), 0)::float AS usd,"
        "       (percentile_cont(0.5) WITHIN GROUP (ORDER BY ms))::float AS median_ms,"
        "       avg(ms)::float AS mean_ms"
        " FROM (SELECT sum(cost_usd) AS usd, sum(latency_ms) AS ms FROM llm_calls"
        "       WHERE purpose = 'score' AND run_id IS NOT NULL"
        "       GROUP BY run_id, domain) per_company"
    ).fetchone()


# ---------------------------------------------------------------- grid runs


# A search that got nothing back this many times, in runs where other searches did
# get results, is given up on: the query itself is the trouble, not the engines.
GRID_TRIES = 3


@dataclass
class GridDone:
    done: set[str]  # grid.query_key values the next run skips (given_up included)
    given_up: set[str]  # of those, the ones that got nothing back GRID_TRIES times


def grid_done(conn: psycopg.Connection, brief: str, language: str, days: int) -> GridDone:
    """Grid searches done for this brief (brief_key) in this language within the last
    `days` days. Done = the engines answered (hits or no_results) and every site the
    search found was read; or the search got nothing back GRID_TRIES times in runs
    whose other searches got results, so the engines were working and a further try
    would only stall the grid. Runs where every search got nothing back (engines
    blocking us) don't count towards that. With days 0 nothing is remembered, as with
    known_domains: each grid run starts from the top."""
    if days <= 0:
        return GridDone(set(), set())
    rows = conn.execute(
        "SELECT g.query, g.outcome, g.hits,"
        "   EXISTS (SELECT 1 FROM grid_searches o"
        "           WHERE o.run_id = g.run_id AND o.hits > 0) AS engines_worked"
        " FROM grid_searches g JOIN runs r ON r.id = g.run_id"
        " WHERE brief_key(r.brief) = brief_key(%s) AND g.language = %s"
        "   AND g.searched_at > now() - make_interval(days => %s)",
        (brief, language, days),
    ).fetchall()
    answered, tries = set(), Counter()
    for r in rows:
        key = query_key(r["query"])
        if r["outcome"] in ("hits", "no_results"):
            answered.add(key)
        elif r["hits"] == 0 and r["engines_worked"]:
            tries[key] += 1
    given_up = {key for key, n in tries.items() if n >= GRID_TRIES} - answered
    return GridDone(answered | given_up, given_up)


def add_grid_searches(
    conn: psycopg.Connection, run_id: int, language: str, rows: list[dict]
) -> None:
    """One row per search a grid run made: query, outcome, hits, detail."""
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO grid_searches (run_id, query, language, outcome, hits, detail)"
            " VALUES (%(run_id)s, %(query)s, %(language)s, %(outcome)s, %(hits)s, %(detail)s)",
            [{**r, "run_id": run_id, "language": language} for r in rows],
        )


def lock_grid(conn, brief: str, language: str) -> bool:
    """One grid run per brief and language at a time, or two would make the same
    searches. Held until the connection closes; a classid of its own (7002)."""
    row = conn.execute(
        "SELECT pg_try_advisory_lock(7002, hashtext(brief_key(%s) || '|' || %s)) AS got",
        (brief, language),
    ).fetchone()
    return bool(row["got"])


def search_yield(conn: psycopg.Connection, mode: str | None = None) -> dict:
    """Different websites found per search, run by run (so overlap between one run's
    searches is counted once): {"runs": n, "per_search": mean or None}. For the grid
    dry run's estimate; `mode` limits it to runs of that mode. Searches counts every
    search made, the empty ones too: a grid run's grid_searches rows (a stopped run made
    fewer than it planned), another run's queries."""
    return conn.execute(
        "SELECT count(*) AS runs, avg(sites::float / searches) AS per_search FROM ("
        "  SELECT r.id, count(DISTINCT sr.domain) AS sites,"
        "         CASE WHEN r.mode = 'grid'"
        "              THEN (SELECT count(*) FROM grid_searches g WHERE g.run_id = r.id)"
        "              ELSE jsonb_array_length(r.queries) END AS searches"
        "  FROM search_results sr JOIN runs r ON r.id = sr.run_id"
        "  WHERE sr.domain IS NOT NULL AND (%s::text IS NULL OR r.mode = %s::text)"
        "  GROUP BY r.id) per_run"
        " WHERE searches > 0",
        (mode, mode),
    ).fetchone()


def set_queries(conn: psycopg.Connection, run_id: int, queries: list[str]) -> None:
    conn.execute("UPDATE runs SET queries = %s WHERE id = %s", (Jsonb(queries), run_id))


def candidates(conn: psycopg.Connection, run_id: int, state: str | None = None) -> list[dict]:
    sql = "SELECT * FROM candidates WHERE run_id = %s"
    args: tuple = (run_id,)
    if state:
        sql += " AND state = %s"
        args += (state,)
    return conn.execute(sql + " ORDER BY updated_at, domain", args).fetchall()


# ---------------------------------------------------------------- pages + profiles


PAGE_FIELDS = "url, role, title, site_name, description, text, jsonld, contact_links"


def add_page(conn: psycopg.Connection, run_id: int, page: dict) -> None:
    conn.execute(
        "INSERT INTO pages (run_id, domain, url, status_code, fetched_with, role, title,"
        " site_name, description, text, jsonld, contact_links)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (run_id, url) DO NOTHING",
        (
            run_id,
            page["domain"],
            page["url"],
            page["status"],
            page["fetched_with"],
            page["role"],
            page.get("title"),
            page.get("site_name"),
            page.get("description"),
            page.get("text"),
            Jsonb(page.get("jsonld") or []),
            Jsonb(page.get("contact_links") or []),
        ),
    )


def pages_for(conn: psycopg.Connection, run_id: int, domain: str) -> list[dict]:
    return conn.execute(
        f"SELECT {PAGE_FIELDS} FROM pages WHERE run_id = %s AND domain = %s ORDER BY id",
        (run_id, domain),
    ).fetchall()


def home_url_of(conn: psycopg.Connection, domain: str) -> str:
    return conn.execute("SELECT home_url FROM sites WHERE domain = %s", (domain,)).fetchone()[
        "home_url"
    ]


def save_profile(conn: psycopg.Connection, run_id: int, domain: str, profile: dict) -> None:
    conn.execute(
        "INSERT INTO profiles (run_id, domain, profile) VALUES (%s, %s, %s)"
        " ON CONFLICT (run_id, domain) DO UPDATE SET profile = EXCLUDED.profile",
        (run_id, domain, Jsonb(json.loads(json.dumps(profile, default=str)))),
    )


# ---------------------------------------------------------------- scoring


def add_llm_call(
    conn: psycopg.Connection,
    run_id: int | None,
    domain: str | None,
    purpose: str,
    record: dict,
    valid: bool | None,
) -> int:
    """Store one HTTP attempt to OpenRouter (see llm.py for the record's keys)."""
    row = conn.execute(
        "INSERT INTO llm_calls (run_id, domain, purpose, model, attempt, http_status, provider,"
        " request, response, output_text, valid, error, cost_usd, prompt_tokens,"
        " completion_tokens, latency_ms, cost_estimated)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            run_id,
            domain,
            purpose,
            record["model"],
            record["attempt"],
            record.get("http_status"),
            record.get("provider"),
            Jsonb(record["request"]),
            Jsonb(record["response"]) if record.get("response") is not None else None,
            record.get("output_text"),
            valid,
            (record.get("error") or "")[:2000] or None,
            record.get("cost_usd") or 0,
            record.get("prompt_tokens"),
            record.get("completion_tokens"),
            record.get("latency_ms"),
            bool(record.get("cost_estimated")),
        ),
    ).fetchone()
    return row["id"]


def save_score(
    conn: psycopg.Connection,
    run_id: int,
    domain: str,
    model: str,
    score: dict,
    call_id: int | None,
) -> None:
    conn.execute(
        "INSERT INTO scores (run_id, domain, model, fit_score, reason, confidence, call_id)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (run_id, domain) DO UPDATE SET model = EXCLUDED.model,"
        " fit_score = EXCLUDED.fit_score, reason = EXCLUDED.reason,"
        " confidence = EXCLUDED.confidence, call_id = EXCLUDED.call_id, created_at = now()",
        (run_id, domain, model, score["fit_score"], score["reason"], score["confidence"], call_id),
    )


def profile_of(conn: psycopg.Connection, run_id: int, domain: str) -> dict | None:
    row = conn.execute(
        "SELECT profile FROM profiles WHERE run_id = %s AND domain = %s", (run_id, domain)
    ).fetchone()
    return row["profile"] if row else None


def lock_run(conn, run_id: int) -> bool:
    """Claim a run for this connection. False if another live process holds it.

    Postgres drops the lock when the connection ends, so a killed run frees itself.
    """
    row = conn.execute("SELECT pg_try_advisory_lock(%s) AS got", (run_id,)).fetchone()
    return bool(row["got"])


def lock_spending(conn) -> bool:
    """Only one process may spend at a time, or several could pass the limit together.

    Uses the two-number form of the lock, which can't clash with lock_run's run ids.
    """
    row = conn.execute("SELECT pg_try_advisory_lock(7001, 1) AS got").fetchone()
    return bool(row["got"])


def recorded_spend(conn) -> float:
    """Everything llm_calls says was spent, whichever key paid (estimates included)."""
    row = conn.execute("SELECT coalesce(sum(cost_usd), 0)::float AS usd FROM llm_calls").fetchone()
    return row["usd"]


def run_row(conn: psycopg.Connection, run_id: int) -> dict | None:
    return conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()


# ---------------------------------------------------------------- dedupe + CRM sync


def known_domains(conn, brief: str, run_id: int, days: int) -> dict[str, int]:
    """Domains already judged for this brief (case/spacing ignored) in the last `days`
    days, by an earlier run: {domain: that run's id}. Judged = scored, needs_review, or
    waiting in pending_score (resumable with `score RUN_ID`, so not worth re-reading)."""
    if days <= 0:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT ON (c.domain) c.domain, c.run_id FROM candidates c"
        " JOIN runs r ON r.id = c.run_id"
        " WHERE brief_key(r.brief) = brief_key(%s) AND c.run_id <> %s"
        "   AND c.state IN ('pending_score', 'scored', 'needs_review')"
        "   AND c.updated_at > now() - make_interval(days => %s)"
        " ORDER BY c.domain, c.run_id DESC",
        (brief, run_id, days),
    ).fetchall()
    return {r["domain"]: r["run_id"] for r in rows}


def queue_for_crm(conn, run_id: int | None, min_fit_score: int) -> None:
    """Mark newly scored companies pending_sync, or below_threshold: one run's, or
    (run_id None) every run's. Rows that already have a CRM state are left alone."""
    conn.execute(
        "UPDATE candidates c SET crm_state = CASE WHEN s.fit_score >= %s"
        "   THEN 'pending_sync' ELSE 'below_threshold' END,"
        " crm_note = CASE WHEN s.fit_score >= %s THEN NULL"
        "   ELSE 'fit score ' || s.fit_score || ' is below twenty.min_fit_score ' || %s END"
        " FROM scores s"
        " WHERE s.run_id = c.run_id AND s.domain = c.domain"
        "   AND (%s::bigint IS NULL OR c.run_id = %s)"
        "   AND c.state = 'scored' AND c.crm_state IS NULL",
        (min_fit_score, min_fit_score, str(min_fit_score), run_id, run_id),
    )


def pending_sync(conn) -> list[dict]:
    """Every pending_sync company, newest run first within each domain, with what the
    CRM needs: the brief, the accepted score and the profile."""
    return conn.execute(
        "SELECT c.run_id, c.domain, c.crm_attempts, c.crm_note, r.brief, s.fit_score, s.reason,"
        "       s.confidence, s.created_at AS scored_at, p.profile"
        " FROM candidates c"
        " JOIN runs r ON r.id = c.run_id"
        " JOIN scores s ON s.run_id = c.run_id AND s.domain = c.domain"
        " JOIN profiles p ON p.run_id = c.run_id AND p.domain = c.domain"
        " WHERE c.crm_state = 'pending_sync'"
        " ORDER BY c.domain, c.run_id DESC"
    ).fetchall()


def set_crm(
    conn,
    run_id: int,
    domain: str,
    crm_state: str,
    note: str | None = None,
    twenty_id: str | None = None,
    action: str | None = None,
    attempted: bool = False,
) -> None:
    conn.execute(
        "UPDATE candidates SET crm_state = %s, crm_note = %s, twenty_id = %s,"
        " crm_action = %s, crm_attempts = crm_attempts + %s,"
        " crm_synced_at = CASE WHEN %s = 'sent' THEN now() ELSE crm_synced_at END"
        " WHERE run_id = %s AND domain = %s",
        (
            crm_state,
            (note or "")[:1000] or None,
            twenty_id,
            action,
            1 if attempted else 0,
            crm_state,
            run_id,
            domain,
        ),
    )


def lock_sending(conn) -> bool:
    """One sync at a time, so two can't race over the same pending companies."""
    row = conn.execute("SELECT pg_try_advisory_lock(7001, 2) AS ok").fetchone()
    return bool(row["ok"])


def unlock_sending(conn) -> None:
    conn.execute("SELECT pg_advisory_unlock(7001, 2)")
