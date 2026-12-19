-- 006: the SEND stage (Twenty CRM) and cross-run dedupe.
--
-- Sending is tracked per candidate (run, domain), next to its scoring state, because a
-- run's summary must say what it sent. crm_state is NULL until the SEND stage looks at
-- a company; after that it is one of:
--   pending_sync     to send; Twenty was down, refused, or not configured. Retried by
--                    the next run's SEND stage and by `lead-agent sync`.
--   sent             upserted into Twenty (crm_action says created or updated).
--   below_threshold  scored under twenty.min_fit_score: kept out of the CRM on purpose.
--   deleted_in_crm   the company is in Twenty's bin: the user deleted it, so we don't
--                    bring it back.
--   rejected         Twenty refused this record (HTTP 400): a person should look.
--   superseded       a later run has fresher data for the same domain; that one is sent.

ALTER TABLE candidates ADD COLUMN IF NOT EXISTS crm_state text
  CHECK (crm_state IN ('pending_sync', 'sent', 'below_threshold', 'deleted_in_crm',
                       'rejected', 'superseded'));
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS crm_action text
  CHECK (crm_action IN ('created', 'updated'));
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS crm_note text;     -- last error or detail
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS crm_attempts int NOT NULL DEFAULT 0;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS twenty_id uuid;   -- Twenty's company id
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS crm_synced_at timestamptz;
-- "sent" always says where it went and what happened there.
ALTER TABLE candidates DROP CONSTRAINT IF EXISTS crm_sent_has_id;
ALTER TABLE candidates ADD CONSTRAINT crm_sent_has_id
  CHECK (crm_state IS DISTINCT FROM 'sent' OR (twenty_id IS NOT NULL AND crm_action IS NOT NULL));

CREATE INDEX IF NOT EXISTS candidates_pending_sync_idx
  ON candidates (domain, run_id) WHERE crm_state = 'pending_sync';

-- Dedupe across runs compares briefs ignoring case and spacing.
CREATE OR REPLACE FUNCTION brief_key(brief text) RETURNS text
  LANGUAGE sql IMMUTABLE AS $$ SELECT lower(regexp_replace(btrim(brief), '\s+', ' ', 'g')) $$;
CREATE INDEX IF NOT EXISTS runs_brief_key_idx ON runs (brief_key(brief));

DROP VIEW IF EXISTS run_summary;
CREATE VIEW run_summary AS
SELECT
  r.id AS run_id,
  r.status,
  count(c.domain)                                                    AS found,
  count(*) FILTER (WHERE c.state NOT IN ('found', 'skipped')
                     OR (c.state = 'skipped' AND c.skip_reason IN ('no_content', 'extract_invalid')))
                                                                     AS read,
  count(*) FILTER (WHERE c.state = 'skipped')                        AS skipped,
  count(*) FILTER (WHERE c.state IN ('extracted', 'pending_score', 'scored', 'needs_review'))
                                                                     AS extracted,
  count(*) FILTER (WHERE c.state = 'scored')                         AS scored,
  count(*) FILTER (WHERE c.state = 'needs_review')                   AS needs_review,
  count(*) FILTER (WHERE c.state = 'pending_score')                  AS pending_score,
  count(*) FILTER (WHERE c.crm_state = 'sent')                       AS sent,
  count(*) FILTER (WHERE c.crm_state = 'sent' AND c.crm_action = 'created')
                                                                     AS crm_created,
  count(*) FILTER (WHERE c.crm_state = 'sent' AND c.crm_action = 'updated')
                                                                     AS crm_updated,
  count(*) FILTER (WHERE c.crm_state = 'pending_sync')               AS pending_sync,
  count(*) FILTER (WHERE c.crm_state IN ('deleted_in_crm', 'rejected'))
                                                                     AS not_sent,
  count(*) FILTER (WHERE c.state IN ('found', 'read', 'extracted'))  AS unfinished,
  (SELECT coalesce(sum(l.cost_usd), 0) FROM llm_calls l WHERE l.run_id = r.id)::float
                                                                     AS cost_usd
FROM runs r
LEFT JOIN candidates c ON c.run_id = r.id
GROUP BY r.id, r.status;
