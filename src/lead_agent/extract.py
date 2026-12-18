"""EXTRACT stage: turn a site's pages into a validated CompanyProfile.

Order of trust for each field:
1. schema.org JSON-LD the company published about itself (Organization, LocalBusiness...)
2. page metadata (og:site_name, meta description, <title>)
3. simple, explainable rules over the clean text (postcodes, "team of 25", service words)

Every field records where it came from in `sources`, so a reviewer can see why the
agent believes it. Only company-level facts are kept: no personal names, emails or
phone numbers. A profile that fails validation is skipped as `extract_invalid`,
never silently patched.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, ValidationError

from .settings import Settings

ROLE_ORDER = {"home": 0, "about": 1, "services": 2, "contact": 3}

ORG_TYPES = {
    "Organization",
    "Corporation",
    "LocalBusiness",
    "ProfessionalService",
    "OnlineBusiness",
    "EmploymentAgency",
}

UK_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b")
US_CITY_STATE_ZIP = re.compile(
    r"\b([A-Z][a-zA-Z.\- ]{2,30}),\s*(A[LKZR]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]"
    r"|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\s+(\d{5})(?:-\d{4})?\b"
)
# Size phrases must clearly be about the firm's OWN team. "Helped over 500 people" or
# "trusted by 250 professionals" are about clients (review finding, 2026-12-18), so
# role words (people, engineers...) only count after "team of" / "our" / "we employ";
# only staff words (staff, employees, team members) count on their own.
_QUAL = r"(?:(?:over|more\s+than|around|approximately|about|nearly|almost|some)\s+)?"
_NUM = r"(\d{1,5})\+?\s+(?:[a-z-]+\s+)?"  # one optional word: "12 friendly engineers"
_STAFF = r"(?:staff|employees|team\s+members|members\s+of\s+staff)\b"
_ROLE = (
    r"(?:people|engineers|technicians|consultants|experts|specialists|professionals"
    r"|developers|designers|marketers|staff|employees)\b"
)
SIZE_PHRASE = re.compile(
    rf"\b(?:a\s+)?team\s+of\s+{_QUAL}{_NUM}{_ROLE}"  # a team of 12 engineers
    rf"|\b(?:our|we\s+have|we\s+employ|employing|employs)\s+{_QUAL}{_NUM}{_ROLE}"
    rf"|\b{_QUAL}{_NUM}{_STAFF}",  # over 40 staff
    re.IGNORECASE,
)
# Words that sit in front of a US city in running text: "Visit our office in Austin, TX".
CITY_LEAD_WORDS = {
    "visit",
    "our",
    "office",
    "offices",
    "in",
    "at",
    "located",
    "based",
    "find",
    "us",
    "the",
    "contact",
    "address",
    "headquarters",
    "hq",
    "from",
    "near",
    "serving",
    "and",
}
TITLE_SPLIT = re.compile(r"\s+[|\-–—:·•]\s+")


class Location(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str | None = None
    region: str | None = None
    country: str | None = None
    postcode: str | None = None


class CompanyProfile(BaseModel):
    """What the scorer and the CRM get. Validated; unknown fields are an error."""

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(pattern=r"^[a-z0-9.-]+\.[a-z]{2,}$|^[a-z0-9.-]+:\d+$")
    name: str = Field(min_length=2, max_length=120)
    home_url: HttpUrl
    services: list[str]
    location: Location | None
    contact_url: HttpUrl | None
    size_hint: str | None = Field(default=None, max_length=200)
    employees_estimate: int | None = Field(default=None, ge=1, le=1_000_000)
    description: str | None = Field(default=None, max_length=500)
    text_excerpt: str
    pages_read: int = Field(ge=1)
    sources: dict[str, str]


class ExtractError(Exception):
    """Raised with a skip reason ('no_content' or 'extract_invalid') and a detail."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason, self.detail = reason, detail


# ---------------------------------------------------------------- JSON-LD


def _walk_jsonld(items: list[Any]):
    """Yield every dict in JSON-LD, flattening @graph and nested lists."""
    stack = list(items)
    while stack:
        item = stack.pop(0)
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            yield item
            if "@graph" in item:
                stack.extend(
                    item["@graph"] if isinstance(item["@graph"], list) else [item["@graph"]]
                )


