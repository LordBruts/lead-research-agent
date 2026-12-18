-- Lead-research agent schema, version 1.
-- Applied by `lead-agent db init`, which records each file in schema_migrations so it
-- runs once. Never edit an applied file: add 002_*.sql instead.
--
-- Design rule: no silent drops. Every company found in a run gets exactly one row in
-- `candidates`, and that row always holds a final state (and a reason when skipped).

CREATE TABLE IF NOT EXISTS runs (
  id            bigserial PRIMARY KEY,
  brief         text        NOT NULL,
  queries       jsonb       NOT NULL DEFAULT '[]',   -- the search queries actually used
  status        text        NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'ok', 'partial', 'failed')),
  config        jsonb       NOT NULL DEFAULT '{}',   -- snapshot of config.toml for this run
  summary       jsonb,                               -- found / read / skipped / ... counts
  error         text,
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz
);
CREATE INDEX IF NOT EXISTS runs_started_idx ON runs (started_at DESC);

-- Raw search hits, before dedupe. Kept so a run can be audited later.
CREATE TABLE IF NOT EXISTS search_results (
  id          bigserial PRIMARY KEY,
  run_id      bigint      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  query       text        NOT NULL,
  page        int         NOT NULL,
  rank        int         NOT NULL,                  -- position within that page
  url         text        NOT NULL,
  domain      text,                                  -- registrable domain; NULL if unusable
  title       text,
  snippet     text,
  engines     text[]      NOT NULL DEFAULT '{}',
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS search_results_run_idx ON search_results (run_id);

-- One row per company website (registrable domain) across ALL runs: the dedupe point.
CREATE TABLE IF NOT EXISTS sites (
  domain             text PRIMARY KEY,
  home_url           text        NOT NULL,
  first_seen_run_id  bigint      REFERENCES runs(id) ON DELETE SET NULL,
  last_seen_run_id   bigint      REFERENCES runs(id) ON DELETE SET NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);

-- The per-run ledger. Each candidate moves forward through these states and always
-- ends in one of them; `skipped` always carries a reason.
CREATE TABLE IF NOT EXISTS candidates (
  run_id       bigint      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  domain       text        NOT NULL REFERENCES sites(domain),
  source_url   text        NOT NULL,                 -- the search hit that found it
  state        text        NOT NULL DEFAULT 'found'
               CHECK (state IN ('found', 'read', 'extracted', 'skipped',
                                'pending_score', 'scored', 'needs_review')),
  skip_reason  text
               CHECK (skip_reason IN ('blocklisted', 'robots_disallowed', 'blocked',
                                      'http_error', 'dns_error', 'timeout',
                                      'connection_error', 'not_html', 'no_content',
                                      'extract_invalid', 'already_known', 'over_limit',
                                      'redirected_away', 'crawl_error')),
  skip_detail  text,
  updated_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (run_id, domain),
  CONSTRAINT skipped_needs_reason CHECK ((state = 'skipped') = (skip_reason IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS candidates_state_idx ON candidates (run_id, state);

-- Pages actually fetched. Clean text only (no raw HTML), capped by the crawler.
CREATE TABLE IF NOT EXISTS pages (
  id           bigserial PRIMARY KEY,
  run_id       bigint      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  domain       text        NOT NULL,
  url          text        NOT NULL,
  status_code  int         NOT NULL,
  fetched_with text        NOT NULL CHECK (fetched_with IN ('http', 'playwright')),
  role         text        NOT NULL,                 -- home / about / services / contact / other
  title        text,
  site_name    text,                                 -- og:site_name
  description  text,                                 -- meta / og description
  text         text,                                 -- trafilatura clean text
  jsonld       jsonb       NOT NULL DEFAULT '[]',
  contact_links jsonb      NOT NULL DEFAULT '[]',
  fetched_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, url)
);
CREATE INDEX IF NOT EXISTS pages_run_domain_idx ON pages (run_id, domain);

-- The validated company profile (pydantic CompanyProfile, as JSON).
CREATE TABLE IF NOT EXISTS profiles (
  run_id      bigint      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  domain      text        NOT NULL,
  profile     jsonb       NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (run_id, domain)
);

-- Anything that went wrong outside a single candidate (a search query, a stage).
CREATE TABLE IF NOT EXISTS run_errors (
  id          bigserial PRIMARY KEY,
  run_id      bigint      NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  stage       text        NOT NULL,                  -- search / crawl / extract / ...
  domain      text,
  message     text        NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_errors_run_idx ON run_errors (run_id);

-- Counts per run, straight from the ledger. `read` = at least one page fetched.
CREATE OR REPLACE VIEW run_summary AS
SELECT
  r.id AS run_id,
  r.status,
  count(c.domain)                                                    AS found,
  count(*) FILTER (WHERE c.state NOT IN ('found', 'skipped')
                     OR (c.state = 'skipped' AND c.skip_reason IN ('no_content', 'extract_invalid')))
                                                                     AS read,
  count(*) FILTER (WHERE c.state = 'skipped')                        AS skipped,
  count(*) FILTER (WHERE c.state = 'extracted')                      AS extracted,
  count(*) FILTER (WHERE c.state = 'scored')                         AS scored,
  count(*) FILTER (WHERE c.state = 'needs_review')                   AS needs_review,
  count(*) FILTER (WHERE c.state = 'pending_score')                  AS pending_score,
  count(*) FILTER (WHERE c.state = 'found')                          AS unfinished
FROM runs r
LEFT JOIN candidates c ON c.run_id = r.id
GROUP BY r.id, r.status;
