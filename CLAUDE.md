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
- **Spending:** ask the user before total OpenRouter spend passes **$1**. Each run
  is capped by `scoring.max_spend_usd_per_run` in [config.toml](config.toml), and nothing is
  spent once the key's lifetime total reaches `scoring.total_spend_alert_usd` (or can't be
  read). Only the user raises that line.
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
.venv/bin/lead-agent run "BRIEF"      # full run; the LLM plans the queries unless -q is given
.venv/bin/lead-agent score RUN_ID     # finish scoring a run's pending_score companies
.venv/bin/lead-agent qualify "BRIEF" --list FILE [--dry-run]   # score a lead list; writes
                                      # .tmp/exports/<list> Scored.xlsx, never edits FILE
.venv/bin/lead-agent run "BRIEF" --terms-file T --places-file P --language it [--dry-run]
                                      # search grid: next 60 searches a run, rerun carries on
.venv/bin/lead-agent export RUN_ID    # a run to .tmp/exports as .xlsx (+ .csv for search runs)
.venv/bin/lead-agent db init          # apply new sql/ migrations (there is no `migrate`)
.venv/bin/lead-agent twenty setup     # once: create the 7 custom Company fields (never edits one)
.venv/bin/lead-agent sync             # send every pending_sync company (after a Twenty outage)
.venv/bin/lead-agent eval --labels    # show the eval labels (free); without --labels it spends
.venv/bin/pytest                      # tests (no network, made-up firms only; conftest.py
                                      # points TWENTY_URL at a dead port, so no test can
                                      # reach the real CRM: tests use tests/faketwenty.py)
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
  Checked live 2026-12-19 with a made-up company (then deleted): upsert matches on domain after
  normalising it (`https://`, `www.`, case); a matched upsert overwrites only the fields sent;
  an upsert next to a *binned* company creates a second one; binned rows are listed with
  `deletedAt[is]:NOT_NULL`. **Lookup filters compare the stored text exactly** (`[in]` with
  `stripe.com` finds Stripe, `https://stripe.com` does not), and a hand-made company keeps
  what the user typed, so `find()` uses `or(domainName.primaryLinkUrl[ilike]:"%d%",...)`
  (case-insensitive) and keeps only exact matches after normalising. Lists come in pages:
  `limit` max 200, `pageInfo.hasNextPage`/`endCursor`, continued with `starting_after`.
  Company has **no employees field** in this version (hence the custom `staffCount`).
  The SELECT option values follow `^[A-Z0-9]+_[A-Z0-9]+$` (`FIT_GOOD`, `CONF_LOW`).
- tldextract (task 2) must be built with `TLDExtract(suffix_list_urls=())` so it uses its
  bundled public-suffix snapshot instead of downloading one.
- SearXNG: JSON output must be listed in `search.formats`, otherwise `format=json` returns 403.

## Learnings

Record what broke and what fixed it, newest first, with the date.

- **2026-12-27: list mode, grid mode and export; the medium review found 9 faults.**
  - *A silent engine fails a search only if every engine that gave results earlier in
    the same call was silent on it too.* Before, one engine blocked for good (Google's
    CAPTCHA) made every quiet search look failed. Failed searches retry, but at most `db.GRID_TRIES` (3) times while other
    searches worked; then they are given up, and the dry run says how many.
  - *A reader crash must not lose its batch.* Sites in a batch the reader stopped on go
    back as `not_reached` for the rerun, at most `READER_TRIES` (2) times, then
    `crawl_error`. Before, they became `crawl_error` at once, though the site itself may be fine.
  - *Time and cost per company, not per LLM call.* An invalid reply means a second score
    call for the same company.
    Zero recorded cost means "no estimate", not "free": dividing by it crashed.
  - *Never trust a sheet's stored size.* Some tools write a wrong `<dimension>`, and
    openpyxl's read-only mode then hides rows; `ws.reset_dimensions()` fixes it.
  - *Guard the header too.* A list whose header starts with `=` became a formula in the
    Scored file; every cell, header included, goes through the formula guard.
- **2026-12-27: trial roots share the real `.env`.** `.tmp/printing-test/.env` is a link
  to the main `.env`, whose `TWENTY_*` settings point at the real CRM (port 3030). A trial
  must set `TWENTY_URL` to the test CRM and `TWENTY_API_KEY` to `FakeTwenty.KEY`, and
  refuse if the URL has `:3030`. A 401 from Twenty in a trial means the real key went to
  the test CRM.
- **2026-12-27: Scrapy 2.20 renamed its download errors, and dead sites read as robots.**
  In the Poland trial all 9 `robots_disallowed` skips were sites that don't resolve or time
  out. `crawl_worker.NETWORK_REASONS` knew only Twisted's names (`DNSLookupError`), and
  Scrapy now raises `CannotResolveHostError`, `DownloadTimeoutError` and others, so the
  lookup missed. Both sets are listed now, and test_crawl builds its cases from
  `scrapy.exceptions` itself, so a future rename fails a test. After a Scrapy upgrade,
  check what a dead address and a slow site are labelled.
- **2026-12-27: no `psql` on the Mac.** Query with the project's psycopg via
  `load_settings()`, and back up with
  `docker exec lead-agent-lead-db-1 pg_dump -Fc ...` before applying a migration to the
  real database. Migrations are applied by `lead-agent db init`.

