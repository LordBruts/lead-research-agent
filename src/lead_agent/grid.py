"""GRID mode input: every search term in every place (`run --terms-file --places-file`).

Both files are plain text, one entry per line; blank lines and lines starting with "#"
are skipped, and a repeated entry (case and spacing ignored) counts once. The search
for a term in a place is "<term> <place>", e.g. "tipografia Bologna". With no places
file, each term is searched on its own.

The grid runs term by term: the first term in every place, then the next term. Lists of
trade terms are full of near-synonyms (tipografia, tipografie, tipografo) that find the
same shops, so one term across many places finds more different companies per search
than many terms in one place.

A grid is far bigger than one run (89 terms x 107 provinces = 9,523 searches), so each
run makes the next search.max_searches_per_run searches that are not done yet, and
grid_searches (sql/008) records what each one found. Running the same command again
carries on. What counts as done: see db.grid_done.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_SPACES = re.compile(r"\s+")


class GridError(Exception):
    """The grid can't be used as given (missing or empty file)."""


def query_key(text: str) -> str:
    """How queries are matched: case and runs of spaces ignored (as brief_key does)."""
    return _SPACES.sub(" ", text.strip()).lower()


@dataclass(frozen=True)
class Grid:
    terms_file: Path
    places_file: Path | None
    terms: list[str]
    places: list[str]
    language: str

    @property
    def queries(self) -> list[str]:
        """Every search in the grid, in the order runs make them: term by term."""
        if not self.places:
            return list(self.terms)
        seen: set[str] = set()
        out = []
        for term in self.terms:
            for place in self.places:
                query = f"{term} {place}"
                if query_key(query) not in seen:  # "stampa Roma" from two routes, once
                    seen.add(query_key(query))
                    out.append(query)
        return out

    def places_in(self, queries: list[str]) -> list[str]:
        """The places these searches name, for finding a company's town on its site."""
        wanted = {query_key(q) for q in queries}
        return [p for p in self.places if any(query_key(f"{t} {p}") in wanted for t in self.terms)]

    def source(self, batch: list[str], done_before: int) -> dict:
        """What runs.source records for a grid run (file paths and counts, no results)."""
        return {
            "terms_file": str(self.terms_file),
            "places_file": str(self.places_file) if self.places_file else None,
            "terms": len(self.terms),
            "places": len(self.places),
            "language": self.language,
            "searches_in_grid": len(self.queries),
            "done_before": done_before,
            "this_run": len(batch),
        }


def read_grid(terms_file: Path, places_file: Path | None, language: str) -> Grid:
    terms_path = Path(terms_file).expanduser().resolve()
    places_path = Path(places_file).expanduser().resolve() if places_file else None
    terms = read_lines(terms_path, "terms")
    places = read_lines(places_path, "places") if places_path else []
    return Grid(terms_path, places_path, terms, places, language)


def read_lines(path: Path, what: str) -> list[str]:
    """One entry per line; blank lines, "# comments" and repeats left out."""
    if not path.exists():
        raise GridError(f"no such {what} file: {path}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GridError(f"{path.name} is not UTF-8 text: save it as UTF-8") from exc
    seen: set[str] = set()
    out = []
    for line in text.splitlines():
        entry = _SPACES.sub(" ", line.strip())
        if entry and not entry.startswith("#") and query_key(entry) not in seen:
            seen.add(query_key(entry))
            out.append(entry)
    if not out:
        raise GridError(f"{path.name} has no {what}: one per line, # for comments")
    return out
