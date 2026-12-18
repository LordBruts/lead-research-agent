-- 003: the SCORE stage. Every LLM call is kept, raw, with its cost.

-- One row per HTTP attempt to OpenRouter (retries included), for audit and cost.
CREATE TABLE IF NOT EXISTS llm_calls (
  id                bigserial   PRIMARY KEY,
  run_id            bigint      REFERENCES runs(id) ON DELETE CASCADE,  -- NULL for evals
  domain            text,                       -- NULL for run-level calls (query planning)
  purpose           text        NOT NULL CHECK (purpose IN ('queries', 'score', 'eval')),
  model             text        NOT NULL,
  attempt           int         NOT NULL,       -- HTTP attempt within one logical call
  http_status       int,                        -- NULL: network error, no response
  provider          text,
  request           jsonb       NOT NULL,       -- the body we sent (no headers, no key)
  response          jsonb,                      -- the raw body OpenRouter returned
  output_text       text,                       -- the model's reply text, if any
  valid             boolean,                    -- did the reply pass validation?
  error             text,                       -- why the attempt or reply failed
  cost_usd          numeric(12, 8) NOT NULL DEFAULT 0,   -- usage.cost, as billed
  prompt_tokens     int,
  completion_tokens int,
  latency_ms        int,
  created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS llm_calls_run_idx ON llm_calls (run_id, domain);

-- The accepted score per company per run.
CREATE TABLE IF NOT EXISTS scores (
  run_id      bigint      NOT NULL,
  domain      text        NOT NULL,
  model       text        NOT NULL,
  fit_score   int         NOT NULL CHECK (fit_score BETWEEN 0 AND 100),
  reason      text        NOT NULL,
  confidence  text        NOT NULL CHECK (confidence IN ('low', 'medium', 'high')),
  call_id     bigint      REFERENCES llm_calls(id),
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (run_id, domain),
  FOREIGN KEY (run_id, domain) REFERENCES candidates(run_id, domain) ON DELETE CASCADE
);

-- Why a company needs review or is still pending (scoring is not a skip, so it has no
-- skip_reason); shown by `lead-agent show`.
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS note text;