def _types(item: dict) -> set[str]:
    t = item.get("@type", [])
    return {str(x).rsplit("/", 1)[-1] for x in (t if isinstance(t, list) else [t])}


def find_org(pages: list[dict]) -> dict | None:
    """The first schema.org organisation-like object across the site's pages."""
    for page in sorted(pages, key=lambda p: ROLE_ORDER.get(p["role"], 9)):
        for item in _walk_jsonld(page.get("jsonld") or []):
            types = _types(item)
            if types & ORG_TYPES or any(t.endswith("Business") for t in types):
                return item
    return None


def _text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value")
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value).strip() if value not in (None, "") else None


def _org_location(org: dict) -> Location | None:
    addr = org.get("address")
    if isinstance(addr, list):
        addr = addr[0] if addr else None
    if not isinstance(addr, dict):
        return None
    loc = Location(
        city=_text(addr.get("addressLocality")),
        region=_text(addr.get("addressRegion")),
        country=_text(addr.get("addressCountry")),
        postcode=_text(addr.get("postalCode")),
    )
    return loc if any(loc.model_dump().values()) else None


def _org_employees(org: dict) -> int | None:
    value = org.get("numberOfEmployees")
    if isinstance(value, dict):
        value = value.get("value") or value.get("maxValue") or value.get("minValue")
    try:
        n = int(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 1_000_000 else None


# ---------------------------------------------------------------- text rules


def name_from_title(title: str, domain: str) -> str | None:
    """Pick the <title> segment that looks most like the domain's label."""
    segments = [s.strip() for s in TITLE_SPLIT.split(title) if s.strip()]
    if not segments:
        return None
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())

    def overlap(segment: str) -> int:
        squashed = re.sub(r"[^a-z0-9]", "", segment.lower())
        return sum(1 for i in range(len(label) - 2) if label[i : i + 3] in squashed)

    best = max(segments, key=lambda s: (overlap(s), -len(s)))
    return best if overlap(best) > 0 else None


def _clean_name(name: str | None, domain: str) -> str | None:
    """'IT Support Leeds - Thistledown IT Services' -> 'Thistledown IT Services'.

    Some sites stuff keywords into their structured-data name (seen 2026-12-18). If the
    name has title-style separators, keep the part that matches the domain.
    """
    if name and TITLE_SPLIT.search(name):
        return name_from_title(name, domain) or name
    return name


def _matches_domain(name: str, domain: str) -> bool:
    """True if the name shares a word (3+ letters) or its initials with the domain."""
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())
    words = re.findall(r"[a-z0-9]+", name.lower())
    initials = "".join(w[0] for w in words)
    return any(len(w) >= 3 and w in label for w in words) or (
        len(initials) >= 2 and label.startswith(initials)
    )


def _unbacked(name: str, title: str, domain: str) -> str | None:
    """The title's own name for the firm, if `name` has no support and the title does.

    Some sites put the owner's personal name in the company's structured data (seen
    2026-12-19). We keep no personal names, so a name found in neither the domain nor the
    title gives way to a title part that matches the domain. With no such part the
    published name stands: a trading name can differ from the domain.
    """
    if _matches_domain(name, domain) or name.lower() in title.lower():
        return None
    parts = [part.strip() for part in TITLE_SPLIT.split(title)]
    return next((part for part in parts if part and _matches_domain(part, domain)), None)


