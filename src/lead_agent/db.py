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
) -> None:
    conn.execute(
        "UPDATE candidates SET state = %s, skip_reason = %s, skip_detail = %s,"
        " updated_at = now() WHERE run_id = %s AND domain = %s",
        (state, skip_reason, (skip_detail or "")[:1000] or None, run_id, domain),
    )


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