- **2026-12-19: a job-wide env var in CI reaches every test.** CI sets `LEAD_DB_URL` for the
  whole job, and a test_checks test that parses its own password silently got CI's instead
  (found by the task 5 review, before the first push). Fixtures that build settings must
  clear every variable that overrides config. CI also sets `LEAD_AGENT_NO_SKIPS=1`, so a
  missing Postgres or Chromium fails the run instead of skipping; first run: 190 passed.
- **2026-12-19: Docker hangs on the development Mac can be the Mac pausing.** A `timeout 30`
  took 15 minutes of wall time: the machine was suspending between steps. Check `date`
  around a slow command before blaming the tool.

- **2026-12-19: the task 4 review (Opus, medium) found 6 faults; lessons kept here.**
  - *Queue at the end, not only in the happy path.* Scored companies got a CRM state only
    when SEND ran, so a crash after scoring (or rows from before migration 006) left them
    in no state that any command would send. `_finish` now queues every run, and each sync
    first queues any scored company still without a CRM state.
  - *Check how a filter matches, not only how a write matches.* Upsert normalises domains;
    the lookup filter does not. Fakes must store what users type, not a tidy form, or they
    hide this.
  - *A 400 is about one record only if you can tell which.* A rejected lookup now falls back
    to one domain at a time; before, one odd domain stalled every later batch for ever.
  - *Every retry needs an end.* "Left out of Twenty's reply" now becomes rejected the second
    time instead of retrying on every run.
  - *Follow pages.* Binned copies of a domain are not unique and can fill a page.

- **2026-12-19: Twenty's delete flag is `soft_delete`, and an unknown query parameter is
  ignored.** `?softDelete=true` deleted a test record *permanently* (the default). Read the
  parameter names from Twenty's own spec (`/rest/open-api/core`), never guess them; the agent
  itself never deletes.
- **2026-12-19: the secret scrubber hides any 6+ character run shared with a secret.** A test
  key starting "twenty-" made the error text say "run `lead-agent *** setup`". Fake keys in
  tests must not contain ordinary words (real Twenty keys are JWTs, `eyJ...`).
- **2026-12-19: a circular import** (sync -> evaluate -> pipeline -> sync) came from `band()`
  living in evaluate.py; the score bands belong with the scoring rules in score.py.

- **2026-12-19: the task 3 review (Opus, medium) found 10 faults; lessons kept here.**
  - *Give every error a scope.* An error about one company (bad reply, flagged content) must
    not stop the stage; an error about the whole service (no credit, bad key, spend cap,
    long Retry-After) must. Exceptions in `llm.py` carry `stage_wide`, and the stage also stops
    after `MAX_FAILURES_IN_A_ROW` company errors so a dead provider doesn't eat the list.
  - *Reserve, then settle.* Parallel workers each checked the cap before any of them paid, so
    together they could pass it. `Budget.reserve()` books the worst case under a lock and
    `settle()` swaps in the real `usage.cost`; a timeout or a 200 without a cost is charged the
    estimate (`llm_calls.cost_estimated`), because the provider may have billed it.
  - *One spender at a time.* Two processes each kept their own tally. Spending now holds a
    Postgres advisory lock, and lifetime spend is the larger of the key's usage and what the
    database recorded. So `eval --model both` runs the models one after another.
  - *Escape, don't strip.* Removing `<`/`>` pairs let nested tags rebuild the prompt fence;
    translating them to `‹`/`›` cannot be undone by the input.
  - *OpenRouter 402/403 have two meanings each*: check `error.metadata.limit_source`. A 402
    from `openrouter_in_flight_budget` is temporary (honour Retry-After); any other 402 means no
    credit. A 403 with a limit_source is a spending limit; without one it is moderation,
    guardrail or permissions.
  - *Store what you can show.* NULs and lone surrogates crash Postgres text columns, and
    provider error text can echo secrets: every stored record goes through `storable()` and
    `checks.scrub()`.
  - *A resume must not rewrite history*: `score RUN_ID` keeps a failed run failed, and
    failed companies are retried last.
- **2026-12-19: a site's structured data can name a person as the company.** One firm's JSON-LD
  `name` was an individual's name. A published name that matches neither the domain nor the
  title now gives way to a title part that matches the domain (`extract._unbacked`).
- **2026-12-19: model choice, from the 20-firm eval** ([evals/firms.toml](evals/firms.toml)).
  DeepSeek and Kimi tied: 20/20 valid first try, 19/20 in the right band, 0 serious misses.
  DeepSeek cost $0.09 per 1,000 firms against $4.26, so it stays the default. Both missed the
  same debatable firm (tacolote: B2B social media for restaurants). Re-run after the review's
  prompt rewording: same tie (20/20, 19/20, 0), DeepSeek $0.11 vs Kimi $3.74 per 1,000, the
  same firm missed by both. Re-run the eval after changing the prompt or a model id. Real pages are longer: run 5 cost $0.0023 for 10 firms including query planning.
- **2026-12-19: most firms don't state a staff count**, so good matches often score 65-72
  ("partial"), not 80+. That is the prompt working as intended (no guessing), not a fault.
- **2026-12-18: both models reason before answering**, and reasoning tokens count against
  `max_tokens` (110 of 130 in a test reply). A tight allowance cuts the JSON off.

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
