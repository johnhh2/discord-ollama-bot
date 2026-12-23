"""Dailies channel: a self-cleaning channel with a single 'Claim your dailies'
embed. Reacting 🗓️ runs the player's dailies (daily coin reward + all
remaining scratchoffs) right there in the channel. Once the scratchoffs are
revealed, their last message offers the flip, slots, race and lottery
buttons (src/gambling/scratch_view.py). Reacting ⚙️ opens the player's own
dailies settings (src/dailies_settings.py).

Configured per-guild with `!settings channel dailies #channel` — the channel id,
claim-message id, and last-reset day all live in the guild_settings JSON blob
(no dedicated table/migration needed).

Cleanliness rules:
- On boot (and whenever the setting is applied) the channel is purged of
  everything except the claim embed.
- Any other message posted in the channel — user chatter, command invocations,
  claim results, this bot's own sends — is deleted after 5 minutes. Exceptions
  (tracked in cfg["dailies_keep_ids"] via src/dailies.py): scratchoff/flip/
  slots/race results where 10k+ was won or lost stay up until the reset, and
  unscratched scratchoffs until 5 minutes after they're finished.
- At the 5am CT daily reset the claim embed is reposted, which clears all
  claim reactions so players can click again. The repost doubles as a purge
  and drops the kept big wins along with everything else.
- On a day with a global event (src/global_events.py) a short embed follows
  the claim embed and is kept until the reset.
"""
import asyncio
import logging

import discord
from discord.ext import commands, tasks

from src.helpers import emb, C_GOLD, fetch_member
from src.economy import _ct_today, next_daily_reset_ts
from src.persistence import save_guild_settings
from src.guild_config import get_guild_cfg
from src.features import feature_enabled
from src.gambling.scratchoff import play_scratchoffs
from src.dailies import DAILIES_KEEP_MIN, DAILIES_MESSAGE_TTL, keep_until_reset
from src.dailies_settings import open_daily_settings
from src.economy import _ensure_user
from src.events import claim_daily, post_daily_claim
from src.permissions import is_silenced
from src.streaks import bump_streak
from src.reactions import seed_reactions
from src.welcome_gifts import AcceptGiftButton, gift_embed, gift_view, note_gifts, owed_gift
from src import visitors
from src import global_events, state


DAILIES_CLAIM_EMOJI = "🗓️"     # :calendar_spiral: — claim dailies
DAILIES_SETTINGS_EMOJI = "⚙️"  # :gear: — open the player's dailies settings
# Tuple order is the order reactions are added to (and shown on) the embed.
DAILIES_ALL_EMOJIS = (DAILIES_CLAIM_EMOJI, DAILIES_SETTINGS_EMOJI)
DAILIES_TITLE = "🗓️ Claim your dailies"


async def _delete_unless_kept(message: discord.Message, delay: float):
    """Delete `message` after `delay` — unless it turns out to be the claim
    embed or a kept big-win scratchoff result (dailies_keep_ids).

    The exemptions are checked at deletion time, not schedule time: the gateway
    can deliver MESSAGE_CREATE for a freshly posted claim embed (or a big-win
    result) before refresh_dailies_channel / play_scratchoffs has recorded its
    id, so an up-front check races and schedules the message itself for
    deletion. By the time the TTL expires the config has long settled.
    """
    await asyncio.sleep(delay)
    cfg = state.guild_settings.get(str(message.guild.id))
    if cfg:
        if message.id == cfg.get("dailies_message_id"):
            return
        if message.id in cfg.get("dailies_keep_ids", []):
            return
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass


def _dailies_emojis(guild_id: int) -> tuple:
    """The reactions a guild's claim embed gets: everything, or just 🗓️ where
    gambling is off (every setting is about scratchoffs and the bet)."""
    return DAILIES_ALL_EMOJIS if feature_enabled(guild_id, "gambling") else (DAILIES_CLAIM_EMOJI,)


def _dailies_body(guild_id: int) -> str:
    gambling = feature_enabled(guild_id, "gambling")
    what = "claim your daily reward and play all of your daily scratchoffs" if gambling else "claim your daily reward"
    lines = [
        f"React below to {what}.\n\n"
        "Results (and any other messages here) are cleared after 5 minutes — "
        f"except results where {DAILIES_KEEP_MIN:,} 🪙 or more was won or "
        "lost, which are kept until the dailies reset"
        + (", and scratchoffs you haven't finished.\n" if gambling else ".\n")
        + f"Dailies reset <t:{next_daily_reset_ts()}:R>.\n\n"
        f"{DAILIES_CLAIM_EMOJI} claim dailies"
    ]
    if gambling:
        lines += [
            f"{DAILIES_SETTINGS_EMOJI} change your dailies settings\n",
            "Once your scratchoffs are revealed, the buttons below them let you bet the daily "
            "reward + scratchoff winnings or buy today's lottery ticket.",
        ]
    return "\n".join(lines)


