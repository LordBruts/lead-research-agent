"""SEARCH stage: ask the local SearXNG for company websites.

Each query is sent for `pages_per_query` result pages, with a pause between requests.
Failures never vanish: a query that errors, or an upstream engine that doesn't answer,
is returned in `SearchOutcome.errors` and the pipeline writes it to run_errors.

Each query also gets an outcome (`SearchOutcome.queries`), which grid mode records so
the next run knows what is done: hits; no_results (the engines answered with nothing);
or failed (nothing came back, SearXNG errored, or no engine we can trust answered).
An engine that didn't answer a query only makes it failed if no engine that has given
results earlier in this call answered it: so one engine blocked for good (Google's
CAPTCHA) doesn't fail every quiet search while another engine still works. With
`stop_after_failed`, searching stops after that many failed queries in a row: the
engines are blocking us, and pushing on would only be rude (CLAUDE.md: polite only).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from .settings import Settings


@dataclass(frozen=True)
class SearchHit:
    query: str
    page: int
    rank: int
    url: str
    title: str
    snippet: str
    engines: list[str]


@dataclass
class QueryOutcome:
    hits: int = 0
    problems: list[str] = field(default_factory=list)  # errors, engines that didn't answer
    errored: bool = False  # a request failed outright (network error, HTTP status)
    silent: set[str] = field(default_factory=set)  # engines that didn't answer it
    # Set when the query ends: nothing came back and no trusted engine answered.
    nothing_back: bool = False

    @property
    def outcome(self) -> str:
        if self.hits:
            return "hits"
        return "failed" if self.nothing_back else "no_results"


@dataclass
class SearchOutcome:
    hits: list[SearchHit] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Every query searched, in order. After a stop, the queries not reached are absent.
    queries: dict[str, QueryOutcome] = field(default_factory=dict)
    # (engine, reason) -> how many requests it didn't answer, for one line of report.
    silent_engines: Counter = field(default_factory=Counter)
    stopped: str | None = None  # why searching stopped before the last query, if it did


def search_all(
    settings: Settings,
    client: httpx.Client,
    queries: list[str],
    sleep: Callable[[float], None] = time.sleep,
    language: str | None = None,
    stop_after_failed: int | None = None,
) -> SearchOutcome:
    cfg = settings.config.search
    out = SearchOutcome()
    first = True
    failed_in_a_row = 0
    answered: set[str] = set()  # engines that have given results in this call
    for n, query in enumerate(queries, start=1):
        this = out.queries.setdefault(query, QueryOutcome())
        for page in range(1, cfg.pages_per_query + 1):
            if not first:
                sleep(cfg.delay_between_requests_s)
            first = False
            params = {
                "q": query,
                "format": "json",
                "pageno": page,
                "language": language or cfg.language,
            }
            try:
                resp = client.get(f"{settings.searxng_url}/search", params=params)
            except httpx.HTTPError as exc:
                problem = f"query {query!r} page {page}: {type(exc).__name__}: {exc}"
                out.errors.append(problem)
                this.problems.append(problem)
                this.errored = True
                continue
            if resp.status_code != 200:
                problem = f"query {query!r} page {page}: HTTP {resp.status_code}"
                out.errors.append(problem)
                this.problems.append(problem)
                this.errored = True
                continue
            data = resp.json()
            for engine, reason in data.get("unresponsive_engines") or []:
                problem = f"engine {engine} did not answer ({reason}) for {query!r}"
                out.errors.append(problem)
                this.problems.append(problem)
                this.silent.add(engine)
                out.silent_engines[(engine, reason)] += 1
            results = data.get("results") or []
            for rank, r in enumerate(results, start=1):
                url = (r.get("url") or "").strip()
                if not url:
                    continue
                engines = r.get("engines") or ([r["engine"]] if r.get("engine") else [])
                out.hits.append(
                    SearchHit(
                        query=query,
                        page=page,
                        rank=rank,
                        url=url,
                        title=(r.get("title") or "").strip(),
                        snippet=(r.get("content") or "").strip()[:500],
                        engines=list(engines),
                    )
                )
                this.hits += 1
                answered.update(engines)
            if not results:
                break  # no further pages for this query
        # No hits: trust the quiet only if an engine that has worked in this call
        # answered too. With none (the first queries, or every engine refusing us),
        # an engine's silence means the search is to be made again.
        this.nothing_back = not this.hits and (
            this.errored or bool(this.silent and not answered - this.silent)
        )
        failed_in_a_row = failed_in_a_row + 1 if this.outcome == "failed" else 0
        if stop_after_failed and failed_in_a_row >= stop_after_failed:
            if n < len(queries):
                out.stopped = (
                    f"stopped searching after {failed_in_a_row} searches in a row got nothing"
                    f" back ({this.problems[-1]})"
                )
            break
    return out


def interleave(hits: list[SearchHit]) -> list[SearchHit]:
    """Order hits page by page, then rank by rank, across queries (round robin).

    So with a limit of 10, every query gets to contribute its top results instead of
    the first query filling all 10 slots.
    """
    return sorted(hits, key=lambda h: (h.page, h.rank))
