import asyncio
import logging
import random
import datetime

import discord
from discord.ext import commands, tasks

from src.helpers import (
    ack_slash,
    emb, C_GREEN, C_RED, C_GOLD, C_PURPLE, C_GREY,
    toggle_member_role, announce_record,
)
from src.economy import (
    add_balance, _ct_now, _ct_today, do_daily_reset, _ensure_user, record_gambling_event,
)
from src.permissions import (
    check_game_channel,
)
from src.leveling import grant_xp
from src.persistence import (
    save_economy, save_gambler_streak,
    save_rigged_scratch, try_set_record
)
from src.guild_config import get_guild_cfg
from src.config import SCRATCHOFF_MAX_DAILY
from src.artifacts import scratchoff_daily_cap
from src.gambling.scratch_day import (
    SCRATCH_COMMANDS, day_groups, draw_card, get_day, open_cards,
)
from src.gambling.scratch_view import SCRATCH_ITEMS, auto_buy_tickets, post_cards
from src import state, status_manager


# ─────────────────────────────────────────────────────────────────────────────
# Gambler role helpers
# ─────────────────────────────────────────────────────────────────────────────

async def get_or_create_gamblers_role(guild: discord.Guild) -> discord.Role | None:
    """The 'Gamblers' role, created on demand; None if creation fails."""
    role = discord.utils.get(guild.roles, name="Gamblers")
    if role is None:
        try:
            role = await guild.create_role(name="Gamblers", reason="Auto-created for gambler role tracking")
        except Exception:
            return None
    return role


GAMBLER_ROLE_STREAK_REQUIRED = 3


def _get_streak_entry(uid_key: str) -> dict:
    """Return the streak entry as a dict {date, count}, normalizing legacy str entries."""
    entry = state.gambler_streak.get(uid_key)
    if entry is None:
        return {"date": None, "count": 0}
    if isinstance(entry, dict):
        return {"date": entry.get("date"), "count": int(entry.get("count", 1))}
    return {"date": entry, "count": 1}


async def update_gambler_streak(uid: int, today_ct: str) -> int:
    """Bump the user's full-day scratchoff streak. Returns the new streak count."""
    uid_key = str(uid)
    yesterday = (datetime.date.fromisoformat(today_ct) - datetime.timedelta(days=1)).isoformat()
    entry = _get_streak_entry(uid_key)

    if entry["date"] == today_ct:
        return entry["count"]
    if entry["date"] == yesterday:
        new_count = entry["count"] + 1
    else:
        new_count = 1

    state.gambler_streak[uid_key] = {"date": today_ct, "count": new_count}
    await save_gambler_streak()
    return new_count


async def maybe_assign_gambler_role(guild: discord.Guild, member: discord.Member, channel: discord.abc.Messageable, streak_count: int):
    """Assign the Gamblers role if the user has hit the required streak. Does not remove on loss."""
    cfg = get_guild_cfg(guild.id)
    if not cfg.get("gambler_role_enabled", False):
        return
    if streak_count < GAMBLER_ROLE_STREAK_REQUIRED:
        return

    role = await get_or_create_gamblers_role(guild)
    if role and role not in member.roles:
        if await toggle_member_role(member, role, True, reason=f"Used all 3 scratchoffs {GAMBLER_ROLE_STREAK_REQUIRED} days in a row"):
            # The member just scratched their third card in this channel, so
            # they're already watching — mention for the highlight, no push.
            await channel.send(
                f"🎲 {member.mention} You've been automatically added to the **Gamblers** role for using all 3 scratchoffs **{GAMBLER_ROLE_STREAK_REQUIRED} days in a row**! "
                f"You'll be pinged whenever a slots jackpot or lottery is won. "
                f"Use `!gambler-role off` to opt out.",
                silent=True,
            )


# The presence line stays hidden until the server has scratched more than
# this many cards in the current gameplay-day.
SCRATCHOFF_STATUS_THRESHOLD = 3


