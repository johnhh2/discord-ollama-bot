-- 0095: !daily tickets: the scratchoff 🎟️ button buys today's lottery ticket
-- in every server the player shares with the bot, not just the one pressed in.
ALTER TABLE economy_users ADD COLUMN IF NOT EXISTS daily_ticket_everywhere BOOLEAN NOT NULL DEFAULT TRUE;
