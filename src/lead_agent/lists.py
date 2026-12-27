"""LIST mode input: the Website column of a spreadsheet the user gives (`qualify`).

Only the Website column is kept. Lead lists usually also hold emails, phone numbers and
people's names (the Completed files from the user's directory scrapers do); none of
that is read into the lead finder. The scores meet the rest of each row only in the
output file, which export.py writes by reading the original file again.

Cleaning follows what real lead files hold:
  blank cell                                   -> "no website"
  an email in the Website cell (info@x.it)     -> "email, not a website"
  a stray space beside a dot ("http://www. x.pl", "x. pl") -> closed up
  doubled schemes ("http://https://x.pl")      -> the last scheme kept
  two sites in one cell ("a.pl b.pl")         -> the first piece that is a web address
  nothing usable ("N/A", a phone number)       -> "not a web address"
Rows that share a website are one company: it is read and scored once, and every row
naming it gets the same result. Cleaning is deterministic, so the export maps rows to
results by cleaning each Website cell again.
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook

from .domains import home_url, registrable_domain

SUPPORTED = (".xlsx", ".xlsm", ".csv")

NO_WEBSITE = "no website"
EMAIL_NOT_WEBSITE = "email, not a website"
NOT_A_WEB_ADDRESS = "not a web address"

_EMAIL = re.compile(r"^(mailto:)?[^\s/@:]+@[^\s/@]+\.[^\s/@]+$", re.IGNORECASE)
_PIECES = re.compile(r"[\s,;|]+")
_SPACE_BY_DOT = re.compile(r"\.\s+|\s+\.")
_WRAPPING = "()[]<>\"'"
# Two or more schemes run together at the start of a cell, as directory scrapers leave
# them: "http://https://x.pl", "http://http://www.x.pl", "http://www.http:x.pl".
_SCHEME_RUN = re.compile(r"^(?:https?:/*(?:www\.)?){2,}", re.IGNORECASE)
_SCHEME = re.compile(r"(https?):/*((?:www\.)?)", re.IGNORECASE)


class ListError(Exception):
    """The list can't be used as given (missing file, sheet or column)."""


@dataclass(frozen=True)
class Row:
    number: int  # the spreadsheet row number; the header is row 1
    domain: str | None
    home_url: str | None
    problem: str | None  # why this row has no usable website, else None


@dataclass(frozen=True)
class Site:
    domain: str
    home_url: str
    first_row: int


@dataclass
class ListFile:
    path: Path  # resolved, so the same file matches however it was typed
    sheet: str | None  # None for a CSV
    column: str  # the header as written in the file
    rows: list[Row] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.path.name

    def sites(self) -> list[Site]:
        """Each different website once, in the order the list first names it."""
        seen: dict[str, Site] = {}
        for row in self.rows:
            if row.domain and row.domain not in seen:
                seen[row.domain] = Site(row.domain, row.home_url, row.number)
        return list(seen.values())

    def counts(self) -> dict[str, int]:
        problems = Counter(r.problem for r in self.rows if r.problem)
        return {
            "rows": len(self.rows),
            "with_website": sum(r.domain is not None for r in self.rows),
            "no_website": problems[NO_WEBSITE],
            "email_not_website": problems[EMAIL_NOT_WEBSITE],
            "not_a_web_address": problems[NOT_A_WEB_ADDRESS],
            "different_websites": len(self.sites()),
        }

    def source(self, limit: int | None) -> dict:
        """What runs.source records: where the list is and what cleaning found. The key
        decides whether running the same command again continues an earlier run."""
        key = f"{self.path}|{self.sheet or ''}|{self.column}|{limit if limit else 'all'}"
        return {
            "key": key,
            "path": str(self.path),
            "file": self.name,
            "sheet": self.sheet,
            "column": self.column,
            "limit": limit,
            **self.counts(),
        }


