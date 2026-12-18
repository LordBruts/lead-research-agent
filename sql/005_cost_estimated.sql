-- 005: when a call's real cost is unknown (it timed out, or the reply had no
-- usage.cost), a cautious estimate is charged to the budget and flagged here, so the
-- spend limits can't be passed by calls that look free.
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS cost_estimated boolean NOT NULL DEFAULT false;
