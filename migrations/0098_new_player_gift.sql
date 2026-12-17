-- 0098: new player gift: owed on a player's first daily ever, paid when they
-- press Accept Gift on the dailies channel. returning_gift_paid_at (0097) now
-- records either gift's payment.
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS new_player_gift BOOLEAN NOT NULL DEFAULT FALSE;
