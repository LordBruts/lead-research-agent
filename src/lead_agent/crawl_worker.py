"""READ stage, the Scrapy side. Runs in its own process:

    python -m lead_agent.crawl_worker <input.json> <output.json>

Why a separate process: Scrapy runs on Twisted's reactor, which can only be started once
per Python process. Running each crawl as a child process keeps the CLI and the tests
free of that limit, and a crash in the crawler can't take the pipeline down with it.

Input:  {"sites": [{"domain", "home_url"}], "options": {...}}  (built by crawl.py)
Output: {"pages": [...], "outcomes": {domain: {"state", "reason", "detail"}}, "stats": {}}

Politeness, as CLAUDE.md requires:
* robots.txt is always obeyed, and stricter than Scrapy's default: if robots.txt can't
  be fetched because of a server error, a 429 or a network error, the site is treated
  as "disallow everything" (RFC 9309, section 2.3.1.4).
* One request at a time per site (www. and bare domain share one queue), a fixed
  delay AutoThrottle can only raise, no cookies, an honest user agent.
* A block (401/403/418/429/503 or a bot-challenge page) on ANY page skips the whole site:
  its pages are discarded and nothing more is requested from it (sub-pages are fetched
  one after another, each only once the previous one finished). Nothing here retries
  around a block, rotates identities or solves CAPTCHAs.
* When a real browser renders a page, every request the page itself makes is checked
  too (see _browser_request_filter).
"""

from __future__ import annotations

import json
import logging
import sys
import warnings
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

warnings.filterwarnings("ignore", message=".*SOCKS support.*")  # urllib3 notice via trafilatura

import extruct  # noqa: E402
import scrapy  # noqa: E402
import trafilatura  # noqa: E402
from scrapy.crawler import CrawlerProcess  # noqa: E402
from scrapy.downloadermiddlewares.robotstxt import RobotsTxtMiddleware  # noqa: E402
from scrapy.exceptions import IgnoreRequest  # noqa: E402
from scrapy.spidermiddlewares.httperror import HttpError  # noqa: E402
from scrapy.utils.misc import build_from_crawler  # noqa: E402
from scrapy_playwright.page import PageMethod  # noqa: E402
from twisted.internet.defer import Deferred  # noqa: E402

from .domains import site_key  # noqa: E402

logger = logging.getLogger(__name__)

DISALLOW_ALL = b"User-agent: *\nDisallow: /\n"

# Phrases that only appear on bot-challenge / CAPTCHA wall pages (Cloudflare, PerimeterX,
# DataDome...). A normal contact form with reCAPTCHA must NOT count, so plain
# "recaptcha" is deliberately not in this list.
CHALLENGE_MARKERS = (
    "cf-chl-",
    "/cdn-cgi/challenge-platform",
    "<title>just a moment...</title>",
    "attention required! | cloudflare",
    "px-captcha",
    "captcha-delivery.com",
    "verify you are human",
)

SKIP_EXTENSIONS = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".webp",
    ".zip",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".mp4",
    ".mp3",
)

# Exception class name -> skip reason, for failures that happen before any page arrives.
# Scrapy 2.20 raises its own names (scrapy.exceptions: CannotResolveHostError and so on)
# where older versions passed Twisted's through, so both sets are listed. A name missing
# here turns a dead site into "crawl_error", or, if its robots.txt failed, into
# "robots_disallowed" (Poland trial, 2026-12-27: 9 dead sites labelled as robots).
NETWORK_REASONS = {
    "CannotResolveHostError": "dns_error",
    "DownloadTimeoutError": "timeout",
    "DownloadConnectionRefusedError": "connection_error",
    "DownloadFailedError": "connection_error",
    "ResponseDataLossError": "connection_error",
    "DNSLookupError": "dns_error",
    "TimeoutError": "timeout",
    "TCPTimedOutError": "timeout",
    "ConnectionRefusedError": "connection_error",
    "ConnectError": "connection_error",
    "ConnectionLost": "connection_error",
    "ConnectionDone": "connection_error",
    "ResponseNeverReceived": "connection_error",
    "ResponseFailed": "connection_error",
    "SSLError": "connection_error",
    "Error": "connection_error",  # OpenSSL.SSL.Error
}


