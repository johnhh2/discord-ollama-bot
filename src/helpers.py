import asyncio
import os
import re
import subprocess
import time

import discord
from discord.ext import commands

from src import state
from src.config import RACE_TRACK_LEN, EPHEMERAL_DELETE_AFTER
from src.persistence import add_ephemeral_msg, delete_ephemeral_msg

# ── Embed colors ──────────────────────────────────────────────────────────────

C_GREEN  = 0x2ecc71  # win, success, economy
C_RED    = 0xe74c3c  # loss, error
C_GOLD   = 0xf1c40f  # gambling neutral, admin, cooldown
C_ORANGE = 0xe67e22  # games in-progress
C_BLUE   = 0x3498db  # blackjack in-progress, info
C_PURPLE = 0x9b59b6  # shop
C_GREY   = 0x95a5a6  # utility, neutral


def emb(title: str, description: str, color: int) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color)


RECORD_LABELS = {
    "highest_balance": "highest balance (wallet + savings)",
    "flip": "biggest flip payout",
    "race": "biggest race payout",
    "slots_jackpot": "biggest slots jackpot payout",
    "slots_non_jackpot": "biggest non-jackpot slots payout",
    "lottery": "biggest lottery payout",
    "blackjack": "biggest blackjack payout",
    "hangman_payout": "biggest hangman payout",
    "highest_bot_chess_elo_defeated": "highest Elo defeated",
    "chess_pvp_wins": "most PvP chess wins",
    "total_artifacts": "most artifacts owned",
    "total_assets": "most properties owned",
    "highest_property_value": "highest property portfolio value",
    "command_streak": "longest daily streak",
    "scratchoff_day": "biggest scratchoff day payout",
    "gambling_loss": "biggest gambling loss",
    "crime": "biggest crime payout",
}


def _record_label(category: str) -> str:
    if category.startswith("hangman_wins_"):
        return "most hangman wins"
    return RECORD_LABELS.get(category, category.replace("_", " "))


def _resolve_channel_via(source_channel, target_id: int):
    """Best-effort cache lookup for a channel id, using *source_channel* as a
    handle into the bot's ConnectionState. Returns None if not found or if
    the lookup raises. Used to deliver records-channel embeds without
    threading the bot reference through every announce call site.
    """
    if target_id is None:
        return None
    try:
        client = source_channel._state._get_client()
        return client.get_channel(int(target_id))
    except Exception:
        return None


