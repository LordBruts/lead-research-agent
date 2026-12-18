"""EXTRACT: profiles from made-up firms' pages (structured data first, then rules)."""

import shutil
from pathlib import Path

import pytest

from lead_agent.extract import (
    ExtractError,
    build_profile,
    find_location,
    find_services,
    find_size,
    name_from_title,
)
from lead_agent.settings import load_settings

from fakesite import BRINDLEWOOD_LD, LOREM

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path):
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return load_settings(tmp_path)


def pg(role, text, **kw):
    return {
        "url": f"https://example.test/{role}",
        "role": role,
        "text": text,
        "jsonld": kw.pop("jsonld", []),
        "contact_links": kw.pop("contact_links", []),
        **kw,
    }


def test_jsonld_firm(settings):
    pages = [
        pg("home", LOREM, jsonld=[BRINDLEWOOD_LD], title="Brindlewood IT | Managed IT Support"),
        pg("about", "We are a team of 18 engineers based in Manchester."),
        pg("contact", "Call us."),
    ]
    p = build_profile(settings, "brindlewood-it.co.uk", "https://brindlewood-it.co.uk/", pages)
    assert p.name == "Brindlewood IT Support Ltd" and p.sources["name"] == "json-ld"
    assert (p.location.city, p.location.postcode, p.location.country) == (
        "Manchester",
        "M1 2AB",
        "GB",
    )
    assert p.employees_estimate == 22 and p.sources["employees_estimate"] == "json-ld"
    assert p.size_hint == "a team of 18 engineers"
    assert str(p.contact_url) == "https://example.test/contact"
    assert {"IT support", "cyber security", "backup & recovery", "cloud"} <= set(p.services)
    assert p.pages_read == 3 and p.text_excerpt.startswith("[home page]")


def test_firm_without_structured_data(settings):
    pages = [
        pg(
            "home",
            "Larkspur Digital is a marketing agency. " * 8
            + "Visit us at 4 Mill Lane, Leeds LS1 4AP.",
            site_name=None,
            title="Home - Larkspur Digital - SEO & PPC Agency",
            description="SEO, PPC and branding for B2B firms.",
            contact_links=["https://larkspur-digital.co.uk/contact-us"],
        ),
    ]
    p = build_profile(
        settings,
        "larkspur-digital.co.uk",
        "https://larkspur-digital.co.uk/",
        pages,
        location_hints=["Leeds"],
    )
    assert p.name == "Larkspur Digital" and p.sources["name"] == "title"
    assert p.location.postcode == "LS1 4AP" and p.location.city == "Leeds"
    assert {"SEO", "PPC", "branding"} <= set(p.services)
    assert p.sources["contact_url"] == "link"
    assert p.employees_estimate is None and p.size_hint is None


def test_thin_site_is_no_content(settings):
    with pytest.raises(ExtractError) as err:
        build_profile(
            settings, "quiet-firm.co.uk", "https://quiet-firm.co.uk/", [pg("home", "Hi.")]
        )
    assert err.value.reason == "no_content"


def test_invalid_profile_is_reported_not_patched(settings):
    with pytest.raises(ExtractError) as err:
        build_profile(settings, "brindlewood-it.co.uk", "not a url", [pg("home", LOREM)])
    assert err.value.reason == "extract_invalid" and "home_url" in err.value.detail


@pytest.mark.parametrize(
    ("title", "domain", "expected"),
    [
        (
            "Managed IT Support Manchester | Copperfield Tech",
            "copperfieldtech.com",
            "Copperfield Tech",
        ),
        ("Welcome", "copperfieldtech.com", None),
        ("Hollin & Vale — Creative Marketing", "hollinvale.co.uk", "Hollin & Vale"),
    ],
)
def test_name_from_title(title, domain, expected):
    assert name_from_title(title, domain) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We are a team of 12 friendly engineers", ("a team of 12", 12)),
        ("Since 1998 we have grown to over 40 staff.", ("over 40 staff", 40)),
        ("We have 2005 employees", (None, None)),  # a year, not a headcount
        ("Trusted by 300 clients", (None, None)),  # clients are not staff
        ("We have helped over 500 people", (None, None)),  # people helped, not staff
        ("Trusted by 250 professionals", (None, None)),
        ("We employ 30 people", ("We employ 30 people", 30)),
    ],
)
def test_find_size(text, expected):
    hint, n = find_size(text)
    assert (hint and hint.split(" friendly")[0], n) == expected


def test_services_match_whole_words(settings):
    vocab = settings.config.niche.services
    assert "SEO" not in find_services("We are seasoned professionals", vocab)
    assert "SEO" in find_services("Local SEO for trades", vocab)


def test_keyword_stuffed_jsonld_name_is_trimmed(settings):
    ld = {"@type": "Organization", "name": "IT Support Leeds - Thistledown IT Services"}
    pages = [pg("home", LOREM, jsonld=[ld])]
    p = build_profile(settings, "thistledown-it.co.uk", "https://thistledown-it.co.uk/", pages)
    assert p.name == "Thistledown IT Services"


def test_us_city_is_trimmed_of_leading_words():
    loc, _ = find_location("Visit Our Office In Austin, TX 78701", [])
    assert (loc.city, loc.region, loc.postcode) == ("Austin", "TX", "78701")
    loc, _ = find_location("123 Main St, Salt Lake City, UT 84101", [])
    assert loc.city == "Salt Lake City"


def test_overlong_jsonld_name_falls_back_instead_of_failing(settings):
    ld = {"@type": "Organization", "name": "Best IT Support " * 12}  # 192 chars, no separators
    pages = [pg("home", LOREM, jsonld=[ld], site_name="Thistledown IT")]
    p = build_profile(settings, "thistledown-it.co.uk", "https://thistledown-it.co.uk/", pages)
    assert p.name == "Thistledown IT" and p.sources["name"] == "og:site_name"


def test_malformed_contact_link_is_skipped_not_fatal(settings):
    pages = [pg("home", LOREM, contact_links=["http://[broken", "https://thistledown-it.co.uk/c"])]
    p = build_profile(settings, "thistledown-it.co.uk", "https://thistledown-it.co.uk/", pages)
    assert str(p.contact_url) == "https://thistledown-it.co.uk/c"


@pytest.mark.parametrize(
    ("published", "title", "expected", "source"),
    [
        # The owner's name in the firm's structured data: use the firm's name instead.
        ("Odalys Marrowby", "IT Support Leeds | Thistledown", "Thistledown", "title"),
        # Initials of the domain, or a name the title also uses, are backed up: keep them.
        ("Tarn Hollow IT", "IT Support Leeds | THI", "Tarn Hollow IT", "json-ld"),
        ("Copperfield", "Copperfield | IT by Thistledown", "Copperfield", "json-ld"),
        # Nothing better on offer: the published name stands.
        ("Copperfield", "IT Support in Leeds", "Copperfield", "json-ld"),
    ],
)
def test_unbacked_jsonld_name_gives_way_to_the_title(settings, published, title, expected, source):
    domain = "thi-leeds.co.uk" if "THI" in title else "thistledown.co.uk"
    pages = [pg("home", LOREM, title=title, jsonld=[{"@type": "LocalBusiness", "name": published}])]
    p = build_profile(settings, domain, f"https://{domain}/", pages)
    assert (p.name, p.sources["name"]) == (expected, source)