# ---------------------------------------------------------------- robots.txt, strict


class StrictRobotsTxtMiddleware(RobotsTxtMiddleware):
    """Scrapy's robots.txt middleware, but an unreachable robots.txt means "keep out".

    Scrapy's default treats a robots.txt that answers 5xx (it parses the error page) or
    fails to download as "allow everything". RFC 9309 says a server or network error
    must be treated as complete disallow. We also treat 429 that way: the site is
    asking us to slow down. 404 and other 4xx still mean "no rules", as the RFC says.
    """

    # The live instance, so the browser's request filter can consult the same rules.
    active: StrictRobotsTxtMiddleware | None = None

    def __init__(self, crawler):
        super().__init__(crawler)
        StrictRobotsTxtMiddleware.active = self

    def allows(self, url: str) -> bool | None:
        """True/False if robots.txt for this URL's host is loaded; None if not checked yet."""
        parser = self._parsers.get(urlsplit(url).netloc)
        if parser is None or isinstance(parser, Deferred):
            return None
        return bool(parser.allowed(url, self._robotstxt_useragent))

    def _note(self, netloc: str, why: str) -> None:
        spider = self.crawler.spider
        if spider is not None and hasattr(spider, "robots_unavailable"):
            spider.robots_unavailable[netloc] = why

    async def _parse_robots(self, response, netloc, request):  # type: ignore[override]
        if response.status >= 500 or response.status == 429:
            self._note(netloc, f"HTTP {response.status}")
            response = response.replace(body=DISALLOW_ALL)
        await super()._parse_robots(response, netloc, request)

    def _robots_error(self, exc, netloc, request):  # type: ignore[override]
        # EVERY failure means keep out, IgnoreRequest included: Scrapy raises that for a
        # robots.txt redirect loop ("max redirections reached"), and the parent class
        # would turn it into "no rules at all" (review finding, 2026-12-18).
        self._note(netloc, type(exc).__name__)
        logger.warning("robots.txt for %s unreachable (%r): disallowing the site", netloc, exc)
        rp = build_from_crawler(self._parserimpl, self.crawler, DISALLOW_ALL)
        rp_dfd = self._parsers[netloc]
        self._parsers[netloc] = rp
        rp_dfd.callback(rp)


# ---------------------------------------------------------------- the spider