async def announce_record(channel, category: str, holder_name: str, value: int, *,
                          detail: str | None = None, holder_id: int | None = None,
                          notify: bool = False) -> None:
    """Send a record-broken announcement embed to `channel`. Best-effort; swallows errors.

    `detail` is an optional italicized second line for categories whose value
    alone is ambiguous — the shared `crime` record uses it to say which crime
    set the score (and, for a bank heist, who split the cut).

    Also logs the break to `notable_events` so !recap can mention records
    set today — every record category (lottery/gambling/games) funnels
    through here.

    Records channel (best-effort, never blocks the source-channel post): a
    guild's `records_channel` gets every record set in that guild, plus every
    new GLOBAL top from any guild (a value that beats every other guild's for
    the category), tagged with the source guild's name.

    Pings: with `holder_id`, the source-channel post mentions the holder but
    stays `silent=True` — nearly every record breaks off the holder's own
    action (a gamble, a purchase, a winning move), so they're already
    watching the channel. Pass `notify=True` only when the holder is NOT
    present for the trigger (e.g. the scheduled lottery draw). The
    records-channel copy and the cross-guild mirrors are always silent: they
    fire off other people's gambling, and a records channel mirroring every
    guild would be a notification firehose.
    """
    if channel is None:
        return
    label = _record_label(category)
    if category.startswith("hangman_wins_") or category == "chess_pvp_wins":
        suffix = f"**{value:,}** wins"
    elif category == "highest_bot_chess_elo_defeated":
        suffix = f"**{value:,} Elo**"
    elif category == "total_artifacts":
        suffix = f"**{value:,}** artifact{'' if value == 1 else 's'}"
    elif category == "total_assets":
        suffix = f"**{value:,}** propert{'y' if value == 1 else 'ies'}"
    elif category == "command_streak":
        suffix = f"**{value:,}** day{'' if value == 1 else 's'}"
    else:
        suffix = f"**{value:,} 🪙**"
    desc = f"**{holder_name}** just set a new {label} record: {suffix}"
    if detail:
        desc += f"\n*{detail}*"
    embed = emb("🏆 New Record!", desc, C_GOLD)
    try:
        if holder_id is not None:
            await channel.send(content=f"<@{holder_id}>", embed=embed, silent=not notify)
        else:
            await channel.send(embed=embed, silent=True)
    except Exception:
        pass

    guild = getattr(channel, "guild", None)
    source_channel_id = getattr(channel, "id", None)

    if guild is not None:
        from src.guild_config import get_guild_cfg
        from src.persistence import is_global_top

        # Is this also a new global top? If so it fans out to every guild's
        # records channel; otherwise only the source guild's channel sees it.
        try:
            is_top = await is_global_top(category, value, guild.id)
        except Exception:
            is_top = False

        # Source guild's own records channel — always gets its own records.
        own_chan_id = get_guild_cfg(guild.id).get("records_channel")
        if own_chan_id and int(own_chan_id) != source_channel_id:
            own_chan = _resolve_channel_via(channel, own_chan_id)
            if own_chan is not None:
                try:
                    await own_chan.send(embed=embed, silent=True)
                except Exception:
                    pass

        # Global top → also mirror into every OTHER guild's records channel.
        if is_top:
            global_embed = emb(
                "🌍 New Global Record!",
                f"{desc}\n*from {guild.name}*",
                C_GOLD,
            )
            for gid_str, cfg in list(state.guild_settings.items()):
                try:
                    gid = int(gid_str)
                except (TypeError, ValueError):
                    continue
                if gid == guild.id:
                    continue  # source guild already handled above
                other_chan_id = cfg.get("records_channel")
                if not other_chan_id or int(other_chan_id) == source_channel_id:
                    continue
                other_chan = _resolve_channel_via(channel, other_chan_id)
                if other_chan is not None:
                    try:
                        await other_chan.send(embed=global_embed, silent=True)
                    except Exception:
                        pass

    # Best-effort notable-events log — failures here must never break the
    # announcement path. Function-local imports dodge the helpers↔economy
    # import cycle.
    try:
        if guild is not None:
            from src.economy import _ct_today
            from src.persistence import log_notable_event
            await log_notable_event(
                guild.id, _ct_today(), "record", category, holder_name, value,
            )
    except Exception:
        pass


def mocking_font(text: str) -> str:
    """Convert text to mocking alternating case: LiKe ThIs."""
    result = []
    uppercase = False
    for char in text:
        if char.isalpha():
            result.append(char.upper() if uppercase else char.lower())
            uppercase = not uppercase
        else:
            result.append(char)
    return "".join(result)


def curse_font(text: str) -> str:
    """Convert text to cursed alternating case: tHiS iS cUrSeD."""
    result = []
    uppercase = True
    for char in text:
        if char.isalpha():
            result.append(char.upper() if uppercase else char.lower())
            uppercase = not uppercase
        else:
            result.append(char)
    return "".join(result)


def get_memory_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024  # VmRSS is in kB
    except Exception:
        pass  # no /proc off Linux — report 0
    return 0.0


def format_uptime() -> str:
    seconds = int(time.monotonic() - state.bot_start_time)
    days, r = divmod(seconds, 86400)
    hours, r = divmod(r, 3600)
    minutes = r // 60
    return f"{days}d {hours}h {minutes}m"


_version_cache: "str | None" = None


def get_version() -> str:
    # The commit can't change for the lifetime of the process — don't shell
    # out to git twice on every call.
    global _version_cache
    if _version_cache is not None:
        return _version_cache
    _version_cache = _compute_version()
    return _version_cache


