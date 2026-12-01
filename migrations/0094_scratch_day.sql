-- 0094: scratchoffs revealed one at a time.
-- scratch_day is the player's current gameplay-day as JSON: its goal, the
-- cards revealed so far, the stake still open to a bet, and the messages
-- showing them (src/gambling/scratch_day.py).
-- daily_instant is !daily instant: reveal every card at once (the default).
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS scratch_day TEXT NULL;
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS daily_instant BOOLEAN NOT NULL DEFAULT TRUE;
