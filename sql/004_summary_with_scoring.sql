-- 004: run_summary knows about scoring: LLM spend per run, and "unfinished" now
-- counts every in-between state (found, read, extracted), not only 'found'.
-- DROP + CREATE because a view's columns can't be reordered in place.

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
  count(*) FILTER (WHERE c.state IN ('found', 'read', 'extracted'))  AS unfinished,
  (SELECT coalesce(sum(l.cost_usd), 0) FROM llm_calls l WHERE l.run_id = r.id)::float
                                                                     AS cost_usd
FROM runs r
LEFT JOIN candidates c ON c.run_id = r.id
GROUP BY r.id, r.status;