def _compute_version() -> str:
    try:
        commit_hash = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        commit_count = subprocess.check_output(
            ["git", "rev-list", "--count", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return f"{commit_count} ({commit_hash})"
    except Exception:
        return "unknown"


def get_system_prompt(channel_id: int) -> str:
    from src.config import SYSTEM_PROMPT
    return state.channel_prompts.get(channel_id, SYSTEM_PROMPT)


def log_bot_permission_error(ctx: commands.Context, error_msg: str):
    state.audit_log.append({
        "time": time.time(),
        "user": f"{ctx.author.display_name} ({ctx.author.id})",
        "command": ctx.message.content[:100],
        "error": f"Bot Permission Error: {error_msg}",
    })


def _log_audit(user: str, command: str, error: str):
    state.audit_log.append({
        "time": time.time(),
        "user": user,
        "command": command,
        "error": error,
    })


async def ack_slash(ctx: commands.Context) -> None:
    """Acknowledge a slash invocation before anything slow. Discord kills an
    interaction that hasn't answered in three seconds ("The application did
    not respond"); after `defer`, `ctx.send` posts the followup and still
    returns an editable Message. A no-op on the prefix path, and when a
    converter already answered (OptionalMember's ambiguity embed)."""
    interaction = getattr(ctx, "interaction", None)
    if interaction is not None and not interaction.response.is_done():
        await ctx.defer()


# Strong refs: the loop only holds weak references to tasks.
_ephemeral_timers: set[asyncio.Task] = set()


async def _expire_ephemeral(msg: discord.Message) -> None:
    await asyncio.sleep(EPHEMERAL_DELETE_AFTER)
    try:
        await msg.delete()
    except discord.HTTPException:
        pass
    await delete_ephemeral_msg(msg.channel.id, msg.id)


async def send_ephemeral(ctx: commands.Context, *args, **kwargs) -> discord.Message:
    """Send a message that deletes itself after EPHEMERAL_DELETE_AFTER. Its
    `ephemeral_msgs` row lives exactly as long as the timer, so the boot
    cleanup only sees messages a restart cut off."""
    kwargs.pop("delete_after", None)
    msg = await ctx.send(*args, **kwargs)
    await add_ephemeral_msg(msg.channel.id, msg.id)
    task = asyncio.create_task(_expire_ephemeral(msg))
    _ephemeral_timers.add(task)
    task.add_done_callback(_ephemeral_timers.discard)
    return msg


def parse_int_amount(value: str, allow_negative: bool = False) -> "int | None":
    """Parse a coin/ticket/bet amount string into an int.

    Accepts plain integers and a `k`/`m` suffix shorthand (case-insensitive)
    where `k` = thousand and `m` = million, including decimal multipliers:
    `1k` → 1000, `2.5k` → 2500, `100k` → 100000, `3m` → 3000000.
    Underscores and commas as digit separators are also accepted (`1_000`,
    `1,000`). Returns None if the string isn't a valid amount.

    By default negatives are rejected (returns None). Pass
    ``allow_negative=True`` for signed admin grants like `!give @user -5k`.
    """
    s = value.strip().lower().replace("_", "").replace(",", "")
    if not s:
        return None

    sign = 1
    if s[0] in ("+", "-"):
        if s[0] == "-":
            sign = -1
        s = s[1:]

    mult = 1
    if s and s[-1] in ("k", "m"):
        mult = 1000 if s[-1] == "k" else 1_000_000
        s = s[:-1]

    try:
        if mult != 1:
            amount = sign * int(float(s) * mult)
        else:
            # Reject decimals for plain integers (e.g. "2.5" is not a count).
            amount = sign * int(s)
    except (ValueError, OverflowError):
        # OverflowError: int(float("inf") * mult) from inputs like "infk" —
        # must be a usage error, not an uncaught-exception bug report.
        return None

    if amount < 0 and not allow_negative:
        return None
    return amount


_DURATION_UNITS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86_400,
    "w": 604_800,
    "mo": 2_592_000,    # 30 days
    "y": 31_536_000,    # 365 days
}
# Every spelling a unit is accepted under. A bare "m" is always minutes;
# months need "mo" or longer.
_DURATION_ALIASES = {
    "s": ("s", "sec", "secs", "second", "seconds"),
    "m": ("m", "min", "mins", "minute", "minutes"),
    "h": ("h", "hr", "hrs", "hour", "hours"),
    "d": ("d", "day", "days"),
    "w": ("w", "wk", "wks", "week", "weeks"),
    "mo": ("mo", "mon", "month", "months"),
    "y": ("y", "yr", "yrs", "year", "years"),
}
_DURATION_SECS = {
    alias: _DURATION_UNITS[unit] for unit, aliases in _DURATION_ALIASES.items() for alias in aliases
}
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)")
_DURATION_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*[a-z]+\s*)+")


