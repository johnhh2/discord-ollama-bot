"""Dailies-channel keep list.

The dailies channel (src/cogs/dailies_cog.py) deletes every non-claim message
after 5 minutes. Big gambling results are the exception: any scratchoff, flip, race,
or slots result posted there where DAILIES_KEEP_MIN+ coins were won or lost is
recorded in the guild's cfg["dailies_keep_ids"] and survives until the 5am CT
reset repost purges the channel. Unscratched scratchoffs are kept the same
way until they're finished.

Lives in its own module so the gambling modules (scratchoff, flip, slots) and
the dailies cog can all import it without cycles — this module only touches
state and persistence.
"""
import asyncio

import discord

from src import state
from src.persistence import save_guild_settings

# How long non-claim messages (results, user chatter) survive in the channel.
DAILIES_MESSAGE_TTL = 300.0

# Results at/above this net win/loss stay up until the reset.
DAILIES_KEEP_MIN = 10_000


async def keep_in_dailies_channel(guild, channel, message, delta: int) -> None:
    """Exempt a big gambling result from the dailies channel's 5-minute sweep.

    No-op unless `message` was posted in `guild`'s configured dailies channel
    and |delta| (the net coins won or lost) is at least DAILIES_KEEP_MIN.
    `message` may be None (callers pass through whatever channel.send returned).
    """
    if abs(delta) < DAILIES_KEEP_MIN:
        return
    await keep_message_in_dailies_channel(guild, channel, message)


def is_dailies_channel(guild, channel) -> bool:
    cfg = state.guild_settings.get(str(guild.id)) if guild is not None else None
    return bool(cfg) and channel.id == cfg.get("dailies_channel")


async def keep_message_in_dailies_channel(guild, channel, message) -> None:
    """Keep `message` until the reset, whatever it is — a `!event` drop
    posted in the dailies channel must stay claimable all day. No-op unless
    `channel` is `guild`'s dailies channel."""
    if message is None or not is_dailies_channel(guild, channel):
        return
    keep_until_reset(state.guild_settings[str(guild.id)], message.id)
    await save_guild_settings()


def keep_until_reset(cfg: dict, message_id: int) -> None:
    """Add to the keep list; the caller saves the guild settings."""
    cfg.setdefault("dailies_keep_ids", []).append(message_id)


def release_dailies_message(bot, guild_id: "int | None", channel_id: int, message_id: int) -> None:
    """Delete a kept message DAILIES_MESSAGE_TTL from now. It stays on the
    keep list until then: the sweep timer set when it was posted may fire any
    second, and its player still has buttons to press. No-op if not kept."""
    cfg = state.guild_settings.get(str(guild_id))
    if not cfg or message_id not in cfg.get("dailies_keep_ids", []):
        return
    asyncio.create_task(_release_later(bot, guild_id, channel_id, message_id, DAILIES_MESSAGE_TTL))


async def _release_later(bot, guild_id: int, channel_id: int, message_id: int, delay: float) -> None:
    await asyncio.sleep(delay)
    cfg = state.guild_settings.get(str(guild_id)) or {}
    keep = cfg.get("dailies_keep_ids", [])
    if message_id not in keep:
        return  # released already, or the reset purged it
    cfg["dailies_keep_ids"] = [mid for mid in keep if mid != message_id]
    await save_guild_settings()
    try:
        await bot.get_partial_messageable(channel_id, guild_id=guild_id).get_partial_message(message_id).delete()
    except discord.HTTPException:
        pass  # already gone
