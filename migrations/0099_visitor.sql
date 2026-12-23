-- 0099: daily visitors (src/visitors.py).
-- visitor is the player's visitor record as JSON: the offer waiting for an
-- answer (its amounts are fixed when it rolls), an unanswered one still to
-- settle, and any rig for the next one.
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS visitor TEXT NULL;
