"""A small client for the self-hosted Twenty CRM's REST API: the SEND stage's transport.

What it relies on (checked against the live Twenty v2.73 on 2026-12-19):
- POST /rest/batch/companies?upsert=true creates or updates up to 100 companies,
  matched on domainName. Twenty normalises the domain first (https://, www. and case
  are ignored), so one company can never be created twice.
- A matched upsert overwrites every field it is sent and keeps the ones it isn't sent:
  for a company already in Twenty, send only our own fields and the user's edits stay.
- A company in Twenty's bin does NOT block an upsert: a new one is created beside it.
  So binned domains are looked up first (filter deletedAt[is]:NOT_NULL) and skipped.
- GET /rest/companies?filter=or(domainName.primaryLinkUrl[ilike]:"%d%",...) looks up many
  at once, whatever form the domain was typed in (see `find`).
- The delete flag is `soft_delete`; an unknown parameter is ignored, and the default
  is a permanent delete. (We never delete; the tests' clean-up does.)
- 100 API calls a minute, with no rate-limit headers: we pace ourselves.

Errors carry `stage_wide`, as in llm.py: True means stop sending for now (Twenty is
down, the key is wrong, the custom fields are missing); False means only this record.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .llm import _parse_retry_after
from .settings import Settings


class TwentyError(Exception):
    kind = "twenty_error"
    stage_wide = True


class NotConfigured(TwentyError):
    kind = "not_configured"


class AuthFailed(TwentyError):
    kind = "auth_failed"


class Unavailable(TwentyError):
    kind = "unavailable"


class Unexpected(TwentyError):
    """Twenty answered in a shape we don't understand: stop rather than guess."""

    kind = "unexpected_reply"


class Rejected(TwentyError):
    """HTTP 400: Twenty refused what we sent. Only this record (or batch) is at fault."""

    kind = "rejected"
    stage_wide = False


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str
    label: str
    description: str
    options: tuple[tuple[str, str, str], ...] = ()  # (value, label, colour)

    def body(self, object_id: str) -> dict:
        body: dict[str, Any] = {
            "objectMetadataId": object_id,
            "type": self.type,
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "isNullable": True,
        }
        if self.type == "NUMBER":
            body["settings"] = {"decimals": 0, "type": "number"}
        if self.options:
            body["options"] = [
                {"value": v, "label": label, "color": colour, "position": i}
                for i, (v, label, colour) in enumerate(self.options)
            ]
        return body


SOURCE = "Set by lead-research-agent."
BANDS = {"good": "FIT_GOOD", "partial": "FIT_PARTIAL", "poor": "FIT_POOR"}
CONFIDENCE = {"low": "CONF_LOW", "medium": "CONF_MEDIUM", "high": "CONF_HIGH"}

# The custom Company fields `lead-agent twenty setup` creates (approved 2026-12-19).
FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("fitScore", "NUMBER", "Fit score", f"AI fit score 0-100 for the brief. {SOURCE}"),
    FieldSpec(
        "fitBand",
        "SELECT",
        "Fit band",
        f"good 80-100, partial 50-79, poor 0-49. {SOURCE}",
        (
            (BANDS["good"], "Good", "green"),
            (BANDS["partial"], "Partial", "yellow"),
            (BANDS["poor"], "Poor", "gray"),
        ),
    ),
    FieldSpec("fitReason", "TEXT", "Fit reason", f"The AI's two-line reason. {SOURCE}"),
    FieldSpec(
        "fitConfidence",
        "SELECT",
        "Confidence",
        f"How sure the AI was, given what the website states. {SOURCE}",
        (
            (CONFIDENCE["low"], "Low", "gray"),
            (CONFIDENCE["medium"], "Medium", "blue"),
            (CONFIDENCE["high"], "High", "green"),
        ),
    ),
    FieldSpec(
        "staffCount",
        "NUMBER",
        "Employees",
        "Staff count from the company's own structured data (JSON-LD); blank when it "
        f"publishes none. Figures in page text are not used. {SOURCE}",
    ),
    FieldSpec("leadRun", "TEXT", "Lead run", f"The run and brief that scored it. {SOURCE}"),
    FieldSpec("lastScoredAt", "DATE_TIME", "Last scored", f"When it was last scored. {SOURCE}"),
)