def scratchoffs_today() -> int:
    """Total scratchoff cards played across all users this gameplay-day.

    Derived from the per-user scratch_used/scratch_date fields, so it rolls
    over at the normal 5am CT reset with no extra bookkeeping: entries whose
    scratch_date is stale simply stop counting.
    """
    today = _ct_today()
    users = state.economy.get("users") or {}
    return sum(
        int(u.get("scratch_used") or 0)
        for u in users.values()
        if u.get("scratch_date") == today
    )


def scratchoff_status_text() -> "str | None":
    """Presence line for the status manager; None hides it."""
    total = scratchoffs_today()
    if total <= SCRATCHOFF_STATUS_THRESHOLD:
        return None
    return f"{total}x 🎫 scratched today"


# Line sum (three distinct cells of 1–9, so 6–24) → payout.
CACTPOT_PAYOUTS = {
    6: 10000, 7: 36, 8: 720, 9: 360, 10: 80, 11: 252, 12: 108, 13: 72, 14: 54, 15: 180,
    16: 72, 17: 180, 18: 119, 19: 36, 20: 306, 21: 1080, 22: 144, 23: 1800, 24: 3600
}

class MiniCactpotGame:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.grid = list(range(1, 10))
        random.shuffle(self.grid)
        self.revealed = set()
        self.revealed.add(random.randint(0, 8))
        self.selections = []
        self.selected_line = None

    def get_grid_display(self):
        """Return a 3x3 grid display with numbers or letters A-I"""
        letters = ["A", "B", "C", "D", "E", "F", "G", "H", "I"]
        lines = []
        for row in range(3):
            row_str = ""
            for col in range(3):
                idx = row * 3 + col
                if idx in self.revealed:
                    row_str += str(self.grid[idx]).rjust(2) + " "
                else:
                    row_str += f" {letters[idx]} "
            lines.append(row_str)
        return "\n".join(lines)

    def get_line_sum(self, line_type: str, line_idx: int) -> int:
        """Get sum of a line. Types: row, col, diag1, diag2"""
        cells = []
        if line_type == "row":
            cells = [line_idx * 3, line_idx * 3 + 1, line_idx * 3 + 2]
        elif line_type == "col":
            cells = [line_idx, line_idx + 3, line_idx + 6]
        elif line_type == "diag1":
            cells = [0, 4, 8]
        elif line_type == "diag2":
            cells = [2, 4, 6]
        return sum(self.grid[i] for i in cells)

    def calculate_payout(self, line_type: str, line_idx: int) -> int:
        total = self.get_line_sum(line_type, line_idx)
        return CACTPOT_PAYOUTS.get(total, 0)


async def reveal_cards(bot, author, channel, guild, day: dict, idxs: list[int]) -> None:
    """Draw, pay and record the cards `idxs` from `open_cards`.

    Every card is drawn before the first await, so a caller that hasn't
    awaited since reading `open_cards` can't reveal one twice. A failure past
    that point never un-draws a card: add_balance credits the wallet in
    memory before saving it, so drawing the card again would pay it again.

    Ends with `auto_buy_tickets`, so every way of revealing the last card
    buys the ticket for a player who asked for that.
    """
    uid = author.id
    user = state.economy["users"][str(uid)]
    rig_used = False
    for idx in idxs:
        rig_used |= draw_card(uid, day, idx)
    payouts = [day["cards"][str(idx)]["payout"] for idx in idxs]
    day_total = user["scratch_won_today"]

    # One write saves the cards and their payout together.
    await add_balance(uid, sum(payouts))
    if rig_used:
        await save_rigged_scratch()
    for payout in payouts:
        if payout > 0:
            await record_gambling_event(guild.id if guild else None, uid, gained=payout, channel_id=channel.id)

    if guild is None:
        return
    for _ in idxs:
        _, leveled_up = await grant_xp(uid, "scratch", guild_id=guild.id)
        # _announce_levelup grants the coin reward and skips the
        # announcement itself when no channel is configured.
        if leveled_up:
            cog = bot.cogs.get("LevelingCog")
            if cog and isinstance(author, discord.Member):
                asyncio.create_task(cog._announce_levelup(author, guild.id))

    # "Best scratchoff day" record: the gameplay-day's combined payout. Set
    # as cards are revealed, so an unfinished day counts, but announced by
    # announce_finish so it's one embed.
    if day_total > 0 and await try_set_record(guild.id, "scratchoff_day", day_total, uid, author.display_name):
        day["record"] = [guild.id, day_total]
        await save_economy(uid=uid)
    await auto_buy_tickets(bot, author, channel, guild, day)


