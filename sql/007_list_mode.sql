-- 007: list mode (`lead-agent qualify`): score a spreadsheet of websites the user gives.
--
-- runs.mode says where a run's companies came from:
--   search  web search for the brief (every run before this migration)
--   list    a spreadsheet's Website column
--   grid    search terms x places
-- runs.source (list mode) names the file, sheet and column, the --limit, and the row
-- counts from cleaning the list. It never holds cell values: only the Website column is
-- read, so the list's emails, phone numbers and people's names never enter this database.
--
-- candidates.list_row is the spreadsheet row that first named the site (the header is
-- row 1), so a list is read in its own order.
--
-- not_reached: a list run stopped (spend cap, refusal to spend, Ctrl-C, crash) before it
-- read this site. Running the same `qualify` command again sets these back to `found`
-- and carries on, so they are an honest "not yet", never a silent drop.

ALTER TABLE runs ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'search'
  CHECK (mode IN ('search', 'list', 'grid'));
ALTER TABLE runs ADD COLUMN IF NOT EXISTS source jsonb;

ALTER TABLE candidates ADD COLUMN IF NOT EXISTS list_row int;

ALTER TABLE candidates DROP CONSTRAINT IF EXISTS candidates_skip_reason_check;
ALTER TABLE candidates ADD CONSTRAINT candidates_skip_reason_check
  CHECK (skip_reason IN ('blocklisted', 'robots_disallowed', 'blocked',
                         'http_error', 'dns_error', 'timeout',
                         'connection_error', 'not_html', 'no_content',
                         'extract_invalid', 'already_known', 'over_limit',
                         'redirected_away', 'crawl_error', 'pipeline_error',
                         'not_reached'));