def clean_website(value) -> tuple[str, str] | str:
    """A Website cell -> (registrable domain, home page URL), or the problem with it."""
    text = "" if value is None else str(value).strip()
    if not text:
        return NO_WEBSITE
    if _EMAIL.match(text):
        return EMAIL_NOT_WEBSITE
    # Close up spaces beside dots first: "http://www. x.pl" is one address. Joining the
    # whole cell would be wrong: "a.pl b.pl" would become a different domain, plb.pl.
    for piece in _PIECES.split(_SPACE_BY_DOT.sub(".", text)):
        piece = _one_scheme(piece.strip(_WRAPPING))
        if not piece or ("@" in piece and "/" not in piece):
            continue  # an email next to the website, or nothing left
        domain = registrable_domain(piece)
        if domain:
            return domain, home_url(piece)
    return NOT_A_WEB_ADDRESS


def _one_scheme(piece: str) -> str:
    """Keep only the last of several schemes, and the "www." right after it, if any:
    "http://https://x.pl" -> "https://x.pl", "http://www.http:x.pl" -> "http://x.pl"."""
    run = _SCHEME_RUN.match(piece)
    if not run:
        return piece
    *_, last = _SCHEME.finditer(run.group(0))
    return f"{last.group(1).lower()}://{last.group(2)}{piece[run.end() :]}"


def read_list(path: Path, sheet: str | None = None, column: str = "Website") -> ListFile:
    """Read and clean the Website column of `path` (.xlsx, .xlsm or .csv)."""
    path = Path(path).expanduser().resolve()
    sheet_name, rows = read_table(path, sheet)
    header = next(rows, None)
    if header is None:
        raise ListError(f"{path.name} is empty")
    index = column_index(header, column, path.name, sheet_name)
    listing = ListFile(path, sheet_name, str(header[index]).strip())
    for number, values in enumerate(rows, start=2):
        if not any(_filled(v) for v in values):
            continue  # an empty row is not a company; the export copies it as it is
        cleaned = clean_website(values[index] if index < len(values) else None)
        if isinstance(cleaned, str):
            listing.rows.append(Row(number, None, None, cleaned))
        else:
            listing.rows.append(Row(number, *cleaned, None))
    return listing


def read_table(path: Path, sheet: str | None) -> tuple[str | None, Iterator[tuple]]:
    """(sheet name, every row as a tuple of values, header first). Values, not formulas."""
    if not path.exists():
        raise ListError(f"no such file: {path}")
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED:
        raise ListError(f"{path.name}: use an .xlsx, .xlsm or .csv file")
    if suffix == ".csv":
        if sheet:
            raise ListError("--sheet is for Excel files; a CSV has one table")
        return None, _csv_rows(path)
    wb = load_workbook(path, read_only=True, data_only=True)
    if sheet is not None and sheet not in wb.sheetnames:
        wb.close()
        raise ListError(f'no sheet "{sheet}" in {path.name}; sheets: {", ".join(wb.sheetnames)}')
    ws = wb[sheet] if sheet is not None else wb.worksheets[0]
    # Read-only mode trusts the size the file says it has (<dimension>), and some tools
    # write a wrong one: rows or columns past it would be dropped without a word. Read
    # the rows that are really there instead (they may differ in length: callers pad).
    ws.reset_dimensions()

    def rows() -> Iterator[tuple]:
        try:
            yield from ws.iter_rows(values_only=True)
        finally:
            wb.close()

    return ws.title, rows()


def column_index(header: tuple, column: str, file: str, sheet: str | None) -> int:
    """Where `column` is in the header row, matched without regard to case or spaces."""
    wanted = column.strip().lower()
    names = [str(h).strip() if h is not None else "" for h in header]
    for i, name in enumerate(names):
        if name.lower() == wanted:
            return i
    where = f'sheet "{sheet}" of {file}' if sheet else file
    raise ListError(
        f'no "{column}" column in {where}; its columns are: '
        + ", ".join(n or "(blank)" for n in names)
        + ". Pass --website-column NAME."
    )


def _csv_rows(path: Path) -> Iterator[tuple]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        sample = fh.read(64 * 1024)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel  # one column, or nothing to go on: plain commas
        for record in csv.reader(fh, dialect):
            yield tuple(v if v != "" else None for v in record)


def _filled(value) -> bool:
    return value is not None and str(value).strip() != ""
