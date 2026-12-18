"""Domain helpers. A company is identified by its *registrable* domain.

`https://www.support.brindlewood-it.co.uk/about` and `http://brindlewood-it.co.uk`
are the same company: `brindlewood-it.co.uk`. Getting this right needs the Public
Suffix List (that's why `co.uk` isn't mistaken for the company), which tldextract
provides.

tldextract is built here to work fully offline: it uses the suffix-list snapshot
bundled with the package and never downloads one or writes a cache to disk.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import tldextract

# include_psl_private_domains: hosting platforms (github.io, netlify.app, wixsite.com...)
# are on the list's private section. Without it every firm hosted on one platform would
# collapse into a single "company", e.g. github.io.
_TLD = tldextract.TLDExtract(
    cache_dir=None,
    suffix_list_urls=(),
    fallback_to_snapshot=True,
    include_psl_private_domains=True,
)


def registrable_domain(url: str) -> str | None:
    """'https://www.x.co.uk/a' -> 'x.co.uk'. None for IPs, localhost and junk.

    Internationalised names come back in their ASCII form ('müller.de' -> 'xn--mller-kva.de'),
    which is what DNS, the database and the CRM all agree on.
    """
    parts = _TLD(url.strip())
    if not parts.domain or not parts.suffix:
        return None
    name = f"{parts.domain}.{parts.suffix}".lower()
    try:
        return name.encode("idna").decode("ascii")
    except UnicodeError:
        return None  # not a valid hostname


def site_key(url: str) -> str:
    """Same-site key for link following: the registrable domain, else host:port.

    The fallback lets the crawler treat a local test server (127.0.0.1:port) as a site.
    """
    return registrable_domain(url) or urlsplit(url).netloc.lower()


def home_url(url: str) -> str:
    """The site's front page for a search hit: scheme://host/ (https if missing)."""
    parts = urlsplit(url if "://" in url else f"https://{url}")
    scheme = parts.scheme if parts.scheme in ("http", "https") else "https"
    return f"{scheme}://{parts.netloc.lower()}/"