def parse_duration(value: str) -> "int | None":
    """Parse a duration like ``30s``, ``5m``, ``1hr``, ``2 hours``, ``1h30m``
    or ``1h 30m`` into seconds. Returns None if the string isn't one.

    Units (case-insensitive, see ``_DURATION_ALIASES``): seconds, minutes,
    hours, days, weeks, months (30d), years (365d). A bare ``m`` is always
    minutes — months need ``mo`` or longer. A decimal multiplier is allowed
    (``1.5h``); the parts of a compound add up and must total above zero.
    """
    s = value.strip().lower()
    if not s or not _DURATION_RE.fullmatch(s):
        return None
    total = 0.0
    for num, unit in _DURATION_PART_RE.findall(s):
        secs = _DURATION_SECS.get(unit)
        if secs is None:
            return None
        total += float(num) * secs
    if total <= 0:
        return None
    try:
        return int(total)
    except OverflowError:
        return None  # a number too long for a float — invalid, not a crash


def format_duration(seconds: "int | float") -> str:
    """Render a duration in seconds as a compact human string, e.g.
    ``90`` → ``1m 30s``, ``93784`` → ``1d 2h 3m``. Used by !effects to show
    remaining time. Shows at most the two largest non-zero units."""
    seconds = int(seconds)
    if seconds <= 0:
        return "0s"
    units = [("d", 86_400), ("h", 3600), ("m", 60), ("s", 1)]
    parts = []
    for label, size in units:
        if seconds >= size:
            qty, seconds = divmod(seconds, size)
            parts.append(f"{qty}{label}")
    return " ".join(parts[:2])


def _effect_expired(data: dict) -> bool:
    """True if a shop-effect dict has a set `expires_at` that's in the past.

    An effect with no `expires_at` (None or missing) is permanent and never
    expires by time. Counter-based effects (mock/curse/ragebait) leave
    expires_at unset and are expired by their `remaining` counter instead.
    """
    import time as _t
    exp = data.get("expires_at")
    return exp is not None and exp <= _t.time()


def is_wallet_share(value: str) -> bool:
    """An amount given as a share of the wallet: `50%`, or `all` for 100%."""
    word = value.strip().lower()
    return word == "all" or word.endswith("%")


async def parse_amount(
    ctx: commands.Context, value: str, min_val: int = 1,
    error_msg: str = "Please provide a positive whole number amount."
) -> "int | None":
    """Parse a string as a positive integer >= min_val.

    Accepts plain integers, a `k`/`m` suffix shorthand (`2.5k` → 2500), or
    percentage strings like '50%', which resolve to that percentage of the
    caller's wallet; `all` is 100%. A share never counts savings, and the
    command then won't offer them either.
    """
    from src.economy import get_balance
    from src.spending import keep_to_wallet

    resolved = value.strip()

    if is_wallet_share(resolved):
        if resolved.lower() == "all":
            resolved = "100%"
        keep_to_wallet(ctx.author.id)
        min_val = max(min_val, 1)  # a share of an empty wallet isn't a free game
        try:
            pct = float(resolved[:-1])
            if not (0 < pct <= 100):
                raise ValueError
            balance = await get_balance(ctx.author.id)
            amount = max(0, int(balance * pct / 100))
        except ValueError:
            await ctx.send("Percentage must be between 1% and 100%.")
            return None
    else:
        amount = parse_int_amount(resolved)
        if amount is None:
            if error_msg:
                await ctx.send(error_msg)
            return None

    if amount < min_val:
        if error_msg:
            await ctx.send(error_msg)
        return None
    return amount


def resolve_role(guild: discord.Guild, token: str) -> "discord.Role | None":
    """Resolve a role from a mention (<@&ID>) or plain name string."""
    token = token.strip()
    if token.startswith("<@&") and token.endswith(">"):
        try:
            role_id = int(token[3:-1])
            return guild.get_role(role_id)
        except ValueError:
            return None
    return discord.utils.get(guild.roles, name=token)


