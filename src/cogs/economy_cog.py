import asyncio
import logging
import random
import time
import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from src.helpers import (
    ack_slash, format_duration,
    emb, C_GREEN, C_RED, C_GOLD, C_ORANGE, C_GREY, C_BLUE, parse_amount, parse_int_amount, send_ephemeral, fetch_member, shop_charge, OptionalMember,
    announce_record,
)
from src.economy import (
    add_balance, deduct_balance, get_balance, get_guild_house_balance,
    add_guild_house, insurance_refund, record_insurance_claim, sweep_insurance_subs, _ct_now, _ct_today, do_daily_reset, _ensure_user,
    next_daily_reset_ts, get_savings_value, add_savings, remove_savings,
    savings_growth, user_savings_daily_pct,
    seize_from_savings, record_crime_event, CRIME_ELIGIBLE_NET_WORTH,
    _maybe_latch_crime_eligible, GAMBLING_LOSS_RECORD, format_loss_record_detail,
)
from src.permissions import (
    requires_perm,
    is_silenced, is_admin,
)
from src.features import feature_enabled
from src.persistence import (
    save_economy, save_rigged_steal, save_guild_settings, save_property_owner,
    load_lottery, load_records, load_global_records, try_set_record,
)
from src.config import (
    DAILY_REWARD, DAILY_RESET_HOUR,
)
from src.coin_events import (
    event_budget_remaining, claim_event_budget, refund_event_budget, event_budget_status,
)
from src.dailies import keep_message_in_dailies_channel
from src.jail_reasons import (
    format_steal_reason, format_mug_reason, format_bankheist_reason, format_property_theft_reason,
)
from src.artifacts import bail_cost, steal_success_chance, crime_catch_chance, has_heist_partner, savings_boost_since
from src.rate_curves import savings_pct_text
from src.properties import bank_property_revenue, find_property
from src import property_theft
from src.property_repair import auto_repair, auto_repair_on, claim_report
from src.confirm_view import confirm_purchase
from src.spending import can_cover, offer_savings, spend
from src.forwarding import forward, refusal_for
from src.steal_view import open_steal_panel
from src.rankings_view import send_rankings
from src.crime_result import retry_mug, retry_property, retry_steal, show_crime_result
from src.crime_view import CrimeView
from src.wallet_view import WalletView
from src.reactions import seed_reactions
from src.welcome_gifts import note_gifts
from src import global_events
from src import idlerpg
from src import state


# (escape_chance, steal_pct, jail_chance, fine)
# Bail cost on jail = 10,000 + steal_amount/2, so higher steal_pct also raises bail.
STEAL_TIERS = [
    (0.10, 0.10, 0.25, 1000),
    (0.09, 0.15, 0.30, 1350),
    (0.08, 0.20, 0.35, 3250),
]


# Every crime's sentence scales with the take it went for: (exclusive upper
# bound, seconds). A flat day made a 500-coin pickpocket cost the same as a
# six-figure heist. Past the last bound, CRIME_JAIL_MAX_SECS.
CRIME_JAIL_BRACKETS = (
    (5_000, 12 * 3600),
    (25_000, 86_400),
    (100_000, 2 * 86_400),
    (250_000, 3 * 86_400),
)
CRIME_JAIL_MAX_SECS = 4 * 86_400


def crime_jail_seconds(take: int) -> int:
    for bound, secs in CRIME_JAIL_BRACKETS:
        if take < bound:
            return secs
    return CRIME_JAIL_MAX_SECS


def _heisted_today(uid: int) -> bool:
    """One successful bank heist per player per gameplay day; the day is
    claimed on the winning roll (see _bankheist_resolve)."""
    return state.economy["users"].get(str(uid), {}).get("heist_success_day") == _ct_today()


# ── Shared crime-score record ─────────────────────────────────────────────────
# !steal and !bankheist compete for ONE record rather than two: the biggest
# single payout a crime put in the thief's (or crew's) pocket. The crime that
# set it rides along in extra_json as `crime_type` so !records and the
# record-broken announcement can name it. !mug stays out: the mugger pays the
# muggers and keeps nothing, so a mug "record" would just be the most anyone
# spent on hurting a player — buyable by whoever is richest (migration 0083
# cleared the rows mugs had set).
CRIME_RECORD_CATEGORY = "crime"

CRIME_TYPE_LABELS = {
    "steal": "Steal",
    "bankheist": "Bank Heist",
    "property_theft": "Property Theft",
}


def format_crime_record_detail(rec: dict) -> str:
    """Render the 'which crime, on whom, split how' line for a crime record.

    Shared by the !records entry and the announce_record detail line so the
    two can't drift. `rec` is a record dict (or the meta kwargs about to be
    stored) — everything past `crime_type` is optional, so an older row
    written before a field existed still renders.

    A bankheist row carries `crew`: every participant and their cut. Cuts are
    equal except for the integer-division remainder the host pockets, so the
    common case collapses to a single "N 🪙 each"; when the remainder makes
    them differ, each cut is spelled out instead.
    """
    parts = [CRIME_TYPE_LABELS.get(rec.get("crime_type"), "Crime")]

    victim = rec.get("victim")
    if victim:
        parts.append(f"robbed {victim}")

    crew = rec.get("crew") or []
    if crew:
        cuts = [int(c.get("cut", 0)) for c in crew]
        names = [str(c.get("name", "?")) for c in crew]
        if len(set(cuts)) == 1:
            parts.append(f"crew: {', '.join(names)} — {cuts[0]:,} 🪙 each")
        else:
            parts.append(
                "crew: " + ", ".join(f"{n} {c:,} 🪙" for n, c in zip(names, cuts))
            )

    return " • ".join(parts)


async def try_set_crime_record(
    channel, guild, amount: int, holder_id: int, holder_name: str,
    crime_type: str, victim_name: str, **meta,
) -> bool:
    """Offer `amount` to the shared crime-score record, announcing on a break.

    `holder_name` is the display string the record is attributed to — a single
    thief for !steal, the whole crew for a !bankheist (the user-visible
    holder of a group score is the group). `holder_id` stays a real user id
    either way so the tie-break and any future per-user lookup still work.

    Returns whether the record was taken. Crimes that took nothing (`amount`
    <= 0) and crimes outside a guild never compete.
    """
    if guild is None or amount <= 0:
        return False
    meta = {"crime_type": crime_type, "victim": victim_name, **meta}
    if not await try_set_record(
        guild.id, CRIME_RECORD_CATEGORY, amount, holder_id, holder_name, **meta,
    ):
        return False
    await announce_record(
        channel, CRIME_RECORD_CATEGORY, holder_name, amount,
        detail=format_crime_record_detail(meta), holder_id=holder_id,
    )
    return True


def _is_public_channel(channel) -> bool:
    """True if @everyone can view this channel, i.e. it's public.

    Crimes (steal / mug / bankheist) are blocked in private channels so they
    can only target people in the open. DMs / non-guild contexts return False."""
    guild = getattr(channel, "guild", None)
    if guild is None:
        return False
    default_role = getattr(guild, "default_role", None)
    perms_for = getattr(channel, "permissions_for", None)
    if default_role is None or perms_for is None:
        # Channel doesn't expose permission introspection (e.g. an exotic
        # channel type) — fail open and treat it as public.
        return True
    return bool(perms_for(default_role).view_channel)


def _crime_public_only_error(ctx) -> discord.Embed | None:
    """Return an error embed if this crime can't run in the current channel
    because it's private, else None. Crimes are public-channel only."""
    if not _is_public_channel(ctx.channel):
        return emb(
            "🔒 Private Channel",
            "Crimes can only be committed out in the open — try this in a public channel.",
            C_RED,
        )
    return None


def _property_cap_block(now: float) -> str:
    """!economy's view of the per-player deed cap: the cap now and a bar of
    the economy's net worth toward the next step (src/property_supply.py)."""
    from src.leveling import _bar
    from src.property_supply import cap_progress, economy_net_worth
    net_worth = economy_net_worth(now)
    cap, next_cap, target = cap_progress(net_worth)
    pct = min(100, int(net_worth * 100 / target)) if target else 100
    return (
        f"\n**Property cap:** {cap} deeds per player\n"
        f"`{_bar(net_worth, target)}` {pct}% to {next_cap}\n"
        f"{net_worth:,} / {target:,} 🪙 ({max(0, target - net_worth):,} to go)\n"
        "*Counts wallets, savings, property and artifacts; rechecked daily at the 5am CT reset.*\n"
    )


def _is_jailed(uid: int) -> bool:
    """Sync jail read for places that can't await (the heist lobby's
    reaction predicate). A user with no economy row has never been jailed."""
    return time.time() < state.economy["users"].get(str(uid), {}).get("jail_until", 0)


class _NpcCrewMember:
    """Silas — the stand-in accomplice the heist-partner artifact supplies.

    Quacks like a Member for the roster and chance code (display_name,
    mention, id); `is_npc` marks the paths that must treat him differently:
    he has no wallet (his cut goes to the guild's house pot), can't be
    jailed, and never holds a record. His level is fixed, not looked up."""
    is_npc = True
    id = 0
    bot = False
    display_name = "Silas"
    mention = "**Silas**"
    level = 1


SILAS = _NpcCrewMember()


def _is_npc(member) -> bool:
    return bool(getattr(member, "is_npc", False))


def _jail_body(name: str, jail_until_ts: float, reason: str | None) -> str:
    """Render the standard 'in jail' embed body. Omits the Reason line
    when reason is None/empty (legacy jails written before jail_reason existed)."""
    body = f"**{name}** is locked up! Released <t:{int(jail_until_ts)}:R>."
    if reason:
        body += f"\nReason: {reason}"
    return body


def _insurance_refund_line(victim_name: str, refunded: int) -> str:
    """Trailing line for a crime result embed when the victim's insurance
    paid out. Empty when nothing was refunded."""
    if refunded <= 0:
        return ""
    return f"\n🛡️ **{victim_name}**'s insurance refunded them **{refunded:,} 🪙**."


def _robbed_ping(victim_id: int, verb: str, refunded: int) -> str:
    """The one explicit victim ping a successful crime sends."""
    tail = f" Insurance refunded **{refunded:,} 🪙**." if refunded > 0 else ""
    return f"🚨 <@{victim_id}> — you've been {verb}!{tail}"


async def _ping_robbed(ctx: commands.Context, victim_id: int, verb: str, refunded: int) -> None:
    """Send the victim ping. silent=False on purpose: ctx.send defaults to
    silent, and a silent mention never notifies — the victim is the one
    person in the channel who didn't type the command and should hear it."""
    await ctx.send(_robbed_ping(victim_id, verb, refunded), silent=False)


