"""Channel notices for monitored game servers (Minecraft, V Rising, Vintage Story).

The cogs fold each poll into events (minecraft_cog._mc_events); this module
words them and posts them to every guild's `!settings channel game-servers`.

Notices go through an in-memory queue per guild, so one Discord couldn't take
is retried (`flush`, every minute from connection.tick) only where it's still
missing. A newer notice replaces the same game's out-of-date unsent ones, so a
backlog can't flood the channel. Join/leave notices are never retried.
"""
import asyncio
import dataclasses
import datetime
import logging
import time

import aiohttp
import discord

from src.helpers import emb, format_duration, C_GREEN, C_RED, C_BLUE, C_ORANGE
from src.guild_config import get_guild_cfg

logger = logging.getLogger(__name__)

JOIN_EVENTS = ("count_up", "count_down")
STATUS_EVENTS = ("came_online", "went_offline")


@dataclasses.dataclass(eq=False)
class _Notice:
    event: str
    game: str
    payload: dict
    created: float


# guild id → notices not yet delivered there, oldest first.
_queues: dict[int, list[_Notice]] = {}
# Two flushes at once would post the same notice twice.
_flush_lock = asyncio.Lock()


def _about(seconds: float) -> str:
    """A duration to the minute; polling can't measure any finer."""
    return format_duration(max(60, round(seconds / 60) * 60))


def _version_key(version: str) -> tuple[int, ...]:
    """Numeric prefix of a version string, for ordering: "1.21.51" →
    (1, 21, 51); anything unparsable contributes nothing ("" → ())."""
    parts = []
    for piece in version.split("."):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


def _is_rollback(old: str, new: str) -> bool:
    old_key, new_key = _version_key(old), _version_key(new)
    return bool(old_key and new_key and new_key < old_key)


def event_payloads(game: str, label: str, events: list[str], prev, status,
                   last_seen_online: "float | None") -> list[tuple[str, dict]]:
    """Turn events into (event, channel.send kwargs) pairs. `label` is how the
    text names the server ("The Minecraft server")."""
    # An empty server's "0/10 online" is noise, so the count is left off.
    online = f"**{status.players}/{status.max_players}** online" if status and status.players else ""
    payloads = []
    for ev in events:
        if ev == "came_online":
            desc = f"{label} is back up"
            if prev.offline_since:
                desc += f" after about **{_about(time.time() - prev.offline_since)}**"
            desc += f" — {online}." if online else "."
            payloads.append((ev, {"embed": emb(f"🟢 {game} Server Online", desc, C_GREEN)}))
        elif ev == "went_offline":
            desc = f"{label} stopped responding."
            if last_seen_online:
                # The relative time keeps counting, so on its own an old
                # notice wouldn't say when it happened.
                ts = int(last_seen_online)
                desc += f"\nLast seen online <t:{ts}:f> (<t:{ts}:R>)."
            payloads.append((ev, {"embed": emb(f"🔴 {game} Server Offline", desc, C_RED)}))
        elif ev == "count_up":
            delta = status.players - prev.count
            who = "A player" if delta == 1 else f"{delta} players"
            payloads.append((ev, {"embed": emb(
                "🟢 Player Joined", f"{who} joined the {game} server — {online}", C_GREEN)}))
        elif ev == "count_down":
            delta = prev.count - status.players
            who = "A player" if delta == 1 else f"{delta} players"
            desc = f"{who} left the {game} server" + (f" — {online}" if online else " — it's empty now")
            payloads.append((ev, {"embed": emb("🔴 Player Left", desc, C_RED)}))
        elif ev == "version_changed":
            rollback = _is_rollback(prev.version, status.version)
            title = f"⬇️ {game} Server Rolled Back" if rollback else f"⬆️ {game} Server Updated"
            what = "rolled back" if rollback else "updated"
            # This embed replaces the "back online" one when the monitor
            # saw the server go down for the update.
            lead = "is back up," if prev.online is False else "was"
            desc = f"{label} {lead} {what}: **{prev.version}** → **{status.version}**"
            if online:
                desc += f" — {online}"
            payloads.append((ev, {"embed": emb(title, desc, C_ORANGE if rollback else C_BLUE)}))
    return payloads