async def fetch_member(guild: discord.Guild, user_id: int) -> "discord.Member | None":
    """Return a guild member by ID, falling back to an API fetch if not cached."""
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None
    return member


def _members_matching(guild, query: str) -> list:
    """Case-insensitive display-name / username substring match."""
    q = query.lower()
    return [m for m in guild.members if q in m.display_name.lower() or q in m.name.lower()]


def _declined(exc: commands.BadArgument) -> commands.BadArgument:
    """Mark an error whose prompt was shown and declined (or timed out): the
    closed prompt is the reply, so callers and `on_command_error` — which
    honours `handled` — must add nothing."""
    exc.handled = True
    return exc


class MemberConverter(commands.Converter):
    """Accepts a mention, user ID, or case-insensitive display name / username substring.

    Strict: a miss or an ambiguous name raises, with no prompt — this is the
    probe for "is this token a member, or the start of free text?" (`!shop
    nickname`, `!effects`). A command whose argument *must* be a user uses
    `resolve_member` / `OptionalMember`, which open a dropdown instead.

    Purely numeric tokens only ever resolve as exact IDs (via the built-in
    converter) — they are never substring-matched against names, so a stray
    number like `!pay 42 100` can't silently target someone with "42" in
    their name. Mirrors `GlobalUser`'s rule."""

    async def convert(self, ctx: commands.Context, argument: str) -> discord.Member:
        # Try built-in converter first (handles mentions and exact IDs)
        try:
            return await commands.MemberConverter().convert(ctx, argument)
        except commands.BadArgument:
            pass

        if ctx.guild is None or argument.isdigit():
            raise commands.BadArgument(f"Member '{argument}' not found.")

        matches = _members_matching(ctx.guild, argument)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(m.display_name for m in matches[:5])
            raise commands.BadArgument(f"'{argument}' matched multiple members: {names}")
        raise commands.BadArgument(f"Member '{argument}' not found.")


async def resolve_member(ctx: commands.Context, argument: str) -> discord.Member:
    """`MemberConverter`, plus a dropdown when the name doesn't land on exactly
    one member: the candidates (with "None of the above") when several match,
    Discord's user picker when none does (src/pickers.py). Raises
    `BadArgument` like the converter; after a declined prompt the error is
    `handled` (see `_declined`) and the caller should just return. A numeric
    token never prompts — it's an ID that doesn't exist, or an amount that
    belongs to the next parameter."""
    try:
        return await commands.MemberConverter().convert(ctx, argument)
    except commands.BadArgument:
        pass

    if ctx.guild is None or argument.isdigit():
        raise commands.BadArgument(f"Member '{argument}' not found.")

    from src import pickers  # lazy: pickers imports this module
    matches = _members_matching(ctx.guild, argument)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        picked = await pickers.choose_member(ctx, argument, matches)
        if picked is not None:
            return picked
        names = ", ".join(m.display_name for m in matches[:5])
        raise _declined(commands.BadArgument(f"'{argument}' matched multiple members: {names}"))
    picked = await pickers.find_member(ctx, argument)
    if picked is not None:
        return picked
    raise _declined(commands.BadArgument(f"Member '{argument}' not found."))