async def _chase(ctx: commands.Context, success: bool):
    """The robber-and-cop chase a steal plays before its result; returns the
    message, which the caller edits into the result."""
    track = 20
    msg = None

    def build_frame(robber_p, cop_p, done=False, caught=False):
        robber_icon = "🏃" if not caught else "🤜"
        r_track = "░" * robber_p + robber_icon + "░" * (track - robber_p)
        c_track = "░" * cop_p + "👮" + "░" * (track - cop_p)
        lines = [f"`{r_track}` 🦹", f"`{c_track}` 🚔"]
        if done:
            lines.append("\n**You got caught!** 🚨" if caught else "\n**Escaped!** 💨")
        return "\n".join(lines)

    steps = 8
    if success:
        robber_steps = [int(track * (i + 1) / steps) for i in range(steps)]
        cop_steps = [max(0, int(track * (i + 1) / steps) - random.randint(3, 6)) for i in range(steps)]
    else:
        half = steps // 2
        robber_steps = [int((track // 2) * (i + 1) / half) if i < half else track // 2 for i in range(steps)]
        cop_steps = [max(0, int((track // 2) * (i + 1) / half) - random.randint(2, 4)) if i < half
                     else min(track // 2, int((track // 2) + (track // 2) * (i - half + 1) / (steps - half)))
                     for i in range(steps)]

    for i in range(steps):
        caught_now = (not success) and (i == steps - 1)
        frame = build_frame(robber_steps[i], cop_steps[i], done=(i == steps - 1), caught=caught_now)
        e = emb("🦹 Robbery in Progress...", frame, C_ORANGE)
        if msg is None:
            # silent=True: the animation (and the result embed it edits into)
            # must never notify the channel; the victim gets one explicit
            # ping instead.
            msg = await ctx.send(embed=e, silent=True)
        else:
            await msg.edit(embed=e)
        await asyncio.sleep(0.6)
    return msg


def _typed_rest(ctx: commands.Context, argument: str) -> str:
    """Everything typed after the command, for a converter whose value can
    be several tokens ("Moon Base"); `argument` when nothing was typed."""
    if ctx.prefix is not None and ctx.invoked_with:
        return ctx.message.content[len(ctx.prefix) + len(ctx.invoked_with):].strip() or argument
    return argument


class _StealTarget(commands.Converter):
    """`!steal`'s argument: a property's name (or an owner's custom name)
    wins over a member's. The whole argument text is tried as a deed, since
    "Moon Base" is two tokens; anything else goes to OptionalMember."""

    async def convert(self, ctx: commands.Context, argument: str):
        prop = find_property(_typed_rest(ctx, argument))
        if prop is not None:
            return prop
        return await OptionalMember().convert(ctx, argument)


class _DeedGift:
    """`!give`'s words when they name a property instead of coins."""

    def __init__(self, words: tuple[str, ...]):
        self.words = words


class _PayTarget(commands.Converter):
    """`!pay`'s first argument: the member to pay, unless everything typed
    names a property to give (`!give Moon Base @user`, either way round;
    see `split_gift`). Nothing is resolved here, so `!assets gift` asks
    about an unclear user once."""

    async def convert(self, ctx: commands.Context, argument: str):
        from src.cogs.assets_cog import split_gift  # at call time: a cog module, reloaded as an extension
        words = tuple(_typed_rest(ctx, argument).replace('"', "").split())
        if ctx.bot.get_command("assets gift") is not None and split_gift(words, ctx.author.id, payable=True):
            return _DeedGift(words)
        return await OptionalMember().convert(ctx, argument)


def _deed_label(prop: dict, row: dict | None) -> str:
    custom = row.get("custom_name") if row else None
    return f"{prop['emoji']} **{custom}** ({prop['name']})" if custom else f"{prop['emoji']} **{prop['name']}**"


def _bail_base(jdata: dict) -> int:
    """Bail before artifact discounts: a jail's fixed price if it set one
    (property theft), else the formula on bail_amount."""
    if jdata.get("bail_price"):
        return int(jdata["bail_price"])
    return 10_000 + int(jdata.get("bail_amount", 0) or 0) // 2


def _crime_wave_tag() -> str:
    return f" ({global_events.label('crime_wave')})" if global_events.active("crime_wave") else ""


def wallet_steal_odds(thief_id: int, victim_bal: int, tier: int) -> dict:
    """What a wallet steal at `tier` risks and pays, as the panel previews
    it and `_run_steal` rolls it."""
    escape, pct, jail, fine = STEAL_TIERS[tier - 1]
    take = max(1, int(victim_bal * pct))
    return {
        "pct": pct, "take": take, "fine": fine,
        "success": steal_success_chance(thief_id, escape),
        "jail": crime_catch_chance(thief_id, jail),
        "sentence": crime_jail_seconds(take),
        "bail": bail_cost(thief_id, _bail_base({"bail_amount": take})),
    }


def property_theft_odds(thief_id: int, pid: str, row: dict) -> dict:
    """The same for robbing a deed. `jail` is a failure's roll, `arrest` a
    success's (zero without investigators)."""
    take = property_theft.theft_take(pid, row)
    return {
        "take": take, "fine": property_theft.fine_for(take),
        "success": property_theft.success_chance(thief_id, pid, row),
        "jail": property_theft.jail_chance(thief_id, pid, row, succeeded=False),
        "arrest": property_theft.jail_chance(thief_id, pid, row, succeeded=True),
        "sentence": crime_jail_seconds(take),
        "bail": bail_cost(thief_id, property_theft.bail_for(take)),
        "secured": bool(row.get("secured")),
    }


class _HeistLobbyView(discord.ui.View):
    """The bankheist lobby's buttons: Join / Leave for the crew, Start /
    Cancel for the host. Each press edits the lobby embed itself and sets
    `changed`, which wakes `cmd_bankheist`'s loop to re-check the crew, the
    verdict and the clock. A joiner takes the first open seat, so with Silas
    aboard (see _bankheist_joiners) only the third joiner takes his."""

    def __init__(self, cog, hstate: dict, guild_id: int, savings_value: float, *, timeout: float):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.hstate = hstate
        self.guild_id = guild_id
        self.savings_value = savings_value
        self.changed = asyncio.Event()

    async def _refuse(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(text, ephemeral=True)

    async def _redraw(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=self.cog._bankheist_render(
            self.hstate, self.guild_id, self.savings_value, last_call=self.hstate["warned"],
        ))
        self.changed.set()

    async def _verdict(self, interaction: discord.Interaction, key: str) -> None:
        if interaction.user.id != self.hstate["host"].id:
            await self._refuse(interaction, "Only the host decides that.")
            return
        self.hstate[key] = True
        await interaction.response.defer()
        self.stop()
        self.changed.set()

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success, emoji="🧑‍🤝‍🧑")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        user = interaction.user
        h = self.hstate
        slots = h["slots"]
        if user.id == h["target"].id:
            await self._refuse(interaction, "You're the one being robbed.")
        elif user.id == h["host"].id:
            await self._refuse(interaction, "You're the host — press **Start** when the crew is ready.")
        elif user.id in {m.id for m in slots if m is not None}:
            await self._refuse(interaction, "You're already in the crew.")
        elif _is_jailed(user.id):
            # Same gate as the host: a jailed player would take a full share
            # with nothing at stake — another jail roll costs nothing inside.
            await self._refuse(interaction, "You're in jail — no heists from a cell.")
        elif _heisted_today(user.id):
            await self._refuse(
                interaction,
                f"You already pulled off a heist today. Next one <t:{next_daily_reset_ts()}:R>.",
            )
        elif None not in slots[1:]:
            await self._refuse(interaction, "The crew is full.")
        else:
            slots[slots.index(None, 1)] = user
            await self._redraw(interaction)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        slots = self.hstate["slots"]
        for i in range(1, len(slots)):
            if slots[i] is not None and slots[i].id == interaction.user.id:
                slots[i] = None
                await self._redraw(interaction)
                return
        await self._refuse(interaction, "You're not in this crew.")

    @discord.ui.button(label="Start", style=discord.ButtonStyle.primary, emoji="🚀")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._verdict(interaction, "started")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="❌")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._verdict(interaction, "cancelled")


class EconomyCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # uids currently mid-crime (steal/mug). In-flight per-cog state, never persisted.
        self._crime_active: set[int] = set()
        # channel_id → heist_state. One bankheist lobby per channel at a time.
        self._active_heists: dict[int, dict] = {}

    async def cog_load(self):
        # Started here (not __init__) so tests constructing the cog directly
        # don't spawn the background loop — only bot.add_cog does.
        self._insurance_sweep_task.start()

    def cog_unload(self):
        self._insurance_sweep_task.cancel()

    @tasks.loop(minutes=1)
    async def _insurance_sweep_task(self):
        """Charge insurance subscribers for the new gameplay-day at the first
        tick after the 5am CT rollover — whether or not they log on. Guarded:
        a failed tick must not stop the loop for good. The property release
        pass rides the same tick and the same once-a-day gate shape."""
        try:
            await sweep_insurance_subs()
        except Exception:
            logging.exception("[insurance] sweep tick failed")
        try:
            from src.property_supply import run_property_release
            await run_property_release()
        except Exception:
            logging.exception("[property_supply] release tick failed")

    @_insurance_sweep_task.before_loop
    async def _before_insurance_sweep(self):
        await self.bot.wait_until_ready()
        import src.persistence as _pkg
        await _pkg.init_done.wait()

    @commands.group(name="daily", invoke_without_command=True,
                    help="Claim your daily coin reward and any property revenue; resets at 5am CT")
    async def cmd_daily(self, ctx: commands.Context):
        uid = ctx.author.id
        await _ensure_user(uid)
        await global_events.ensure_rolled()  # a claim just after 5am gets the new day's event
        today = _ct_today()
        user_data = state.economy["users"][str(uid)]
        if user_data.get("daily_date") == today:
            now_ct = _ct_now()
            next_reset = datetime.datetime.combine(
                now_ct.date() if now_ct.hour < DAILY_RESET_HOUR else now_ct.date() + datetime.timedelta(days=1),
                datetime.time(DAILY_RESET_HOUR, 0),
                tzinfo=ZoneInfo("America/Chicago"),
            )
            remaining = int((next_reset - now_ct).total_seconds())
            hours, rem = divmod(remaining, 3600)
            minutes = rem // 60
            await ctx.send(embed=emb("⏳ Already Claimed", f"**{ctx.author.display_name}** already claimed today. Resets at **{DAILY_RESET_HOUR}am** — come back in **{hours}h {minutes}m**.", C_GOLD))
            return
        # Claim the day BEFORE awaiting add_balance — otherwise a user spamming
        # !daily can pass the check above twice before either invocation
        # increments the counter, double-collecting the reward.
        note_gifts(uid)  # before the stamps below erase the absence
        user_data["daily_date"] = today
        user_data["last_daily"] = time.time()
        # Premiums charged by the 5am sweep since the user's last claim —
        # read + reset inside the same synchronous claim window.
        ins_paid = int(user_data.get("ins_paid_since_claim", 0) or 0)
        ins_lapsed = int(user_data.get("ins_lapsed_since_claim", 0) or 0)
        user_data["ins_paid_since_claim"] = 0
        user_data["ins_lapsed_since_claim"] = 0
        gid = ctx.guild.id if ctx.guild else None
        # Property revenue rides the daily claim (banks + stamps atomically;
        # see src/properties.py). Banked BEFORE the reward's add_balance so
        # the highest_balance record offer below sees the full new balance.
        prop_rev = await bank_property_revenue(uid)
        await add_balance(uid, DAILY_REWARD, guild_id=gid, holder_name=ctx.author.display_name)
        await save_economy(uid=uid)
        theft_str = await claim_report(uid)
        prop_str = f" + **{prop_rev:,} 🪙** property revenue{global_events.rent_note()}" if prop_rev else ""
        ins_str = f"\n🛡️ Insurance paid since your last claim: **{ins_paid:,} 🪙**" if ins_paid else ""
        lapse_str = (
            f"\n⚠️ {ins_lapsed} insurance renewal{'s' if ins_lapsed != 1 else ''} couldn't be paid — "
            "coverage lapsed those days." if ins_lapsed else ""
        )
        await ctx.send(embed=emb("🪙 Daily Reward", f"**{ctx.author.display_name}** claimed **+{DAILY_REWARD:,} 🪙**{prop_str}! Balance: **{await get_balance(uid):,} 🪙**{ins_str}{lapse_str}{theft_str}", C_GREEN))

    async def _set_daily_flag(self, ctx, setting: "str | None", key: str, default: bool) -> "bool | None":
        """Set the invoker's `key` to on/off, or flip it when nothing was
        typed. Returns the new value, or None after refusing another word."""
        uid = ctx.author.id
        await _ensure_user(uid)
        user_data = state.economy["users"][str(uid)]
        word = setting.lower() if setting else None
        if word not in (None, "on", "off"):
            name = ctx.command.qualified_name
            await ctx.send(embed=emb("🗓️ Dailies Settings", f"Use `!{name} on` or `!{name} off`.", C_RED))
            return None
        enabled = word == "on" if word else not user_data.get(key, default)
        user_data[key] = enabled
        await save_economy(uid=uid)
        return enabled

    @cmd_daily.command(name="property",
                       help="Choose whether property revenue joins the bet offered after your dailies scratchoffs",
                       usage="[on|off]")
    async def cmd_daily_property(self, ctx: commands.Context, setting: str = None):
        # Off by default: revenue always banks with the claim either way.
        enabled = await self._set_daily_flag(ctx, setting, "daily_gamble_property", False)
        if enabled is None:
            return
        if enabled:
            body = (
                "Property revenue is now **included** in the bet after your dailies scratchoffs, along with "
                "the daily reward and scratchoff winnings. `!daily property off` leaves it out."
            )
        else:
            body = (
                "Property revenue is now **left out** of the bet after your dailies scratchoffs (the default). "
                "It still banks with your claim, but only the daily reward and scratchoff winnings "
                "are bet. `!daily property on` includes it."
            )
        await ctx.send(embed=emb("🏠 Dailies Bet", body, C_GREEN))

    @cmd_daily.command(name="instant",
                       help="Choose whether your scratchoffs are all revealed at once or one button at a time",
                       usage="[on|off]")
    async def cmd_daily_instant(self, ctx: commands.Context, setting: str = None):
        enabled = await self._set_daily_flag(ctx, setting, "daily_instant", True)
        if enabled is None:
            return
        if enabled:
            body = (
                "Your scratchoffs are now **all revealed at once** (the default). "
                "`!daily instant off` lets you reveal them yourself."
            )
        else:
            body = (
                "Your scratchoffs now come with a **Scratch button** each, and a card pays when you reveal it. "
                "Any you haven't revealed by the 5am reset expire. `!daily instant on` reveals them all at once."
            )
        await ctx.send(embed=emb("🎫 Instant Scratchoffs", body, C_GREEN))

    @cmd_daily.command(name="tickets",
                       help="Choose whether the lottery ticket button under your scratchoffs buys in every server or just this one",
                       usage="[on|off]")
    async def cmd_daily_tickets(self, ctx: commands.Context, setting: str = None):
        from src.cogs.lottery_cog import DAILY_TICKET_PRICE
        enabled = await self._set_daily_flag(ctx, setting, "daily_ticket_everywhere", True)
        if enabled is None:
            return
        if enabled:
            body = (
                "The 🎟️ button under your scratchoffs now buys today's lottery ticket in **every server** "
                f"you share with the bot (the default), **{DAILY_TICKET_PRICE:,} 🪙** each. "
                "`!daily tickets off` buys only in the server you press it in."
            )
        else:
            body = (
                "The 🎟️ button under your scratchoffs now buys today's lottery ticket **only in the server "
                f"you press it in**, for **{DAILY_TICKET_PRICE:,} 🪙**. `!daily tickets on` buys in every server."
            )
        await ctx.send(embed=emb("🎟️ Daily Lottery Tickets", body, C_GREEN))

    @cmd_daily.command(name="autoticket", aliases=["autotickets"],
                       help="Choose whether today's lottery ticket is bought for you once your scratchoffs are revealed",
                       usage="[on|off]")
    async def cmd_daily_autoticket(self, ctx: commands.Context, setting: str = None):
        from src.cogs.lottery_cog import DAILY_TICKET_PRICE
        # Off by default: nothing spends a player's coins unasked.
        enabled = await self._set_daily_flag(ctx, setting, "daily_ticket_auto", False)
        if enabled is None:
            return
        if enabled:
            body = (
                f"Today's lottery ticket (**{DAILY_TICKET_PRICE:,} 🪙**) is now **bought for you** once your "
                "scratchoffs are revealed: in every server or only that one, as `!daily tickets` says. "
                "It is bought only while your wallet also covers the bet offered under your scratchoffs; "
                "otherwise the 🎟️ button stays. `!daily autoticket off` goes back to the button."
            )
        else:
            body = (
                "Today's lottery ticket is now bought **only when you press 🎟️** under your scratchoffs "
                "(the default). `!daily autoticket on` buys it for you once your scratchoffs are revealed."
            )
        await ctx.send(embed=emb("🛒 Automatic Lottery Ticket", body, C_GREEN))


    @commands.hybrid_command(name="balance", aliases=["bal", "b", "!", "$", "wallet"],
                             description="Show your wallet balance, or another user's",
                             help="Show your wallet balance, or another user's; @Bot shows the house pot")
    @app_commands.describe(target="Whose wallet — a name, @mention or id (default: yours)")
    async def cmd_balance(self, ctx: commands.Context, target: OptionalMember = None):
        await ack_slash(ctx)
        target = target or ctx.author
        if self.bot.user and target.id == self.bot.user.id and ctx.guild:
            bal = get_guild_house_balance(ctx.guild.id)
            await ctx.send(embed=emb("🏦 House Pot", f"**{ctx.guild.name}**: {bal:,} 🪙", C_GOLD))
            return

        async def _card():
            return emb("💰 Balance", f"**{target.display_name}**: {await get_balance(target.id):,} 🪙", C_GREEN)
        if target.id != ctx.author.id or ctx.guild is None:
            await ctx.send(embed=await _card())
            return
        # Your own wallet carries its actions (src/wallet_view.py).
        view = WalletView(self, render=_card, pay=True, shop=feature_enabled(ctx.guild.id, "shop"))
        view.message = await ctx.send(embed=await _card(), view=view)


    # `!lb <word>` picks a board; the bare form is Net Worth.
    _LEADERBOARD_WORDS = {
        "networth": "networth", "worth": "networth", "nw": "networth",
        "coins": "coins", "coin": "coins", "wallet": "coins", "balance": "coins",
        "idle": "idle", "irpg": "idle", "idlerpg": "idle",
    }

    @commands.command(name="leaderboard", aliases=["leaderboards", "lb"],
                      help="Top 10 by net worth, by server or globally; or the coins or Idle RPG board",
                      usage="[coins|idle] [server|global]")
    async def cmd_leaderboard(self, ctx: commands.Context, board: str = None, scope: str = None):
        if ctx.guild is None:
            await ctx.send("Leaderboard is only available in servers.")
            return

        words = [w.lower() for w in (board, scope) if w]
        picked = next((self._LEADERBOARD_WORDS[w] for w in words if w in self._LEADERBOARD_WORDS), "networth")
        if picked == "idle":
            await send_rankings(self, ctx, "idle")  # falls back to the first board where the idle RPG is off
            return
        scoped = next((w for w in words if w in ("server", "global")), None)
        await send_rankings(self, ctx, picked, scope=scoped)

    async def _ranked_lines(self, ctx: commands.Context, ranked: list[tuple[int, str]]) -> list[str]:
        """`ranked` is (uid, the line's text after the name), best first."""
        async def resolve_name(uid: int) -> str:
            member = await fetch_member(ctx.guild, uid)
            if member:
                return member.display_name
            try:
                return (await self.bot.fetch_user(uid)).display_name
            except (discord.NotFound, discord.HTTPException):
                return f"User {uid}"

        names = await asyncio.gather(*(resolve_name(uid) for uid, _ in ranked))
        medals = ["🥇", "🥈", "🥉"]
        return [f"{medals[i] if i < 3 else f'{i + 1}.'} **{name}** — {text}"
                for i, (name, (_uid, text)) in enumerate(zip(names, ranked))]

    @staticmethod
    def _in_scope(ctx: commands.Context, scope: str, uid: int) -> bool:
        # Balances are global; server scope keeps this guild's cached members.
        return scope != "server" or ctx.guild.get_member(uid) is not None

    async def _net_worth_embed(self, ctx: commands.Context, scope: str) -> discord.Embed:
        from src.property_supply import user_net_worths
        worths = user_net_worths()
        ranked = sorted(((uid, w) for uid, w in worths.items() if w > 0 and self._in_scope(ctx, scope, uid)),
                        key=lambda x: x[1], reverse=True)[:10]
        title = "💎 Server Net Worth Leaderboard" if scope == "server" else "💎 Net Worth Leaderboard"
        if not ranked:
            return emb(title, "No members on the leaderboard yet." if scope == "server" else "No users yet.", C_GREEN)
        lines = await self._ranked_lines(ctx, [(uid, f"{w:,} 🪙") for uid, w in ranked])
        lines.append("\n*Wallet + savings + properties + artifacts · `!lb coins` for wallets alone*")
        return emb(title, "\n".join(lines), C_GREEN)

    async def _leaderboard_embed(self, ctx: commands.Context, scope: str) -> discord.Embed:
        lottery = await load_lottery(ctx.guild.id)
        lottery_players = lottery.get("players", {})
        ranked = sorted(
            ((k, v) for k, v in state.economy["users"].items()
             if (v["balance"] > 0 or k in lottery_players) and self._in_scope(ctx, scope, int(k))),
            key=lambda x: x[1]["balance"], reverse=True
        )[:10]

        title = "🪙 Server Coins Leaderboard" if scope == "server" else "🪙 Coins Leaderboard"
        if not ranked:
            return emb(title, "No members on the leaderboard yet." if scope == "server" else "No users yet.", C_GREEN)

        def text(uid_str: str, data: dict) -> str:
            tickets = lottery_players.get(uid_str, 0)
            return f"{data['balance']:,} 🪙" + (f" • {tickets:,} 🎟️" if tickets else "")
        lines = await self._ranked_lines(ctx, [(int(k), text(k, v)) for k, v in ranked])
        return emb(title, "\n".join(lines), C_GREEN)

    async def _idle_leaderboard(self, ctx: commands.Context) -> discord.Embed:
        """`!lb idle` — this server's idle RPG ladder. Characters are per
        guild, so there is no global scope to offer."""
        now = int(time.time())
        ranked = idlerpg.ladder(state.idle_characters.get(ctx.guild.id, {}), now, 10)
        title = "⚔️ Idle RPG Leaderboard"
        if not ranked:
            return emb(title, "Nobody is adventuring here yet. `!idle join <class>` starts a character.", C_GREEN)
        medals = ["🥇", "🥈", "🥉"]
        members = await asyncio.gather(*(fetch_member(ctx.guild, uid) for uid, _ in ranked))
        lines = []
        for i, (member, (uid, char)) in enumerate(zip(members, ranked)):
            prefix = medals[i] if i < 3 else f"{i + 1}."
            who = member.display_name if member else f"User {uid}"
            stars = "★" * char["prestige"] + " " if char["prestige"] else ""
            clock = "paused" if idlerpg.is_paused(char) else f"next <t:{char['next_level_at']}:R>"
            unclaimed = "" if char.get("claimed", True) else " · *unclaimed*"
            lines.append(f"{prefix} **{who}** — {stars}Lv {char['level']} {char['class']} · {clock}{unclaimed}")
        lines.append("\n*Ranked by prestige, then level · `!idle status` for a character*")
        return emb(title, "\n".join(lines), C_GREEN)


    # ── !crime ────────────────────────────────────────────────────────────────
    @commands.group(name="crime", invoke_without_command=True,
                    help="Crime menu: steal, mug, bankheist and jailbreak, plus your jail status")
    @requires_perm
    async def cmd_crime(self, ctx: commands.Context):
        gid = ctx.guild.id if ctx.guild else 0
        # The card carries the crime buttons and Insurance (src/crime_view.py).
        view = CrimeView(self, ctx, render=lambda: self._crime_embed(ctx.author.id, gid))
        view.message = await send_ephemeral(ctx, embed=await self._crime_embed(ctx.author.id, gid), view=view)

    async def _crime_embed(self, uid: int, gid: int) -> discord.Embed:
        await _ensure_user(uid)
        jail_until = state.economy["users"][str(uid)].get("jail_until", 0)
        if time.time() < jail_until:
            jail_status = f"🚔 **You are in jail!** Released <t:{int(jail_until)}:R>."
        else:
            jail_status = "✅ **You are not in jail.**"
        from src.level_unlocks import lock_marker
        steal_lock = lock_marker("steal", uid, gid)
        mug_lock   = lock_marker("mug",   uid, gid)
        bankheist_lock = lock_marker("bankheist", uid, gid)
        lines = [
            f"**`!steal @user`**{steal_lock} — Rob their wallet or one of their properties. Pick one, see the odds, payout and jail time, then press Submit.",
            "",
        ]
        if feature_enabled(gid, "assets"):
            lines += [
                f"**`!steal <property>`**{steal_lock} — Rob a player's property for two days of its rent. "
                "Its income drops until the owner repairs it. Fails more on security; one success a day.",
                "",
            ]
        lines += [
            f"**`!mug @user <amount>`**{mug_lock} — Pay muggers `<amount>` 🪙 to take that amount from a target. The muggers keep it. 50% chance you get jailed, longer for bigger amounts.",
            "",
        ]
        if feature_enabled(gid, "savings"):  # a heist raids savings — nothing to raid without them
            lines += [
                f"**`!bankheist @user`**{bankheist_lock} — Open a 4-slot lobby; rally a crew to split a cut of the target's savings. One successful heist a day.",
                "",
            ]
        if time.time() < jail_until:  # the Jailbreak / Bail buttons show only then too
            lines += [
                "**`!jailbreak`** — Attempt to escape jail (20% success). One attempt per day.",
                "",
            ]
        lines.append(jail_status)
        return emb("🦹 Crime", "\n".join(lines), C_GOLD)

    @commands.command(name="steal",
                      help="Pick a user's pocket for a % of their balance (tier 1-3), or rob a property's takings",
                      usage="<@user> [1-3] | <property>")
    async def cmd_steal(self, ctx: commands.Context, target: _StealTarget = None):
        if (err := _crime_public_only_error(ctx)) is not None:
            await ctx.send(embed=err)
            return
        if target is None:
            # Bare: the panel with a Choose target button; the pick runs _steal_preflight.
            await open_steal_panel(self, ctx, None)
            return
        # Every form opens the panel (src/steal_view.py); a typed tier or
        # deed arrives picked, and only its Submit robs anyone.
        if isinstance(target, dict):
            err, owner = await self._property_theft_gate(ctx, target)
            if err is not None:
                await ctx.send(embed=err)
                return
            await open_steal_panel(self, ctx, owner, pid=target["id"])
            return
        if target.id == ctx.author.id:
            await ctx.send("You can't steal from yourself.")
            return
        gate = await self._steal_preflight(ctx, target)
        if gate is not None:
            await ctx.send(embed=gate)
            return
        args = ctx.message.content.split()
        tier_str = args[-1] if len(args) >= 3 else None
        tier = int(tier_str) if tier_str and tier_str.isdigit() and 1 <= int(tier_str) <= len(STEAL_TIERS) else None
        await open_steal_panel(self, ctx, target, tier=tier)

    async def _steal_preflight(self, ctx: commands.Context, target) -> discord.Embed | None:
        """The gates `_run_steal` runs, checked before the panel opens so it
        isn't drawn for a robbery that can't happen. Returns the refusal, or
        None."""
        thief_id = ctx.author.id
        victim_id = target.id

        if victim_id == thief_id:
            return emb("🦹 Steal", "You can't steal from yourself.", C_RED)
        if self.bot.user and victim_id == self.bot.user.id:
            return emb("🦹 Steal", "You can't steal from the house.", C_RED)

        await _ensure_user(thief_id)
        await _ensure_user(victim_id)
        await _maybe_latch_crime_eligible(victim_id)

        if not state.economy["users"][str(victim_id)].get("crime_eligible"):
            return emb(
                "🛡️ Off-Limits",
                f"**{target.display_name}** isn't in the crime system yet — they're below Level 10 and have never held more than {CRIME_ELIGIBLE_NET_WORTH:,} 🪙 across wallet + savings.",
                C_GOLD,
            )

        thief_data = state.economy["users"][str(thief_id)]
        jail_until = thief_data.get("jail_until", 0)
        if time.time() < jail_until:
            return emb(
                "🚔 You're in Jail",
                _jail_body(ctx.author.display_name, jail_until, thief_data.get("jail_reason")),
                C_RED,
            )

        if thief_id in self._crime_active:
            return emb("⏳ Already Running", "You already have a crime in progress — wait for it to finish.", C_RED)

        return None

    async def _run_steal(self, ctx: commands.Context, target, tier_num: int):
        thief_id = ctx.author.id
        victim_id = target.id

        if victim_id == thief_id:
            await ctx.send("You can't steal from yourself.")
            return
        if self.bot.user and victim_id == self.bot.user.id:
            await ctx.send("You can't steal from the house.")
            return

        await _ensure_user(thief_id)
        await _ensure_user(victim_id)
        await _maybe_latch_crime_eligible(victim_id)
        if not state.economy["users"][str(victim_id)].get("crime_eligible"):
            await ctx.send(embed=emb(
                "🛡️ Off-Limits",
                f"**{target.display_name}** isn't in the crime system yet — they're below Level 10 and have never held more than {CRIME_ELIGIBLE_NET_WORTH:,} 🪙 across wallet + savings.",
                C_GOLD,
            ))
            return

        thief_data = state.economy["users"][str(thief_id)]

        jail_until = thief_data.get("jail_until", 0)
        if time.time() < jail_until:
            reason = thief_data.get("jail_reason")
            await ctx.send(embed=emb(
                "🚔 You're in Jail",
                _jail_body(ctx.author.display_name, jail_until, reason),
                C_RED,
            ))
            return

        if thief_id in self._crime_active:
            await ctx.send(embed=emb("⏳ Already Running", "You already have a crime in progress — wait for it to finish.", C_RED))
            return
        # Claim synchronously at the gate: the balance lookups below yield,
        # so two rapid invocations could otherwise both pass the check.
        self._crime_active.add(thief_id)
        try:
            steal_chance, steal_pct, jail_chance, fee = STEAL_TIERS[tier_num - 1]
            steal_chance = steal_success_chance(thief_id, steal_chance)
            jail_chance = crime_catch_chance(thief_id, jail_chance)
            victim_bal = await get_balance(victim_id)
            steal_amount = max(1, int(victim_bal * steal_pct))

            if thief_id in state.rigged_steal:
                state.rigged_steal[thief_id] -= 1
                if state.rigged_steal[thief_id] <= 0:
                    del state.rigged_steal[thief_id]
                await save_rigged_steal()
                success = True
            else:
                roll = random.random()
                success = roll < steal_chance

            msg = await _chase(ctx, success)

            # Resolve outcome
            stolen = 0
            refunded = 0
            if success:
                # Re-read the victim's balance: the ~5s chase animation yielded,
                # so it may have dropped (gambling, another steal). Crediting the
                # thief against the stale pre-animation balance minted coins when
                # the deduct silently failed.
                victim_bal = await get_balance(victim_id)
                if victim_bal < steal_amount:
                    steal_amount = victim_bal
                if steal_amount <= 0 or not await deduct_balance(victim_id, steal_amount):
                    result_embed = emb("🦹 Robbery Failed", f"**{target.display_name}** is broke — nothing to steal!", C_RED)
                else:
                    gid = ctx.guild.id if ctx.guild else 0
                    stolen = steal_amount
                    await add_balance(thief_id, steal_amount, guild_id=gid or None, holder_name=ctx.author.display_name)
                    # Insurance doesn't stop the robbery — the insurer refunds
                    # the victim's wallet (minted) and the thief keeps it all.
                    refunded = await insurance_refund(
                        victim_id, steal_amount, guild_id=gid or None, holder_name=target.display_name,
                    )
                    await record_crime_event(gid, thief_id, gained=steal_amount)
                    await record_crime_event(gid, victim_id, lost=steal_amount - refunded)
                    result_embed = emb(
                        "🦹 Successful Robbery!",
                        f"**{ctx.author.display_name}** stole **{steal_amount:,} 🪙** from **{target.display_name}**!\n"
                        f"Your balance: **{await get_balance(thief_id):,} 🪙**"
                        + _insurance_refund_line(target.display_name, refunded),
                        C_GREEN,
                    )
            else:
                jailed = random.random() < jail_chance
                from_wallet = min(fee, await get_balance(thief_id))
                await deduct_balance(thief_id, from_wallet)
                from_savings = await seize_from_savings(thief_id, fee - from_wallet)
                actual_fine = from_wallet + from_savings
                await record_crime_event(ctx.guild.id if ctx.guild else 0, thief_id, lost=actual_fine)
                fine_line = f"Fined **{actual_fine:,} 🪙**"
                if from_savings > 0:
                    fine_line += f" (**{from_savings:,}** taken from savings)"
                if jailed:
                    jail_until_ts = time.time() + crime_jail_seconds(steal_amount)
                    thief_data["jail_until"] = jail_until_ts
                    thief_data["jail_reason"] = format_steal_reason(target.display_name, steal_amount)
                    thief_data["bail_amount"] = steal_amount
                    thief_data["bail_price"] = None
                    await save_economy(uid=thief_id)
                    result_embed = emb(
                        "🚔 Caught & Jailed!",
                        f"**{ctx.author.display_name}** was caught stealing from **{target.display_name}**!\n"
                        f"{fine_line} and jailed until <t:{int(jail_until_ts)}:F> (<t:{int(jail_until_ts)}:R>).\n"
                        f"Balance: **{await get_balance(thief_id):,} 🪙**",
                        C_RED,
                    )
                else:
                    result_embed = emb(
                        "🚔 Caught!",
                        f"**{ctx.author.display_name}** was caught stealing from **{target.display_name}**!\n"
                        f"{fine_line}. You got lucky — no jail time.\n"
                        f"Balance: **{await get_balance(thief_id):,} 🪙**",
                        C_ORANGE,
                    )

            if stolen > 0:
                await _ping_robbed(ctx, victim_id, "robbed", refunded)
            await show_crime_result(self.bot, ctx, msg, result_embed,
                                    retry=None if stolen else retry_steal(target, tier_num))

            await try_set_crime_record(
                ctx.channel, ctx.guild, stolen, thief_id, ctx.author.display_name,
                "steal", target.display_name,
            )
        finally:
            self._crime_active.discard(thief_id)

    # ── !steal <property> ─────────────────────────────────────────────────────
    # The rules live in src/property_theft.py. Every gate runs before the
    # claim block, and the claim (crime slot, the day's success, the damage)
    # has no await in it; the chase animation comes after.
    async def _property_theft_gate(self, ctx: commands.Context, prop: dict):
        """The gates that await, run before the panel opens and again at
        Submit. Returns (refusal embed or None, the owner)."""
        thief_id = ctx.author.id
        gid = ctx.guild.id if ctx.guild else 0
        if not feature_enabled(gid, "assets"):
            return emb("🚫 Turned Off", "Real estate is switched off in this server, so its properties can't be robbed.", C_GOLD), None
        row = state.property_owners.get(prop["id"])
        if row is None:
            return emb("🏦 Bank-Owned", f"{prop['emoji']} **{prop['name']}** belongs to the bank. There's no owner to rob.", C_GOLD), None
        owner_id = row["owner_id"]
        if owner_id == thief_id:
            return emb("🦹 Steal", "You can't rob your own property.", C_RED), None
        if property_theft.theft_take(prop["id"], row) <= 0:
            return emb("🦹 Nothing to Steal", f"{_deed_label(prop, row)} earns nothing right now, so there's nothing to take.", C_GOLD), None
        owner = await fetch_member(ctx.guild, owner_id) if ctx.guild else None
        if owner is None or owner.bot:
            return emb("🛡️ Off-Limits", f"{_deed_label(prop, row)}'s owner isn't in this server.", C_GOLD), None
        await _ensure_user(thief_id)
        await _ensure_user(owner_id)
        await _maybe_latch_crime_eligible(owner_id)
        if not state.economy["users"][str(owner_id)].get("crime_eligible"):
            return emb(
                "🛡️ Off-Limits",
                f"**{owner.display_name}** isn't in the crime system yet — they're below Level 10 and have never held more than {CRIME_ELIGIBLE_NET_WORTH:,} 🪙 across wallet + savings.",
                C_GOLD,
            ), None
        thief_data = state.economy["users"][str(thief_id)]
        if time.time() < thief_data.get("jail_until", 0):
            return emb("🚔 You're in Jail", _jail_body(ctx.author.display_name, thief_data["jail_until"], thief_data.get("jail_reason")), C_RED), None
        return None, owner

    async def _run_property_theft(self, ctx: commands.Context, prop: dict):
        thief_id = ctx.author.id
        pid = prop["id"]
        gid = ctx.guild.id if ctx.guild else 0
        err, owner = await self._property_theft_gate(ctx, prop)
        if err is not None:
            await ctx.send(embed=err)
            return
        owner_id = owner.id
        thief_data = state.economy["users"][str(thief_id)]

        # Gate and claim, no awaits: the awaits above may have let the deed
        # change hands or another theft land.
        row = state.property_owners.get(pid)
        if row is None or row["owner_id"] != owner_id:
            await ctx.send(embed=emb("🦹 Steal", f"{_deed_label(prop, row)} changed hands. Try again.", C_GOLD))
            return
        if property_theft.is_damaged(row):
            await ctx.send(embed=emb(
                "🔧 Already Damaged",
                f"{_deed_label(prop, row)} was robbed already and hasn't been repaired. It can't be hit again until it is.",
                C_GOLD,
            ))
            return
        if property_theft.stolen_today(thief_id):
            await ctx.send(embed=emb(
                "🕵️ Lie Low",
                f"You've already pulled off a property theft today. Try again after the reset <t:{int(next_daily_reset_ts())}:R>.",
                C_GOLD,
            ))
            return
        if thief_id in self._crime_active:
            await ctx.send(embed=emb("⏳ Already Running", "You already have a crime in progress — wait for it to finish.", C_RED))
            return
        self._crime_active.add(thief_id)
        try:
            take = property_theft.theft_take(pid, row)
            investigated = property_theft.has_investigators(row)
            rigged = thief_id in state.rigged_steal
            if rigged:
                state.rigged_steal[thief_id] -= 1
                if state.rigged_steal[thief_id] <= 0:
                    del state.rigged_steal[thief_id]
                success = True
            else:
                success = random.random() < property_theft.success_chance(thief_id, pid, row)
            arrested = random.random() < property_theft.jail_chance(thief_id, pid, row, succeeded=success)
            prior_day = thief_data.get("property_theft_day")
            prior_damage = None
            if success:
                thief_data["property_theft_day"] = _ct_today()
                prior_damage = property_theft.damage(row, take, time.time())
            if rigged:
                await save_rigged_steal()

            msg = await _chase(ctx, success)
            deed = _deed_label(prop, row)
            lines = []
            if success:
                try:
                    await add_balance(thief_id, take, guild_id=gid or None, holder_name=ctx.author.display_name)
                    await save_property_owner(pid, row)
                except Exception:
                    thief_data["property_theft_day"] = prior_day
                    property_theft.restore(row, prior_damage)
                    raise
                await record_crime_event(gid, thief_id, gained=take)
                lines.append(
                    f"**{ctx.author.display_name}** cleaned out the takings at {deed}, "
                    f"owned by **{owner.display_name}**: **{take:,} 🪙**."
                )
                lines.append(f"Its income is down {property_theft.DAMAGE_PCT}% until it's repaired.")
                title, colour = "🏚️ Property Robbed!", C_GREEN
            else:
                fine = property_theft.fine_for(take)
                from_wallet = min(fine, await get_balance(thief_id))
                await deduct_balance(thief_id, from_wallet)
                from_savings = await seize_from_savings(thief_id, fine - from_wallet)
                paid = from_wallet + from_savings
                await record_crime_event(gid, thief_id, lost=paid)
                fine_line = f"Fined **{paid:,} 🪙**"
                if from_savings > 0:
                    fine_line += f" (**{from_savings:,}** taken from savings)"
                lines.append(f"**{ctx.author.display_name}** was caught trying to rob {deed}! {fine_line}.")
                title, colour = "🚔 Caught!", C_ORANGE
            if investigated:
                lines.append("🕵️ The security alarm called in the insurer's investigators.")
            if arrested:
                jail_until_ts = time.time() + crime_jail_seconds(take)
                thief_data["jail_until"] = jail_until_ts
                thief_data["jail_reason"] = format_property_theft_reason(owner.display_name, prop["name"], take)
                thief_data["bail_amount"] = take
                thief_data["bail_price"] = property_theft.bail_for(take)
                await save_economy(uid=thief_id)
                when = f"<t:{int(jail_until_ts)}:F> (<t:{int(jail_until_ts)}:R>)"
                if success:
                    lines.append(f"They traced the job: **{ctx.author.display_name}** was arrested and jailed until {when}. The loot stays theirs.")
                    colour = C_ORANGE
                else:
                    lines.append(f"Jailed until {when}.")
                    title, colour = "🚔 Caught & Jailed!", C_RED
            elif success:
                if investigated:
                    lines.append("They lost the trail.")
                await save_economy(uid=thief_id)
            else:
                lines.append("You got lucky — no jail time.")
            lines.append(f"Balance: **{await get_balance(thief_id):,} 🪙**")
            await show_crime_result(self.bot, ctx, msg, emb(title, "\n".join(lines), colour),
                                    retry=None if success else retry_property(prop))

            # The owner's daily claim reports these (src/property_repair.py).
            owner_data = state.economy["users"][str(owner_id)]
            if success:
                owner_data["robbed_since_claim"] = int(owner_data.get("robbed_since_claim", 0) or 0) + 1
            if investigated:
                owner_data["investigations_since_claim"] = int(owner_data.get("investigations_since_claim", 0) or 0) + 1
                if arrested:
                    owner_data["arrests_since_claim"] = int(owner_data.get("arrests_since_claim", 0) or 0) + 1
            if success:
                covered, share = property_theft.repair_split(row)
                # Logged when the cover is locked in, not at repair: the
                # insurer owes it from here on (saved with owner_data below).
                record_insurance_claim(owner_id, "property", covered)
                cover = f" Your insurance covered **{covered:,} 🪙**." if covered else ""
                fixed, spent = await auto_repair(owner_id, [pid])
                if fixed:
                    owner_data["auto_repaired_since_claim"] = int(owner_data.get("auto_repaired_since_claim", 0) or 0) + spent
                    await ctx.send(
                        f"🚨 <@{owner_id}> — your {deed} was robbed! Auto-repair fixed it for **{spent:,} 🪙**.{cover}",
                        silent=False,
                    )
                else:
                    retry = (" Auto-repair couldn't cover it from your wallet; it tries again at your next daily claim."
                             if auto_repair_on(owner_id) else "")
                    from src.repair_view import RepairView
                    view = RepairView(self.bot, owner_id, pid)
                    view.message = await ctx.send(
                        f"🚨 <@{owner_id}> — your {deed} was robbed! Its income is down "
                        f"{property_theft.DAMAGE_PCT}% until it's repaired, for **{share:,} 🪙**.{cover} "
                        f"Press **Repair** or use `!assets repair`.{retry}",
                        view=view, silent=False,
                    )
            if success or investigated:
                await save_economy(uid=owner_id)
            if success:
                await try_set_crime_record(
                    ctx.channel, ctx.guild, take, thief_id, ctx.author.display_name,
                    "property_theft", f"{owner.display_name}'s {prop['name']}",
                )
        finally:
            self._crime_active.discard(thief_id)


    # ── !bankheist ────────────────────────────────────────────────────────────
    # Lobby/party heist: host opens a 4-slot window (slot 1 = host, slots 2–4
    # taken with the Join button, in order). Host presses Start or Cancel;
    # auto-starts at 60s with a 10s last-call warning. On success, seizes 20%
    # of the target's savings via seize_from_savings and splits evenly among
    # participants (host gets the integer-division remainder). Failure leaves
    # the savings untouched, but win or lose every participant rolls 50% for
    # jail, sentenced on their share (crime_jail_seconds). Jail and the
    # one-successful-heist-a-day limit gate both ends: the host opening, a
    # player joining, and the crew again at resolve.
    #
    # Silas: a host who owns the heist-partner artifact gets SILAS (Lv 1, an
    # NPC) in slot 4 whenever fewer than three players have joined. `slots`
    # only ever holds real members — he's appended by _bankheist_joiners at
    # read time — so "lobby full" still means four humans. A joiner takes the
    # first open seat, so only the third joiner takes his place. He counts
    # for party size and takes an equal
    # cut (paid to the guild house pot), but can't be jailed.

    BANKHEIST_CREW_SLOTS = 3  # seats besides the host
    BANKHEIST_SEAT_EMOJIS = ["2️⃣", "3️⃣", "4️⃣"]  # the crew lines' markers
    BANKHEIST_LOBBY_TIMEOUT = 60.0
    BANKHEIST_LAST_CALL = 10.0
    BANKHEIST_SEIZE_PCT = 0.20

    @staticmethod
    def _crew_level(member, guild_id: int) -> int:
        """A crew member's display level — fixed for an NPC, looked up for
        a real member."""
        if _is_npc(member):
            return int(member.level)
        from src.level_unlocks import user_display_level
        return user_display_level(member.id, guild_id)

    def _bankheist_joiners(self, hstate: dict) -> list:
        """The crew besides the host: every filled slot, plus Silas while the
        host's artifact is active and fewer than three players have joined."""
        joiners = [m for m in hstate["slots"][1:] if m is not None]
        if hstate.get("silas") and len(joiners) < self.BANKHEIST_CREW_SLOTS:
            joiners.append(SILAS)
        return joiners

    @classmethod
    def _bankheist_chance(cls, host, joiners: list, guild_id: int) -> float:
        """Compute success chance from party size + per-player display level.
        Host: 0–10% bonus linear over levels 1→100 (level 1 = 0%, level 100 = 10%).
        Each joiner: 0–3% bonus on the same scale (Silas is Lv 1: +0%).
        A Crime Wave raises the total, still capped at 0.95."""
        party_size = 1 + len(joiners)
        base = {1: 0.01, 2: 0.10, 3: 0.15, 4: 0.25}[party_size]
        host_lvl = cls._crew_level(host, guild_id)
        bonus = min(0.10, max(0.0, (host_lvl - 1) / 99.0) * 0.10)
        for j in joiners:
            jl = cls._crew_level(j, guild_id)
            bonus += min(0.03, max(0.0, (jl - 1) / 99.0) * 0.03)
        return global_events.crime_chance(min(0.95, base + bonus), cap=0.95)

    def _bankheist_header(self, host, target, joiners: list, guild_id: int, savings_value: float, *, include_open_slots: bool = True) -> str:
        """Render the crew roster + chance + pot block. Used by both the
        lobby embed and every resolution embed so the result keeps the
        context the user saw when they joined.

        When `include_open_slots` is False, unfilled slots are omitted
        (used in result embeds where 'open —' is no longer meaningful)."""
        chance = self._bankheist_chance(host, joiners, guild_id)
        pot = int(savings_value * self.BANKHEIST_SEIZE_PCT)
        host_lvl = self._crew_level(host, guild_id)

        # Per-player bonus inline labels — keep in sync with _bankheist_chance().
        host_bonus_pct = round(min(0.10, max(0.0, (host_lvl - 1) / 99.0) * 0.10) * 100, 1)
        crew_lines = [
            f"  👑 {host.display_name}  (Lv {host_lvl}) (+{host_bonus_pct}%; up to 10%)"
        ]
        # Players fill slots 2/3/4 left-to-right; Silas (if along) always
        # renders on the last line, since that's the slot he holds.
        humans = [j for j in joiners if not _is_npc(j)]
        npcs = [j for j in joiners if _is_npc(j)]
        last = self.BANKHEIST_CREW_SLOTS - 1
        for i, emoji in enumerate(self.BANKHEIST_SEAT_EMOJIS):
            member = humans[i] if i < len(humans) else None
            if member is None and i == last and npcs:
                member = npcs[0]
            if member is None:
                if include_open_slots:
                    crew_lines.append(f"  {emoji} — open —")
                continue
            lvl = self._crew_level(member, guild_id)
            joiner_bonus_pct = round(min(0.03, max(0.0, (lvl - 1) / 99.0) * 0.03) * 100, 1)
            tag = " 🎩 your artifact's accomplice" if _is_npc(member) else ""
            crew_lines.append(
                f"  {emoji} {member.display_name}  (Lv {lvl}) (+{joiner_bonus_pct}%; up to 3%){tag}"
            )

        return (
            f"Host: {host.mention}\n"
            f"Crew:\n" + "\n".join(crew_lines) + "\n\n"
            f"**Success chance:** {round(chance * 100, 1)}%{_crime_wave_tag()}\n"
            f"**Pot if successful:** ~{pot:,} 🪙 from {target.display_name}'s savings"
        )

    def _bankheist_render(self, hstate: dict, guild_id: int, savings_value: float, last_call: bool = False):
        """Build the lobby embed reflecting current slot occupants and chance."""
        host = hstate["host"]
        target = hstate["target"]
        joiners = self._bankheist_joiners(hstate)

        deadline_ts = int(hstate["opened_at_wall"] + self.BANKHEIST_LOBBY_TIMEOUT)
        body = (
            self._bankheist_header(host, target, joiners, guild_id, savings_value)
            + "\n\n"
            f"Press **Join** to ride along (**Leave** to step out). Host: **Start** or **Cancel**.\n"
            f"{target.display_name} cannot join.\n"
        )
        if hstate.get("silas"):
            body += "🎩 Silas rides along in the last seat until a third player takes his place.\n"
        body += f"Auto-starts <t:{deadline_ts}:R>."
        if last_call:
            body += f"\n\n⚠️ **Last call** — auto-starting <t:{deadline_ts}:R>!"
        return emb(f"🏦 Bank Heist — targeting {target.display_name}", body, C_ORANGE)

    BANKHEIST_PARTICIPANT_JAIL_CHANCE = 0.50

    async def _roll_participant_jail(self, participants: list, target_name: str, intended_per_person: int = 0) -> list:
        """For each participant, roll 50% to be jailed. Returns the list of
        jailed Members (for embed display). Mutates state and persists.

        `intended_per_person` — the share each tried to / did take — sets
        both the sentence and the bail_amount bail is priced from."""
        jailed: list = []
        jail_until_ts = time.time() + crime_jail_seconds(intended_per_person)
        for p in participants:
            if _is_npc(p):
                continue  # Silas has no record to jail — and no roll to spend
            if random.random() < self.BANKHEIST_PARTICIPANT_JAIL_CHANCE:
                await _ensure_user(p.id)
                pdata = state.economy["users"][str(p.id)]
                pdata["jail_until"] = jail_until_ts
                pdata["jail_reason"] = format_bankheist_reason(target_name)
                pdata["bail_amount"] = int(intended_per_person)
                pdata["bail_price"] = None
                await save_economy(uid=p.id)
                jailed.append(p)
        return jailed

    @staticmethod
    def _format_caught_line(jailed: list, share: int) -> str:
        """Render the trailing 'Caught:' line for the result embed."""
        if not jailed:
            return ""
        names = ", ".join(p.mention for p in jailed)
        return f"\n\n🚔 **Caught:** {names} — jailed for {format_duration(crime_jail_seconds(share))}."

    async def _bankheist_resolve(self, ctx: commands.Context, hstate: dict) -> discord.Embed:
        """Roll the heist and apply outcome. Returns the result embed.
        Pure-ish: reads/writes state via the standard economy helpers, doesn't
        touch reactions or the lobby loop. Tests call this directly.

        After the loot split (or on failure / empty vault), every participant
        rolls 50% for jail. Caught players are listed in a trailing line on
        the result embed."""
        host = hstate["host"]
        target = hstate["target"]
        gid = ctx.guild.id if ctx.guild else 0

        savings_value = await get_savings_value(target.id)

        # From here to the success claim below runs without an await, so a
        # crew member's heist resolving in another channel can't land between
        # this check and the claim.
        if _heisted_today(host.id):
            return emb(
                "🏦 Heist Called Off",
                f"**{host.display_name}** already pulled off a heist today. "
                f"Next one <t:{next_daily_reset_ts()}:R>.",
                C_GREY,
            )
        slots = hstate["slots"]
        benched = [m for m in slots[1:] if m is not None and _heisted_today(m.id)]
        for i in range(1, len(slots)):
            if slots[i] in benched:
                slots[i] = None
        bench_line = (
            f"\n\n🪑 {', '.join(m.display_name for m in benched)} already pulled off a heist "
            "today and sat this one out."
            if benched else ""
        )
        joiners = self._bankheist_joiners(hstate)
        participants = [host] + joiners

        # Snapshot the lobby header (crew + chance + pot) once so every result
        # embed below shows the user the same info they saw in the lobby.
        header = self._bankheist_header(
            host, target, joiners, gid, savings_value, include_open_slots=False,
        ) + bench_line

        intended = int(savings_value * self.BANKHEIST_SEIZE_PCT)
        intended_share = intended // len(participants)
        chance = self._bankheist_chance(host, joiners, gid)
        success = random.random() < chance

        if not success:
            jailed = await self._roll_participant_jail(
                participants, target.display_name, intended_per_person=intended_share,
            )
            return emb(
                "🚨 Heist Failed!",
                header + "\n\n"
                f"The crew bailed at the door — {target.display_name}'s savings are untouched.\n"
                f"(Roll missed a {round(chance * 100, 1)}% chance.)"
                + self._format_caught_line(jailed, intended_share),
                C_RED,
            )

        # Claim today's heist for every player on the winning roll; an empty
        # vault below hands it back. Saved with the payout's own writes.
        humans = [p for p in participants if not _is_npc(p)]
        prior_days = {}
        for p in humans:
            pdata = state.economy["users"].setdefault(str(p.id), {"balance": 0, "savings": []})
            prior_days[p.id] = pdata.get("heist_success_day")
            pdata["heist_success_day"] = _ct_today()

        def _unclaim():
            for p in humans:
                state.economy["users"][str(p.id)]["heist_success_day"] = prior_days[p.id]

        if intended <= 0:
            _unclaim()
            jailed = await self._roll_participant_jail(
                participants, target.display_name, intended_per_person=intended_share,
            )
            return emb(
                "💨 Empty Vault",
                header + "\n\n"
                f"You broke in clean — but **{target.display_name}** had no savings to steal."
                + self._format_caught_line(jailed, intended_share),
                C_GREY,
            )

        seized = await seize_from_savings(target.id, intended)
        if seized <= 0:
            _unclaim()
            jailed = await self._roll_participant_jail(
                participants, target.display_name, intended_per_person=intended_share,
            )
            return emb(
                "💨 Empty Vault",
                header + "\n\n"
                f"You broke in clean — but **{target.display_name}**'s savings were already empty."
                + self._format_caught_line(jailed, intended_share),
                C_GREY,
            )

        share = seized // len(participants)
        remainder = seized - share * len(participants)
        gid = ctx.guild.id if ctx.guild else 0
        cuts: list[tuple] = []
        for p in participants:
            cut = share + (remainder if p is host else 0)
            if _is_npc(p):
                # Silas has no wallet: his equal cut goes to the guild's
                # house pot, so the artifact dilutes the take like any
                # fourth crew member would rather than being a free boost.
                if gid:
                    await add_guild_house(gid, cut)
            else:
                await add_balance(
                    p.id, cut,
                    guild_id=gid or None,
                    holder_name=p.display_name,
                )
                await record_crime_event(gid, p.id, gained=cut)
            cuts.append((p, cut))
        # The crew keeps every cut; the victim's insurer (if any) refunds
        # their share of the seized amount into their wallet — minted.
        refunded = await insurance_refund(
            target.id, seized, guild_id=gid or None, holder_name=target.display_name,
        )
        await record_crime_event(gid, target.id, lost=seized - refunded)
        await _ping_robbed(ctx, target.id, "robbed in a bank heist", refunded)

        jailed = await self._roll_participant_jail(
            participants, target.display_name, intended_per_person=share,
        )
        cut_lines = "\n".join(
            f"  • {p.display_name}: **{cut:,} 🪙**" for p, cut in cuts
        )

        # The crew shares one score, so the record is attributed to all of
        # them; holder_id stays the host's. The value is `seized` — the whole
        # pot the crew split — rather than any one player's cut.
        # Silas is listed in the crew (he split the cut) with no user id.
        await try_set_crime_record(
            ctx.channel, ctx.guild, seized, host.id,
            ", ".join(p.display_name for p, _ in cuts),
            "bankheist", target.display_name,
            crew=[
                {"id": None if _is_npc(p) else p.id, "name": p.display_name, "cut": cut}
                for p, cut in cuts
            ],
        )

        return emb(
            "🏦 Heist Successful!",
            header + "\n\n"
            f"The crew cracked **{target.display_name}**'s savings for **{seized:,} 🪙**!\n\n"
            f"{cut_lines}"
            + _insurance_refund_line(target.display_name, refunded)
            + self._format_caught_line(jailed, share),
            C_GREEN,
        )

    @commands.command(name="bankheist", aliases=["heist"],
                      help="Open a 4-slot lobby to raid a user's savings with a crew; auto-starts in 60s", usage="<@user>")
    @requires_perm
    async def cmd_bankheist(self, ctx: commands.Context, target: OptionalMember = None):
        if target is None:
            await ctx.send(embed=emb(
                "🏦 Bank Heist",
                "Usage: `!bankheist @user` — opens a 4-slot lobby. Up to 3 others press "
                "**Join**, then the host presses **Start** (or **Cancel**). Auto-starts in 60s.",
                C_BLUE,
            ))
            return

        if (err := _crime_public_only_error(ctx)) is not None:
            await ctx.send(embed=err)
            return

        host = ctx.author
        gid = ctx.guild.id if ctx.guild else 0

        if target.id == host.id:
            await ctx.send("You can't rob yourself.")
            return
        if target.bot or (self.bot.user and target.id == self.bot.user.id):
            await ctx.send("You can't rob the house.")
            return

        await _ensure_user(target.id)
        await _maybe_latch_crime_eligible(target.id)
        if not state.economy["users"][str(target.id)].get("crime_eligible"):
            await ctx.send(embed=emb(
                "🛡️ Off-Limits",
                f"**{target.display_name}** isn't in the crime system yet — they're below Level 10 and have never held more than {CRIME_ELIGIBLE_NET_WORTH:,} 🪙 across wallet + savings.",
                C_GOLD,
            ))
            return

        await _ensure_user(host.id)
        host_data = state.economy["users"][str(host.id)]
        jail_until = host_data.get("jail_until", 0)
        if time.time() < jail_until:
            await ctx.send(embed=emb(
                "🚔 You're in Jail",
                f"**{host.display_name}** is locked up! Released <t:{int(jail_until)}:R>.",
                C_RED,
            ))
            return
        if _heisted_today(host.id):
            await ctx.send(embed=emb(
                "🏦 One Heist a Day",
                f"You already pulled off a heist today. Next one <t:{next_daily_reset_ts()}:R>.",
                C_GOLD,
            ))
            return

        ch_id = ctx.channel.id
        if ch_id in self._active_heists:
            await ctx.send(embed=emb(
                "⏳ Heist Already Running",
                "Another bankheist is already open in this channel — wait for it to finish.",
                C_RED,
            ))
            return

        slots: list = [host, None, None, None]
        hstate: dict = {
            "host": host,
            "target": target,
            "slots": slots,
            "message": None,
            # Loop time drives the timeout; wall time feeds the <t:…> deadline.
            "opened_at": asyncio.get_running_loop().time(),
            "opened_at_wall": time.time(),
            "warned": False,
            "started": False,
            "cancelled": False,
            # Silas rides along (see _bankheist_joiners) — decided once at
            # open, so buying the artifact mid-lobby doesn't change the crew.
            "silas": has_heist_partner(host.id),
        }
        self._active_heists[ch_id] = hstate

        try:
            savings_value = await get_savings_value(target.id)
            view = _HeistLobbyView(self, hstate, gid, savings_value, timeout=self.BANKHEIST_LOBBY_TIMEOUT)
            lobby_msg = await ctx.send(embed=self._bankheist_render(hstate, gid, savings_value), view=view)
            hstate["message"] = lobby_msg

            while True:
                if all(s is not None for s in slots):
                    break  # auto-start when full

                elapsed = asyncio.get_running_loop().time() - hstate["opened_at"]
                time_left = self.BANKHEIST_LOBBY_TIMEOUT - elapsed
                if time_left <= 0:
                    break

                if not hstate["warned"] and time_left <= self.BANKHEIST_LAST_CALL:
                    hstate["warned"] = True
                    try:
                        await lobby_msg.edit(embed=self._bankheist_render(
                            hstate, gid, savings_value, last_call=True,
                        ), view=view)
                    except Exception:
                        pass  # best-effort refresh — a failed edit mustn't end the lobby
                    wait_for_timeout = time_left
                else:
                    time_until_warning = max(0.0, time_left - self.BANKHEIST_LAST_CALL)
                    wait_for_timeout = time_until_warning if not hstate["warned"] else time_left
                    if wait_for_timeout <= 0:
                        wait_for_timeout = time_left

                # The buttons edit the lobby themselves; the loop only wakes
                # to re-check the crew, the host's verdict and the clock.
                try:
                    await asyncio.wait_for(view.changed.wait(), wait_for_timeout)
                except asyncio.TimeoutError:
                    continue  # loop re-evaluates time_left / warning state
                view.changed.clear()
                if hstate["cancelled"] or hstate["started"]:
                    break

            view.stop()  # lobby phase over — the buttons stop answering

            if hstate["cancelled"]:
                await lobby_msg.edit(embed=emb(
                    "🏦 Bank Heist — Cancelled",
                    f"{host.display_name} called it off.",
                    C_GREY,
                ), view=None)
                return

            result_embed = await self._bankheist_resolve(ctx, hstate)
            await lobby_msg.edit(embed=result_embed, view=None)
        finally:
            self._active_heists.pop(ch_id, None)


    @commands.command(name="jail",
                      help="Show whether you or another user are in jail, and how to get out")
    async def cmd_jail(self, ctx: commands.Context, target: OptionalMember = None):
        member = target or ctx.author
        await _ensure_user(member.id)
        user_data = state.economy["users"][str(member.id)]
        jail_until = user_data.get("jail_until", 0)
        if time.time() < jail_until:
            reason = user_data.get("jail_reason")
            body = _jail_body(member.display_name, jail_until, reason)
            if member.id == ctx.author.id:
                options = ["`!bail`"]
                if not user_data.get("jailbreak_used", False):
                    options.insert(0, "`!jailbreak`")
                body += f"\nGet out with {' or '.join(options)}."
            await ctx.send(embed=emb(
                "🚔 In Jail",
                body,
                C_RED,
            ))
        else:
            await ctx.send(embed=emb(
                "✅ Not in Jail",
                f"**{member.display_name}** is a free citizen.",
                C_GREEN,
            ))


    @commands.command(name="jailbreak",
                      help="Attempt to escape jail (20% success); one attempt per day")
    @requires_perm
    async def cmd_jailbreak(self, ctx: commands.Context):
        uid = ctx.author.id
        await _ensure_user(uid)

        today = _ct_today()
        if state.economy.get("last_daily_reset") != today:
            await do_daily_reset()

        user_data = state.economy["users"][str(uid)]

        jail_until = user_data.get("jail_until", 0)
        if time.time() >= jail_until:
            await ctx.send(embed=emb("🔓 Not Jailed", "You're already a free citizen — no need to escape.", C_GOLD))
            return

        if user_data.get("jailbreak_used", False):
            reset_ts = next_daily_reset_ts()
            await ctx.send(embed=emb("🚔 One Attempt Per Day", f"You already tried to break out today. Next attempt available <t:{reset_ts}:R> (at 5am CT).", C_RED))
            return

        user_data["jailbreak_used"] = True
        await save_economy(uid=uid)

        if random.random() < 0.20:
            user_data["jail_until"] = 0
            user_data["jail_reason"] = None
            await save_economy(uid=uid)
            await ctx.send(embed=emb(
                "🏃 Escaped!",
                f"**{ctx.author.display_name}** dug a tunnel under the fence and slipped out! You're free.",
                C_GREEN,
            ))
        else:
            await ctx.send(embed=emb(
                "🚨 Failed Escape",
                f"**{ctx.author.display_name}** was caught by the guards and thrown back in the cell.\n"
                f"Released <t:{int(jail_until)}:R>. No more attempts until tomorrow.",
                C_RED,
            ))

    @commands.command(name="adminjailbreak",
                      help="Admin: free a user from jail immediately", usage="<@user>")
    @requires_perm
    async def cmd_adminjailbreak(self, ctx: commands.Context, target: OptionalMember = None):
        if target is None:
            await ctx.send(embed=emb("❌ Usage", "`!adminjailbreak @user`", C_RED))
            return
        await _ensure_user(target.id)
        user_data = state.economy["users"][str(target.id)]
        user_data["jail_until"] = 0
        user_data["jail_reason"] = None
        await save_economy(uid=target.id)
        await ctx.send(embed=emb("🔓 Released", f"**{target.display_name}** has been freed from jail.", C_GREEN))

    @commands.command(name="bail", aliases=["bailout"],
                      help="Pay bail (10k + half the haul) to free yourself or another user from jail")
    @requires_perm
    async def cmd_bail(self, ctx: commands.Context, target: OptionalMember = None):
        payer = ctx.author
        jailed = target if target is not None else payer

        await _ensure_user(payer.id)
        await _ensure_user(jailed.id)
        jdata = state.economy["users"][str(jailed.id)]

        jail_until = jdata.get("jail_until", 0)
        if time.time() >= jail_until:
            who = "You're" if jailed.id == payer.id else f"**{jailed.display_name}** is"
            await ctx.send(embed=emb("🔓 Not Jailed", f"{who} not in jail.", C_GOLD))
            return

        cost = bail_cost(payer.id, _bail_base(jdata))

        if not can_cover(payer.id, cost, ctx.guild):
            await ctx.send(embed=emb(
                "❌ Insufficient Funds",
                f"Bail costs **{cost:,} 🪙** — you only have **{await get_balance(payer.id):,} 🪙**.",
                C_RED,
            ))
            return

        is_self = jailed.id == payer.id
        confirm_desc = "Bail yourself out of jail." if is_self else f"Bail **{jailed.display_name}** out of jail."
        confirmed = await confirm_purchase(
            ctx,
            title="🪙 Pay Bail",
            description=confirm_desc,
            cost=cost,
            payer=payer,
        )
        if not confirmed:
            return

        # Reserve the bail synchronously so a concurrent !bail confirmation
        # for the same jailed user sees jail_until=0 and bails out early
        # instead of double-charging. Snapshot the prior values first so we
        # can roll back if the charge fails.
        prior_jail_until = jdata.get("jail_until", 0)
        if time.time() >= prior_jail_until:
            free_msg = (
                "You got out before you confirmed — no charge."
                if is_self
                else f"**{jailed.display_name}** got out before you confirmed — no charge."
            )
            await ctx.send(embed=emb("🔓 Already Free", free_msg, C_GOLD))
            return
        prior_jail_reason = jdata.get("jail_reason")
        prior_bail_amount = jdata.get("bail_amount", 0)
        prior_bail_price = jdata.get("bail_price")
        jdata["jail_until"] = 0
        jdata["jail_reason"] = None
        jdata["bail_amount"] = 0
        jdata["bail_price"] = None

        if not await spend(payer.id, cost):
            # Roll back the jail state so the user stays jailed.
            jdata["jail_until"] = prior_jail_until
            jdata["jail_reason"] = prior_jail_reason
            jdata["bail_amount"] = prior_bail_amount
            jdata["bail_price"] = prior_bail_price
            await ctx.send(embed=emb(
                "❌ Insufficient Funds",
                f"Your balance dropped during confirmation — bail costs **{cost:,} 🪙**.",
                C_RED,
            ))
            return

        await save_economy(uid=jailed.id)

        if is_self:
            released_line = f"**{payer.display_name}** paid **{cost:,} 🪙** to bail themself out of jail."
        else:
            released_line = f"**{payer.display_name}** paid **{cost:,} 🪙** to bail **{jailed.display_name}** out of jail."
        await ctx.send(embed=emb(
            "🔓 Released on Bail",
            f"{released_line}\nPayer balance: **{await get_balance(payer.id):,} 🪙**",
            C_GREEN,
        ))

    @commands.command(name="mug",
                      help="Pay muggers an amount to take that much from a user; 50% chance of jail, longer for bigger amounts", usage="<@user> <amount>")
    @requires_perm
    async def cmd_mug(self, ctx: commands.Context, target: OptionalMember = None, amount: str = None):
        uid = ctx.author.id

        await _ensure_user(uid)
        user_data = state.economy["users"][str(uid)]
        jail_until = user_data.get("jail_until", 0)
        if time.time() < jail_until:
            reason = user_data.get("jail_reason")
            body = f"You can't mug anyone from behind bars! Released <t:{int(jail_until)}:R>."
            if reason:
                body += f"\nReason: {reason}"
            await ctx.send(embed=emb("🚔 In Jail", body, C_RED))
            return

        if target is None or amount is None:
            await ctx.invoke(self.cmd_crime)
            return

        if (err := _crime_public_only_error(ctx)) is not None:
            await ctx.send(embed=err)
            return

        if uid in self._crime_active:
            await ctx.send(embed=emb("⏳ Already Running", "You already have a crime in progress — wait for it to finish.", C_RED))
            return
        # Claim synchronously at the gate: the eligibility/charge awaits
        # below yield, so two rapid invocations could otherwise both pass
        # the check (and both get charged).
        self._crime_active.add(uid)
        try:
            if target.id == uid:
                await ctx.send(embed=emb("❌ Self Mug", "You can't mug yourself!", C_RED))
                return
            if self.bot.user and target.id == self.bot.user.id:
                await ctx.send(embed=emb("❌ Invalid Target", "You can't mug the house.", C_RED))
                return

            await _ensure_user(target.id)
            await _maybe_latch_crime_eligible(target.id)
            if not state.economy["users"][str(target.id)].get("crime_eligible"):
                await ctx.send(embed=emb(
                    "🛡️ Off-Limits",
                    f"**{target.display_name}** isn't in the crime system yet — they're below Level 10 and have never held more than {CRIME_ELIGIBLE_NET_WORTH:,} 🪙 across wallet + savings.",
                    C_GOLD,
                ))
                return

            parsed = await parse_amount(ctx, amount)
            if parsed is None:
                return
            if parsed <= 0:
                await ctx.send(embed=emb("❌ Invalid Amount", "Amount must be positive.", C_RED))
                return

            target_bal = await get_balance(target.id)
            if target_bal <= 0:
                await ctx.send(embed=emb("❌ Broke Target", f"**{target.display_name}** has no coins for the muggers to take.", C_RED))
                return

            your_bal = await get_balance(uid)
            if target_bal < your_bal * 0.2:
                await ctx.send(embed=emb("❌ Too Easy", f"**{target.display_name}** has less than 20% of your balance — find someone your own size.", C_RED))
                return

            cost = 0 if uid in state.godmode_users else parsed
            if not await offer_savings(ctx, uid, cost):
                return
            if time.time() < user_data.get("jail_until", 0):
                await ctx.send(embed=emb("🚔 In Jail", "You were jailed before the muggers were paid. You were not charged.", C_RED))
                return
            if not await shop_charge(ctx, uid, cost, cost_label=f"{parsed:,}"):
                return

            jailed = uid not in state.godmode_users and random.random() < crime_catch_chance(uid, 0.5)

            TRACK = 20
            steps = 8
            def build_mug_frame(robber_p, cop_p, done=False, caught=False):
                robber_icon = "🏃" if not caught else "🤜"
                r_track = "░" * robber_p + robber_icon + "░" * (TRACK - robber_p)
                c_track = "░" * cop_p + "👮" + "░" * (TRACK - cop_p)
                lines = [f"`{r_track}` 🔪", f"`{c_track}` 🚔"]
                if done:
                    lines.append("\n**Witness called the cops!** 🚨" if caught else "\n**Clean getaway!** 💨")
                return "\n".join(lines)

            if jailed:
                half = steps // 2
                robber_steps = [int((TRACK // 2) * (i + 1) / half) if i < half else TRACK // 2 for i in range(steps)]
                cop_steps = [max(0, int((TRACK // 2) * (i + 1) / half) - random.randint(2, 4)) if i < half
                             else min(TRACK // 2, int((TRACK // 2) + (TRACK // 2) * (i - half + 1) / (steps - half)))
                             for i in range(steps)]
            else:
                robber_steps = [int(TRACK * (i + 1) / steps) for i in range(steps)]
                cop_steps = [max(0, int(TRACK * (i + 1) / steps) - random.randint(3, 6)) for i in range(steps)]

            msg = None
            for i in range(steps):
                caught_now = jailed and (i == steps - 1)
                frame = build_mug_frame(robber_steps[i], cop_steps[i], done=(i == steps - 1), caught=caught_now)
                e = emb("🔪 Mugging in Progress...", frame, C_ORANGE)
                if msg is None:
                    # silent=True: see _run_steal — result must not notify the
                    # channel; the victim gets one explicit ping below.
                    msg = await ctx.send(embed=e, silent=True)
                else:
                    await msg.edit(embed=e)
                await asyncio.sleep(0.6)

            # Re-read the target's balance post-animation; only report a loss
            # the deduct actually took.
            actual_steal = min(parsed, await get_balance(target.id))
            if actual_steal > 0 and not await deduct_balance(target.id, actual_steal):
                actual_steal = 0
            # Attacker paid `parsed` upfront (muggers' fee, charged via shop_charge);
            # victim loses `actual_steal`. Neither gains — but the victim's
            # insurer refunds their share of it (minted; the muggers' take is
            # already gone).
            gid = ctx.guild.id if ctx.guild else 0
            refunded = await insurance_refund(
                target.id, actual_steal, guild_id=gid or None, holder_name=target.display_name,
            )
            refund_line = _insurance_refund_line(target.display_name, refunded)
            await record_crime_event(gid, uid, lost=parsed)
            await record_crime_event(gid, target.id, lost=actual_steal - refunded)

            if jailed:
                jail_until_ts = time.time() + crime_jail_seconds(parsed)
                state.economy["users"][str(uid)]["jail_until"] = jail_until_ts
                state.economy["users"][str(uid)]["jail_reason"] = format_mug_reason(target.display_name, parsed)
                state.economy["users"][str(uid)]["bail_amount"] = parsed
                state.economy["users"][str(uid)]["bail_price"] = None
                await save_economy(uid=uid)
                result_embed = emb(
                    "🔪 Mugged — but Caught!",
                    f"**{ctx.author.display_name}** paid muggers **{parsed:,} 🪙** to take **{actual_steal:,} 🪙** from **{target.display_name}**!\n"
                    f"The muggers kept it all.\n"
                    f"**{target.display_name}**'s balance: **{await get_balance(target.id):,} 🪙**{refund_line}\n\n"
                    f"🚔 A witness called the cops — **{ctx.author.display_name}** is jailed until <t:{int(jail_until_ts)}:F> (<t:{int(jail_until_ts)}:R>)!",
                    C_RED,
                )
            else:
                result_embed = emb(
                    "🔪 Mugged!",
                    f"**{ctx.author.display_name}** paid muggers **{parsed:,} 🪙** to take **{actual_steal:,} 🪙** from **{target.display_name}**!\n"
                    f"The muggers kept it all.\n"
                    f"**{target.display_name}**'s balance: **{await get_balance(target.id):,} 🪙**{refund_line}",
                    C_ORANGE,
                )
            if actual_steal > 0:
                await _ping_robbed(ctx, target.id, "mugged", refunded)
            # A mug only fails when the target's wallet emptied during the animation.
            await show_crime_result(self.bot, ctx, msg, result_embed,
                                    retry=None if actual_steal else retry_mug(target, parsed))
            # No crime-record offer: the mugger pockets nothing (see
            # CRIME_RECORD_CATEGORY).
        finally:
            self._crime_active.discard(uid)

    # The records board's sections — the dropdown above it, and the typed
    # `!records [server|global] [section]`. Keys match the section headers
    # below by position.
    RECORD_SECTIONS = (
        ("all", "🏆 All records"), ("economy", "💰 Economy"), ("gambling", "🎰 Gambling"),
        ("games", "🎮 Games"), ("assets", "🏠 Assets"),
    )

    @commands.command(name="records", aliases=["record", "rec"],
                      help="Show all-time records for this server or globally, optionally one section", usage="[server|global] [all|economy|gambling|games|assets]")
    async def cmd_records(self, ctx: commands.Context, *args: str):
        """Display all-time records. `!records global` spans all servers;
        a section word (`gambling`, `games`…) shows one board."""
        scope, section = "server", "all"
        keys = {key for key, _ in self.RECORD_SECTIONS}
        for word in (a.lower() for a in args):
            if word in ("server", "global"):
                scope = word
            elif word in keys:
                section = word
            else:
                await ctx.send(embed=emb(
                    "🏆 Records",
                    "Usage: `!records [server|global] [economy|gambling|games|assets]` — "
                    "`global` spans all servers, default is this server.",
                    C_RED,
                ))
                return
        if scope == "server" and ctx.guild is None:
            await ctx.send(embed=emb("🏆 Records", "Server records are only available in servers.", C_RED))
            return
        if ctx.guild is None:
            await ctx.send(embed=await self._records_embed(ctx, scope, section))
            return
        await send_rankings(self, ctx, "records", scope=scope, section=section)

    async def _records_embed(self, ctx: commands.Context, scope: str, section: str = "all") -> discord.Embed:
        if scope == "global":
            r = await load_global_records()
            title = "🏆 Global All-Time Records"
        else:
            r = await load_records(ctx.guild.id)
            title = "🏆 All-Time Records"

        def fmt(cat: str, label: str, extra_fn=None, unit: str = "🪙") -> str:
            rec = r.get(cat)
            if not rec:
                return f"**{label}:** *none yet*"
            name = rec.get("holder_name", "?")
            val = rec["value"]
            suffix = f" {unit}" if unit else ""
            base = f"**{label}:** {val:,}{suffix} — **{name}**"
            if extra_fn:
                base += extra_fn(rec)
            return base

        # Hangman wins are tallied per user in hangman_wins_<uid> rows — show
        # the top one.
        hangman_wins_entries = [
            (k, v) for k, v in r.items()
            if k.startswith("hangman_wins_")
        ]
        if hangman_wins_entries:
            _, top_v = max(hangman_wins_entries, key=lambda x: x[1]["value"])
            hm_wins_str = f"**Hangmans Completed:** {top_v['value']} — **{top_v['holder_name']}**"
        else:
            hm_wins_str = "**Hangmans Completed:** *none yet*"

        sections = [
            ("💰 Economy", [
                fmt("highest_balance", "Highest Balance"),
                fmt(CRIME_RECORD_CATEGORY, "Crime Payout",
                    lambda rec: f"\n  ↳ {format_crime_record_detail(rec)}"),
                fmt("command_streak", "Streak",
                    unit="day" if (r.get("command_streak") or {}).get("value") == 1 else "days"),
            ]),
            ("🎰 Gambling", [
                fmt("lottery", "Lottery Payout"),
                fmt("slots_jackpot", "Slots Jackpot Payout",
                    lambda rec: f"\n  ↳ Symbols: {rec.get('symbols', '?')} • Bet: {rec['bet']:,} 🪙" if rec.get('bet') is not None else ""),
                fmt("slots_non_jackpot", "Slots Non-Jackpot Payout",
                    lambda rec: f"\n  ↳ Symbols: {rec.get('symbols', '?')} • Bet: {rec['bet']:,} 🪙" if rec.get('bet') is not None else ""),
                fmt("blackjack", "Blackjack Payout",
                    lambda rec: f"\n  ↳ Hand: {rec.get('player_hand', '?')} ({rec.get('player_score', '?')}) • Dealer: {rec.get('dealer_score', '?')}"),
                fmt("flip", "Flip Payout"),
                fmt("race", "Race Payout"),
                fmt("scratchoff_day", "Scratchoff Day Payout"),
                fmt(GAMBLING_LOSS_RECORD, "Biggest Loss",
                    lambda rec: f"\n  ↳ {format_loss_record_detail(rec)}"),
            ]),
            ("🎮 Games", [
                fmt("hangman_payout", "Hangman Payout",
                    lambda rec: f"\n  ↳ Word: `{rec.get('word', '?')}`"),
                hm_wins_str,
                fmt("highest_bot_chess_elo_defeated", "Highest Elo Defeated", unit="Elo"),
                fmt("chess_pvp_wins", "PvP Chess Wins",
                    unit="win" if (r.get("chess_pvp_wins") or {}).get("value") == 1 else "wins"),
            ]),
            ("🏠 Assets", [
                fmt("total_assets", "Properties Owned", unit=""),
                fmt("highest_property_value", "Property Portfolio"),
                fmt("total_artifacts", "Artifacts Owned", unit=""),
            ]),
        ]

        if section != "all":
            label = dict(self.RECORD_SECTIONS)[section]
            sections = [(header, entries) for header, entries in sections if header == label]
            title += f" — {label.split(' ', 1)[1]}"
        embed = discord.Embed(title=title, color=C_GOLD)
        embed.description = "\n\n".join(
            f"__**{header}**__\n" + "\n".join(entries) for header, entries in sections
        )
        return embed

    @commands.hybrid_command(name="savings", aliases=["piggybank"],
                             description="Piggy bank: view your savings, or deposit/withdraw coins that earn daily interest",
                             help="Piggy bank: view your savings, or deposit/withdraw coins that earn daily interest", usage="[add|remove|+|-|principals] [amount|all]")
    @app_commands.describe(action="add, remove or principals (default: show the piggy bank)",
                           amount="Coins to move, e.g. 2.5k or all")
    @requires_perm
    async def cmd_savings(self, ctx: commands.Context, action: str = None, amount: str = None):
        await ack_slash(ctx)
        uid = ctx.author.id
        await _ensure_user(uid)

        # Support fused tokens: !savings +1000 or !savings -500
        if action is not None and action[0] in ("+", "-") and len(action) > 1:
            amount = action[1:]
            action = "add" if action[0] == "+" else "remove"

        if action in ("+", "add", "deposit"):
            action = "add"
        elif action in ("-", "remove", "withdraw"):
            action = "remove"

        # A signed amount wins over the action word: the piggy bank's rule is
        # "minus means withdraw" (`!savings -500`), so `!withdraw -500` and
        # `!deposit -500` both withdraw instead of dead-ending on a
        # contradictory "must be positive" error. A leading `+` is just noise.
        if action in ("add", "remove") and amount:
            token = amount.strip()
            if len(token) > 1 and token[0] == "-":
                action = "remove"
                amount = token[1:]
            elif len(token) > 1 and token[0] == "+":
                amount = token[1:]

        show_principals = action in ("principals", "principal")

        if action is None or action not in ("add", "remove"):
            value = await get_savings_value(uid)
            deposits = state.economy["users"][str(uid)].get("savings", [])
            # The user's own rate: the savings artifact lifts it above what
            # the generic help quotes.
            rate_pct = user_savings_daily_pct(uid)
            rate_note = " (boosted by your artifact)" if savings_boost_since(uid) is not None else ""
            if not deposits:
                desc = (
                    f"**{ctx.author.display_name}** has no savings yet.\n\n"
                    "**Usage:**\n"
                    "`!deposit <amount>` — put coins in (`!savings +<amount>` works too)\n"
                    "`!withdraw <amount>` — take coins out (`!savings -<amount>` works too)\n\n"
                    f"*Savings earn **{rate_pct} compound interest per day**{rate_note}.*"
                )
            elif show_principals:
                now = time.time()
                principal = int(sum(e["amount"] for e in deposits))
                interest = int(value) - principal
                deposit_lines = []
                for e in deposits:
                    e_val = int(e["amount"] * savings_growth(e["deposited_at"], now, uid))
                    e_principal = int(e["amount"])
                    e_interest = e_val - e_principal
                    # <t:...:d> renders in the viewer's timezone — naive
                    # fromtimestamp used the container's (UTC), so dates near
                    # midnight were off by a day for CT users.
                    deposit_lines.append(
                        f"<t:{int(e['deposited_at'])}:d> — {e_principal:,} 🪙 (+{e_interest:,})"
                    )
                desc = (
                    f"**{ctx.author.display_name}**'s piggy bank:\n\n"
                    f"**Current value:** {int(value):,} 🪙\n"
                    f"**Principal:** {principal:,} 🪙\n"
                    f"**Interest earned:** +{interest:,} 🪙\n\n"
                    "**Deposits:**\n" + "\n".join(deposit_lines)
                )
            else:
                principal = int(sum(e["amount"] for e in deposits))
                interest = int(value) - principal
                desc = (
                    f"**{ctx.author.display_name}**'s piggy bank:\n\n"
                    f"**Current value:** {int(value):,} 🪙\n"
                    f"**Principal:** {principal:,} 🪙\n"
                    f"**Interest earned:** +{interest:,} 🪙\n\n"
                    "**Usage:**\n"
                    "`!deposit <amount>` — put coins in\n"
                    "`!withdraw <amount>` — take coins out\n"
                    "`!savings principals` — show deposit breakdown\n\n"
                    f"*{rate_pct} compound interest per day{rate_note}, compounded on each deposit separately.*"
                )
            if ctx.guild is None:
                await send_ephemeral(ctx, embed=emb("🐷 Piggy Bank", desc, C_GREEN))
                return

            async def _card():
                return emb("🐷 Piggy Bank", f"**{ctx.author.display_name}**'s piggy bank: **{int(await get_savings_value(uid)):,} 🪙**", C_GREEN)
            view = WalletView(self, render=_card)
            view.message = await send_ephemeral(ctx, embed=emb("🐷 Piggy Bank", desc, C_GREEN), view=view)
            return

        if amount is None or not amount.strip():
            verb = "deposit" if action == "add" else "withdraw"
            await ctx.send(embed=emb(
                "❌ Missing Amount",
                f"Usage: `!{verb} <amount>` — e.g. `!{verb} 2.5k`.",
                C_RED,
            ))
            return

        if amount.strip().lower() == "all":
            # `!save all` is advertised in command_tips.txt; make withdraw
            # symmetric: everything in the wallet / the full savings value.
            parsed = (
                await get_balance(uid) if action == "add"
                else int(await get_savings_value(uid))
            )
            if parsed <= 0:
                where = "wallet" if action == "add" else "savings"
                await ctx.send(embed=emb(
                    "❌ Nothing to Move", f"Your {where} is empty.", C_RED,
                ))
                return
        else:
            # parse_amount enforces >= 1, and the sign-routing above already
            # turned any minus into a withdraw — so the only failures left
            # are genuinely malformed amounts.
            parsed = await parse_amount(
                ctx, amount,
                error_msg="Amount must be at least 1 coin — plain numbers, `2.5k`/`1m` shorthand, `50%` of your wallet, or `all`.",
            )
            if parsed is None:
                return

        if action == "add":
            if not await add_savings(uid, parsed):
                bal = await get_balance(uid)
                await ctx.send(embed=emb(
                    "❌ Insufficient Funds",
                    f"You only have **{bal:,} 🪙** in your wallet.",
                    C_RED,
                ))
                return
            value = await get_savings_value(uid)
            await ctx.send(embed=emb(
                "🐷 Deposited",
                f"**{ctx.author.display_name}** tucked away **{parsed:,} 🪙** into the piggy bank!\n"
                f"Savings value: **{int(value):,} 🪙** | Wallet: **{await get_balance(uid):,} 🪙**",
                C_GREEN,
            ))
        else:  # remove
            if not await remove_savings(uid, parsed):
                value = await get_savings_value(uid)
                await ctx.send(embed=emb(
                    "❌ Insufficient Savings",
                    f"Your savings are only worth **{int(value):,} 🪙**.",
                    C_RED,
                ))
                return
            value = await get_savings_value(uid)
            await ctx.send(embed=emb(
                "🐷 Withdrawn",
                f"**{ctx.author.display_name}** smashed the piggy bank for **{parsed:,} 🪙**!\n"
                f"Savings remaining: **{int(value):,} 🪙** | Wallet: **{await get_balance(uid):,} 🪙**",
                C_GREEN,
            ))

    @commands.command(name="save",
                      help="Put coins into your piggy bank (same as deposit)", usage="<amount|all>")
    async def cmd_save(self, ctx: commands.Context, amount: str = None):
        await self.cmd_savings(ctx, "add", amount)

    # Shorthands for the savings subcommands. Both take a plain positive
    # amount; a minus still flips to withdraw via the sign-routing in
    # cmd_savings. Level-gated with `savings` via _GATE_ALIASES in
    # src/level_unlocks.py.
    @commands.command(name="deposit", aliases=["dep"],
                      help="Put coins into your piggy bank, where they earn daily compound interest", usage="<amount|all>")
    async def cmd_deposit(self, ctx: commands.Context, amount: str = None):
        await self.cmd_savings(ctx, "add", amount)

    @commands.command(name="withdraw", aliases=["wd"],
                      help="Take coins out of your piggy bank", usage="<amount|all>")
    async def cmd_withdraw(self, ctx: commands.Context, amount: str = None):
        await self.cmd_savings(ctx, "remove", amount)

    @commands.command(name="economy", aliases=["eco"],
                      help="Economy overview: coins in wallets, savings, property, lottery pool and house pot")
    @requires_perm
    async def cmd_economy(self, ctx: commands.Context):

        from src.level_unlocks import fmt_line
        uid_help = ctx.author.id
        gid_help = ctx.guild.id if ctx.guild else 0

        users = state.economy["users"]
        now = time.time()

        total_wallets = sum(u.get("balance", 0) for u in users.values())
        total_savings = 0
        users_with_savings = 0
        jailed = 0
        for uid_str, u in users.items():
            deps = u.get("savings", [])
            if deps:
                users_with_savings += 1
                total_savings += int(sum(e["amount"] * savings_growth(e["deposited_at"], now, int(uid_str)) for e in deps))
            if u.get("jail_until", 0) > now:
                jailed += 1

        total_circulation = total_wallets + total_savings
        lottery_pool = (await load_lottery(ctx.guild.id)).get("prize_pool", 0) if ctx.guild else 0
        house_bal = get_guild_house_balance(ctx.guild.id) if ctx.guild else 0
        total_users = len(users)

        # Property stats: book value isn't "circulation" (the purchase coins
        # were burned), so it gets its own lines and a combined net worth.
        from src.properties import (
            PROPERTIES_BY_ID, property_daily_revenue, released_properties,
            total_owned_property_value,
        )
        owned_count = sum(1 for pid in state.property_owners if pid in PROPERTIES_BY_ID)
        total_property = total_owned_property_value()
        total_property_daily = sum(
            property_daily_revenue(pid)
            for pid in state.property_owners if pid in PROPERTIES_BY_ID
        )

        stats = (
            f"**Total in wallets:** {total_wallets:,} 🪙\n"
            f"**Total in savings:** {total_savings:,} 🪙\n"
            f"**Total in circulation:** {total_circulation:,} 🪙\n"
            f"**Total in property:** {total_property:,} 🪙 ({owned_count}/{len(released_properties())} owned)\n"
            f"**Daily property revenue:** {total_property_daily:,} 🪙/day\n"
            f"**Net worth (circulation + property):** {total_circulation + total_property:,} 🪙\n"
            f"{_property_cap_block(now)}\n"
            f"**Lottery pool:** {lottery_pool:,} 🪙\n"
            f"**House pot:** {house_bal:,} 🪙\n\n"
            f"**Users tracked:** {total_users:,}\n"
            f"**Users with savings:** {users_with_savings:,}\n"
            f"**Users in jail:** {jailed:,}\n\n"
            "**Economy commands:**\n"
            "`!balance [@user]` — Check wallet\n"
            "`!pay @user <amount>` — Send coins\n"
        )
        # Only the extensions this server has on (src/features.py).
        on = {key: feature_enabled(gid_help, key) for key in ("savings", "assets", "gambling", "shop")}
        command_lines = []
        if on["savings"]:
            command_lines.append(fmt_line('savings', '`!savings` — Piggy bank (' + savings_pct_text() + ' daily interest)', uid_help, gid_help))
        if on["assets"]:
            command_lines.append("`!assets` — Real estate (revenue with your daily)")
        command_lines.append("`!crime` — Steal, mug, jailbreak")
        if on["gambling"]:
            command_lines.append("`!lottery` — Monthly lottery info")
        if on["shop"]:
            command_lines.append("`!shop` — Spend coins")
        stats += "\n".join(command_lines)
        await send_ephemeral(ctx, embed=emb("📊 Economy", stats, C_GOLD))

    @commands.command(name="pay", aliases=["give", "gift", "donate", "tip", "send"],
                      help="Send coins from your wallet to another user (or to @Bot for the house pot), or give them one of your properties",
                      usage="<@user> <amount> | <property> [@user]")
    async def cmd_pay(self, ctx: commands.Context, recipient: _PayTarget = None, amount: str = None):
        if isinstance(recipient, _DeedGift):
            # `!assets gift` does it, behind the gates a direct call skips.
            gift = self.bot.get_command("assets gift")
            refusal = refusal_for(ctx, gift, level=False)
            if refusal:
                await ctx.send(refusal)
                return
            await forward(ctx, gift, *recipient.words)
            return
        if recipient is None or amount is None:
            # Echo the alias the user typed (!give, !gift, ...) — a hardcoded
            # `!pay` here reads as "that command doesn't exist, use !pay".
            invoked = getattr(ctx, "invoked_with", None) or "pay"
            usage = f"Usage: `!{invoked} @user <amount>`"
            if feature_enabled(ctx.guild.id if ctx.guild else None, "assets"):
                usage += f", or `!{invoked} <property name> @user` to give a property"
            await ctx.send(usage)
            return
        if recipient.id == ctx.author.id:
            await ctx.send(embed=emb("❌ Invalid Recipient", f"**{ctx.author.display_name}** can't pay themselves.", C_RED))
            return
        amount = await parse_amount(ctx, amount)
        if amount is None:
            return
        if not await offer_savings(ctx, ctx.author.id, amount):
            return
        if not await shop_charge(ctx, ctx.author.id, amount):
            return
        if self.bot.user and recipient.id == self.bot.user.id and ctx.guild:
            await add_guild_house(ctx.guild.id, amount)
            await ctx.send(embed=emb(
                "💸 Payment Sent",
                f"**{ctx.author.display_name}** paid **{amount:,} 🪙** to the house pot.\n"
                f"Your balance: **{await get_balance(ctx.author.id):,} 🪙**",
                C_GREEN,
            ))
            return
        await add_balance(recipient.id, amount)
        await ctx.send(embed=emb(
            "💸 Payment Sent",
            f"**{ctx.author.display_name}** paid **{recipient.display_name}** {amount:,} 🪙\n"
            f"Your balance: **{await get_balance(ctx.author.id):,} 🪙**",
            C_GREEN,
        ))


    # ── Bot-admin economy mutators ────────────────────────────────────────────

    @commands.command(name="event",
                      help="Admin: post a coin drop that pays each user who reacts, optionally timed or in a channel; a server admin's events share a weekly budget", usage="<amount> [duration_hours] [#channel]")
    @requires_perm
    async def cmd_event(self, ctx: commands.Context, amount: str = None, duration: str = None):
        try:
            await ctx.message.delete()
        except discord.Forbidden:
            logging.warning(f"[event] No permission to delete command message in {ctx.channel}")
        except Exception as e:
            logging.warning(f"[event] Failed to delete command message: {e}")
        # Bot admins' events are unlimited; a server admin's pay out of the
        # guild's weekly budget (src/coin_events.py). No guild means a DM,
        # which only bot admins reach.
        capped = ctx.guild is not None and not is_admin(ctx)
        if amount is None:
            usage = "Usage: `!event <amount> [duration_hours] [#channel]`"
            if capped:
                usage += "\n" + event_budget_status(ctx.guild.id)
            await ctx.send(embed=emb("⚙️ Event", usage, C_GREY))
            return
        amount = parse_int_amount(amount)
        if amount is None or amount <= 0:
            await ctx.send(embed=emb("❌ Invalid Amount", "Please provide a positive whole number.", C_RED))
            return
        if capped and amount > event_budget_remaining(ctx.guild.id):
            await ctx.send(embed=emb(
                "❌ Over Budget",
                f"Each reaction would pay **{amount:,} 🪙**, more than the budget has left. "
                + event_budget_status(ctx.guild.id),
                C_RED,
            ))
            return

        duration_hours = None
        if duration is not None:
            if duration.startswith("<#"):
                # No duration given — the second arg is the #channel mention.
                duration = None
            else:
                try:
                    duration_hours = float(duration)
                    if duration_hours <= 0:
                        raise ValueError
                except ValueError:
                    await ctx.send(embed=emb("❌ Invalid Duration", "Duration must be a positive number of hours.", C_RED))
                    return

        target_channel = ctx.channel
        if ctx.message.channel_mentions:
            target_channel = ctx.message.channel_mentions[-1]

        duration_str = ""
        if duration_hours:
            expires_at = int(time.time() + duration_hours * 3600)
            duration_str = f" (expires <t:{expires_at}:R>)"
        body = f"React with 🪙 to receive **{amount:,} 🪙**!{duration_str}"
        if capped:
            body += (
                f"\nPays from this server's weekly event budget — "
                f"**{event_budget_remaining(ctx.guild.id):,} 🪙** left, so the event ends when that runs out."
            )
        event_msg = await target_channel.send(embed=emb("🎉 Coin Event!", body, C_GOLD))
        # Register before seeding: on_reaction_add keys on this dict, and a
        # click on 🪙 the instant it appears must find the event.
        state.active_events[event_msg.id] = {
            "amount": amount, "rewarded": set(),
            "guild_id": ctx.guild.id if ctx.guild else None, "budget": capped,
        }
        await seed_reactions(event_msg, ["🪙"], what="coin event")
        # In the dailies channel the 5-minute sweep would delete the drop;
        # the keep list holds it until the reset repost purges the channel.
        await keep_message_in_dailies_channel(ctx.guild, target_channel, event_msg)

        if target_channel != ctx.channel:
            await ctx.send(embed=emb("✅ Event Started", f"Event posted in {target_channel.mention}.", C_GREEN))

        if duration_hours:
            async def _close_event():
                await asyncio.sleep(duration_hours * 3600)
                await self._end_event(event_msg, "its time is up")
            asyncio.create_task(_close_event())

    async def _end_event(self, message, why: str) -> None:
        """Close a coin event: drop it so no further reaction pays, then say
        so on the embed. No-op if it already ended; the edit is best-effort
        (the message may have been deleted)."""
        event = state.active_events.pop(message.id, None)
        if event is None:
            return
        try:
            await message.edit(embed=emb(
                "🎉 Event Ended",
                f"This event has ended — {why}. **{event['amount']:,} 🪙** per reaction "
                f"was given out to {len(event['rewarded'])} user{'s' if len(event['rewarded']) != 1 else ''}.",
                C_GREY,
            ))
        except Exception as e:
            logging.warning(f"[event] Failed to edit ended event {message.id}: {e}")


    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        """Award the configured event amount to each unique user reacting 🪙
        on a !event message. Idempotent — same user reacting twice grants once."""
        if reaction.message.id not in state.active_events:
            return
        if str(reaction.emoji) != "🪙":
            return
        if getattr(user, "bot", False):
            return
        guild = getattr(reaction.message, "guild", None)
        if is_silenced(user.id, guild.id if guild else None):
            return
        event = state.active_events[reaction.message.id]
        if user.id in event["rewarded"]:
            return
        # Claim before the await (rolled back below): racing reactions grant
        # once, and a budgeted event reserves the coins before paying them.
        event["rewarded"].add(user.id)
        budgeted = event.get("budget") and event.get("guild_id") is not None
        if budgeted and not claim_event_budget(event["guild_id"], event["amount"]):
            event["rewarded"].discard(user.id)
            await self._end_event(reaction.message, "the server's weekly event budget ran out")
            return
        try:
            await add_balance(user.id, event["amount"])
        except Exception as e:
            logging.error(f"[event] Error rewarding {user.id}: {e}")
            event["rewarded"].discard(user.id)
            if budgeted:
                refund_event_budget(event["guild_id"], event["amount"])
            return
        if budgeted:
            await save_guild_settings()
            if event_budget_remaining(event["guild_id"]) < event["amount"]:
                await self._end_event(reaction.message, "the server's weekly event budget ran out")


    @commands.command(name="admingive", aliases=["adminpay"],
                      help="Admin: give coins to a user or @Bot's house pot; a negative amount removes them", usage="<@user> <amount>")
    @requires_perm
    async def cmd_give(self, ctx: commands.Context, target: OptionalMember = None, amount: str = None):
        if target is None or amount is None:
            await ctx.send(embed=emb("⚙️ Give", "Usage: `!give @user <amount>`", C_GREY))
            return
        amount = parse_int_amount(amount, allow_negative=True)
        if amount is None or amount == 0:
            await ctx.send(embed=emb("❌ Invalid Amount", "Please provide a non-zero whole number.", C_RED))
            return
        if amount < 0:
            if self.bot.user and target.id == self.bot.user.id:
                amount = max(amount, -1 * get_guild_house_balance(ctx.guild.id if ctx.guild else 0))
            else:
                amount = max(amount, -1 * await get_balance(target.id))
        if self.bot.user and target.id == self.bot.user.id and ctx.guild:
            await add_guild_house(ctx.guild.id, amount)
            action = "given to" if amount > 0 else "removed from"
            await ctx.send(embed=emb(
                "💸 Give",
                f"**{abs(amount):,} 🪙** {action} the **house pot** for this server. "
                f"House pot: {get_guild_house_balance(ctx.guild.id):,} 🪙",
                C_GOLD,
            ))
        else:
            await add_balance(target.id, amount)
            action = "given" if amount > 0 else "removed"
            await ctx.send(embed=emb(
                "💸 Give",
                f"**{abs(amount):,} 🪙** {action} {'to' if amount > 0 else 'from'} **{target.display_name}**. "
                f"New balance: {await get_balance(target.id):,} 🪙",
                C_GOLD,
            ))


    @commands.command(name="admingivexp", aliases=["adminxp", "adminpayxp"],
                      help="Admin: give XP to a user in this server; a negative amount removes it", usage="<@user> <amount>")
    @requires_perm
    async def cmd_givexp(self, ctx: commands.Context, target: OptionalMember = None, amount: str = None):
        if target is None or amount is None:
            await ctx.send(embed=emb("⚙️ Give XP", "Usage: `!admingivexp @user <amount>`", C_GREY))
            return
        if not ctx.guild:
            await ctx.send(embed=emb("❌ Guild Only", "This command can only be used in a server.", C_RED))
            return
        amount = parse_int_amount(amount, allow_negative=True)
        if amount is None or amount == 0:
            await ctx.send(embed=emb("❌ Invalid Amount", "Please provide a non-zero whole number.", C_RED))
            return

        from src.persistence import save_leveling
        from src.leveling import _ensure_lvl_record, level_from_xp, display_level

        rec = _ensure_lvl_record(ctx.guild.id, target.id)
        if amount < 0:
            amount = max(amount, -rec["xp"])
            if amount == 0:
                await ctx.send(embed=emb(
                    "⚙️ Give XP",
                    f"**{target.display_name}** has 0 XP — nothing to remove.",
                    C_GREY,
                ))
                return
        rec["xp"] += amount
        rec["level"] = level_from_xp(rec["xp"])
        await save_leveling(guild_id=ctx.guild.id, uid=target.id)

        action = "given" if amount > 0 else "removed"
        await ctx.send(embed=emb(
            "✨ Give XP",
            f"**{abs(amount):,} XP** {action} {'to' if amount > 0 else 'from'} **{target.display_name}**. "
            f"New total: {rec['xp']:,} XP (Level {display_level(rec['level'])})",
            C_GOLD,
        ))


async def setup(bot):
    await bot.add_cog(EconomyCog(bot))
