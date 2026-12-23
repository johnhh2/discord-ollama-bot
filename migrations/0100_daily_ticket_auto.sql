-- 0100: !daily autoticket: the day's lottery ticket is bought as the last
-- scratchoff is revealed, without the 🎟️ button. Off until a player opts in.
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS daily_ticket_auto BOOLEAN NOT NULL DEFAULT FALSE;