def find_services(text: str, vocabulary: dict[str, list[str]]) -> list[str]:
    lowered = f" {text.lower()} "
    found = []
    for label, phrases in vocabulary.items():
        if any(re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", lowered) for p in phrases):
            found.append(label)
    return found


def find_size(text: str) -> tuple[str | None, int | None]:
    """('a team of 25 engineers', 25) from the first plausible size phrase."""
    for m in SIZE_PHRASE.finditer(text):
        n = int(next(g for g in m.groups() if g))
        if 1 <= n <= 100_000 and not (1900 <= n <= 2100):  # skip years
            return m.group(0).strip()[:200], n
    return None, None


def _trim_city(raw: str) -> str | None:
    """'Visit Our Office In Austin' -> 'Austin'; 'Salt Lake City' stays."""
    words = raw.split()[-3:]  # US city names are at most three words
    while words and words[0].lower() in CITY_LEAD_WORDS:
        words.pop(0)
    return " ".join(words) or None


def find_location(text: str, hints: list[str]) -> tuple[Location | None, str | None]:
    if m := UK_POSTCODE.search(text):
        city = next((h for h in hints if h.lower() in text.lower()), None)
        return Location(postcode=f"{m.group(1)} {m.group(2)}", city=city, country="UK"), "text"
    if m := US_CITY_STATE_ZIP.search(text):
        return Location(
            city=_trim_city(m.group(1)), region=m.group(2), postcode=m.group(3), country="US"
        ), "text"
    lowered = text.lower()
    counts = {h: lowered.count(h.lower()) for h in hints}
    best = max(counts, key=counts.get) if counts else None
    if best and counts[best] > 0:
        return Location(city=best), "text (mentions)"
    return None, None


_URL = TypeAdapter(HttpUrl)


def _valid_url(value: str) -> bool:
    try:
        _URL.validate_python(value)
    except ValidationError:
        return False
    return True


# ---------------------------------------------------------------- profile


def build_profile(
    settings: Settings,
    domain: str,
    home_url: str,
    pages: list[dict],
    location_hints: list[str] | None = None,
) -> CompanyProfile:
    """Build and validate a profile, or raise ExtractError(reason, detail)."""
    cfg = settings.config.extract
    pages = sorted(pages, key=lambda p: ROLE_ORDER.get(p["role"], 9))
    total_text = sum(len(p.get("text") or "") for p in pages)
    if not pages or total_text < cfg.min_text_chars:
        raise ExtractError(
            "no_content", f"{total_text} chars of readable text across {len(pages)} pages"
        )

    home = pages[0]
    org = find_org(pages) or {}
    sources: dict[str, str] = {}

    def pick(field: str, *candidates: tuple[str | None, str], ok=bool) -> str | None:
        """First candidate that passes `ok`; an unusable one falls through to the next."""
        for value, source in candidates:
            if value and ok(value):
                sources[field] = source
                return value
        return None

    title = home.get("title") or ""
    published = [
        (_clean_name(_text(org.get("name")), domain), "json-ld"),
        (_clean_name(home.get("site_name"), domain), "og:site_name"),
    ]
    name = pick(
        "name",
        *[(v, src) for v, src in published if v and not _unbacked(v, title, domain)],
        (name_from_title(home.get("title") or "", domain), "title"),
        (domain.split(".")[0].replace("-", " ").title(), "domain"),
        # a keyword-stuffed 200-char JSON-LD name falls back to og:site_name, title...
        ok=lambda v: 2 <= len(v) <= 120,
    )
    description = pick(
        "description",
        (_text(org.get("description")), "json-ld"),
        (home.get("description"), "meta description"),
    )

    all_text = "\n".join(p.get("text") or "" for p in pages)
    meta_text = " ".join(filter(None, [home.get("title"), description]))
    services = find_services(f"{meta_text}\n{all_text}", settings.config.niche.services)
    if services:
        sources["services"] = "text (service words)"

    location = _org_location(org)
    if location:
        sources["location"] = "json-ld"
    else:
        location, src = find_location(all_text, location_hints or [])
        if src:
            sources["location"] = src

    employees = _org_employees(org)
    size_hint, size_n = find_size(all_text)
    if employees:
        sources["employees_estimate"] = "json-ld"
    elif size_n:
        employees = size_n
        sources["employees_estimate"] = "text"
    if size_hint:
        sources["size_hint"] = "text"

    contact = pick(
        "contact_url",
        *[(p["url"], "page") for p in pages if p["role"] == "contact"],
        *[(link, "link") for p in pages for link in p.get("contact_links") or []],
        ok=_valid_url,  # one malformed link must not sink the whole profile
    )

    excerpt = "\n\n".join(
        f"[{p['role']} page]\n{(p.get('text') or '').strip()}" for p in pages if p.get("text")
    )[: cfg.text_excerpt_chars]

    try:
        return CompanyProfile(
            domain=domain,
            name=name,
            home_url=home_url,
            services=services,
            location=location,
            contact_url=contact,
            size_hint=size_hint,
            employees_estimate=employees,
            description=(description or "")[:500] or None,
            text_excerpt=excerpt,
            pages_read=len(pages),
            sources=sources,
        )
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, e["loc"])) + f" ({e['type']})" for e in exc.errors())
        raise ExtractError("extract_invalid", f"invalid: {fields}") from exc
