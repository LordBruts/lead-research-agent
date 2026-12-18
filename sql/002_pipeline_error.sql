-- 002: a skip reason for candidates left unfinished when a run crashes.
--
-- If a stage raises (bad crawler output, a bug in extraction, a lost DB connection),
-- every candidate not yet in a final state is swept to skipped / pipeline_error with
-- the (scrubbed) error as its detail. "No silent drops" holds even for failed runs.

ALTER TABLE candidates DROP CONSTRAINT IF EXISTS candidates_skip_reason_check;
ALTER TABLE candidates ADD CONSTRAINT candidates_skip_reason_check
  CHECK (skip_reason IN ('blocklisted', 'robots_disallowed', 'blocked',
                         'http_error', 'dns_error', 'timeout',
                         'connection_error', 'not_html', 'no_content',
                         'extract_invalid', 'already_known', 'over_limit',
                         'redirected_away', 'crawl_error', 'pipeline_error'));