def summary_line(game: str, known: bool, status, prev, events: list[str]) -> str:
    """One server's line in the outage summary. `known` is False when the
    re-check couldn't tell either way."""
    if not known:
        return f"⚪ **{game}**: couldn't be checked yet"
    if status is None:
        return f"🔴 **{game}**: still not responding"
    line = f"🟢 **{game}**: online"
    if status.players:
        line += f" ({status.players}/{status.max_players} players)"
    if "version_changed" in events:
        what = "rolled back" if _is_rollback(prev.version, status.version) else "updated"
        line += f", {what} **{prev.version}** → **{status.version}**"
    return line


# ── Posting ──────────────────────────────────────────────────────────────────
def _retryable(exc: Exception) -> bool:
    """Whether a failed send may work later. A missing channel or permission
    won't fix itself, so those notices are dropped."""
    if isinstance(exc, discord.HTTPException):
        return exc.status >= 500 or exc.status == 429
    return isinstance(exc, (aiohttp.ClientError, OSError, asyncio.TimeoutError))


def _enqueue(guild_id: int, notice: _Notice, games, stale):
    """Queue `notice`, dropping the guild's unsent `stale` events for `games`."""
    queue = _queues.setdefault(guild_id, [])
    queue[:] = [old for old in queue if not (old.game in games and old.event in stale)]
    queue.append(notice)


async def announce(bot, payloads: list[tuple[str, dict]], *, game: str, joins_key: "str | None" = None):
    """Post to each guild's game-servers channel; join/leave notices only
    where `cfg[joins_key]` isn't switched off (missing means on)."""
    now = time.time()
    for guild in bot.guilds:
        cfg = get_guild_cfg(guild.id)
        if not cfg.get("game_servers_channel"):
            continue
        for event, payload in payloads:
            stale = STATUS_EVENTS
            if event in JOIN_EVENTS:
                if joins_key is not None and not cfg.get(joins_key, True):
                    continue
                stale = ()
            elif event == "version_changed":
                # It also says the server is back up.
                stale = (*STATUS_EVENTS, event)
            _enqueue(guild.id, _Notice(event, game, payload, now), (game,), stale)
    await flush(bot)


async def announce_outage(bot, start: float, end: float, lines: list[str], games: list[str]):
    """Post the summary of a connection outage that cut off `games`."""
    embed = emb("🌐 Internet Connection Restored", (
        f"The connection was down for about **{_about(end - start)}** "
        f"(<t:{int(start)}:f> – <t:{int(end)}:f>). "
        "Players outside the local network couldn't reach these servers.\n\n" + "\n".join(lines)), C_BLUE)
    now = time.time()
    for guild in bot.guilds:
        if get_guild_cfg(guild.id).get("game_servers_channel"):
            _enqueue(guild.id, _Notice("outage", "", {"embed": embed}, now), games, STATUS_EVENTS)
    await flush(bot)


async def flush(bot):
    """Send every queued notice, keeping what Discord couldn't take."""
    async with _flush_lock:
        guild_ids = {guild.id for guild in bot.guilds}
        for guild_id in list(_queues):
            if guild_id in guild_ids:
                await _flush_guild(bot, guild_id)
            if guild_id not in guild_ids or not _queues[guild_id]:
                del _queues[guild_id]


async def _flush_guild(bot, guild_id: int):
    queue = _queues[guild_id]
    while queue:
        channel_id = get_guild_cfg(guild_id).get("game_servers_channel")
        if not channel_id:
            queue.clear()
            return
        notice = queue[0]
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            await channel.send(silent=True, **notice.payload)
        except Exception as exc:
            if _retryable(exc):
                logger.warning("[game servers] notice for guild %s will be retried: %s", guild_id, exc)
                queue[:] = [n for n in queue if n.event not in JOIN_EVENTS]
                for late in queue:
                    # Discord shows this in the footer, so a late notice still
                    # says when it happened.
                    late.payload["embed"].timestamp = datetime.datetime.fromtimestamp(
                        late.created, datetime.timezone.utc)
                return
            logger.exception("[game servers] announce failed for guild %s", guild_id)
        # A newer notice may have replaced it during the send.
        if notice in queue:
            queue.remove(notice)
