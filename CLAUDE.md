# CLAUDE.md

## What this project is

A Python lead-research agent. Given a short brief ("IT support companies in Manchester, UK,
10-50 staff") it finds company websites through a self-hosted SearXNG, reads them politely
with Scrapy, extracts a validated profile, scores fit with an LLM through OpenRouter, keeps
everything in its own PostgreSQL, and upserts the companies into a self-hosted Twenty CRM.
It is a public portfolio repo (GitHub: LordBruts), so everything committed must be safe to
publish.

v1 scope is fixed: search → read → extract → score → save → send. HubSpot, LangGraph, MCP
and any outreach (emails, messages) are out of scope until the user says otherwise.

## Supersedes the parent CLAUDE.md

This repo is developed inside a larger local workspace whose own CLAUDE.md (one folder up,
outside this repo) defines a `directives/` + `execution/` layout. **That layout does not
apply inside this folder.**

- Do **not** create `directives/` or `execution/` here.
- The Python package [src/lead_agent/](src/lead_agent/) **is** the execution layer. API work,
  crawling and database writes happen in that code, never inline in chat.
- `.tmp/` holds local logs, the Scrapy HTTP cache and scratch exports. It is never committed.

Two parent conventions still hold: don't create or overwrite documentation without asking,
and self-anneal when something breaks (read the error → fix → retest → record the learning
in the "Learnings" section below).

## Rules (not negotiable without the user saying so)

- **Polite crawling only.** `ROBOTSTXT_OBEY = True`, AutoThrottle plus a download delay, one
  request at a time per site, and an honest user agent that links to the project. A block
  (403/429, CAPTCHA, challenge page) means skip the site and log why. Never rotate agents,
  use proxies, solve CAPTCHAs or otherwise get around a block.
- **No silent drops.** Every candidate ends in exactly one recorded state (skipped with a
  reason, scored, needs_review, pending_score), and every scored company has a sync state
  (pending_sync, synced, failed). A run whose counts don't add up is marked `partial`.
- **Secrets** live only in `.env` (gitignored). Never print `.env` or any key. The user adds
  `OPENROUTER_API_KEY` and `TWENTY_API_KEY` themselves; `scripts/bootstrap_env.py` generates
  the rest and never prints values or overwrites an existing one.
- **No real lead data in the repo.** Fixtures, tests, screenshots and the eval set use
  made-up firms only. Real scraped data stays in the local Postgres.
- **Spending:** ask the user before total OpenRouter spend passes **$1**. Each run will be
  capped by a `max_spend_usd_per_run` setting in [config.toml](config.toml) (added with the
  scorer in task 3).
- **Git:** no `Co-Authored-By:` trailers, "Generated with…" footers or any tool credit in
  commits or PRs. Ask before creating the GitHub repo and before the first push.
- **Licences:** this repo is MIT. Keep to the approved stack (see [pyproject.toml](pyproject.toml));
  ask before adding a dependency, and name its licence and cost when asking. Twenty's
  commercial (enterprise) modules are not used.

## Telemetry: off, and keep it off

| Tool | Switch | Where |
|---|---|---|
| Twenty | `TELEMETRY_ENABLED=false` (default is **true**: posts sign-up events to twenty-telemetry.com) | [docker-compose.yml](docker-compose.yml) |
| Twenty | `ANALYTICS_ENABLED=false` (already the default; set explicitly) | docker-compose.yml |
| Twenty | `MARKETPLACE_CATALOG_SYNC_CRON_ENABLED=false` (npm catalog pull; not telemetry, not needed) | docker-compose.yml |
| Twenty | `ALLOW_REQUESTS_TO_TWENTY_ICONS=false` (default **true**: the browser fetches `twenty-icons.com/<domain>` for every company shown, leaking the lead list; `extra_hosts` can't stop browser requests) | docker-compose.yml |
| Twenty | `PEOPLE_DATA_LABS_API_KEY` never set (if set, Twenty sends company domains to People Data Labs) | docker-compose.yml |
| Twenty | `twenty-telemetry.com` mapped to 127.0.0.1 in `extra_hosts` on server and worker (belt and braces) | docker-compose.yml |
| SearXNG | No telemetry feature exists. `search.autocomplete: ""` stops the DuckDuckGo autocomplete calls | [infra/searxng/settings.yml](infra/searxng/settings.yml) |
| Scrapy | No telemetry. `TELNETCONSOLE_ENABLED = False` (a local console, closed anyway) | crawler settings |

`lead-agent check` proves all of this on every run, four ways: Twenty's own `/client-config`
(the values it actually uses), the env of **both** server and worker, Twenty's database
overrides (`core."keyValuePair"`, which win over env vars), and DNS inside both containers.
If it can't verify, it fails. If you ever regenerate docker-compose.yml from Twenty's
upstream file, carry these variables over.

Two outbound calls in Twenty have no switch, but only run when an admin clicks through
them and send no CRM data: the admin panel's version list (hub.docker.com) and AI-provider
setup (models.dev). We use neither.

## Local stack and ports

Everything binds to 127.0.0.1. Other local stacks on the development machine already use
5432 and 5433/5678/6333/2525: never start, stop or change them, and don't take those ports.

| Service | URL / port |
|---|---|
| Twenty CRM (server, worker, its own Postgres 16 and Redis) | http://localhost:3030 |
| SearXNG | http://localhost:8088 |
| Project Postgres 18 (`lead_agent`) | 127.0.0.1:5434 |

## Commands

```bash
python3 scripts/bootstrap_env.py      # create .env and fill generated secrets (safe to re-run)
docker compose up -d                  # start SearXNG, Twenty and the project Postgres
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/lead-agent check            # check every service before a run
.venv/bin/pytest                      # tests (no network, made-up firms only)
```

## Verified facts (re-check when versions change)

- OpenRouter (2026-12-18): `deepseek/deepseek-v4.1-flash-1214` and `moonshotai/kimi-k3.1-pro`
  are live with `structured_outputs`. Send `provider: {require_parameters: true,
  data_collection: "deny"}`. Strict mode is a hint on some providers, so validate every reply.
  429/503 may carry `Retry-After`; 402 is out of credit (don't retry); a 200 can still carry an
  `error` object.
- Twenty v2.73.0: REST `?upsert=true` on create and batch create; `Company.domainName` has a
  unique index (live rows only, so a soft-deleted company does not block a new one). API limit
  100 requests/minute; **max 100 records per mutation** (`MUTATION_MAXIMUM_AFFECTED_RECORDS`).
- tldextract (task 2) must be built with `TLDExtract(suffix_list_urls=())` so it uses its
  bundled public-suffix snapshot instead of downloading one.
- SearXNG: JSON output must be listed in `search.formats`, otherwise `format=json` returns 403.

## Learnings

Record what broke and what fixed it, newest first, with the date.

- **2026-12-18: `python -m` loads the worker module twice.** Run as `__main__`, while Scrapy
  imports the middleware by dotted name, crawl_worker.py existed as two copies; the browser
  filter read robots rules from the empty copy and refused every page. The `__main__` block
  now calls the package copy's `main()`, and Scrapy settings name hooks by dotted path.
- **2026-12-18: Scrapy downloader middleware runs before a request waits in its site's
  queue**, so it can't cancel requests already queued for a site that just blocked us.
  Sub-pages are therefore requested one after another (each from the previous response),
  and a block ends the chain. Delay jitter is `DOWNLOAD_DELAY_JITTER` (Scrapy 2.20;
  `RANDOMIZE_DOWNLOAD_DELAY` is deprecated); it is 0 so the configured delay is a floor.

- **2026-12-18: Scrapy's HTTP cache hid the browser.** The cache keys a request by method, URL
  and body, not by `meta["playwright"]`, so the browser re-fetch of a thin JavaScript page was
  answered from the cached plain-HTTP copy: the browser never ran, yet the page was labelled
  `playwright`. Fix: browser requests carry `dont_cache=True`, wait for `load` plus 1.5 s.
  Regression test: `test_browser_refetch_is_not_served_from_http_cache`.
- **2026-12-18: Search results are full of non-firms.** Dictionaries, directories, job boards
  and course sites rank for service queries. Add them to `[blocklist]` in config.toml rather
  than special-casing in code; blocklisted sites are still recorded as skipped.

- **2026-12-18: Twenty phones home in more ways than "telemetry".** Reading only the telemetry
  setting missed `ALLOW_REQUESTS_TO_TWENTY_ICONS` (browser-side logo lookups per company domain,
  default on). Lesson: check a tool's effective client config (`/client-config`) and search its
  source for outbound hosts, not just settings named "telemetry".
- **2026-12-18: OpenRouter prices move.** Within one afternoon DeepSeek's listed input price went
  $0.034 → $0.15 (with weekday peak-hour tiers up to $0.30 in `pricing.overrides`) → back to
  $0.034 per 1M tokens. Cost per 1,000 leads must come from each response's `usage.cost`,
  never from the model list.
- **2026-12-18: libpq errors can echo the password.** A malformed connection string makes libpq
  quote the bad fragment. Build conninfo with `psycopg.conninfo.make_conninfo` and scrub every
  error with `checks.scrub()` before showing it.
- **2026-12-18: SearXNG engines.** With `use_default_settings.engines.keep_only` set to
  duckduckgo, brave, bing and google, all four answered from this machine. Wikipedia, Wikidata
  and OSM need a `contact_url`; we don't load them.