async def _update_claim_reactions(claim_msg, guild_id: int) -> bool:
    """Bring a claim embed kept from earlier today up to date after its
    reactions changed (an update, or gambling switched on or off)."""
    try:
        await claim_msg.edit(embed=emb(DAILIES_TITLE, _dailies_body(guild_id), C_GOLD))
        await claim_msg.clear_reactions()
    except discord.HTTPException:
        # Old reactions may stay, but on_raw_reaction_add ignores them.
        logging.warning("[dailies] guild=%s couldn't update the claim embed", guild_id)
    return await seed_reactions(claim_msg, _dailies_emojis(guild_id), what=f"dailies guild={guild_id}")


async def refresh_dailies_channel(bot, guild_id: int):
    """Bring a guild's dailies channel to its canonical state.

    Purges everything except the current claim embed; if that embed is missing
    or stale (a new gameplay-day started since it was posted), it is purged too
    and a fresh embed + reactions posted — which is how claim reactions get
    reset at 5am CT. Idempotent, so boot, the minute loop and the settings
    command can all call it. No-op when the guild has no dailies channel.
    """
    cfg = get_guild_cfg(guild_id)
    ch_id = cfg.get("dailies_channel")
    if not ch_id or not feature_enabled(guild_id, "economy"):
        return
    try:
        channel = bot.get_channel(ch_id) or await bot.fetch_channel(ch_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        logging.warning("[dailies] guild=%s channel %s unavailable", guild_id, ch_id)
        return

    today = _ct_today()
    claim_msg = None
    msg_id = cfg.get("dailies_message_id")
    if msg_id and cfg.get("dailies_reset_day") == today:
        try:
            claim_msg = await channel.fetch_message(msg_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            claim_msg = None

    # Purge everything except the claim embed we're keeping and any big-win
    # results pinned until the reset. A stale/missing claim embed means a new
    # gameplay-day (or a lost embed): clear the whole channel, kept wins
    # included, and drop their ids.
    if claim_msg is not None:
        keep_ids = {claim_msg.id, *cfg.get("dailies_keep_ids", [])}
    else:
        keep_ids = set()
        cfg.pop("dailies_keep_ids", None)
        for key in ("global_event_posted_day", "global_event_message_id"):
            cfg.pop(key, None)  # the purge takes the event post too
    seen: set[int] = set()

    def _purgeable(m) -> bool:
        seen.add(m.id)
        return m.id not in keep_ids
    try:
        await channel.purge(limit=None, check=_purgeable, bulk=True)
    except (discord.Forbidden, discord.HTTPException):
        logging.warning("[dailies] guild=%s purge failed (missing Manage Messages?)", guild_id)
    else:
        # The purge read the whole channel: a kept event post that's gone (a
        # mod deleted it) is posted again below.
        event_id = cfg.get("global_event_message_id")
        if claim_msg is not None and event_id is not None and event_id not in seen:
            _forget_event_post(cfg, event_id)

    if claim_msg is None:
        try:
            # Posted by the 5am reset / boot sweep — nobody asked for it, and
            # it pings nobody, so it must not push-notify channel subscribers.
            claim_msg = await channel.send(embed=emb(DAILIES_TITLE, _dailies_body(guild_id), C_GOLD), silent=True)
        except (discord.Forbidden, discord.HTTPException):
            logging.warning("[dailies] guild=%s failed to post claim embed", guild_id)
            return
        # Record the id before seeding: on_raw_reaction_add keys on it, and
        # players click 🗓️ the moment it appears, before ⚙️ lands.
        # A seeding failure leaves the day unstamped, so the next minute tick
        # reposts; clicks on the half-seeded embed still work.
        cfg["dailies_message_id"] = claim_msg.id
        if not await seed_reactions(claim_msg, _dailies_emojis(guild_id), what=f"dailies guild={guild_id}"):
            return
    elif cfg.get("dailies_emojis") != list(_dailies_emojis(guild_id)):
        if not await _update_claim_reactions(claim_msg, guild_id):
            return

    cfg["dailies_emojis"] = list(_dailies_emojis(guild_id))
    cfg["dailies_reset_day"] = today
    await _post_global_event(channel, cfg, guild_id, today)
    await save_guild_settings()


def _global_event_embed(event: global_events.GlobalEvent) -> discord.Embed:
    return emb(f"{event.emoji} {event.name}", f"{event.body}\nEnds <t:{next_daily_reset_ts()}:R>.", C_GOLD)


def _event_key() -> str:
    event = global_events.current()
    return event.key if event is not None else global_events.NONE


def _event_posted(cfg: dict, today: str) -> bool:
    """Whether the guild shows today's event as it stands; `!rig event` can
    change it after the post."""
    return cfg.get("global_event_posted_day") == today and cfg.get("global_event_posted_key") == _event_key()


def _forget_event_post(cfg: dict, message_id: int) -> None:
    """Unstamp a vanished event post so the next refresh or tick posts it again."""
    for key in ("global_event_posted_day", "global_event_posted_key", "global_event_message_id"):
        cfg.pop(key, None)
    cfg["dailies_keep_ids"] = [mid for mid in cfg.get("dailies_keep_ids", []) if mid != message_id]


async def _post_global_event(channel, cfg: dict, guild_id: int, today: str) -> None:
    """Post today's global event under the claim embed, kept until the next
    reset purges it, replacing a post of a different event from earlier
    today. Skipped where its feature is off. Not stamped until the day is
    rolled, so the next tick tries again. A failed send is retried on the next
    tick, except Forbidden, which would only fail again every minute."""
    if _event_posted(cfg, today) or not global_events.rolled_for():
        return
    old = cfg.pop("global_event_message_id", None)
    replacing = old is not None and cfg.get("global_event_posted_day") == today
    event = global_events.current()
    # Stamped before any await, so an overlapping refresh can't post it too.
    cfg["global_event_posted_day"] = today
    cfg["global_event_posted_key"] = key = _event_key()
    if replacing:
        cfg["dailies_keep_ids"] = [mid for mid in cfg.get("dailies_keep_ids", []) if mid != old]
        await delete_event_post(channel, old, guild_id)
    if event is None or not feature_enabled(guild_id, event.feature):
        return
    try:
        msg = await channel.send(embed=_global_event_embed(event), silent=True)
    except discord.Forbidden:
        logging.warning("[dailies] guild=%s can't post the global event (missing permissions)", guild_id)
        return
    except discord.HTTPException:
        logging.warning("[dailies] guild=%s couldn't post the global event; retrying next tick", guild_id)
        # Unless a rig or another refresh re-stamped it meanwhile.
        if (cfg.get("global_event_posted_day") == today and cfg.get("global_event_posted_key") == key
                and "global_event_message_id" not in cfg):
            cfg.pop("global_event_posted_day", None)
        return
    keep_until_reset(cfg, msg.id)
    cfg["global_event_message_id"] = msg.id


async def delete_event_post(channel, message_id: int, guild_id: int) -> None:
    try:
        await (await channel.fetch_message(message_id)).delete()
    except discord.NotFound:
        pass
    except discord.HTTPException:
        logging.warning("[dailies] guild=%s couldn't delete the old global event post", guild_id)


async def post_global_event(bot, guild_id: int) -> None:
    """Post a missing event without a refresh's purge, which would cut short
    results still inside their 5-minute TTL."""
    cfg = get_guild_cfg(guild_id)
    ch_id = cfg.get("dailies_channel")
    if not ch_id or not feature_enabled(guild_id, "economy"):
        return
    try:
        channel = bot.get_channel(ch_id) or await bot.fetch_channel(ch_id)
    except discord.HTTPException:
        logging.warning("[dailies] guild=%s channel %s unavailable", guild_id, ch_id)
        return
    await _post_global_event(channel, cfg, guild_id, _ct_today())
    await save_guild_settings()


class DailiesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Serializes refreshes so a boot sweep and the minute loop can't both
        # repost the claim embed for the same guild.
        self._refresh_lock = asyncio.Lock()
        self._reset_task.start()

    async def cog_load(self):
        self.bot.add_dynamic_items(AcceptGiftButton)

    def cog_unload(self):
        self._reset_task.cancel()
        if isinstance(self.bot, commands.Bot):
            self.bot.remove_dynamic_items(AcceptGiftButton)

    async def _refresh_all(self):
        async with self._refresh_lock:
            for gid_str, cfg in list(state.guild_settings.items()):
                if not cfg.get("dailies_channel"):
                    continue
                try:
                    await refresh_dailies_channel(self.bot, int(gid_str))
                except Exception:
                    logging.exception("[dailies] refresh failed for guild %s", gid_str)

    @commands.Cog.listener()
    async def on_ready(self):
        # Boot sweep: clears anything that accumulated while offline and
        # reposts the claim embed if a reset was missed. on_ready re-fires on
        # gateway reconnects; the refresh is idempotent so that's fine.
        import src.persistence as _pkg
        await _pkg.init_done.wait()
        await global_events.ensure_rolled()
        await self._refresh_all()

    @tasks.loop(minutes=1)
    async def _reset_task(self):
        """Repost the claim embed when the 5am CT gameplay-day rolls over,
        clearing claim reactions so everyone can click again. Guarded — a
        failed tick must not stop the loop for good."""
        try:
            # Rolled bot-wide, dailies channel or not: the effects apply everywhere.
            await global_events.ensure_rolled()
            today = _ct_today()
            channels = [(int(g), cfg) for g, cfg in state.guild_settings.items() if cfg.get("dailies_channel")]
            stale = [gid for gid, cfg in channels if cfg.get("dailies_reset_day") != today]
            unposted = [gid for gid, cfg in channels if gid not in stale and not _event_posted(cfg, today)]
            if not stale and not unposted:
                return
            async with self._refresh_lock:
                for gid in stale:
                    try:
                        await refresh_dailies_channel(self.bot, gid)
                    except Exception:
                        logging.exception("[dailies] reset failed for guild %s", gid)
                for gid in unposted:
                    try:
                        await post_global_event(self.bot, gid)
                    except Exception:
                        logging.exception("[dailies] event post failed for guild %s", gid)
        except Exception:
            logging.exception("[dailies] reset tick failed")

    @_reset_task.before_loop
    async def _before_reset_task(self):
        await self.bot.wait_until_ready()
        import src.persistence as _pkg
        await _pkg.init_done.wait()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if payload.guild_id is None:
            return
        cfg = state.guild_settings.get(str(payload.guild_id))
        if not cfg or payload.message_id != cfg.get("dailies_message_id"):
            return
        emoji = str(payload.emoji)
        if emoji not in DAILIES_ALL_EMOJIS:
            return
        if not feature_enabled(payload.guild_id, "economy"):
            return
        if emoji not in _dailies_emojis(payload.guild_id):
            return
        if is_silenced(payload.user_id, payload.guild_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        member = payload.member or await fetch_member(guild, payload.user_id)
        if member is None or member.bot:
            return
        try:
            channel = self.bot.get_channel(payload.channel_id) or await self.bot.fetch_channel(payload.channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        if emoji == DAILIES_SETTINGS_EMOJI:
            try:
                # Taken back off so the next click opens the panel again.
                claim_msg = await channel.fetch_message(payload.message_id)
                await claim_msg.remove_reaction(emoji, member)
            except discord.HTTPException:
                pass
            await _ensure_user(member.id)
            await open_daily_settings(self.bot, member, channel)
            return
        # A dailies click counts toward the daily streak exactly like a
        # command would (no-op after the day's first). Counted before the
        # run so a Discord hiccup mid-dailies can't cost the user the day.
        await bump_streak(member.id, member.display_name, guild.id, channel, _ct_today())
        await self._run_dailies(member, channel, guild)

    async def _run_dailies(self, member, channel, guild):
        """Run all of the member's dailies in `channel`.

        Extension point for future daily claims: every step is idempotent per
        gameplay-day (each has its own daily gate), so a second click pays
        nothing. It reports the daily limit, or reposts unscratched cards.
        Result messages need no explicit cleanup; on_message below schedules
        deletion for everything posted in the dailies channel.

        A new or returning player is offered their gift first; its Accept
        Gift button calls this again once it has paid.
        """
        note_gifts(member.id)
        gift = owed_gift(member.id)
        if gift is not None:
            await channel.send(embed=gift_embed(gift, member), view=gift_view(gift, member.id), silent=True)
            return
        if not feature_enabled(guild.id, "gambling"):
            await post_daily_claim(member, channel)
            return
        # reserve_claim: auto-repair leaves the claimed coins for the bet.
        claim = await claim_daily(member, reserve_claim=True)
        await play_scratchoffs(self.bot, member, channel, guild, claim=claim)
        # The one place a visitor comes from (AGENTS.md: Daily visitors).
        await visitors.dailies_click(member, channel, guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Schedule deletion of every non-claim message in a dailies channel —
        claim results, normal user chatter, command replies, and this bot's
        own sends alike. The claim embed and kept big-win results are exempted
        inside _delete_unless_kept at deletion time; the id check here is only
        a fast path and can be stale for a just-reposted embed."""
        if message.guild is None:
            return
        cfg = state.guild_settings.get(str(message.guild.id))
        if not cfg or message.channel.id != cfg.get("dailies_channel"):
            return
        if message.id == cfg.get("dailies_message_id"):
            return
        asyncio.create_task(_delete_unless_kept(message, DAILIES_MESSAGE_TTL))


async def setup(bot):
    await bot.add_cog(DailiesCog(bot))
