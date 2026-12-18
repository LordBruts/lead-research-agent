"""SEARCH stage: ask the local SearXNG for company websites.

Each query is sent for `pages_per_query` result pages, with a pause between requests.
Failures never vanish: a query that errors, or an upstream engine that doesn't answer,
is returned in `SearchOutcome.errors` and the pipeline writes it to run_errors.
"""

from __future__ import annotations

import time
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
class SearchOutcome:
    hits: list[SearchHit] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def search_all(
    settings: Settings,
    client: httpx.Client,
    queries: list[str],
    sleep: Callable[[float], None] = time.sleep,
) -> SearchOutcome:
    cfg = settings.config.search
    out = SearchOutcome()
    first = True
    for query in queries:
        for page in range(1, cfg.pages_per_query + 1):
            if not first:
                sleep(cfg.delay_between_requests_s)
            first = False
            params = {"q": query, "format": "json", "pageno": page, "language": cfg.language}
            try:
                resp = client.get(f"{settings.searxng_url}/search", params=params)
            except httpx.HTTPError as exc:
                out.errors.append(f"query {query!r} page {page}: {type(exc).__name__}: {exc}")
                continue
            if resp.status_code != 200:
                out.errors.append(f"query {query!r} page {page}: HTTP {resp.status_code}")
                continue
            data = resp.json()
            for engine, reason in data.get("unresponsive_engines") or []:
                out.errors.append(f"engine {engine} did not answer ({reason}) for {query!r}")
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
            if not results:
                break  # no further pages for this query
    return out


def interleave(hits: list[SearchHit]) -> list[SearchHit]:
    """Order hits page by page, then rank by rank, across queries (round robin).

    So with a limit of 10, every query gets to contribute its top results instead of
    the first query filling all 10 slots.
    """
    return sorted(hits, key=lambda h: (h.page, h.rank))