class SiteSpider(scrapy.Spider):
    name = "lead_sites"

    def __init__(self, sites: list[dict], options: dict, **kwargs):
        super().__init__(**kwargs)
        self.sites = sites
        self.home_by_domain = {s["domain"]: s["home_url"] for s in sites}
        self.opt = options
        self.pages: list[dict] = []
        self.outcomes: dict[str, dict] = {}
        self.robots_unavailable: dict[str, str] = {}
        self.blocked: set[str] = set()  # sites that blocked us; never asked again

    async def start(self):
        for site in self.sites:
            yield self._request(site["home_url"], site["domain"], "home", self.parse_home)

    def _request(self, url, domain, role, callback, playwright=False, meta=None):
        # download_slot = the site, not the hostname: www.x.com and x.com share one queue,
        # so "one request at a time per site" holds across both.
        m = {"domain": domain, "role": role, "download_slot": domain, **(meta or {})}
        if playwright:
            m.update(
                playwright=True,
                # Scrapy's cache keys requests by method + URL + body, not by this flag,
                # so a browser re-fetch would be served the cached plain-HTTP page and
                # the browser would never run (seen 2026-12-18). Never cache these.
                dont_cache=True,
                # Wait for the page's own load event, then give client-side rendering a
                # moment. Bounded: navigation itself times out at download_timeout_s.
                playwright_page_goto_kwargs={"wait_until": "load"},
                playwright_page_methods=[PageMethod("wait_for_timeout", 1500)],
            )
        # Home requests bypass Scrapy's duplicate filter: if one firm's site redirects to
        # another firm's homepage, the filter would otherwise drop it with no callback,
        # and we'd lose the real reason (redirected_away).
        return scrapy.Request(
            url,
            callback=callback,
            errback=self.on_error,
            meta=m,
            dont_filter=playwright or role == "home",
        )

    # ------------------------------------------------------------ home page

    def parse_home(self, response):
        domain = response.meta["domain"]
        if site_key(response.url) != site_key(self._home_of(domain)):
            return self._skip(domain, "redirected_away", f"home redirects to {response.url}")
        if not self._is_html(response):
            ctype = response.headers.get(b"Content-Type", b"").decode(errors="replace")
            return self._skip(domain, "not_html", ctype or "no Content-Type")

        page = self._page(response)
        if self._is_challenge(response.text, page["text"]):
            return self._skip(domain, "blocked", "bot-challenge page; not bypassed")

        thin = len(page["text"]) < self.opt["playwright_min_text_chars"]
        if thin and self.opt["use_playwright"] and not response.meta.get("playwright"):
            # Almost no text over plain HTTP: probably a JavaScript-only site. Try once
            # with a real browser, keeping this version in case that fails.
            yield self._request(
                response.url,
                domain,
                "home",
                self.parse_home,
                playwright=True,
                meta={"http_version": page},
            )
            return

        self._keep(page)
        self.outcomes[domain] = {"state": "read", "reason": None, "detail": None}
        yield from self._next_subpage(
            domain, self._pick_links(response, domain), bool(response.meta.get("playwright"))
        )

    def _next_subpage(self, domain: str, queue: list, use_browser: bool):
        """Request the next sub-page, unless the site has blocked us meanwhile."""
        if queue and domain not in self.blocked:
            role, url = queue[0]
            yield self._request(
                url,
                domain,
                role,
                self.parse_page,
                playwright=use_browser,
                meta={"queue": list(queue[1:])},
            )

    def parse_page(self, response):
        """Sub-pages (contact, about, services): kept if HTML and still on the same site."""
        domain = response.meta["domain"]
        if domain in self.blocked:
            return
        if self._is_html(response) and site_key(response.url) == site_key(self._home_of(domain)):
            page = self._page(response)
            if self._is_challenge(response.text, page["text"]):
                self._block(domain, f"bot-challenge page at {response.url}; not bypassed")
                return
            self._keep(page)
        yield from self._next_subpage(
            domain, response.meta.get("queue", []), bool(response.meta.get("playwright"))
        )

    # ------------------------------------------------------------ errors

    def on_error(self, failure):
        request = failure.request
        domain, role = request.meta["domain"], request.meta["role"]
        if domain in self.blocked:
            return  # already skipped as blocked; this is one of its dropped requests
        reason, detail = self._classify(failure, request)
        if reason == "blocked":
            # A block anywhere (home, sub-page, browser retry) skips the whole site.
            return self._block(domain, detail if role == "home" else f"{detail} at {request.url}")
        if role != "home":
            # Any other sub-page failure doesn't sink the site; note it and move on.
            self.outcomes.setdefault(domain, {}).setdefault("page_errors", []).append(
                f"{request.url}: {reason} {detail}".strip()
            )
            return self._next_subpage(
                domain, request.meta.get("queue", []), bool(request.meta.get("playwright"))
            )
        if request.meta.get("playwright") and "http_version" in request.meta:
            # The browser retry failed: fall back to the thin HTTP version we already had.
            self._keep(request.meta["http_version"])
            self.outcomes[domain] = {
                "state": "read",
                "reason": None,
                "detail": f"browser fetch failed ({reason}: {detail}); used plain HTTP page",
            }
            return
        self._skip(domain, reason, detail)

    def _classify(self, failure, request) -> tuple[str, str]:
        exc = failure.value
        if failure.check(HttpError):
            status = exc.response.status
            # 418 "I'm a teapot" is a common anti-bot reply (seen 2026-12-18).
            if status in (401, 403, 418, 429, 503):
                return "blocked", f"HTTP {status}"
            return "http_error", f"HTTP {status}"
        if failure.check(IgnoreRequest) and "robots.txt" in str(exc):
            netloc = urlsplit(request.url).netloc
            why = self.robots_unavailable.get(netloc)
            if why is None:
                return "robots_disallowed", "robots.txt disallows this page"
            if why in NETWORK_REASONS:
                return NETWORK_REASONS[why], f"site unreachable ({why})"
            return "robots_disallowed", f"robots.txt unavailable ({why}): treated as disallow-all"
        name = type(exc).__name__
        return NETWORK_REASONS.get(name, "crawl_error"), f"{name}: {exc}"[:300]

    # ------------------------------------------------------------ helpers

    def _home_of(self, domain: str) -> str:
        return self.home_by_domain[domain]

    def _skip(self, domain: str, reason: str, detail: str):
        self.outcomes[domain] = {"state": "skipped", "reason": reason, "detail": detail}
        return None

    def _block(self, domain: str, detail: str):
        """Skip the site as blocked, keeping any sub-page notes already gathered."""
        self.blocked.add(domain)
        notes = self.outcomes.get(domain, {}).get("page_errors", [])
        self.outcomes[domain] = {
            "state": "skipped",
            "reason": "blocked",
            "detail": detail[:300],
            **({"page_errors": notes} if notes else {}),
        }
        return None

    def _keep(self, page: dict) -> None:
        self.pages.append(page)

    @staticmethod
    def _is_html(response) -> bool:
        ctype = response.headers.get(b"Content-Type", b"").decode(errors="replace").lower()
        return "html" in ctype or (not ctype and hasattr(response, "text"))

    @staticmethod
    def _is_challenge(html: str, text: str) -> bool:
        head = html[:20_000].lower()
        return len(text) < 500 and any(m in head for m in CHALLENGE_MARKERS)

    def _page(self, response) -> dict:
        html = response.text
        text = (
            trafilatura.extract(
                html,
                url=response.url,
                include_comments=False,
                include_tables=True,
                favor_recall=True,
                deduplicate=True,
            )
            or ""
        )
        if len(text) < self.opt["playwright_min_text_chars"]:
            # trafilatura's main-content extractor is tuned for articles and can discard
            # a short business homepage outright ("discarding data", seen 2026-12-18).
            # Fall back to all visible text, still cleaned of scripts and styles.
            fallback = trafilatura.html2txt(html, clean=True) or ""
            if len(fallback) > len(text):
                text = fallback
        try:
            jsonld = extruct.extract(
                html, base_url=response.url, syntaxes=["json-ld"], errors="ignore"
            ).get("json-ld", [])
        except Exception:  # noqa: BLE001 - broken markup must not lose the page
            jsonld = []
        sel = response.selector
        meta = {
            "title": (sel.css("title::text").get() or "").strip(),
            "site_name": sel.css('meta[property="og:site_name"]::attr(content)').get(),
            "description": sel.css('meta[name="description"]::attr(content)').get()
            or sel.css('meta[property="og:description"]::attr(content)').get(),
        }
        # Links labelled "contact" that lead somewhere else on the site. A "Contact" link
        # pointing at this same page or the homepage (e.g. href="/#contact") is not a
        # contact page (seen 2026-12-18), so it is left out.
        here = {
            urldefrag(response.url)[0].rstrip("/"),
            self._home_of(response.meta["domain"]).rstrip("/"),
        }
        contact_links = sorted(
            {
                link
                for a in sel.css("a[href]")
                if "contact"
                in (a.attrib.get("href", "") + " ".join(a.css("::text").getall())).lower()
                and (link := urldefrag(response.urljoin(a.attrib["href"]))[0]).startswith("http")
                and link.rstrip("/") not in here
                # a "Contact" link to a social page or form host isn't this firm's page
                and site_key(link) == site_key(response.url)
            }
        )[:5]
        return {
            "domain": response.meta["domain"],
            "url": response.url,
            "status": response.status,
            "fetched_with": "playwright" if response.meta.get("playwright") else "http",
            "role": response.meta["role"],
            "text": text[: self.opt["max_text_chars_per_page"]],
            "jsonld": jsonld,
            "contact_links": contact_links,
            **{k: (v or "").strip()[:500] or None for k, v in meta.items()},
        }

    def _pick_links(self, response, domain: str) -> list[tuple[str, str]]:
        """Best internal link per role (contact, about, services), shortest path first."""
        home_key = site_key(response.url)
        best: dict[str, str] = {}
        for a in response.css("a[href]"):
            url = urldefrag(response.urljoin(a.attrib["href"]))[0]
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or site_key(url) != home_key:
                continue
            path = parts.path.lower().rstrip("/")
            if not path or path.endswith(SKIP_EXTENSIONS):
                continue
            label = f"{path} {' '.join(a.css('::text').getall()).lower()}"
            for role, words in self.opt["follow_links"].items():
                if role in best and len(urlsplit(best[role]).path) <= len(parts.path):
                    continue
                if any(w in label for w in words):
                    best[role] = url
        ordered = [(r, best[r]) for r in ("contact", "about", "services") if r in best]
        seen, picked = {urldefrag(response.url)[0]}, []
        for role, url in ordered:
            if url not in seen:
                seen.add(url)
                picked.append((role, url))
        return picked[: self.opt["max_pages_per_site"] - 1]


