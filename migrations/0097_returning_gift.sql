-- 0097: returning player gift: owed after a long absence from daily claims,
-- paid when the player presses Accept Gift on the dailies channel.
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS returning_gift BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS returning_gift_paid_at DOUBLE NOT NULL DEFAULT 0;
