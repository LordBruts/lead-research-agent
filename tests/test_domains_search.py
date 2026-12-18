"""Domains (offline public-suffix logic), blocklist, and the SearXNG search stage."""

import shutil
from pathlib import Path

import httpx
import pytest

from lead_agent import domains
from lead_agent.search import SearchHit, interleave, search_all
from lead_agent.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return load_settings(tmp_path)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.support.brindlewood-it.co.uk/about", "brindlewood-it.co.uk"),
        ("http://COPPERFIELDTECH.com", "copperfieldtech.com"),
        ("https://hollin-vale.agency/x", "hollin-vale.agency"),
        ("http://127.0.0.1:8080/", None),
        ("http://localhost/", None),
    ],
)
def test_registrable_domain(url, expected):
    assert domains.registrable_domain(url) == expected


def test_tldextract_never_downloads():
    assert tuple(domains._TLD.suffix_list_urls) == ()
    assert domains._TLD._cache.enabled is False  # nothing written to disk


def test_home_url():
    assert domains.home_url("http://WWW.Example.co.uk/path?q=1") == "http://www.example.co.uk/"
    assert domains.home_url("example.com/about") == "https://example.com/"


@pytest.mark.parametrize(
    ("domain", "category"),
    [
        ("clutch.co", "directories"),
        ("linkedin.com", "social_and_jobs"),
        ("manchester.gov.uk", "public_sector_or_education"),
        ("brindlewood-it.co.uk", None),
    ],
)
def test_blocklist(settings, domain, category):
    assert settings.config.blocklist.category(domain) == category


def test_search_pages_errors_and_engines(settings):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        q, page = req.url.params["q"], int(req.url.params["pageno"])
        calls.append((q, page))
        if q == "broken":
            return httpx.Response(500)
        if page == 2:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": f"https://{q}-firm.test/",
                        "title": q,
                        "content": "x",
                        "engines": ["brave"],
                    }
                ],
                "unresponsive_engines": [["google", "CAPTCHA"]],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = search_all(settings, client, ["alpha", "broken"], sleep=lambda s: None)
    assert [h.url for h in out.hits] == ["https://alpha-firm.test/"]
    assert ("alpha", 2) in calls  # asked for page 2, got nothing, stopped
    assert any("HTTP 500" in e for e in out.errors)  # failed query is reported
    assert any("google did not answer (CAPTCHA)" in e for e in out.errors)


def test_interleave_round_robin():
    hit = lambda q, p, r: SearchHit(q, p, r, f"https://{q}{p}{r}.test", "", "", [])  # noqa: E731
    hits = [hit("a", 1, 1), hit("a", 1, 2), hit("b", 1, 1), hit("b", 1, 2), hit("a", 2, 1)]
    assert [(h.query, h.page, h.rank) for h in interleave(hits)] == [
        ("a", 1, 1),
        ("b", 1, 1),
        ("a", 1, 2),
        ("b", 1, 2),
        ("a", 2, 1),
    ]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://foo.github.io/x", "foo.github.io"),  # hosting platforms: one firm each
        ("https://bar.netlify.app/", "bar.netlify.app"),
        ("http://müller.de/", "xn--mller-kva.de"),  # ASCII (punycode) form
    ],
)
def test_registrable_domain_platforms_and_idn(url, expected):
    assert domains.registrable_domain(url) == expected