# ---------------------------------------------------------------- process wiring


def scrapy_settings(opt: dict) -> dict:
    settings = {
        "USER_AGENT": opt["user_agent"],
        "ROBOTSTXT_OBEY": True,
        "ROBOTSTXT_USER_AGENT": opt["user_agent"].split("/")[0],
        "DOWNLOADER_MIDDLEWARES": {
            "scrapy.downloadermiddlewares.robotstxt.RobotsTxtMiddleware": None,
            "lead_agent.crawl_worker.StrictRobotsTxtMiddleware": 100,
        },
        "DOWNLOAD_DELAY": opt["download_delay_s"],
        # 0: Scrapy's default varies the delay by +-50%, so 1.5 s could become 0.75 s.
        # (Scrapy 2.20 name; RANDOMIZE_DOWNLOAD_DELAY is deprecated.)
        "DOWNLOAD_DELAY_JITTER": 0,
        "AUTOTHROTTLE_ENABLED": True,
        "AUTOTHROTTLE_START_DELAY": opt["download_delay_s"],
        "AUTOTHROTTLE_MAX_DELAY": 30,
        "AUTOTHROTTLE_TARGET_CONCURRENCY": 1.0,
        "CONCURRENT_REQUESTS": opt["concurrent_sites"],
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "DOWNLOAD_TIMEOUT": opt["download_timeout_s"],
        "DOWNLOAD_MAXSIZE": opt["max_page_bytes"],
        "DNS_TIMEOUT": 10,
        "RETRY_TIMES": 1,
        # 429 and 503 are not retried: they mean "back off", and we do.
        "RETRY_HTTP_CODES": [500, 502, 504, 522, 524, 408],
        "COOKIES_ENABLED": False,
        "TELNETCONSOLE_ENABLED": False,
        # Home (0) -> browser re-fetch of home (1) -> sub-pages, each requested from the
        # previous one (2, 3, ...). Only a safety net: sub-pages come from a fixed list.
        "DEPTH_LIMIT": opt["max_pages_per_site"] + 2,
        "REDIRECT_MAX_TIMES": 5,
        "LOG_LEVEL": "INFO",
        "LOG_FILE": opt.get("log_file"),
        "LOG_FILE_APPEND": False,
    }
    if opt["http_cache_hours"] > 0:
        settings.update(
            HTTPCACHE_ENABLED=True,
            HTTPCACHE_DIR=opt["cache_dir"],
            HTTPCACHE_EXPIRATION_SECS=int(opt["http_cache_hours"] * 3600),
            # Never cache a refusal: next time we ask again, politely.
            HTTPCACHE_IGNORE_HTTP_CODES=[401, 403, 429, 500, 502, 503, 504],
        )
    if opt["use_playwright"]:
        handler = "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler"
        settings.update(
            DOWNLOAD_HANDLERS={"http": handler, "https": handler},
            PLAYWRIGHT_BROWSER_TYPE="chromium",
            PLAYWRIGHT_LAUNCH_OPTIONS={"headless": True},
            PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT=opt["download_timeout_s"] * 1000,
            PLAYWRIGHT_ABORT_REQUEST="lead_agent.crawl_worker._browser_request_filter",
        )
    return settings


