"""Tiny local web servers that play made-up company websites for the crawler tests.

Each FakeSite runs on its own 127.0.0.1 port (so each has its own robots.txt) and
records every path requested, which lets a test prove a page was NEVER fetched.
All firms here are invented; no real company data is used in tests.
"""

from __future__ import annotations

import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

Route = tuple[int, dict[str, str], str]  # status, headers, body


class _FastServer(ThreadingHTTPServer):
    """HTTPServer.server_bind() does a reverse-DNS lookup (socket.getfqdn), which took
    ~3 s per server on macOS. We never need the server's FQDN, so skip it."""

    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def html(title: str, body: str, jsonld: dict | None = None, head: str = "") -> str:
    ld = f'<script type="application/ld+json">{json.dumps(jsonld)}</script>' if jsonld else ""
    return (
        f"<!doctype html><html><head><title>{title}</title>{head}{ld}</head>"
        f"<body>{body}</body></html>"
    )


def page(body: str, status: int = 200, **headers: str) -> Route:
    return status, {"Content-Type": "text/html; charset=utf-8", **headers}, body


def text(body: str, status: int = 200) -> Route:
    return status, {"Content-Type": "text/plain"}, body


class FakeSite:
    def __init__(self, routes: dict[str, Route]):
        self.routes = routes
        self.requested: list[str] = []
        self.posted: list[tuple[str, dict, dict]] = []  # (path, headers, JSON body)
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                site.requested.append(self.path)
                route = site.route_for(self.path)
                # A route may be a function of the request path: a fake search API.
                self._answer(route(self.path) if callable(route) else route)

            def do_POST(self):  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode() if length else ""
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = {"_raw": raw}
                site.requested.append(self.path)
                site.posted.append((self.path, dict(self.headers), body))
                route = site.route_for(self.path)
                # A route may be a function of the request body: a fake API.
                self._answer(route(body) if callable(route) else route)

            def _answer(self, route):
                status, headers, body = route
                data = body.encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):  # keep test output quiet
                pass

        self.server = _FastServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def route_for(self, path: str):
        """Exact path first, then the longest route ending in '*' that prefixes it."""
        if path in self.routes:
            return self.routes[path]
        prefixes = [k for k in self.routes if k.endswith("*") and path.startswith(k[:-1])]
        if prefixes:
            return self.routes[max(prefixes, key=len)]
        return 404, {"Content-Type": "text/html"}, "<h1>Not found</h1>"

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def key(self) -> str:
        """The crawler's site key for this server (host:port)."""
        return self.base.split("://", 1)[1]

    def __enter__(self) -> FakeSite:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- made-up firms

LOREM = (
    "We keep small and medium businesses running with friendly, fast IT support. "
    "Our help desk answers within minutes, and our engineers fix problems remotely "
    "or on site. We look after Microsoft 365, backup and disaster recovery, cyber "
    "security and networking for offices across the region. "
) * 3

BRINDLEWOOD_LD = {
    "@context": "https://schema.org",
    "@type": "LocalBusiness",
    "name": "Brindlewood IT Support Ltd",
    "description": "Managed IT services and IT support for small businesses.",
    "address": {
        "@type": "PostalAddress",
        "addressLocality": "Manchester",
        "postalCode": "M1 2AB",
        "addressCountry": "GB",
    },
    "numberOfEmployees": {"@type": "QuantitativeValue", "value": 22},
}


def brindlewood_routes(robots: str = "User-agent: *\nDisallow: /contact\n") -> dict[str, Route]:
    """A normal, readable firm. Its robots.txt forbids /contact by default."""
    return {
        "/robots.txt": text(robots),
        "/": page(
            html(
                "Brindlewood IT | Managed IT Support in Manchester",
                f"<nav><a href='/about'>About us</a> <a href='/services'>Services</a> "
                f"<a href='/contact'>Contact</a></nav>"
                f"<h1>IT support that answers</h1><p>{LOREM}</p>",
                BRINDLEWOOD_LD,
            )
        ),
        "/about": page(
            html(
                "About | Brindlewood IT",
                f"<p>We are a team of 18 engineers based in Manchester. {LOREM}</p>",
            )
        ),
        "/services": page(
            html(
                "Services | Brindlewood IT",
                "<p>Managed services, cyber security, VoIP phone systems.</p>",
            )
        ),
        "/contact": page(html("Contact | Brindlewood IT", "<p>Call us.</p>")),
    }


# A short business homepage that trafilatura's article extractor tends to discard,
# and whose "Contact" link points back at the homepage itself.
SHORT_HOME = html(
    "Fernhollow IT | IT Services for Small Businesses",
    "<header><a href='/#contact'>Contact</a></header><h1>IT services for small businesses</h1>"
    "<ul><li>Help desk support</li><li>Microsoft 365</li><li>Backups</li></ul>"
    "<p>Friendly local IT support for offices of 5 to 50 people.</p>",
)


# A JavaScript-only homepage (made-up agency): the text exists only after the script runs.
JS_ONLY_HOME = (
    "<!doctype html><html><head><title>Quillfeather Agency</title></head><body>"
    "<div id='root'></div><script>document.getElementById('root').innerHTML = "
    "'<h1>Quillfeather Agency</h1><p>' + 'We are a B2B marketing agency offering SEO, "
    "PPC and content marketing for software companies. '.repeat(8) + '</p>';</script>"
    "</body></html>"
)