class VoiceChannelConverter(commands.Converter):
    """Accepts a voice-channel ID, exact name, or case-insensitive name substring.

    Same strategy as `resolve_member`: discord.py's own converter first (ID,
    `<#id>`, exact name), then a case-insensitive match over the guild's voice
    channels — exact before substring, so `general` finds "🔊 General" and
    "General" still wins over "General 2" — and a dropdown when that leaves
    several (the candidates plus "None of the above") or none (Discord's
    channel picker). The fallback matters more here than for members:
    Discord's chat box can't #mention a voice channel, so a typed name is all
    most users have. Purely numeric tokens only ever resolve as IDs and never
    prompt. A miss raises `ChannelNotFound`, an ambiguous name a plain
    `BadArgument`; after a declined prompt either is `handled` (see
    `_declined`) and the caller should stay quiet. `prompt=False` matches
    without the dropdowns — for a caller that only wants to know whether a
    token *is* a channel (`!announce` with an unquoted argument)."""

    def __init__(self, *, prompt: bool = True):
        self.prompt = prompt

    async def convert(self, ctx: commands.Context, argument: str) -> discord.VoiceChannel:
        try:
            return await commands.VoiceChannelConverter().convert(ctx, argument)
        except commands.BadArgument:
            pass

        if ctx.guild is None or argument.isdigit():
            raise commands.ChannelNotFound(argument)

        from src import pickers  # lazy: pickers imports this module
        query = argument.strip().lower()
        exact, subs = [], []
        for ch in ctx.guild.voice_channels:
            name = ch.name.lower()
            if query == name:
                exact.append(ch)
            elif query in name:
                subs.append(ch)
        matches = exact or subs
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(ch.name for ch in matches[:5])
            exc = commands.BadArgument(f"'{argument}' matched multiple voice channels: {names}")
            if not self.prompt:
                raise exc
            picked = await pickers.choose_voice_channel(ctx, argument, matches)
            if picked is not None:
                return picked
            raise _declined(exc)
        if not self.prompt:
            raise commands.ChannelNotFound(argument)
        picked = await pickers.find_voice_channel(ctx, argument)
        if picked is not None:
            return picked
        raise _declined(commands.ChannelNotFound(argument))


class OptionalMember(commands.Converter):
    """`resolve_member` for a command signature: never raises `BadArgument`
    back to the command.

    - **Ambiguous or not found** → the dropdowns in src/pickers.py; the pick
      is returned, a declined prompt returns `None`.
    - **A numeric token** (`!pay 1`) → `None` with no prompt, so the command
      sees the same value as a missing argument and falls through to its own
      usage message.

    Use this for command-signature annotations that already default to `None`.
    Code paths that need to distinguish not-found from a real member (e.g.
    `shop_cog`'s "no @user → target self" logic) should keep using
    `MemberConverter` and catch `BadArgument` themselves.
    """

    async def convert(self, ctx: commands.Context, argument: str) -> "discord.Member | None":
        try:
            return await resolve_member(ctx, argument)
        except commands.BadArgument:
            return None


# A mention or a bare snowflake ID — 15–20 digits, so a short number (a
# count or an amount) is never read as an ID.
_USER_TOKEN_RE = re.compile(r"<@!?(\d{15,20})>|(\d{15,20})")


def _match_users_by_name(users, query: str) -> list:
    """Case-insensitive name match over *users*; exact matches trump substrings."""
    q = query.lower()
    subs, exact = [], []
    for u in users:
        disp = u.display_name.lower()
        name = u.name.lower()
        if q == disp or q == name:
            exact.append(u)
        elif q in disp or q in name:
            subs.append(u)
    return exact or subs


class GlobalUser(commands.Converter):
    """Resolves a user beyond the current guild: mention, raw ID, or name.

    Resolution order:
    1. Mention / ID token → current-guild member if present, else a global
       ``fetch_user`` — so a user in no shared-with-here guild still resolves.
    2. Name (exact, then substring) against current-guild members.
    3. Name (exact, then substring) against every user the bot can see
       across all its guilds (``bot.users``).

    Purely numeric tokens shorter than a real ID are **never** name-matched —
    a short number is a count/amount, not a name. Unlike `OptionalMember`,
    failure raises `BadArgument`, so annotate as ``Optional[GlobalUser]``:
    discord.py then rewinds the failed token onto the next parameter
    (``!rig flip 5`` rigs 5 flips for yourself instead of eating the 5).
    Ambiguous and unknown names open the dropdowns in src/pickers.py, like
    `resolve_member`; a declined prompt raises `handled`.
    """

    async def convert(self, ctx: commands.Context, argument: str) -> "discord.Member | discord.User":
        arg = argument.strip()

        m = _USER_TOKEN_RE.fullmatch(arg)
        if m:
            uid = int(m.group(1) or m.group(2))
            if ctx.guild:
                member = await fetch_member(ctx.guild, uid)
                if member:
                    return member
            user = ctx.bot.get_user(uid)
            if user:
                return user
            try:
                return await ctx.bot.fetch_user(uid)
            except discord.HTTPException:
                raise commands.BadArgument(f"No user with ID `{uid}`.")

        if arg.isdigit():
            raise commands.BadArgument(f"User '{arg}' not found.")

        from src import pickers  # lazy: pickers imports this module
        pools = [ctx.guild.members] if ctx.guild else []
        pools.append(list(ctx.bot.users))
        for pool in pools:
            matches = _match_users_by_name(pool, arg)
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                picked = await pickers.choose_member(ctx, arg, matches)
                if picked is not None:
                    return picked
                names = ", ".join(u.display_name for u in matches[:5])
                raise _declined(commands.BadArgument(f"'{arg}' matched multiple users: {names}"))
        if ctx.guild:
            picked = await pickers.find_member(ctx, arg)
            if picked is not None:
                return picked
            raise _declined(commands.BadArgument(f"User '{arg}' not found."))
        raise commands.BadArgument(f"User '{arg}' not found.")