# What a rendered page may load from a host whose robots.txt we haven't checked
# (a CDN, typically): only what's needed to draw the page, never data calls.
RENDER_ONLY = ("script", "stylesheet")


def _browser_request_filter(request) -> bool:
    """Return True to abort a request the browser wants to make while rendering a page.

    Scrapy checked robots.txt for the page itself, but a rendered page loads more:
    scripts, styles, API calls, sometimes a navigation elsewhere. Rules:
    * images, fonts and media: never (text is all we read);
    * a host whose robots.txt we already hold (the site being read): obey it;
    * any other host: scripts and stylesheets only, so the page can render; no
      documents, XHR/fetch, beacons or websockets.
    These loads happen in parallel as one page view, as in any browser; the per-site
    delay applies between page views. Known limit: the browser follows a navigation
    redirect without asking us; parse_home still rejects a redirect to another site.
    """
    if request.resource_type in ("image", "media", "font"):
        return True
    if not request.url.startswith(("http://", "https://")):
        return False  # data:, blob: and the like never touch the network
    robots = StrictRobotsTxtMiddleware.active
    allowed = robots.allows(request.url) if robots else None
    if allowed is not None:
        return not allowed
    return request.resource_type not in RENDER_ONLY


def main(argv: list[str]) -> int:
    in_path, out_path = Path(argv[0]), Path(argv[1])
    job = json.loads(in_path.read_text())
    process = CrawlerProcess(settings=scrapy_settings(job["options"]), install_root_handler=True)
    crawler = process.create_crawler(SiteSpider)
    process.crawl(crawler, sites=job["sites"], options=job["options"])
    process.start()

    spider: SiteSpider = crawler.spider
    stats = crawler.stats.get_stats() if crawler.stats else {}
    keep = ("robotstxt/", "downloader/response_status_count/", "retry/count", "httpcache/")
    # A site skipped mid-crawl (e.g. blocked on a sub-page) keeps none of its pages.
    pages = [p for p in spider.pages if spider.outcomes.get(p["domain"], {}).get("state") == "read"]
    out = {
        "pages": pages,
        "outcomes": spider.outcomes,
        "stats": {k: v for k, v in stats.items() if k.startswith(keep)},
    }
    out_path.write_text(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    # Run the *package* copy of this module, not this __main__ copy. Scrapy loads the
    # middleware by its dotted name (lead_agent.crawl_worker...), so running main() from
    # __main__ would leave two copies of every class: the browser filter would look for
    # the robots rules in the wrong one and refuse every page (seen 2026-12-18).
    from lead_agent.crawl_worker import main as package_main

    sys.exit(package_main(sys.argv[1:]))