LOOKUP_FIELDS = "id,name,domainName,deletedAt"
LOOKUP_CHUNK = 25  # domains per lookup call: keeps the URL short
LOOKUP_PAGE = 200  # Twenty's maximum `limit` (its spec, v2.73.0)
MAX_LOOKUP_PAGES = 20  # a runaway guard: 25 domains never need 4,000 rows


def _sleep(seconds: float) -> None:
    """Every wait (pacing, backoff) goes through here, so tests can skip and count them."""
    time.sleep(seconds)


def norm_domain(url: str) -> str:
    """The form Twenty stores and matches a domain in: no scheme, no www., lower case."""
    d = url.strip().lower()
    d = d.split("://", 1)[-1]
    d = d.split("/", 1)[0]
    return d.removeprefix("www.")


class Twenty:
    """One client per sync. Paces calls and retries what is safe to retry.

    Every call here is safe to repeat: lookups read, and an upsert matched on domain
    gives the same result twice, so a timeout can be retried without a duplicate.
    """

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not settings.twenty_api_key:
            raise NotConfigured("TWENTY_API_KEY is not set in .env")
        self.cfg = settings.config.twenty
        self.base = settings.twenty_url
        key = settings.twenty_api_key.get_secret_value()
        self.client = client or httpx.Client(timeout=settings.config.agent.http_timeout_s)
        self.headers = {"Authorization": f"Bearer {key}"}
        self._last = 0.0
        self.calls = 0

    def close(self) -> None:
        self.client.close()

    # ------------------------------------------------------------ transport

    def _pace(self) -> None:
        wait = self._last + self.cfg.min_interval_s - time.monotonic()
        if wait > 0:
            _sleep(wait)
        self._last = time.monotonic()

    def request(self, method: str, path: str, **kw) -> Any:
        """Send one call; return its JSON body. Raises a TwentyError on failure."""
        problem = ""
        for attempt in range(1, self.cfg.max_attempts_per_call + 1):
            self._pace()
            self.calls += 1
            try:
                resp = self.client.request(method, self.base + path, headers=self.headers, **kw)
            except httpx.TransportError as exc:  # down, refused, timed out
                problem, wait = f"{type(exc).__name__}: {exc}", None
            else:
                if resp.status_code in (401, 403):
                    raise AuthFailed(
                        f"Twenty refused the API key (HTTP {resp.status_code}); "
                        "check TWENTY_API_KEY in .env"
                    )
                if resp.status_code == 400:
                    raise Rejected(f"HTTP 400: {_message(resp)}")
                if resp.status_code == 429 or resp.status_code >= 500:
                    problem = f"HTTP {resp.status_code}: {_message(resp)}"
                    wait = _parse_retry_after(resp.headers.get("Retry-After"))
                elif resp.status_code >= 300:
                    raise Unexpected(f"HTTP {resp.status_code} from {path}: {_message(resp)}")
                else:
                    try:
                        return resp.json()
                    except ValueError as exc:
                        raise Unexpected(f"{path} did not return JSON") from exc
            if attempt == self.cfg.max_attempts_per_call:
                break
            delay = min(self.cfg.max_backoff_s, 2.0 ** (attempt - 1)) if wait is None else wait
            if delay > self.cfg.max_backoff_s:  # asked to wait longer than we will: later
                problem += f" (Retry-After {delay:.0f}s)"
                break
            _sleep(delay)
        raise Unavailable(f"Twenty unavailable at {self.base}: {problem}")

    # ------------------------------------------------------------ companies

    def find(self, domains: list[str], binned: bool = False) -> dict[str, dict]:
        """Companies with these domains, live or (binned=True) in the bin, by domain.

        Twenty's `[in]` filter compares the stored text exactly, and a company typed in by
        hand may be stored as `https://www.Example.com/` (checked live 2026-12-19: `[in]`
        with `stripe.com` finds Stripe, `https://stripe.com` does not). So each domain is
        matched case-insensitively as a substring (`ilike`), and only rows whose
        normalised domain is one we asked for are kept: extra matches cost nothing.
        """
        wanted = {norm_domain(d) for d in domains}
        found: dict[str, dict] = {}
        keys = sorted(wanted)
        for start in range(0, len(keys), LOOKUP_CHUNK):
            chunk = keys[start : start + LOOKUP_CHUNK]
            parts = [f"domainName.primaryLinkUrl[ilike]:{json.dumps(f'%{d}%')}" for d in chunk]
            flt = parts[0] if len(parts) == 1 else f"or({','.join(parts)})"
            if binned:
                flt = f"and({flt},deletedAt[is]:NOT_NULL)"
            for key, row in _by_domain(self._all_pages(flt)).items():
                if key in wanted:
                    found[key] = row
        return found

    def _all_pages(self, flt: str) -> list:
        """Every company matching a filter, following Twenty's page cursor."""
        rows: list = []
        params: dict[str, Any] = {
            "filter": flt,
            "depth": 0,
            "limit": LOOKUP_PAGE,
            "fields": LOOKUP_FIELDS,
        }
        for _ in range(MAX_LOOKUP_PAGES):
            body = self.request("GET", "/rest/companies", params=params)
            page = _path(body, "data", "companies")
            if not isinstance(page, list):
                raise Unexpected("company lookup: no data.companies list")
            rows += page
            info = body.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return rows
            if not info.get("endCursor"):
                raise Unexpected("company lookup: more pages but no endCursor")
            params["starting_after"] = info["endCursor"]
        raise Unexpected(f"company lookup: more than {MAX_LOOKUP_PAGES} pages")

    def upsert(self, records: list[dict]) -> dict[str, str]:
        """Create or update these companies (matched on domain). Returns {domain: id}."""
        body = self.request(
            "POST",
            "/rest/batch/companies",
            params={"upsert": "true", "depth": 0},
            json=records,
        )
        rows = _path(body, "data", "createCompanies")
        if not isinstance(rows, list):
            raise Unexpected("batch upsert: no data.createCompanies list")
        return {d: row["id"] for d, row in _by_domain(rows).items()}

    # ------------------------------------------------------------ custom fields

    def company_object(self) -> dict:
        body = self.request("GET", "/rest/metadata/objects")
        objects = body.get("data") if isinstance(body, dict) else None
        if isinstance(objects, dict):
            objects = objects.get("objects")
        for obj in objects if isinstance(objects, list) else []:
            if isinstance(obj, dict) and obj.get("nameSingular") == "company":
                return obj
        raise Unexpected("Twenty's metadata has no company object")

    def field_problems(self) -> tuple[str, list[FieldSpec], list[str]]:
        """(company object id, fields missing, fields present with the wrong type)."""
        obj = self.company_object()
        have = {
            f.get("name"): f
            for f in obj.get("fields") or []
            if isinstance(f, dict) and f.get("isActive", True)
        }
        missing = [spec for spec in FIELDS if spec.name not in have]
        wrong = [
            f"{spec.name} is {have[spec.name].get('type')}, expected {spec.type}"
            for spec in FIELDS
            if spec.name in have and have[spec.name].get("type") != spec.type
        ]
        return obj["id"], missing, wrong

    def require_fields(self) -> None:
        _, missing, wrong = self.field_problems()
        if wrong:
            raise NotConfigured("custom fields have the wrong type: " + "; ".join(wrong))
        if missing:
            names = ", ".join(s.name for s in missing)
            raise NotConfigured(
                f"Twenty is missing custom fields ({names}): run `lead-agent twenty setup`"
            )

    def setup_fields(self) -> list[str]:
        """Create any missing custom field. Never changes or deletes an existing one."""
        object_id, missing, wrong = self.field_problems()
        if wrong:
            raise NotConfigured(
                "won't change existing fields; fix or delete them in Twenty first: "
                + "; ".join(wrong)
            )
        for spec in missing:
            self.request("POST", "/rest/metadata/fields", json=spec.body(object_id))
        return [spec.name for spec in missing]


def _by_domain(rows: list) -> dict[str, dict]:
    """Company rows keyed by normalised domain; rows without an id or domain are dropped."""
    out = {}
    for row in rows:
        url = _path(row, "domainName", "primaryLinkUrl")
        if isinstance(url, str) and url and isinstance(row.get("id"), str):
            out[norm_domain(url)] = row
    return out


def _path(data: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _message(resp: httpx.Response) -> str:
    """Twenty's error text, short. (Scrubbed by the caller before it is stored.)"""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(body, dict):
        msgs = body.get("messages") or body.get("message") or body.get("error")
        if isinstance(msgs, list):
            msgs = "; ".join(str(m) for m in msgs)
        return str(msgs)[:300]
    return str(body)[:200]
