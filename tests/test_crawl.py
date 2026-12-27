"""The crawler against local fake sites (made-up firms). Proves the politeness rules.

One real crawl (a child process, as in production) covers every scenario at once;
each fake site has its own port, so its own robots.txt.
"""

import shutil
from pathlib import Path

import pytest

from lead_agent.crawl import crawl_sites
from lead_agent.settings import load_settings

from fakesite import LOREM, SHORT_HOME, FakeSite, brindlewood_routes, html, page, text

ROOT = Path(__file__).resolve().parents[1]

# A made-up firm's homepage linking to /about then /services (fetched in that order).
COPPERFIELD_HOME = html(
    "Copperfield Tech",
    f"<h1>Copperfield Tech</h1><p>{LOREM}</p>"
    '<a href="/about">About us</a> <a href="/services">Our services</a>',
)
COPPERFIELD = {"/robots.txt": text(""), "/": page(COPPERFIELD_HOME)}

# Fast, cache-free, browser-free options for tests. Politeness logic is unchanged.
TEST_OPTIONS = {"download_delay_s": 0.05, "http_cache_hours": 0, "use_playwright": False}


@pytest.fixture(scope="module")
def crawl(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("crawl")
    shutil.copy(ROOT / "config.toml", tmp / "config.toml")
    settings = load_settings(tmp)

    sites = {
        # robots.txt forbids /contact; home links to it
        "polite": FakeSite(brindlewood_routes()),
        # robots.txt forbids everything
        "keep_out": FakeSite(brindlewood_routes(robots="User-agent: *\nDisallow: /\n")),
        # robots.txt answers 503: RFC 9309 says treat as disallow-all
        "robots_503": FakeSite({**brindlewood_routes(), "/robots.txt": text("busy", 503)}),
        # homepage refuses us
        "forbidden": FakeSite({"/robots.txt": text(""), "/": page("<h1>No</h1>", 403)}),
        # anti-bot "I'm a teapot"
        "teapot": FakeSite({"/robots.txt": text(""), "/": page("<h1>418</h1>", 418)}),
        # a bot-challenge wall
        "challenge": FakeSite(
            {
                "/robots.txt": text(""),
                "/": page(html("Just a moment...", "<div id='cf-chl-widget'></div>")),
            }
        ),
        # homepage is a PDF, not a web page
        "not_html": FakeSite(
            {
                "/robots.txt": text(""),
                "/": (200, {"Content-Type": "application/pdf"}, "%PDF-1.4"),
            }
        ),
    }
    # robots.txt redirects to itself forever: unreachable, so keep out
    sites["robots_loop"] = FakeSite(
        {**brindlewood_routes(), "/robots.txt": (301, {"Location": "/robots.txt"}, "")}
    )
    # homepage fine, first sub-page refuses us: the whole site counts as blocked
    sites["sub_blocked"] = FakeSite(
        {**COPPERFIELD, "/about": page("<h1>No</h1>", 403), "/services": page(COPPERFIELD_HOME)}
    )
    # a challenge wall on a sub-page
    sites["sub_challenge"] = FakeSite(
        {
            **COPPERFIELD,
            "/about": page(html("Just a moment...", "<div id='cf-chl-widget'></div>")),
            "/services": page(COPPERFIELD_HOME),
        }
    )
    # "Contact" link that points at another website
    sites["offsite_contact"] = FakeSite(
        {
            "/robots.txt": text(""),
            "/": page(
                html(
                    "Hollin & Vale",
                    f"<p>{LOREM}</p>"
                    '<a href="https://social.example.net/hollinvale">Contact us on Social</a>',
                )
            ),
        }
    )
    # short homepage: text needs the html2txt fallback; its Contact link is itself
    sites["short"] = FakeSite({"/robots.txt": text(""), "/": page(SHORT_HOME)})
    # homepage redirects to a different site
    sites["moved"] = FakeSite(
        {
            "/robots.txt": text(""),
            "/": (301, {"Location": sites["polite"].base + "/"}, ""),
        }
    )

    for s in sites.values():
        s.__enter__()
    try:
        tasks = [{"domain": s.key, "home_url": s.base + "/"} for s in sites.values()]
        result = crawl_sites(
            settings, tasks, label="test", options_override=TEST_OPTIONS, timeout_s=120
        )
    finally:
        for s in sites.values():
            s.__exit__()
    return sites, result


def outcome(crawl, name):
    sites, result = crawl
    return result.outcomes[sites[name].key]


def test_robots_disallowed_page_is_never_requested(crawl):
    sites, result = crawl
    polite = sites["polite"]
    assert outcome(crawl, "polite")["state"] == "read"
    assert "/contact" not in polite.requested  # the proof: never fetched
    assert {"/robots.txt", "/", "/about", "/services"} <= set(polite.requested)
    roles = {p["role"] for p in result.pages if p["domain"] == polite.key}
    assert roles == {"home", "about", "services"}


def test_disallow_all_skips_site_and_fetches_only_robots(crawl):
    sites, _ = crawl
    assert outcome(crawl, "keep_out")["reason"] == "robots_disallowed"
    assert sites["keep_out"].requested == ["/robots.txt"]


def test_robots_server_error_means_keep_out(crawl):
    sites, _ = crawl
    o = outcome(crawl, "robots_503")
    assert o["state"] == "skipped" and o["reason"] == "robots_disallowed"
    assert "disallow-all" in o["detail"]
    assert "/" not in sites["robots_503"].requested


def test_403_is_blocked_not_retried(crawl):
    sites, _ = crawl
    o = outcome(crawl, "forbidden")
    assert (o["state"], o["reason"], o["detail"]) == ("skipped", "blocked", "HTTP 403")
    assert sites["forbidden"].requested.count("/") == 1


def test_challenge_page_is_blocked(crawl):
    o = outcome(crawl, "challenge")
    assert o["reason"] == "blocked" and "challenge" in o["detail"]


def test_non_html_is_skipped(crawl):
    assert outcome(crawl, "not_html")["reason"] == "not_html"


def test_redirect_to_another_site_is_skipped(crawl):
    o = outcome(crawl, "moved")
    assert o["reason"] == "redirected_away"


def test_every_site_has_an_outcome(crawl):
    sites, result = crawl
    assert set(result.outcomes) == {s.key for s in sites.values()}


def test_page_carries_jsonld_and_clean_text(crawl):
    sites, result = crawl
    home = next(
        p for p in result.pages if p["domain"] == sites["polite"].key and p["role"] == "home"
    )
    assert home["jsonld"][0]["name"] == "Brindlewood IT Support Ltd"
    assert "help desk" in home["text"].lower()
    assert home["title"].startswith("Brindlewood IT")


def test_short_homepage_text_and_self_contact_link(crawl):
    sites, result = crawl
    home = next(p for p in result.pages if p["domain"] == sites["short"].key)
    assert "Help desk support" in home["text"]  # recovered by the html2txt fallback
    assert home["contact_links"] == []  # "/#contact" is the homepage, not a contact page


def test_teapot_418_counts_as_blocked(crawl):
    assert outcome(crawl, "teapot")["reason"] == "blocked"


def test_robots_redirect_loop_means_keep_out(crawl):
    sites, _ = crawl
    o = outcome(crawl, "robots_loop")
    assert (o["state"], o["reason"]) == ("skipped", "robots_disallowed")
    assert "/" not in sites["robots_loop"].requested


def test_block_on_a_subpage_skips_site_and_stops_requests(crawl):
    sites, result = crawl
    site = sites["sub_blocked"]
    o = outcome(crawl, "sub_blocked")
    assert (o["state"], o["reason"]) == ("skipped", "blocked") and "403" in o["detail"]
    assert "/services" not in site.requested  # nothing more asked after the block
    assert not [p for p in result.pages if p["domain"] == site.key]  # pages discarded


def test_challenge_on_a_subpage_skips_site(crawl):
    sites, result = crawl
    o = outcome(crawl, "sub_challenge")
    assert o["reason"] == "blocked" and "challenge" in o["detail"]
    assert "/services" not in sites["sub_challenge"].requested
    assert not [p for p in result.pages if p["domain"] == sites["sub_challenge"].key]


def test_contact_links_stay_on_the_site(crawl):
    sites, result = crawl
    [home] = [p for p in result.pages if p["domain"] == sites["offsite_contact"].key]
    assert home["contact_links"] == []


def test_block_during_browser_retry_skips_site():
    """The browser re-fetch is refused: skip as blocked, don't fall back to the thin page."""
    from scrapy import Request
    from scrapy.http import HtmlResponse
    from scrapy.spidermiddlewares.httperror import HttpError
    from twisted.python.failure import Failure

    from lead_agent.crawl_worker import SiteSpider

    spider = SiteSpider(sites=[{"domain": "d.test", "home_url": "https://d.test/"}], options={})
    meta = {"domain": "d.test", "role": "home", "playwright": True, "http_version": {"x": 1}}
    req = Request("https://d.test/", meta=meta)
    failure = Failure(HttpError(HtmlResponse(req.url, status=429, request=req), "refused"))
    failure.request = req
    spider.on_error(failure)
    assert spider.outcomes["d.test"]["reason"] == "blocked"
    assert spider.pages == []


def _browser_installed() -> bool:
    cache = Path.home() / "Library/Caches/ms-playwright"
    linux = Path.home() / ".cache/ms-playwright"
    return any(d.glob("chromium_headless_shell-*") for d in (cache, linux) if d.exists())


@pytest.mark.skipif(not _browser_installed(), reason="Playwright Chromium not installed")
def test_browser_refetch_is_not_served_from_http_cache(tmp_path):
    """A JS-only page: plain HTTP sees an empty shell; the browser must really run,
    even with the HTTP cache on (it used to return the cached empty shell)."""
    from fakesite import JS_ONLY_HOME

    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    settings = load_settings(tmp_path)
    opts = {"download_delay_s": 0.05, "http_cache_hours": 1, "use_playwright": True}
    with FakeSite({"/robots.txt": text(""), "/": page(JS_ONLY_HOME)}) as site:
        task = [{"domain": site.key, "home_url": site.base + "/"}]
        result = crawl_sites(settings, task, label="pw", options_override=opts, timeout_s=120)
    [home] = [p for p in result.pages if p["role"] == "home"]
    assert home["fetched_with"] == "playwright"
    assert "B2B marketing agency" in home["text"]


@pytest.mark.skipif(not _browser_installed(), reason="Playwright Chromium not installed")
def test_browser_obeys_robots_for_requests_the_page_makes(tmp_path):
    """A rendered page loads its own script (allowed) and calls an API robots.txt forbids:
    the browser must not make that call."""
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    settings = load_settings(tmp_path)
    opts = {"download_delay_s": 0.05, "http_cache_hours": 0, "use_playwright": True}
    app_js = (
        "document.getElementById('root').innerHTML = '<h1>Quillfeather Agency</h1><p>' + "
        "'We are a B2B marketing agency offering SEO and PPC. '.repeat(8) + '</p>';"
        "fetch('/api/private').catch(() => {});"
    )
    shell = "<!doctype html><html><body><div id='root'></div><script src='/app.js'></script>"
    routes = {
        "/robots.txt": text("User-agent: *\nDisallow: /api/\n"),
        "/": page(shell + "</body></html>"),
        "/app.js": (200, {"Content-Type": "application/javascript"}, app_js),
        "/api/private": (200, {"Content-Type": "application/json"}, "{}"),
    }
    with FakeSite(routes) as site:
        task = [{"domain": site.key, "home_url": site.base + "/"}]
        result = crawl_sites(settings, task, label="pw2", options_override=opts, timeout_s=120)
    [home] = [p for p in result.pages if p["role"] == "home"]
    assert home["fetched_with"] == "playwright" and "B2B marketing agency" in home["text"]
    assert "/app.js" in site.requested  # the page's own script was allowed
    assert "/api/private" not in site.requested  # robots.txt honoured inside the browser


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("CannotResolveHostError", "dns_error"),
        ("DownloadTimeoutError", "timeout"),
        ("DownloadConnectionRefusedError", "connection_error"),
        ("DownloadFailedError", "connection_error"),
        ("ResponseDataLossError", "connection_error"),
    ],
)
def test_a_dead_site_is_labelled_unreachable_not_robots(error, reason):
    """Scrapy 2.20 raises its own download errors (scrapy.exceptions), not Twisted's.
    A site whose robots.txt can't be fetched because the address doesn't resolve or
    times out is still kept out, but its reason must say what happened: in the Poland
    trial (2026-12-27) 9 dead sites read "the site asks robots to stay out".
    The classes are taken from Scrapy itself, so a rename there fails this test."""
    import scrapy.exceptions
    from scrapy import Request
    from twisted.python.failure import Failure

    from lead_agent.crawl_worker import SiteSpider

    exc_class = getattr(scrapy.exceptions, error)  # AttributeError if Scrapy renamed it
    home = "https://gone.example/"
    spider = SiteSpider([{"domain": "gone.example", "home_url": home}], {})

    # The homepage itself fails with the network error.
    got, _ = spider._classify(Failure(exc_class("boom")), Request(home))
    assert got == reason

    # robots.txt failed with it first, so Scrapy refuses the homepage "by robots.txt".
    spider.robots_unavailable["gone.example"] = exc_class.__name__
    robots = Failure(scrapy.exceptions.IgnoreRequest("Forbidden by robots.txt"))
    got, detail = spider._classify(robots, Request(home))
    assert (got, detail) == (reason, f"site unreachable ({error})")


def test_robots_txt_that_really_disallows_is_still_robots():
    """The other side of the test above: a real robots.txt refusal keeps its reason."""
    import scrapy.exceptions
    from scrapy import Request
    from twisted.python.failure import Failure

    from lead_agent.crawl_worker import SiteSpider

    home = "https://private.example/"
    spider = SiteSpider([{"domain": "private.example", "home_url": home}], {})
    robots = Failure(scrapy.exceptions.IgnoreRequest("Forbidden by robots.txt"))
    assert spider._classify(robots, Request(home)) == (
        "robots_disallowed",
        "robots.txt disallows this page",
    )
    spider.robots_unavailable["private.example"] = "HTTP 503"
    assert spider._classify(robots, Request(home))[0] == "robots_disallowed"
