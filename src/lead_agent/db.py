"""Database access for the agent's own Postgres.

Small, explicit functions over plain SQL (psycopg 3). Each pipeline stage writes its
results here as it goes, so a crash mid-run still leaves an honest record of what
happened up to that point.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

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


def create_run(conn: psycopg.Connection, brief: str, queries: list[str], config: dict) -> int:
    row = conn.execute(
        "INSERT INTO runs (brief, queries, config) VALUES (%s, %s, %s) RETURNING id",
        (brief, Jsonb(queries), Jsonb(config)),
    ).fetchone()
    return row["id"]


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
