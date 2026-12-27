-- 008: grid mode (`lead-agent run --terms-file ... --places-file ...`): search every term
-- in every place, a batch of searches per run, carrying on where the last run stopped.
--
-- grid_searches holds one row per search a grid run made: the query ("term place"), the
-- language it was searched in, and how it went:
--   hits        results came back
--   no_results  the engines answered, with nothing
--   failed      no results, SearXNG errored, or no engine that had given results earlier
--               in the run answered it (one engine blocked for good, with the others
--               answering, is no_results); or the run stopped before reading what it
--               found (hits > 0 then).
-- A query counts as done for a brief (brief_key, as in dedupe) and language once it has
-- a hits or no_results row from the last run.known_for_days days (queries matched with
-- case and runs of spaces ignored); or once it has 3 failed rows with hits = 0 from runs
-- in which other searches got results (db.GRID_TRIES: the engines worked, the query
-- didn't, so it is given up rather than stall the grid). A search is recorded failed,
-- and made again by a later run, when nothing came back, or when the run did not read
-- every site it found (a spending limit, --limit, Ctrl-C, a crash, or the reader
-- stopping on a batch): sites judged by then are skipped as already_known, so making it
-- again costs a search, not a second read or score.
-- Rows are written when the run ends, so a run killed outright leaves its searches
-- not done.

CREATE TABLE IF NOT EXISTS grid_searches (
  id bigserial PRIMARY KEY,
  run_id bigint NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  query text NOT NULL,
  language text NOT NULL,
  outcome text NOT NULL CHECK (outcome IN ('hits', 'no_results', 'failed')),
  hits int NOT NULL DEFAULT 0,
  detail text,
  searched_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS grid_searches_run_idx ON grid_searches (run_id);
