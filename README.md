# Lead Research Agent

[![CI](https://github.com/LordBruts/lead-research-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/LordBruts/lead-research-agent/actions/workflows/ci.yml)

Give it a short brief, such as *"IT support companies in Manchester, UK, 10-50 staff"*.
It finds matching company websites, reads them politely, has an AI model score how well
each company fits, and saves the good ones in a self-hosted [Twenty](https://twenty.com)
CRM. Running it again creates no duplicates.

Everything runs on your own machine. The only paid part is the AI scoring, at about
**$0.26 per 1,000 companies** (see [Cost](#cost)).

## How it works

```mermaid
flowchart LR
    brief([Brief]) --> plan[Plan search queries<br/>LLM]
    plan --> search[SEARCH<br/>SearXNG, self-hosted]
    search --> pick[Pick candidates<br/>blocklist, dedupe,<br/>skip already judged]
    pick --> read[READ<br/>Scrapy, robots.txt obeyed<br/>Playwright for JS-only pages]
    read --> extract[EXTRACT<br/>JSON-LD, then page text<br/>validated with pydantic]
    extract --> score[SCORE<br/>LLM via OpenRouter<br/>strict JSON schema]
    score --> send[SEND<br/>upsert by domain]
    send --> crm[(Twenty CRM)]

    pick -. every decision .-> db[(PostgreSQL<br/>runs, sites, skip reasons,<br/>scores, raw LLM output)]
    read -.-> db
    extract -.-> db
    score -.-> db
    send -.-> db
```

| Stage | What happens | When it goes wrong |
|---|---|---|
| Search | The LLM turns the brief into a few search queries; a self-hosted SearXNG runs them. | A search engine that stops answering is reported by `lead-agent check`. |
| Read | Up to 4 pages per site (home, contact, about, services), one request at a time per site, with a delay and an honest user agent. A real browser is used only for pages that need JavaScript. | robots.txt says no, a 403/429, a CAPTCHA or a site that is down: the site is **skipped and the reason logged**. Blocks are never worked around. |
| Extract | Name, location, services and staff count from the site's structured data (JSON-LD) first, then from page text, checked against a schema. | Too little to work with: skipped with a reason. |
| Score | A fit score of 0-100, a two-line reason and a confidence level, in a strict JSON schema. | Invalid output is retried once, then marked `needs_review`; it is never sent. Rate limits and server errors back off and retry. |
| Save | Every run, site, skip reason, score and raw LLM reply is kept in PostgreSQL. | A run whose counts don't add up is marked `partial`. |
| Send | Companies scoring 50 or more are upserted into Twenty by domain. A company already in Twenty only gets the AI fields; your own edits are kept. A company you deleted is not brought back. | Twenty is down: the company waits as `pending_sync` and goes with the next run or `lead-agent sync`. |

Every run ends with a summary (example figures):

```
run 12: OK  found 14 / read 9 / skipped 5 / extracted 9 / scored 9 / needs_review 0 / pending_score 0 / sent 6 (5 new, 1 updated) / pending_sync 0  (LLM cost $0.0026)
skipped because: already_known 2, blocklisted 2, robots_disallowed 1
```

## Setup (about 15 minutes)

You need Docker (Docker Desktop, OrbStack or similar), Python 3.13, about 4 GB of disk for
the images, and an [OpenRouter](https://openrouter.ai) account with a little credit.
Most of the time goes on downloads (about 1.5 GB).

```bash
git clone https://github.com/LordBruts/lead-research-agent.git
cd lead-research-agent

python3 scripts/bootstrap_env.py      # creates .env with random local passwords
docker compose up -d                  # SearXNG, Twenty CRM and the agent's Postgres

python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/playwright install --only-shell chromium   # for JavaScript-only websites
```

Then:

1. Open http://localhost:3030 and create your Twenty workspace (it is local; nothing
   leaves your machine).
2. In Twenty go to **Settings > APIs & Webhooks**, create an API key and put it in `.env`
   as `TWENTY_API_KEY=`.
3. Put your OpenRouter key in `.env` as `OPENROUTER_API_KEY=`.
4. Finish:

```bash
.venv/bin/lead-agent db init          # create the agent's tables
.venv/bin/lead-agent twenty setup     # add 7 custom fields to Twenty's Company object
.venv/bin/lead-agent check            # every service, the keys, and telemetry switched off
```

All services bind to 127.0.0.1 only. The ports (3030, 8088, 5434) can be changed in `.env`.

## Use

```bash
.venv/bin/lead-agent run "B2B marketing agencies in Austin, Texas, 5-40 staff" --limit 10
.venv/bin/lead-agent runs             # recent runs and their counts
.venv/bin/lead-agent show 7           # every company in run 7: state, reason, profile
.venv/bin/lead-agent sync             # send anything left waiting after a Twenty outage
```

In Twenty each company gets these fields: **Fit score**, **Fit band** (good 80-100,
partial 50-79, poor 0-49), **Fit reason**, **Confidence**, **Employees** (only when the
firm publishes it in its own structured data), **Lead run** and **Last scored**.

A brief run again within 30 days skips the companies it already judged, so repeat runs
don't spend credit on the same firms. A different brief that finds the same company
updates it in Twenty instead of adding a second one.

Settings live in [config.toml](config.toml): models, spending caps, crawl politeness,
the score needed to reach the CRM, and a blocklist of directories and job boards that
rank for service searches but aren't companies.

### Score a lead list you already have

```bash
.venv/bin/lead-agent qualify "Print shops and print-on-demand firms" --list leads.xlsx --dry-run
.venv/bin/lead-agent qualify "Print shops and print-on-demand firms" --list leads.xlsx
```

`qualify` reads every website in an `.xlsx`, `.xlsm` or `.csv` list (the `Website` column,
or `--website-column`; `--sheet` picks the sheet) and scores it against the brief. It
writes `.tmp/exports/<list> Scored.xlsx` (or `--out`): your list, in its order, with
**Fit score**, **Fit band**, **Reason**, **Services**, **Staff** and **Status** added.
Status says why a row has no score (no website, site blocked, robots, over the limit).
Your file is never changed. Good fits still go to Twenty.

`--dry-run` counts the sites and estimates cost and time without reading any. `--limit N`
reads only the first N different websites. Sites are read in rounds of 200. If a spending
cap stops the run, run the same command again: it carries on where it stopped and skips
sites already judged in the last 30 days.

### Search every term in every place (a search grid)

```bash
.venv/bin/lead-agent run "Print shops" --terms-file terms.txt --places-file places.txt --language it --dry-run
.venv/bin/lead-agent run "Print shops" --terms-file terms.txt --places-file places.txt --language it
```

Each term (one per line, `#` for comments) is searched in each place. A run makes the next
60 searches not done yet (`search.max_searches_per_run`) and reads every new company they
find; run the same command again to carry on. Done searches are remembered per brief and
language for 30 days. A search that gets nothing back three times while other searches
worked is given up, and a run stops searching after three searches in a row get nothing
back (an engine blocking it, SearXNG down). `--dry-run` shows the next searches, how many
are left and given up, and the estimated sites, cost and time.

### Export a run to Excel

```bash
.venv/bin/lead-agent export 12        # .tmp/exports/run-12.xlsx, or --out PATH
```

A search or grid run becomes three sheets (leads, skipped sites and a summary) plus a CSV
of the leads; a list run becomes the Scored copy of the list. Cell text that starts like a
formula (`=`, `+`, `-`, `@`) is kept as text, so a website can't put a formula in your sheet.

## Cost

Measured from real runs with the default model, `deepseek/deepseek-v4.1-flash-1214`:

| | Per company | Per 1,000 companies |
|---|---|---|
| Scoring (about 1,750 tokens in, 220 out) | $0.00026 | **$0.26** |
| Search query planning | per run, not per company | $0.0001-0.003 a run |
| SearXNG, Twenty, PostgreSQL | self-hosted | $0 |

The quality option, `moonshotai/kimi-k3.1-pro`, costs about 34 times as much (roughly
$9 per 1,000) and did no better on the 20-firm eval set ([evals/firms.toml](evals/firms.toml),
made-up firms): both models got 20/20 replies valid and 19/20 in the right band.
Prices on OpenRouter move, so the agent records the real cost of every call from
OpenRouter's reply rather than from a price list.

Spending is capped twice: per run (`scoring.max_spend_usd_per_run`) and in total
(`scoring.total_spend_alert_usd`). When either cap is reached, scoring stops and the
remaining companies wait as `pending_score` for `lead-agent score RUN_ID`.

Small runs of 4-10 companies took 40-70 seconds end to end. Crawling is deliberately
slow per site (1.5 s between requests) and runs 8 sites at a time.

## Privacy and politeness

- robots.txt is always obeyed; a blocked site is skipped and logged, never bypassed.
- The user agent names the project and links to this repo.
- Twenty's telemetry, analytics, logo lookups and data enrichment are switched off in
  [docker-compose.yml](docker-compose.yml), and `lead-agent check` verifies it on every run.
- OpenRouter is asked to route only to providers that don't keep prompts for training
  (`data_collection: deny`).
- Keys live only in `.env`, which is never committed. Error messages are scrubbed of
  secrets before they are shown or stored.

## Tests

```bash
.venv/bin/pytest
```

The tests never touch the internet: search results, websites, OpenRouter and Twenty
are all local fakes, and every company in them is made up. Database tests create a
throwaway database in the local Postgres and drop it afterwards. They cover, among
other things: a robots.txt disallow is honoured, a second run creates no duplicates in
Twenty, a forced Twenty outage is logged and the lead is sent by the next sync, and
every LLM reply is either valid or marked `needs_review`.

GitHub Actions runs ruff and the full suite against a real PostgreSQL 18 on every push,
and fails if any test is skipped.

## Project layout

```
src/lead_agent/   the agent: cli, pipeline, search, crawl, extract, score, sync, twenty, db
sql/              database migrations, applied in order by `lead-agent db init`
tests/            pytest suite and the fake websites, search engine and CRM it uses
evals/            20 made-up firms with expected fit bands, for comparing models
infra/            SearXNG settings
```

## Out of scope (v1)

HubSpot, email or message outreach, LangGraph and MCP. The agent finds and qualifies
companies; it does not contact anyone.

## Licence

MIT. See [LICENSE](LICENSE). Twenty is used as a separate, unmodified service under its
own AGPL licence; none of its commercial modules are used.
