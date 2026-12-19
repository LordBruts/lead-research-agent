"""An in-memory Twenty CRM for the SEND tests: the REST calls the agent makes, nothing more.

It copies the behaviour checked against the live Twenty v2.73 (2026-12-19):
- batch upsert matches on domainName, after normalising it (no https://, no www., lower
  case); fields not sent are kept, fields sent overwrite;
- a binned (soft-deleted) company does not match: an upsert creates a new one beside it;
- lookups by `domainName.primaryLinkUrl[ilike]:"%d%"`, alone or inside `or(...)`, live
  or within `and(..., deletedAt[is]:NOT_NULL)`; ilike is a case-insensitive substring
  match on the *stored* text, which for a company made by hand is whatever the user typed;
- results come in pages of `limit` (capped by `page_cap`), with `pageInfo.hasNextPage`
  and `endCursor`, continued by `starting_after`;
- unknown fields are a 400, like any field Twenty doesn't have;
- metadata: the company object's fields, and POST /rest/metadata/fields to add one.

Failure switches for the tests:
- `fail_next`: HTTP statuses to answer before behaving; `bad_key`: every call is a 401;
- `reject_domains`: a batch containing one of them is a 400;
- `reject_lookups`: a lookup whose filter mentions one of them is a 400;
- `drop_from_reply`: upserted, but left out of the reply;
- `bin_on_lookup`: binned right after a live lookup returns it (the user, mid-sync).
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from fakesite import _FastServer

STANDARD = ["id", "name", "domainName", "address", "linkedinLink", "annualRevenue", "deletedAt"]


def norm(url: str) -> str:
    d = url.strip().lower().split("://", 1)[-1].split("/", 1)[0]
    return d.removeprefix("www.")


class FakeTwenty:
    KEY = "tk-FAKEKEYFORTESTS0123456789"

    def __init__(self, custom_fields: bool = True):
        from lead_agent.twenty import FIELDS

        self.fields = {name: "TEXT" for name in STANDARD}
        if custom_fields:
            self.fields.update({f.name: f.type for f in FIELDS})
        self.companies: list[dict] = []
        self.fail_next: list[int] = []
        self.reject_domains: set[str] = set()
        self.reject_lookups: set[str] = set()
        self.drop_from_reply: set[str] = set()
        self.bin_on_lookup: set[str] = set()  # binned right after a live lookup finds it
        self.page_cap = 200  # Twenty's own maximum `limit`
        self.bad_key = False
        self.calls: list[tuple[str, str]] = []  # (method, path)
        self.upserts: list[list[dict]] = []  # every batch body received
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def _send(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                body = self._body() if method == "POST" else None
                with fake.lock:
                    fake.calls.append((method, url.path))
                    if fake.fail_next:
                        status = fake.fail_next.pop(0)
                        return self._send(status, {"messages": [f"fake failure {status}"]})
                    if self.headers.get("Authorization") != f"Bearer {fake.KEY}" or fake.bad_key:
                        return self._send(401, {"messages": ["Unauthorized"]})
                    status, data = fake.route(method, url.path, query, body)
                self._send(status, data)

            def do_GET(self):  # noqa: N802
                self._handle("GET")

            def do_POST(self):  # noqa: N802
                self._handle("POST")

            def log_message(self, *args):
                pass

        self.server = _FastServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # ---------------------------------------------------------------- routes

    def route(self, method, path, query, body):
        if method == "GET" and path == "/rest/companies":
            return self._lookup(query)
        if method == "POST" and path == "/rest/batch/companies":
            return self._upsert(body, query.get("upsert") == "true")
        if method == "GET" and path == "/rest/metadata/objects":
            fields = [{"name": n, "type": t, "isActive": True} for n, t in self.fields.items()]
            obj = {"id": "obj-company", "nameSingular": "company", "fields": fields}
            return 200, {"data": [{"id": "obj-note", "nameSingular": "note", "fields": []}, obj]}
        if method == "POST" and path == "/rest/metadata/fields":
            if body["name"] in self.fields:
                return 400, {"messages": ["field already exists"]}
            self.fields[body["name"]] = body["type"]
            return 201, {"data": {"createOneField": {"id": str(uuid.uuid4()), **body}}}
        return 404, {"messages": [f"no route {method} {path}"]}

    def _lookup(self, query):
        flt = query.get("filter", "")
        if any(d in flt for d in self.reject_lookups):
            return 400, {"messages": ["Invalid filter"]}
        binned = "deletedAt[is]:NOT_NULL" in flt
        needles = [n.strip("%").lower() for n in re.findall(r'\[ilike\]:"([^"]*)"', flt)]
        rows = [
            c
            for c in self.companies
            if any(n in c["domainName"]["primaryLinkUrl"].lower() for n in needles)
            and (c["deletedAt"] is not None) == binned
        ]
        start = int(query.get("starting_after", 0))
        size = min(int(query.get("limit", 60)), self.page_cap)
        page = [dict(c) for c in rows[start : start + size]]  # a snapshot, as over HTTP
        for c in rows[start : start + size]:
            if not binned and norm(c["domainName"]["primaryLinkUrl"]) in self.bin_on_lookup:
                c["deletedAt"] = "2026-12-19T00:00:00Z"  # the user bins it mid-sync
        more = start + size < len(rows)
        info = {"hasNextPage": more, "endCursor": str(start + size) if more else None}
        return 200, {"data": {"companies": page}, "totalCount": len(rows), "pageInfo": info}

    def _upsert(self, records, upsert):
        self.upserts.append(records)
        for rec in records:
            if unknown := set(rec) - set(self.fields):
                return 400, {"messages": [f"unknown fields: {sorted(unknown)}"]}
            if norm(rec["domainName"]["primaryLinkUrl"]) in self.reject_domains:
                return 400, {"messages": ["Invalid value for field fitReason"]}
        out = []
        for rec in records:
            domain = norm(rec["domainName"]["primaryLinkUrl"])
            rec = {**rec, "domainName": {**rec["domainName"], "primaryLinkUrl": domain}}
            live = self.live(domain)
            if live and upsert:
                live.update(rec)
                out.append(live)
            elif live:
                return 400, {"messages": ["duplicate domainName"]}
            else:
                new = {"id": str(uuid.uuid4()), "deletedAt": None, **rec}
                self.companies.append(new)
                out.append(new)
        dropped = self.drop_from_reply
        out = [c for c in out if norm(c["domainName"]["primaryLinkUrl"]) not in dropped]
        return 201, {"data": {"createCompanies": out}}

    # ---------------------------------------------------------------- helpers

    def live(self, domain: str) -> dict | None:
        return next(
            (
                c
                for c in self.companies
                if norm(c["domainName"]["primaryLinkUrl"]) == norm(domain)
                and c["deletedAt"] is None
            ),
            None,
        )

    def add(self, domain: str, **fields) -> dict:
        """A company the user already has, made by hand: its domain is stored exactly as
        typed (`https://www.Example.com/`), unlike one made through an upsert."""
        row = {
            "id": str(uuid.uuid4()),
            "deletedAt": None,
            "domainName": {"primaryLinkUrl": domain},
            **fields,
        }
        self.companies.append(row)
        return row

    def bin(self, domain: str) -> None:
        self.live(domain)["deletedAt"] = "2026-12-19T00:00:00Z"

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> FakeTwenty:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