async def toggle_member_role(
    member: discord.Member, role: discord.Role, add: bool, reason: str = ""
) -> bool:
    """Add or remove *role* from *member*. Returns True on success."""
    try:
        if add:
            if role not in member.roles:
                await member.add_roles(role, reason=reason)
        else:
            if role in member.roles:
                await member.remove_roles(role, reason=reason)
        return True
    except Exception:
        return False


async def shop_charge(
    ctx: commands.Context, uid: int, cost: int, cost_label: str = None
) -> bool:
    """Check and deduct *cost* coins for a shop action. Returns True if the user can proceed.

    Never asks about savings: callers hold claims by now, so they ask first
    (`confirm_purchase` or `offer_savings`)."""
    from src.economy import get_balance
    from src.spending import spend
    if uid in state.godmode_users or cost == 0:
        return True
    if not await spend(uid, cost):
        label_str = f"This costs **{cost_label or f'{cost:,}'} 🪙**. "
        # `ctx` may be a bare channel (dailies reaction claims) whose send is
        # loud by default — the payer just acted, so keep this quiet.
        await ctx.send(embed=emb(
            "💸 Insufficient Funds",
            f"{label_str}Balance: {await get_balance(uid):,} 🪙",
            C_RED,
        ), silent=True)
        return False
    return True


async def shop_payout(
    uid: int, amount: int, *, guild_id: int = None, holder_name: str = None
) -> bool:
    """Credit a gambling win/refund. The mirror image of `shop_charge`.

    A no-op for godmode users, refunds and pushes included: `shop_charge` lets
    them play without paying, so crediting the win would make godmode an
    unbounded money printer — `!flip 1m 100000` costs nothing, pays out
    billions, and balances have no guild dimension, so those coins spend in
    every server.

    Returns True if the credit set a new highest_balance record.
    """
    from src.economy import add_balance
    if uid in state.godmode_users or amount <= 0:
        return False
    return await add_balance(uid, amount, guild_id=guild_id, holder_name=holder_name)


def _render_race(game: dict) -> str:
    lines = []
    for uid in game["players"]:
        pos = game["positions"][uid]
        name = game["names"][uid]
        track = "▓" * pos + "🏇" + "░" * (RACE_TRACK_LEN - pos)
        lines.append(f"`{track}` **{name}**")
    return "\n".join(lines)


async def _delete_after(message: discord.Message, delay: float = 5.0):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass


async def _edit_board(
    channel: discord.abc.Messageable, game: dict, embed: discord.Embed,
    *, file: discord.File | None = None,
):
    """Edit the persistent board message in-place; falls back to a new send if deleted.

    When `file` is given, it replaces the message's attachments — caller must
    have set embed.set_image(url=f"attachment://{file.filename}") for it to show.
    """
    edit_kwargs: dict = {"embed": embed}
    if file is not None:
        edit_kwargs["attachments"] = [file]
    try:
        msg = await channel.fetch_message(game["board_msg_id"])
        await msg.edit(**edit_kwargs)
    except (discord.NotFound, discord.HTTPException):
        # Silent: the normal edit path notifies nobody, and any player
        # mentions here live inside the embed, which never notifies anyway.
        send_kwargs: dict = {"embed": embed, "silent": True}
        if file is not None:
            send_kwargs["file"] = file
        await channel.send(**send_kwargs)