async def announce_finish(author, channel, guild, day: dict) -> None:
    """The messages that follow revealed cards: the Gamblers role, then the
    day's record. Called after the cards are shown, so they land below."""
    if guild is None:
        return
    if day["first"] + len(day["cards"]) >= SCRATCHOFF_MAX_DAILY:
        new_streak = await update_gambler_streak(author.id, day["day"])
        await maybe_assign_gambler_role(guild, author, channel, new_streak)
    if open_cards(author.id, day["day"]):
        return
    record = day.pop("record", None)  # popped before the await: announced once
    if record and record[0] == guild.id:
        await announce_record(channel, "scratchoff_day", author.display_name, record[1], holder_id=author.id)


async def play_scratchoffs(bot, author, channel, guild, *, claim=None) -> None:
    """Post the user's remaining daily scratchoffs: already revealed, or with
    a Scratch button each if they turned `!daily instant` off.

    Separate from cmd_scratches so the dailies-channel reaction handler can
    run a player's scratchoffs without a commands.Context. `author` must be a
    discord.Member for XP level-up announcements and the Gamblers role grant.
    A caller that claimed the daily passes its `DailyClaim` (src/events.py),
    which shows at the top of the message and joins the stake the bet buttons
    offer. Every card of the day is in the one message, which replaces any
    posted earlier.
    """
    uid = author.id
    await _ensure_user(uid)

    today = _ct_today()
    user = state.economy["users"][str(uid)]
    day = get_day(uid, today)
    if claim is not None:
        day["stake"] += claim.total - claim.prop_rev
        day["prop"] += claim.prop_rev

    todo = open_cards(uid, today)
    has_cards = bool(day_groups(day, todo))
    if claim is not None and has_cards:
        day["reward"] = {"text": claim.text}
    if not todo and claim is not None and has_cards:
        # The cards were used before the claim: repost the message so the
        # claim shows and can still be bet.
        await post_cards(bot, author, channel, guild, day)
        return
    if not todo:
        if claim is not None:
            await channel.send(embed=claim.embed, silent=True)  # no cards to show it on
        await save_economy(uid=uid)
        cap = scratchoff_daily_cap(uid)
        await channel.send(embed=emb("🎰 Daily Limit", f"**{author.display_name}** has used all **{cap}** daily scratchoffs.\nCome back tomorrow!", C_GOLD), silent=True)
        return

    if not user.get("scratchoff_seen_rewards", False):
        user["scratchoff_seen_rewards"] = True
        day["hint"] = True

    if not user.get("daily_instant", True):
        await post_cards(bot, author, channel, guild, day)
        return
    await reveal_cards(bot, author, channel, guild, day, todo)
    await post_cards(bot, author, channel, guild, day)
    await announce_finish(author, channel, guild, day)


class ScratchoffCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        status_manager.register("scratchoffs", scratchoff_status_text)
        self._daily_reset_task.start()

    async def cog_load(self):
        self.bot.add_dynamic_items(*SCRATCH_ITEMS)

    def cog_unload(self):
        status_manager.unregister("scratchoffs")
        self._daily_reset_task.cancel()
        if isinstance(self.bot, commands.Bot):
            self.bot.remove_dynamic_items(*SCRATCH_ITEMS)

    @tasks.loop(minutes=1)
    async def _daily_reset_task(self):
        """Reset daily counters at 5am CT. Guarded — a failed tick must not
        stop the loop for good."""
        try:
            now_ct = _ct_now()
            if now_ct.hour != 5 or now_ct.minute != 0:
                return
            today = now_ct.date().isoformat()
            if state.economy.get("last_daily_reset") != today:
                await do_daily_reset()
        except Exception:
            logging.exception("[scratchoff] daily reset tick failed")

    @_daily_reset_task.before_loop
    async def _before_daily_reset_task(self):
        # State must be loaded before the reset can compare/stamp dates.
        await self.bot.wait_until_ready()
        from src.persistence import init_done
        await init_done.wait()

    @commands.command(name=SCRATCH_COMMANDS[0], aliases=list(SCRATCH_COMMANDS[1:]),
                      help="Play all of your free daily scratchoffs, matching symbols to the daily goal "
                           f"({SCRATCHOFF_MAX_DAILY} a day, plus any from artifacts)")
    async def cmd_scratches(self, ctx: commands.Context):
        if await check_game_channel(ctx, "Gambling"):
            return
        from src.events import claim_daily  # at call time: events imports the cogs' dependencies
        # No daily here for companion bots, as with XP; they can type !daily.
        claim = None if ctx.author.bot else await claim_daily(ctx.author, reserve_claim=True)
        await play_scratchoffs(ctx.bot, ctx.author, ctx.channel, ctx.guild, claim=claim)
        if not ctx.author.bot:
            from src import visitors
            await visitors.greet(ctx.author, ctx.channel, ctx.guild)

    @commands.hybrid_command(name="streak",
                             description="Your scratchoff streak and how close you are to the Gamblers role",
                             help="Show your scratchoff streak and how close you are to the Gamblers role")
    async def cmd_streak(self, ctx: commands.Context):
        await ack_slash(ctx)
        uid = ctx.author.id
        await _ensure_user(uid)

        today_ct = _ct_today()
        yesterday = (datetime.date.fromisoformat(today_ct) - datetime.timedelta(days=1)).isoformat()

        user = state.economy["users"][str(uid)]
        scratch_used = user.get("scratch_used", 0) if user.get("scratch_date") == today_ct else 0
        cap = scratchoff_daily_cap(uid)
        entry = _get_streak_entry(str(uid))
        last_full_day = entry["date"]
        count = entry["count"]

        # Effective current streak: today/yesterday keep it alive; otherwise it's broken
        if last_full_day == today_ct:
            effective = count
            streak_text = f"🔥 **{effective}-day streak** — you filled all 3 today!"
            color = C_GREEN
        elif last_full_day == yesterday:
            effective = count
            streak_text = f"⏳ **{effective}-day streak** — fill all 3 today to extend it! ({scratch_used}/{cap} used today)"
            color = C_GOLD
        elif last_full_day:
            effective = 0
            streak_text = f"❌ **Streak broken** — last full day was `{last_full_day}` ({count}-day streak). Use all 3 today to start a new streak! ({scratch_used}/{cap} used today)"
            color = C_RED
        else:
            effective = 0
            streak_text = f"❌ **No streak yet** — use all 3 scratchoffs in a day to start one! ({scratch_used}/{cap} used today)"
            color = C_GREY

        cfg = get_guild_cfg(ctx.guild.id) if ctx.guild else {}
        role_enabled = cfg.get("gambler_role_enabled", False)
        role_line = ""
        if role_enabled:
            if effective >= GAMBLER_ROLE_STREAK_REQUIRED:
                role_line = "\n\n🎲 You've earned the **Gamblers** role!"
            else:
                role_line = f"\n\nFill all 3 **{GAMBLER_ROLE_STREAK_REQUIRED} days in a row** to auto-join the **Gamblers** role."

        await ctx.send(embed=emb("🎫 Scratchoff Streak", streak_text + role_line, color))

    @commands.command(name="scratchoffrewards", aliases=["scratchrewards", "scratchoffreward", "scratchreward"],
                      help="Show the scratchoff payout table and daily limit")
    async def cmd_scratchoff_rewards(self, ctx: commands.Context):
        embed = discord.Embed(title="🎫 Scratchoff Payouts", color=C_PURPLE)
        embed.description = "**Scratchoff** — Match symbols to your daily goal"

        table = "```\nMatches  Payout\n─────────────────\n"
        payouts = [
            ("0", "0 🪙"),
            ("1", "100 🪙"),
            ("2", "1,000 🪙"),
            ("3", "10,000 🪙"),
            ("4", "100,000 🪙"),
        ]

        for matches, payout in payouts:
            table += f"{matches}        {payout}\n"

        table += "─────────────────```"

        embed.add_field(name="Limit", value="**3 per day**", inline=False)
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(ScratchoffCog(bot))


