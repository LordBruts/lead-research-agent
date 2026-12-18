# Lead Research Agent

Give it a short brief, such as *"IT support companies in Manchester, UK, 10-50 staff"*.
It finds matching company websites, reads them politely, scores how well each company
fits with an AI model, and saves the good ones in a self-hosted
[Twenty](https://twenty.com) CRM, with no duplicates.

> Work in progress. The full README (architecture diagram, 15-minute setup, cost per
> 1,000 leads) arrives with the first release.

## Quick start (local)

```bash
python3 scripts/bootstrap_env.py          # creates .env with random local secrets
docker compose up -d                      # SearXNG, Twenty CRM, Postgres
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/lead-agent check                # are all services ready?
```

## Licence

MIT. See [LICENSE](LICENSE).
