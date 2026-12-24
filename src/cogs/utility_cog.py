import asyncio
import json
import logging
import math
import random
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from src.discord_retry import send_dm
from src.reactions import seed_reactions
from src.command_menu import Action, Call, send_with_menu
from src.settings_views import Field, open_form
from src.helpers import (
    ack_slash,
    emb, C_GREEN, C_RED, C_GOLD, C_BLUE, C_GREY,
    send_ephemeral, toggle_member_role, get_memory_mb, format_uptime, _log_audit,
)
from src.economy import (
    get_guild_ask_model, get_guild_roleplay_model,
    get_guild_coding_model, _ct_today,
)
from src.streaks import effective_streak
from src.permissions import (
    is_admin, check_puzzle_channel,
    requires_perm,
    is_bot_admin_id, is_silenced,
)
from src.persistence import (
    save_bot_settings, load_saved_quotes,
    insert_issue, get_issue_by_message, get_issue_by_id, update_issue_status,
    list_issues, soft_delete_issue,
    insert_error_mute, delete_error_mute,
    insert_feature_request, get_feature_request_by_message,
    get_feature_request_by_feature_id,
    update_feature_request_status, link_feature_to_request,
    add_feature_request_watcher, remove_feature_request_watcher,
    list_feature_request_watchers,
)
from src.guild_config import get_guild_cfg
from src.features import feature_enabled
from src.rate_curves import savings_pct_text
from src.ai import (
    check_ollama_connected, keep_typing,
    ollama_semaphore, OLLAMA_NUM_PREDICT, OLLAMA_REQUEST_TIMEOUT,
    TOKEN_BUCKET_MAX, TOKEN_BUCKET_REFILL_PER_SEC, _peek_token_budget,
)
from src.config import (
    OLLAMA_MODEL, OLLAMA_BASE_URL, PUZZLE_REWARDS, MC_SERVER_HOST,
    MC_CONSOLE_HOST, MC_CONSOLE_PASSWORD, EVENT_WEEKLY_BUDGET,
    VRISING_SERVER_HOST, VINTAGESTORY_SERVER_HOST,
)
from src.puzzle import (
    PUZZLE_RIDDLE_PROMPT, build_coding_prompt,
    extract_puzzle_fields, normalize_code,
)
from src import state


def _pop_puzzle_if_mine(cid: int, entry: dict) -> None:
    """Release the channel's active-puzzle slot only if it still holds `entry`.

    After `!stop` + a fresh `!puzzle`, the slot belongs to the newer puzzle —
    an unconditional pop from a stale generation would cancel it."""
    if state.active_puzzles.get(cid) is entry:
        del state.active_puzzles[cid]


def _msg_text(msg: discord.Message) -> str:
    """Best-effort plain text from a Message, including embed title/description/fields."""
    parts: list[str] = []
    if msg.content:
        parts.append(msg.content)
    for e in msg.embeds:
        if e.title:
            parts.append(str(e.title))
        if e.description:
            parts.append(str(e.description))
        for f in e.fields:
            name = str(f.name) if f.name else ""
            value = str(f.value) if f.value else ""
            if name and value:
                parts.append(f"{name}: {value}")
            elif value:
                parts.append(value)
        if e.footer and e.footer.text:
            parts.append(str(e.footer.text))
    return " | ".join(p for p in parts if p)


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


PUZZLE_RIDDLE_REWARD = 20


async def build_ai_overview_embed(ctx: commands.Context) -> discord.Embed:
    """The `!ai` overview embed — connection status, token budget and the
    cost of every AI command. `!ask` shows it verbatim when the AI is
    switched off, so the two can't drift."""
    ai_connected = await check_ollama_connected()
    ask_model = get_guild_ask_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL
    roleplay_model = get_guild_roleplay_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL
    coding_model = get_guild_coding_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL

    ai_enabled = state.bot_settings.get("ai_enabled", True)
    ai_status = "Online" if ai_connected else "Offline"
    ai_status_emoji = "🟢" if (ai_connected and ai_enabled) else "🔴"
    passive_status = "Enabled" if ai_enabled else "**Disabled**"
    embed_color = C_BLUE if ai_enabled else C_RED

    embed = discord.Embed(title="🤖 AI Commands", color=embed_color)

    embed.add_field(
        name=f"{ai_status_emoji} Connection",
        value=f"Status: **{ai_status}** · Passive responses: {passive_status}",
        inline=False
    )

    tokens_left = _peek_token_budget(ctx.author.id)
    if tokens_left >= TOKEN_BUCKET_MAX:
        budget_value = (
            f"✅ **{int(tokens_left):,} / {TOKEN_BUCKET_MAX:,}** tokens — "
            f"refills 512 per minute"
        )
    else:
        seconds_to_full = (TOKEN_BUCKET_MAX - tokens_left) / TOKEN_BUCKET_REFILL_PER_SEC
        budget_value = (
            f"⏳ **{int(tokens_left):,} / {TOKEN_BUCKET_MAX:,}** tokens "
            f"(full in {seconds_to_full:.0f}s) — refills 512 per minute"
        )
    embed.add_field(
        name="🪙 Your Token Budget",
        value=budget_value,
        inline=False
    )

    # Costs come from FEATURE_COSTS, never hardcoded, so this menu can't
    # drift from the real prices. Where the economy is off nothing is charged
    # (enforce_cost), so no price is quoted.
    from src.ai import FEATURE_COSTS
    economy_on = feature_enabled(ctx.guild.id if ctx.guild else 0, "economy")

    def _cost(key: str) -> str:
        return f"Cost: **{FEATURE_COSTS[key]:,} 🪙**" if economy_on else "Cost: free (economy off here)"

    embed.add_field(
        name="💬 !ask",
        value=(
            f"Ask the AI a question\n"
            f"{_cost('ask')}\n"
            f"Model: `{ask_model}`\n"
            f"Usage: `!ask <question>`"
        ),
        inline=False
    )

    story_aliases = get_guild_cfg(ctx.guild.id).get("story_aliases", {}) if ctx.guild else {}
    aliases_line = (
        "Aliases: " + ", ".join(f"`!{k}`" for k in story_aliases)
        if story_aliases
        else "Server admins can register custom-prompt aliases via `!settings story-alias`"
    )
    embed.add_field(
        name="📖 !story",
        value=(
            f"Generate an original short story on any topic\n"
            f"{_cost('story')} · `!continue` for next chapter" + (f" ({FEATURE_COSTS['continue']:,} 🪙)" if economy_on else "") + " · `!tldr` to summarize\n"
            f"Model: `{ask_model}`\n"
            f"Usage: `!story <prompt>`\n"
            f"{aliases_line}"
        ),
        inline=False
    )

    embed.add_field(
        name="🎭 !roleplay",
        value=(
            f"Start an AI roleplay session\n"
            f"{_cost('roleplay')} · `!tldr` to summarize the last response\n"
            f"Model: `{roleplay_model}`\n"
            f"Usage: `!roleplay <character> [@user1 @user2 ...]`"
        ),
        inline=False
    )

    embed.add_field(
        name="🗺️ !rpg",
        value=(
            f"Start an interactive text adventure game\n"
            f"{_cost('rpg')}\n"
            f"Model: `{roleplay_model}`\n"
            f"Usage: `!rpg [@user1 @user2 ...]`\n"
        ),
        inline=False
    )

    embed.add_field(
        name="🧩 !puzzle coding / riddle",
        value=(
            f"AI-generated puzzles\n"
            f"`!puzzle coding [easy|medium|hard|extreme] [@user …]` — figure out the code output · **10–50 🪙**\n"
            f"`!puzzle riddle [@user …]` — curated one-word riddle · **{PUZZLE_RIDDLE_REWARD:,} 🪙**\n"
            f"`!puzzle riddleai [@user …]` — AI-generated riddle · **{PUZZLE_RIDDLE_REWARD:,} 🪙**\n"
            f"Model: `{coding_model}`\n"
            f"Only the creator can answer by default; mention users to invite them."
        ),
        inline=False
    )

    embed.add_field(
        name="⏹️ !closeall",
        value=(
            "Close every AI thread you own (ask/story/roleplay/rpg) in this server\n"
            "Runs from any AI channel"
        ),
        inline=False
    )

    if is_admin(ctx):
        embed.add_field(
            name="⚙️ !ai on / !ai off (bot admin)",
            value="Toggle passive AI responses globally.",
            inline=False,
        )
    return embed


class UtilityCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Epoch of the last !puzzle per uid, for the 6h cooldown — which
        # cmd_puzzle applies to bot authors only.
        self._last_puzzle_by_uid: dict[int, float] = {}
        # Per-admin cache for `!issue delete <N>`: {uid: [issue_id, ...]}, in
        # the order of the user's latest `!issues` (N is 1-indexed). In-memory
        # only — a delete after a restart just asks them to re-list.
        self._issues_listing_by_user: dict[int, list[int]] = {}

    @commands.command(name="gambler-role", aliases=["gamblerole", "gamblers"],
                      help="Opt in or out of the Gamblers role, pinged when a progressive jackpot is won", usage="[on|off]")
    async def cmd_gambler_role(self, ctx: commands.Context, toggle: str = None):
        if not ctx.guild:
            return
        cfg = get_guild_cfg(ctx.guild.id)
        if not cfg.get("gambler_role_enabled", False):
            await ctx.send(embed=emb("🎲 Gambler Role", "The gambler role feature is not enabled on this server.", C_GREY))
            return

        if toggle is None or toggle.lower() not in ("on", "off"):
            has_role = discord.utils.get(ctx.author.roles, name="Gamblers") is not None
            status = "✅ you have it" if has_role else "❌ you don't have it"
            await ctx.send(embed=emb("🎲 Gambler Role", f"Gamblers role: {status}\nUse `!gambler-role on` or `!gambler-role off` to opt in/out.", C_GOLD))
            return

        role = await get_or_create_gamblers_role(ctx.guild)
        if role is None:
            await ctx.send(embed=emb("❌ Error", "Could not find or create the Gamblers role.", C_RED))
            return

        adding = toggle.lower() == "on"
        already = role in ctx.author.roles
        if adding and already:
            await ctx.send(embed=emb("🎲 Gambler Role", f"**{ctx.author.display_name}** already has the Gamblers role.", C_GREY))
        elif not adding and not already:
            await ctx.send(embed=emb("🎲 Gambler Role", f"**{ctx.author.display_name}** doesn't have the Gamblers role.", C_GREY))
        else:
            reason = "User opted in via !gambler-role" if adding else "User opted out via !gambler-role"
            if await toggle_member_role(ctx.author, role, adding, reason=reason):
                msg = "✅ You've been added to the **Gamblers** role. You'll be pinged when a progressive jackpot is won!" if adding else "✅ You've been removed from the **Gamblers** role."
                await ctx.send(embed=emb("🎲 Gambler Role", msg, C_GREEN))
            else:
                await ctx.send(embed=emb("❌ Error", f"Failed to {'add' if adding else 'remove'} the role.", C_RED))

    @commands.hybrid_command(name="help", aliases=["h"], description="List the bot's commands by category",
                             help="List the bot's commands by category")
    async def cmd_help(self, ctx: commands.Context):
        await ack_slash(ctx)
        # The idle channel and its feed threads get the game's card instead.
        idle = getattr(self.bot, "get_cog", lambda _name: None)("IdleCog")
        if idle is not None and idle.in_idle_context(ctx):
            await idle.cmd_rules.callback(idle, ctx)
            return
        from src.level_unlocks import fmt_line
        gid = ctx.guild.id if ctx.guild else 0
        uid = ctx.author.id

        # Every section lists only what this server has switched on
        # (src/features.py) — a command that would only answer "Turned Off"
        # doesn't belong in the menu.
        on = {key: feature_enabled(gid, key) for key in ("economy", "gambling", "savings", "shop", "ai")}
        help_embed = discord.Embed(title="📖 Commands", color=0x3498db)
        if on["economy"]:
            eco_lines = ["`!economy` — Economy overview and command list"]
            if on["savings"]:
                eco_lines.append(fmt_line("savings", "`!savings` — 🐷 Piggy bank with " + savings_pct_text() + " daily interest", uid, gid))
            eco_lines.append("`!crime` — Steal, mug, and jailbreak commands")
            help_embed.add_field(name="💰 Economy", inline=False, value="\n".join(eco_lines))
        help_embed.add_field(name="🎮 Games" + (" / Gambling" if on["gambling"] else ""), inline=False, value=(
            "`!games` — View all games" + (" and gambling commands" if on["gambling"] else "")
        ))
        lb_lines = ["`!profile [@user]` — Player overview: coins, level, tickets, chess ranks"]
        if on["economy"]:
            lb_lines.append("`!leaderboard` — Top 10 by net worth (`!lb coins` for wallets, `!lb idle` for the idle RPG ladder)")
        if on["shop"]:
            lb_lines.append("`!roles` — View role thresholds and your progress")
        lb_lines.append("`!levels` — Top 10 users by XP level")
        if on["economy"]:
            lb_lines.append("`!records` — All-time records for economy and games")
        help_embed.add_field(name="🏆 Leaderboards", inline=False, value="\n".join(lb_lines))
        if on["ai"]:
            help_embed.add_field(name="🤖 AI", inline=False, value=(
                "`!ai` — View AI connection status and command info"
            ))
        if on["shop"]:
            help_embed.add_field(name="🛒 Shop", inline=False, value=(
                "`!shop` — The shop panel: pick a section, pick an item (`/shop` opens it just for you)"
            ))

        if ctx.guild:
            cfg = get_guild_cfg(ctx.guild.id)
            nsfw_enabled = cfg.get("nsfw_enabled", False)
        else:
            nsfw_enabled = False

        if nsfw_enabled:
            help_embed.add_field(name="🔞 NSFW", inline=False, value=(
                fmt_line("nsfw", "`!nsfw [tags]` — Random NSFW image", uid, gid)
                + "\n`!ew` — Delete the last NSFW image you posted in this channel"
            ))

        fun_lines = [
            "`!dog` — Random dog picture",
            "`!cat` — Random cat picture",
        ]
        if on["shop"]:
            fun_lines.append("`!effects [@user]` — View active shop effects (mock, tax, curse, …)")
        fun_lines.append("`!quote` — Save a quoted message (reply) or display a random saved quote")
        if on["ai"]:
            fun_lines.append("`!searchquote [#channel] [@user]` — Find spicy/volatile messages to quote")
        if MC_SERVER_HOST:
            fun_lines.append("`!minecraft` — Minecraft server status (players, ping)")
        if MC_SERVER_HOST or VRISING_SERVER_HOST or VINTAGESTORY_SERVER_HOST:
            fun_lines.append("`!servers` — Which game servers are up, with players and version")
        # The block shop is off until a server admin switches it on, and
        # needs the console configured (see AGENTS.md: Minecraft block shop).
        if MC_CONSOLE_HOST and MC_CONSOLE_PASSWORD and ctx.guild and get_guild_cfg(ctx.guild.id).get("mc_shop"):
            fun_lines.append("`!mc shop` — Sell ores and buy building blocks on the Minecraft server for 🟫 blocks")
        fun_lines.append("`!tips` — Show a random tip about hidden commands")
        help_embed.add_field(name="🎉 Fun", inline=False, value="\n".join(fun_lines))
        utility_lines = [
            "`!stats` — Show bot statistics",
            "`!stop` — Stop roleplay / forfeit active game",
            "`!subscribe [voice-channel]` — DM you when a voice channel fills up (`!unsubscribe all` to stop)",
            "`!count [counter] [@user]` — This server's custom counters",
        ]
        # The idle RPG is off until `!settings channel idle` names a channel.
        if ctx.guild and get_guild_cfg(ctx.guild.id).get("idle_channel"):
            utility_lines.append("`!idle` — Idle RPG: level up by doing nothing (`!idle rules`)")
        utility_lines.append("`!bugreport <message>` — Send a bug report to the maintainer")
        utility_val = "\n".join(utility_lines)
        help_embed.add_field(name="🔧 Utility", inline=False, value=utility_val)
        await send_ephemeral(ctx, embed=help_embed)


    @commands.command(name="stats", aliases=["stat"], help="Show bot statistics: uptime, memory, ping, servers and AI status")
    async def cmd_stats(self, ctx: commands.Context):
        elapsed = time.monotonic() - state.bot_start_time
        msg_rate = state.stats_messages_seen / (elapsed / 60) if elapsed > 0 else 0
        text_channels = sum(len(g.text_channels) for g in self.bot.guilds)
        voice_channels = sum(len(g.voice_channels) for g in self.bot.guilds)
        ai_connected = await check_ollama_connected()
        vram_text = state.bot_settings.get("vram_text", "16GB")

        embed = discord.Embed(title="📊 Bot Stats", color=C_BLUE)
        indent = "⠀ "  # Invisible character + space for indentation that Discord preserves
        embed.add_field(name="🤖 Bot", value=f"{indent}{self.bot.user}\n{self.bot.user.id}", inline=True)
        embed.add_field(name="⚙️ Shard", value=f"{indent}#0 / 1", inline=True)
        embed.add_field(name="💬 Commands Ran", value=f"{indent}{state.stats_commands_ran} Commands", inline=True)
        embed.add_field(name="📨 Messages", value=f"{indent}{state.stats_messages_seen} ({msg_rate:.2f}/min)", inline=True)
        embed.add_field(name="🧠 Memory", value=f"{indent}{get_memory_mb():.2f} MB", inline=True)
        embed.add_field(name="⏱️ Uptime", value=f"{indent}{format_uptime()}", inline=True)
        # Gateway heartbeat latency to Discord's servers; nan until the first
        # heartbeat ack after (re)connect.
        latency_s = self.bot.latency
        ping_text = f"{latency_s * 1000:.0f} ms" if math.isfinite(latency_s) else "measuring…"
        embed.add_field(name="📡 Discord Ping", value=f"{indent}{ping_text}", inline=True)
        embed.add_field(name="🌐 Presence", value=(
            f"{indent}{len(self.bot.guilds)} Servers\n"
            f"{indent}{text_channels} Text Channels\n"
            f"{indent}{voice_channels} Voice Channels"
        ), inline=True)
        ai_enabled = state.bot_settings.get("ai_enabled", True)
        ai_status = "Online" if ai_connected else "Offline"
        ai_status_emoji = "🟢" if (ai_connected and ai_enabled) else "🔴"
        passive_status = "Enabled" if ai_enabled else "**Disabled**"
        ask_model = get_guild_ask_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL
        roleplay_model = get_guild_roleplay_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL
        coding_model = get_guild_coding_model(ctx.guild.id) if ctx.guild else OLLAMA_MODEL
        embed.add_field(name=f"{ai_status_emoji} AI Status", value=(
            f"{indent}Status: {ai_status} · Passive: {passive_status}\n"
            f"{indent}Ask model: `{ask_model}`\n"
            f"{indent}Roleplay model: `{roleplay_model}`\n"
            f"{indent}Coding model: `{coding_model}`\n"
            f"{indent}vRAM: {vram_text}"
        ), inline=True)
        await send_ephemeral(ctx, embed=embed)


    @commands.group(name="ai", invoke_without_command=True, help="View AI connection status and command info")
    async def cmd_ai(self, ctx: commands.Context):
        await send_ephemeral(ctx, embed=await build_ai_overview_embed(ctx))

    @cmd_ai.command(name="on", aliases=["online"], help="Turn the bot's passive AI responses on (bot admins)")
    @requires_perm
    async def ai_on(self, ctx: commands.Context):
        state.bot_settings["ai_enabled"] = True
        await save_bot_settings()
        await ctx.send(embed=emb("🤖 AI Enabled", "Passive AI responses are now **online**.", C_GREEN))

    @cmd_ai.command(name="off", aliases=["offline"], help="Turn the bot's passive AI responses off (bot admins)")
    @requires_perm
    async def ai_off(self, ctx: commands.Context):
        state.bot_settings["ai_enabled"] = False
        await save_bot_settings()
        await ctx.send(embed=emb("🤖 AI Disabled", "Passive AI responses are now **offline**.", C_RED))


    @commands.command(name="game", aliases=["games"], help="View all games and gambling commands")
    async def cmd_game(self, ctx: commands.Context):
        gid = ctx.guild.id if ctx.guild else 0
        gambling = feature_enabled(gid, "gambling")
        economy = feature_enabled(gid, "economy")
        ai = feature_enabled(gid, "ai")
        embed = discord.Embed(title="🎮 Games & Gambling" if gambling else "🎮 Games", color=C_BLUE)

        if gambling:
            embed.add_field(
                name="💰 Gambling",
                value=(
                    "`!flip <amount>` — 50/50 coinflip; `!flip 1:20 <amount>` is a 5% chance at 20x\n"
                    "`!race @Bot [amount]` — Race the bot: a coin flip with a track (a win doubles the bet)\n"
                    "`!slots <amount>` — 3-reel slot machine with progressive jackpot\n"
                    "`!scratches` — Play all of your daily scratchoffs, then bet what you won\n"
                    "`!visitor` — Answer the visitor the dailies button sometimes brings: a gamble or a safe choice\n"
                    "`!blackjack <amount>` — Interactive blackjack (Hit / Stand / Double Down buttons, or type `hit` / `stand` / `double`)\n"
                    "`!session` — Open a gambling thread: only the commands above, `!race` and `!stop` work inside"
                ),
                inline=False
            )

        # Wagers are coins, so the `[amount]` only reads where there are coins.
        bet = " [amount]" if economy else ""
        bet_note = " (optional bet)" if economy else ""
        embed.add_field(
            name="🎯 Competitive",
            value=(
                "`!hangman [@user1 @user2]` — Start hangman\n"
                f"`!race @user1 [@user2 ...]{bet}` — Race against others{bet_note}\n"
                f"`!ttt @user{bet}` — Tic-Tac-Toe (use `!m <1-9>`)\n"
                f"`!c4 @user{bet}` — Connect 4 (use `!m <1-7>`)\n"
                "`!chess` — Chess (PvP, vs Stockfish, view past games). Run `!chess` for the full menu.\n"
            ),
            inline=False
        )

        riddle_reward = f" · Reward: **{PUZZLE_RIDDLE_REWARD:,} 🪙**" if economy else ""
        puzzle_lines = []
        if ai:
            puzzle_lines.append("`!puzzle coding [easy|medium|hard|extreme] [@user …]` — AI-generated coding puzzle"
                                + ("\nReward: **10–50 🪙** depending on difficulty." if economy else ""))
        puzzle_lines.append(f"`!puzzle riddle [@user …]` — curated one-word riddle{riddle_reward}")
        if ai:
            puzzle_lines.append(f"`!puzzle riddleai [@user …]` — AI-generated riddle{riddle_reward}")
        puzzle_lines.append("Only the creator can answer by default; mention users to invite them.")
        embed.add_field(name="🧩 Puzzles", value="\n".join(puzzle_lines), inline=False)

        utility_val = "`!stop` — Forfeit/stop active game"
        if gambling and ctx.guild and get_guild_cfg(ctx.guild.id).get("gambler_role_enabled", False):
            utility_val += "\n`!gambler-role on|off` — Opt in/out of the Gamblers role"
        embed.add_field(
            name="🏁 Utility",
            value=utility_val,
            inline=False
        )

        await send_ephemeral(ctx, embed=embed)



    async def _puzzle_menu(self, ctx: commands.Context, invited: set[int]) -> None:
        """Bare `!puzzle`: a button per kind; its modal picks the difficulty
        (coding) and who else may answer, then runs the typed form. Mentions
        typed with the bare command arrive preselected."""
        gid = ctx.guild.id if ctx.guild else None
        ai = gid is None or feature_enabled(gid, "ai")
        economy = gid is None or feature_enabled(gid, "economy")
        rewards = " · ".join(f"{d} {c:,} 🪙" for d, c in PUZZLE_REWARDS.items())
        riddle_reward = f" **{PUZZLE_RIDDLE_REWARD:,} 🪙**" if economy else ""
        lines = []
        if ai:
            lines.append("💻 **Coding**: an AI writes a code snippet; work out what it prints."
                         + (f" Rewards by difficulty: {rewards}." if economy else ""))
        lines.append(f"🧠 **Riddle**: a classic one-word riddle.{riddle_reward}")
        if ai:
            lines.append(f"🤖 **AI riddle**: an AI-made one-word riddle.{riddle_reward}")
        lines.append("\nOnly you can answer unless you invite others.")

        invite = Field("invite", "Invite others (optional)", kind="users", required=False, max_values=10,
                       defaults=tuple(invited))

        def _call(kind: str, values: dict, extra: tuple = ()) -> Call:
            args = (kind, *extra, *(f"<@{uid}>" for uid in values.get("invite") or []))
            return Call(args=args, content="!puzzle " + " ".join(args))

        difficulty = Field("difficulty", "Difficulty", kind="choices", defaults=("medium",),
                           options=tuple(((f"{d.title()}: {c:,} coins" if economy else d.title()), d)
                                         for d, c in PUZZLE_REWARDS.items()))
        actions = []
        if ai:
            actions.append(Action(label="Coding", emoji="💻", command="puzzle", style=discord.ButtonStyle.primary,
                                  title="Coding puzzle", fields=(difficulty, invite),
                                  build=lambda v, g: _call("coding", v, (v["difficulty"][0],))))
        actions.append(Action(label="Riddle", emoji="🧠", command="puzzle", style=discord.ButtonStyle.primary,
                              title="Riddle", fields=(invite,), build=lambda v, g: _call("riddle", v)))
        if ai:
            actions.append(Action(label="AI riddle", emoji="🤖", command="puzzle", style=discord.ButtonStyle.primary,
                                  title="AI riddle", fields=(invite,), build=lambda v, g: _call("riddleai", v)))
        await send_with_menu(self.bot, ctx, actions, embed=emb("🧩 Puzzles", "\n".join(lines), C_BLUE))

    @commands.command(name="puzzle", help="Start a coding puzzle or riddle for coins; bare opens a picker, mention users to invite them",
                      usage="<coding|riddle|riddleai> [easy|medium|hard|extreme] [@user...]")
    async def cmd_puzzle(self, ctx: commands.Context, *args):
        if await check_puzzle_channel(ctx):
            return

        # Parse args: subcommand, optional difficulty, optional @mentions (in any order after subcommand)
        subcommand = None
        difficulty = None
        invited_ids: set[int] = {ctx.author.id}

        pos_args = []
        for arg in args:
            # Mentions come through as <@123> or <@!123>
            if arg.startswith("<@") and arg.endswith(">"):
                uid_str = arg.strip("<@!>")
                if uid_str.isdigit():
                    invited_ids.add(int(uid_str))
            else:
                pos_args.append(arg)

        if pos_args:
            subcommand = pos_args[0]
        if len(pos_args) > 1:
            difficulty = pos_args[1]

        if subcommand is None:
            await self._puzzle_menu(ctx, invited_ids - {ctx.author.id})
            return

        if subcommand.lower() not in ("coding", "riddle", "riddleai"):
            await ctx.send(f"Unknown puzzle type `{subcommand}`. Try `!puzzle coding`, `!puzzle riddle`, or `!puzzle riddleai`.")
            return
        # The curated riddles need no model, so `!puzzle` itself isn't an AI
        # command (src/features.py) — only the generated kinds are.
        if subcommand.lower() != "riddle" and ctx.guild and not feature_enabled(ctx.guild.id, "ai"):
            await ctx.send(embed=emb(
                "🚫 Turned Off",
                "AI-generated puzzles need **🤖 AI**, which is off in this server. `!puzzle riddle` still works.",
                C_GREY,
            ))
            return

        uid = ctx.author.id
        _PUZZLE_COOLDOWN = 6 * 3600
        if ctx.author.bot:
            _now = time.time()
            _last = self._last_puzzle_by_uid.get(uid, 0)
            if _now - _last < _PUZZLE_COOLDOWN:
                _remaining = int(_PUZZLE_COOLDOWN - (_now - _last))
                _h, _m = divmod(_remaining // 60, 60)
                await ctx.send(embed=emb("🧩 Cooldown", f"You can start another puzzle in **{_h}h {_m}m**.", C_GOLD))
                return
        if any(p["user_id"] == uid for p in state.active_puzzles.values()):
            await ctx.send(embed=emb("⚠️ Puzzle Active", f"**{ctx.author.display_name}** already has a puzzle running! Solve it or use `!stop` to cancel.", C_GOLD))
            return

        cid = ctx.channel.id
        if cid in state.active_puzzles:
            await ctx.send(embed=emb("⚠️ Puzzle Active", "A puzzle is already running in this channel! Solve it first.", C_GOLD))
            return

        if ctx.author.bot:
            self._last_puzzle_by_uid[uid] = time.time()

        # ── Riddle branch (static list) ────────────────────────────────────────────
        if subcommand.lower() == "riddle":
            if not state.RIDDLES_LIST:
                await ctx.send(embed=emb("❌ No Riddles", "Riddle list failed to load. Ask an admin to check `assets/riddles.csv` exists.", C_RED))
                return

            reward = PUZZLE_RIDDLE_REWARD
            entry = random.choice(state.RIDDLES_LIST)
            riddle_text = entry["riddle"]
            answer = entry["answer"]

            state.active_puzzles[cid] = {"answer": answer, "reward": reward, "user_id": uid, "invited_ids": invited_ids}

            guests = invited_ids - {uid}
            if guests:
                invite_line = "\nInvited: " + " ".join(f"<@{i}>" for i in guests)
                footer = f"Only {ctx.author.display_name} and invited users can answer · Use !stop to cancel"
            else:
                invite_line = ""
                footer = f"Only {ctx.author.display_name} can answer · Use !stop to cancel"
            embed = discord.Embed(
                title="🧩 Riddle",
                description=f"{riddle_text}\n\nType the **one-word answer** to win **{reward:,} 🪙**!{invite_line}",
                color=C_GOLD,
            )
            embed.set_footer(text=footer)
            await ctx.send(embed=embed)
            return

        # ── Riddle AI branch ───────────────────────────────────────────────────────
        if subcommand.lower() == "riddleai":
            reward = PUZZLE_RIDDLE_REWARD
            messages = [
                {"role": "system", "content": PUZZLE_RIDDLE_PROMPT},
                {"role": "user", "content": "Generate a riddle. Output the JSON object only."},
            ]
            guild_id = ctx.guild.id if ctx.guild else None
            coding_model = get_guild_coding_model(guild_id) if guild_id else OLLAMA_MODEL
            # Claim the channel slot synchronously BEFORE the first await —
            # two spam-fired !puzzle both pass the gates otherwise, and the
            # loser's generation clobbers the winner's answer. Also lets
            # !stop cancel during generation.
            gen_entry = {"generating": True, "user_id": uid, "reward": reward, "invited_ids": invited_ids}
            state.active_puzzles[cid] = gen_entry
            thinking_msg = await ctx.send(embed=emb("🧩 Generating riddle...", f"Reward: **{reward:,} 🪙**", C_BLUE))

            if not state.bot_settings.get("ai_enabled", True):
                _pop_puzzle_if_mine(cid, gen_entry)
                await thinking_msg.edit(embed=emb("🤖 AI Offline", "Passive AI responses are currently disabled.", C_RED))
                return

            try:
                async with aiohttp.ClientSession() as session:
                    if ollama_semaphore.locked():
                        await thinking_msg.edit(embed=emb("⏳ Queued", "Another AI request is running. Your riddle will generate next...", C_BLUE))
                    async with ollama_semaphore:
                        if state.active_puzzles.get(cid) is not gen_entry:
                            await thinking_msg.edit(embed=emb("🚫 Cancelled", "Puzzle generation was cancelled.", C_RED))
                            return
                        await thinking_msg.edit(embed=emb("🧩 Generating riddle...", f"Reward: **{reward:,} 🪙**", C_BLUE))
                        typing_task = asyncio.create_task(keep_typing(ctx.channel))
                        try:
                            payload = {
                                "model": coding_model,
                                "messages": messages,
                                "stream": False,
                                "options": {"num_predict": OLLAMA_NUM_PREDICT},
                            }
                            async with session.post(
                                f"{OLLAMA_BASE_URL}/api/chat",
                                json=payload,
                                timeout=OLLAMA_REQUEST_TIMEOUT,
                            ) as resp:
                                resp.raise_for_status()
                                data = await resp.json()
                                raw = data.get("message", {}).get("content", "")
                        finally:
                            typing_task.cancel()
            except aiohttp.ClientError as e:
                _pop_puzzle_if_mine(cid, gen_entry)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"Ollama offline: {e}")
                await thinking_msg.edit(embed=emb("❌ AI Offline", "Could not connect to the AI.", C_RED))
                return
            except asyncio.TimeoutError:
                _pop_puzzle_if_mine(cid, gen_entry)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], "Ollama riddle generation timed out (>120s)")
                await thinking_msg.edit(embed=emb("⏱️ Timed Out", "The AI took too long to generate a riddle. Try again.", C_RED))
                return

            if state.active_puzzles.get(cid) is not gen_entry:
                await thinking_msg.edit(embed=emb("🚫 Cancelled", "Puzzle generation was cancelled.", C_RED))
                return

            json_match = re.search(r'\{.*\}', raw, re.DOTALL)
            if not json_match:
                _pop_puzzle_if_mine(cid, gen_entry)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI malformed response (no JSON): {raw[:200]}")
                await thinking_msg.edit(embed=emb("❌ Parse Error", "The AI returned an unexpected format. Try again.", C_RED))
                return
            try:
                puzzle_data = json.loads(json_match.group())
                riddle_text = str(puzzle_data["riddle"])
                answer = str(puzzle_data["answer"]).lower().strip()
            except (json.JSONDecodeError, KeyError) as e:
                _pop_puzzle_if_mine(cid, gen_entry)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI malformed response ({type(e).__name__}): {raw[:200]}")
                await thinking_msg.edit(embed=emb("❌ Parse Error", "The AI returned an unexpected format. Try again.", C_RED))
                return

            if " " in answer or not answer.isalpha():
                _pop_puzzle_if_mine(cid, gen_entry)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI generated non-single-word answer: {answer[:200]}")
                await thinking_msg.edit(embed=emb("❌ Bad Riddle", "The AI generated a multi-word answer. Try again.", C_RED))
                return

            state.active_puzzles[cid] = {
                "answer": answer,
                "reward": reward,
                "user_id": uid,
                "invited_ids": invited_ids,
            }

            guests = invited_ids - {uid}
            if guests:
                invite_line = "\nInvited: " + " ".join(f"<@{i}>" for i in guests)
                footer = f"Only {ctx.author.display_name} and invited users can answer · Use !stop to cancel"
            else:
                invite_line = ""
                footer = f"Only {ctx.author.display_name} can answer · Use !stop to cancel"
            embed = discord.Embed(
                title="🧩 Riddle",
                description=f"{riddle_text}\n\nType the **one-word answer** to win **{reward:,} 🪙**!{invite_line}",
                color=C_GOLD,
            )
            embed.set_footer(text=footer)
            try:
                await ctx.send(embed=embed)
                await thinking_msg.delete()
            except discord.HTTPException as e:
                state.active_puzzles.pop(cid, None)
                _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"Discord error sending riddle: {e}")
                await thinking_msg.edit(embed=emb("❌ Discord Error", "Failed to send the riddle. Please try again.", C_RED))
            return

        # ── Coding branch ──────────────────────────────────────────────────────────
        difficulty = (difficulty or "medium").lower()
        if difficulty not in PUZZLE_REWARDS:
            await ctx.send(f"Unknown difficulty `{difficulty}`. Choose: {', '.join(PUZZLE_REWARDS)}")
            return

        reward = PUZZLE_REWARDS[difficulty]
        system_prompt = build_coding_prompt(difficulty)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": (
                f"Generate a {difficulty} coding output puzzle. "
                "Follow STEP 1, STEP 2, and STEP 3 from the instructions. "
                "Mentally trace execution before writing the answer field. "
                "Output the JSON object only."
            )},
        ]

        guild_id = ctx.guild.id if ctx.guild else None
        coding_model = get_guild_coding_model(guild_id) if guild_id else OLLAMA_MODEL
        # Claim the channel slot synchronously BEFORE the first await (see the
        # riddleai branch) — also lets !stop cancel during generation.
        gen_entry = {"generating": True, "user_id": uid, "reward": reward, "invited_ids": invited_ids}
        state.active_puzzles[cid] = gen_entry
        thinking_msg = await ctx.send(embed=emb("🧩 Generating puzzle...", f"Difficulty: **{difficulty}** · Reward: **{reward:,} 🪙**", C_BLUE))

        if not state.bot_settings.get("ai_enabled", True):
            _pop_puzzle_if_mine(cid, gen_entry)
            await thinking_msg.edit(embed=emb("🤖 AI Offline", "Passive AI responses are currently disabled.", C_RED))
            return

        try:
            async with aiohttp.ClientSession() as session:
                if ollama_semaphore.locked():
                    await thinking_msg.edit(embed=emb("⏳ Queued", "Another AI request is running. Your puzzle will generate next...", C_BLUE))
                async with ollama_semaphore:
                    if state.active_puzzles.get(cid) is not gen_entry:
                        # Cancelled while waiting in queue
                        await thinking_msg.edit(embed=emb("🚫 Cancelled", "Puzzle generation was cancelled.", C_RED))
                        return
                    await thinking_msg.edit(embed=emb("🧩 Generating puzzle...", f"Difficulty: **{difficulty}** · Reward: **{reward:,} 🪙**", C_BLUE))
                    typing_task = asyncio.create_task(keep_typing(ctx.channel))
                    try:
                        payload = {
                            "model": coding_model,
                            "messages": messages,
                            "stream": False,
                            "options": {"num_predict": OLLAMA_NUM_PREDICT},
                        }
                        async with session.post(
                            f"{OLLAMA_BASE_URL}/api/chat",
                            json=payload,
                            timeout=OLLAMA_REQUEST_TIMEOUT,
                        ) as resp:
                            resp.raise_for_status()
                            data = await resp.json()
                            raw = data.get("message", {}).get("content", "")
                    finally:
                        typing_task.cancel()
        except aiohttp.ClientError as e:
            _pop_puzzle_if_mine(cid, gen_entry)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"Ollama offline: {e}")
            await thinking_msg.edit(embed=emb("❌ AI Offline", "Could not connect to the AI.", C_RED))
            return
        except asyncio.TimeoutError:
            _pop_puzzle_if_mine(cid, gen_entry)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], "Ollama puzzle generation timed out (>120s)")
            await thinking_msg.edit(embed=emb("⏱️ Timed Out", "The AI took too long to generate a puzzle. Try again.", C_RED))
            return

        if state.active_puzzles.get(cid) is not gen_entry:
            # Cancelled after generation completed but before we parsed
            await thinking_msg.edit(embed=emb("🚫 Cancelled", "Puzzle generation was cancelled.", C_RED))
            return

        puzzle_data = extract_puzzle_fields(raw)
        if puzzle_data is None:
            _pop_puzzle_if_mine(cid, gen_entry)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI malformed response (no JSON): {raw[:200]}")
            await thinking_msg.edit(embed=emb("❌ Parse Error", "The AI returned an unexpected format. Try again.", C_RED))
            return
        try:
            code_snippet = normalize_code(puzzle_data["code"])
            answer = str(puzzle_data["answer"])
            language = puzzle_data.get("language", "Unknown")
        except KeyError as e:
            _pop_puzzle_if_mine(cid, gen_entry)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI malformed response ({type(e).__name__}): {raw[:200]}")
            await thinking_msg.edit(embed=emb("❌ Parse Error", "The AI returned an unexpected format. Try again.", C_RED))
            return

        if "\n" in answer:
            _pop_puzzle_if_mine(cid, gen_entry)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"AI generated multi-line answer: {answer[:200]}")
            await thinking_msg.edit(embed=emb("❌ Bad Puzzle", "The AI generated a multi-line answer. Try again.", C_RED))
            return

        state.active_puzzles[cid] = {
            "answer": answer,
            "code_snippet": code_snippet,
            "reward": reward,
            "user_id": uid,
            "invited_ids": invited_ids,
        }

        guests = invited_ids - {uid}
        if guests:
            invite_line = "\nInvited: " + " ".join(f"<@{i}>" for i in guests)
            footer = f"Only {ctx.author.display_name} and invited users can answer · Use !stop to cancel"
        else:
            invite_line = ""
            footer = f"Only {ctx.author.display_name} can answer · Use !stop to cancel"
        embed = discord.Embed(
            title=f"🧩 Coding Puzzle — {difficulty.capitalize()} · {language}",
            description=f"What will the output of this code be?\n```{language.lower()}\n{code_snippet}\n```\nType the **exact output** to win **{reward:,} 🪙**!{invite_line}",
            color=C_GOLD,
        )
        embed.set_footer(text=footer)
        try:
            await ctx.send(embed=embed)
            await thinking_msg.delete()
        except discord.HTTPException as e:
            state.active_puzzles.pop(cid, None)
            _log_audit(f"{ctx.author.display_name} ({ctx.author.id})", ctx.message.content[:100], f"Discord error sending puzzle: {e}")
            await thinking_msg.edit(embed=emb("❌ Discord Error", "Failed to send the puzzle. Please try again.", C_RED))


    @commands.command(name="streaks")
    async def cmd_streaks(self, ctx: commands.Context):
        """Server-admin: list all active streaks held by members of this server."""
        if not ctx.guild:
            await ctx.send(embed=emb("❌ Error", "This command only works in a server.", C_RED))
            return
        today = _ct_today()

        def _active_rows(store: dict) -> list[tuple[discord.Member, int]]:
            rows = []
            for uid_key, entry in store.items():
                member = ctx.guild.get_member(int(uid_key))
                if member is None:
                    continue
                if isinstance(entry, str):   # legacy gambler_streak format
                    entry = {"date": entry, "count": 1}
                count = effective_streak(entry, today)
                if count > 0:
                    rows.append((member, count))
            rows.sort(key=lambda r: (-r[1], r[0].display_name.lower()))
            return rows

        def _fmt(rows: list[tuple[discord.Member, int]], limit: int = 15) -> str:
            if not rows:
                return "*None*"
            lines = [
                f"{i}. **{member.display_name}** — {count} day{'s' if count != 1 else ''}"
                for i, (member, count) in enumerate(rows[:limit], 1)
            ]
            if len(rows) > limit:
                lines.append(f"…and {len(rows) - limit} more")
            return "\n".join(lines)

        embed = discord.Embed(title=f"🔥 Streaks — {ctx.guild.name}", color=C_GOLD)
        embed.add_field(
            name="🔥 Streaks (any command or dailies click, daily)",
            value=_fmt(_active_rows(state.command_streak)), inline=False,
        )
        embed.add_field(
            name="🎰 Gambler streaks (all 3 scratchoffs, daily)",
            value=_fmt(_active_rows(state.gambler_streak)), inline=False,
        )
        embed.set_footer(text="Days roll over at 5am CT. Only unbroken streaks (today or yesterday) are shown.")
        await ctx.send(embed=embed)

    @commands.command(name="adminhelp", aliases=["helpadmin"], help="List the admin commands: settings, moderation, effects, economy, AI and bot control")
    @requires_perm
    async def cmd_adminhelp(self, ctx: commands.Context):
        gid = ctx.guild.id if ctx.guild else 0
        admin_embed = discord.Embed(title="⚙️ Admin Commands", color=C_GOLD)
        admin_embed.add_field(name="🔧 Server Settings", inline=False, value=(
            "`!settings` — Every server setting in one panel: pick a category, pick a setting, done. `/settings` opens it just for you\n"
            "`!admin` — Moderation, effects, permissions, grants and counters as pickers and forms. `/admin` opens it just for you\n"
            "`!settings features` — Turn the economy, gambling, savings, assets, shop, artifacts or AI on/off\n"
            "`!settings channel` — Every channel setting\n"
            "`!settings setup` — Re-run the first-run questions"
        ))
        admin_embed.add_field(name="🔍 Moderation", inline=False, value=(
            "`!audit` — Last 5 failed command attempts\n"
            "`!clear <n>` — Delete last n messages (any author)\n"
            "`!saved` — Show saved data (admin-only)\n"
            "`!streaks` — All active daily-use streaks in this server"
        ))
        admin_embed.add_field(name="✨ Effects", inline=False, value=(
            "`!effects list` — List every available effect type\n"
            "`!effects @user add <effect> [duration]` — Grant a duration-based effect "
            "(tax, insurance, social_insurance); no duration = permanent\n"
            "`!effects @user remove <effect>` — Clear an effect from a user"
        ))
        if feature_enabled(gid, "economy"):
            # `!event` is the one economy line a server admin gets.
            eco_lines = []
            if is_admin(ctx):
                eco_lines.append("`!admingive @user <amount>` — Add or remove coins from a user")
                eco_lines.append("`!event <amount> [hours]` — Start a reaction event")
            else:
                eco_lines.append(f"`!event <amount> [hours]` — Start a reaction event ({EVENT_WEEKLY_BUDGET:,} 🪙 a week for server admins)")
            if is_admin(ctx) and feature_enabled(gid, "shop") and feature_enabled(gid, "ai"):
                eco_lines.append("`!adminragebait @user [n]` — Force ragebait on user (default 5 messages)")
            admin_embed.add_field(name="🪙 Economy", inline=False, value="\n".join(eco_lines))
        if is_admin(ctx):
            if feature_enabled(gid, "ai"):
                admin_embed.add_field(name="🤖 AI", inline=False, value=(
                    "`!model [name]` — Change the AI model (bare: a dropdown of installed models)\n"
                    "`!roleplaymodel [name]` — Change the roleplay model\n"
                    "`!codingmodel [name]` — Change the coding puzzle model"
                ))
            admin_embed.add_field(name="⚙️ Config", inline=False, value=(
                "`!setprompt [prompt]` — Set a custom system prompt for this channel (bare: a form)\n"
                "`!clearprompt` — Reset this channel's prompt to default\n"
                "`!godmode [user]` — Toggle free costs on/off (for yourself or a user)\n"
                "`!setperm @user <server_admin|bot_admin|clear>` — Grant or clear a per-guild permission override for a user\n"
                "`!vramtext [text]` — View or set the vRAM display text in !stats"
            ))
            admin_embed.add_field(name="📢 Bot Control", inline=False, value=(
                "`!say <text>` — Make the bot repeat text in channel\n"
                "`!botinvitelink` — Display bot invite link\n"
                "`!invitelink` — Display server invite link\n"
                "`!restart` — Restart the bot process"
            ))
        await send_ephemeral(ctx, embed=admin_embed)


    @commands.command(name="saved", aliases=["persistent", "saves"], help="Show a snapshot of the bot's saved data: effects, jackpot, chess games, quotes, economy totals")
    @requires_perm
    async def cmd_saved(self, ctx: commands.Context):
        """Show a snapshot of the bot's persisted in-memory state."""
        embed = discord.Embed(title="💾 Saved Data", color=C_GOLD)

        embed.add_field(
            name="🛡️ Insurance",
            value=f"**{len(state.insurance)}** personal, **{len(state.social_insurance)}** social policies",
            inline=False,
        )
        embed.add_field(
            name="🎭 Mock",
            value=f"**{len(state.active_mocks)}** users being mocked",
            inline=False,
        )
        embed.add_field(
            name="🎯 Ragebait",
            value=f"**{len(state.active_ragebaits)}** users with ragebait active",
            inline=False,
        )
        embed.add_field(
            name="🍆 Tax",
            value=f"**{len(state.active_taxes)}** users with active tax",
            inline=False,
        )
        embed.add_field(
            name="🔮 Curse",
            value=f"**{len(state.active_curses)}** users with curse active",
            inline=False,
        )
        embed.add_field(
            name="👑 Godmode",
            value=f"**{len(state.godmode_users)}** users with godmode",
            inline=False,
        )
        embed.add_field(
            name="💰 Slot Jackpot",
            value=f"**{state.slot_jackpot:,} 🪙** in jackpot",
            inline=False,
        )
        embed.add_field(
            name="♟️ Chess Games",
            value=f"**{len(state.active_chess_games)}** active correspondence chess games",
            inline=False,
        )

        _all_saved = await load_saved_quotes()
        _guild_id = str(ctx.guild.id) if ctx.guild else "dm"
        saved_quotes_count = len(_all_saved.get(_guild_id, []))
        embed.add_field(
            name="📜 Quotes",
            value=f"**{saved_quotes_count}** saved quotes (this server) | **{len(state.quote_log)}** in searchquote log (max 10)",
            inline=False,
        )

        total_users = len(state.economy.get("users", {}))
        total_balance = sum(u.get("balance", 0) for u in state.economy.get("users", {}).values())
        embed.add_field(
            name="🪙 Economy",
            value=f"**{total_users}** users with **{total_balance:,} 🪙** total balance",
            inline=False,
        )

        await send_ephemeral(ctx, embed=embed)

    @commands.hybrid_command(name="bugreport", aliases=["bug"], description="Send a bug report to the bot admins",
                             help="Send a bug report to the bot admins; bare opens a form")
    @app_commands.describe(report="What went wrong (leave empty for a form)")
    @requires_perm
    async def cmd_bugreport(self, ctx: commands.Context, *, report: str = None):
        await ack_slash(ctx)
        await self._submit_issue(ctx, kind="bug", report=report)

    @commands.hybrid_command(name="featurerequest", aliases=["feature", "frequest"],
                             description="Submit a feature request to this server's feature-request channel",
                             help="Submit a feature request to this server's feature-request channel; bare opens a form")
    @app_commands.describe(description="What you'd like (leave empty for a form)")
    @requires_perm
    async def cmd_featurerequest(self, ctx: commands.Context, *, description: str = None):
        await ack_slash(ctx)
        """User-facing feature-request submission.

        Posts an embed to the per-guild `feature_request_channel` and seeds
        ✅ (accept → spawns a feature issue), ❌ (reject) and 👀 (watch).
        Distinct from `!issue feature` which is bot-admin only.
        """
        title = "📖 Feature Request"
        if description is None or not description.strip():
            values = await open_form(
                ctx, title=title, description="Usage: `!featurerequest <description of the feature>` — or fill in the form.",
                fields=[Field("description", "What would you like?", kind="paragraph", max_length=1500)], button="Request…",
            )
            if not values or not values.get("description"):
                return
            description = values["description"]
        if ctx.guild is None:
            await ctx.send(embed=emb(title, "Feature requests can only be filed in a server.", C_RED))
            return

        cfg = get_guild_cfg(ctx.guild.id)
        chan_id = cfg.get("feature_request_channel")
        if not chan_id:
            await ctx.send(embed=emb(
                title,
                "Feature requests are not configured for this server. Ask an admin to run `!settings channel feature-request #channel`.",
                C_GREY,
            ))
            return

        try:
            channel = self.bot.get_channel(int(chan_id)) or await self.bot.fetch_channel(int(chan_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
            channel = None
        if channel is None:
            await ctx.send(embed=emb(title, "Could not reach the feature-request channel.", C_RED))
            return

        guild_name = ctx.guild.name
        chan_ref = ctx.channel.mention if hasattr(ctx.channel, "mention") else str(ctx.channel)
        desc_lines = [
            f"**Time:** <t:{int(time.time())}:f>",
            f"**User:** {ctx.author.display_name} (`{ctx.author.id}`)",
            f"**Guild:** {guild_name} (`{ctx.guild.id}`)",
            f"**Channel:** {chan_ref}",
            "",
            f"**Description:**\n{description[:1500]}",
        ]

        try:
            request_msg = await channel.send(embed=emb(title, "\n".join(desc_lines), C_GOLD))
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(embed=emb(title, "Could not post the feature request — please try again later.", C_RED))
            return

        try:
            await insert_feature_request(
                guild_id=ctx.guild.id,
                channel_id=request_msg.channel.id,
                message_id=request_msg.id,
                reporter_id=ctx.author.id,
                description=description[:1500],
            )
        except Exception as e:
            logging.error(f"[featurerequest] failed to persist row: {e}", exc_info=True)

        # Seed last — the row above is what the reaction listener keys on.
        await seed_reactions(request_msg, _FEATURE_REQUEST_REACTIONS, what="feature request")

        # When the user filed from the feature-request channel itself, the
        # posted embed is its own confirmation — skip the redundant ack.
        if ctx.channel.id == request_msg.channel.id:
            return

        jumplink = (
            f"https://discord.com/channels/{ctx.guild.id}/"
            f"{request_msg.channel.id}/{request_msg.id}"
        )
        await ctx.send(embed=emb(
            title,
            f"Thanks — [your feature request]({jumplink}) has been submitted.",
            C_GREEN,
        ))

    @commands.command(name="issue", help="Log a bug, feature, task or improvement for the maintainer, or delete one from your last listing",
                      usage="<bug|feature|task|improvement> <description> | delete <N>")
    @requires_perm
    async def cmd_issue(self, ctx: commands.Context, kind: str = None, *, rest: str = None):
        """Bot-admin gateway for logging non-bug items + maintenance.

        Logging form: `!issue <bug|feature|task|improvement> <description>`.
        Delete form:  `!issue delete <N>` (or `remove`) — soft-deletes the
        Nth issue from the caller's most recent `!issues` listing.
        """
        kind_norm = (kind or "").lower().strip()
        if kind_norm in ("delete", "remove"):
            await self._delete_issue_by_number(ctx, rest)
            return
        if kind_norm not in _ISSUE_KINDS:
            allowed = "|".join(_ISSUE_KINDS)
            usage = f"Usage: `!issue <{allowed}> <description>` or `!issue delete <N>`"
            if kind_norm:
                await ctx.send(embed=emb("📒 Issue", usage, C_GREY))
                return
            values = await open_form(
                ctx, title="📒 Issue", description=usage + " — or fill in the form.",
                fields=[Field("kind", "Kind", kind="choices",
                              options=tuple((f"{m['emoji']} {m['title']}", k) for k, m in _ISSUE_KINDS.items())),
                        Field("report", "Description", kind="paragraph", max_length=1500)],
                button="Log an issue…",
            )
            if not values or not values.get("kind") or not values.get("report"):
                return
            kind_norm, rest = values["kind"][0], values["report"]
        await self._submit_issue(ctx, kind=kind_norm, report=rest)

    @commands.command(name="issues", help="List logged issues for triage, newest first, optionally filtered by status",
                      usage="[all|open|not_started|wip|completed|rejected]")
    @requires_perm
    async def cmd_issues(self, ctx: commands.Context, filt: str = None):
        """List issues for triage, newest first.

        Default filter is the non-terminal set (`open`, `not_started`, `wip`).
        Optional filter argument: `all`, or one of `open` / `not_started` /
        `wip` / `completed` / `rejected`. The displayed numbering is cached
        per caller so `!issue delete <N>` lines up with what you just saw.
        """
        filt_norm = (filt or "").lower().strip()
        if filt_norm == "":
            statuses: tuple[str, ...] | None = ("open", "not_started", "wip")
            header = "Open issues"
        elif filt_norm == "all":
            statuses = None
            header = "All issues"
        elif filt_norm in _ISSUE_VALID_STATUSES:
            statuses = (filt_norm,)
            header = f"Issues — {filt_norm}"
        else:
            allowed = "|".join(("all",) + tuple(_ISSUE_VALID_STATUSES))
            await ctx.send(embed=emb(
                "📒 Issues",
                f"Usage: `!issues [{allowed}]`",
                C_GREY,
            ))
            return

        rows = await list_issues(statuses=statuses, limit=_ISSUES_LIST_LIMIT)
        if not rows:
            await ctx.send(embed=emb("📒 Issues", f"_No {filt_norm or 'open'} issues._", C_GREY))
            self._issues_listing_by_user[ctx.author.id] = []
            return

        self._issues_listing_by_user[ctx.author.id] = [r["id"] for r in rows]

        lines: list[str] = []
        for n, row in enumerate(rows, start=1):
            lines.append(_format_issue_listing_line(n, row))
        body = "\n".join(lines)
        if len(rows) >= _ISSUES_LIST_LIMIT:
            body += f"\n\n_Showing first {_ISSUES_LIST_LIMIT}; older rows truncated._"
        body += "\n\nUse `!issue delete <N>` to remove an entry from this list."
        await ctx.send(embed=emb(f"📒 {header} ({len(rows)})", body, C_GREY))

    async def _delete_issue_by_number(self, ctx: commands.Context, arg: str | None) -> None:
        if not arg or not arg.strip().isdigit():
            await ctx.send(embed=emb(
                "📒 Issue",
                "Usage: `!issue delete <N>` — number is the position in your last `!issues` listing.",
                C_GREY,
            ))
            return
        n = int(arg.strip())
        listing = self._issues_listing_by_user.get(ctx.author.id)
        if not listing:
            await ctx.send(embed=emb(
                "📒 Issue",
                "Run `!issues` first — the number refers to the position in that listing.",
                C_GREY,
            ))
            return
        if n < 1 or n > len(listing):
            await ctx.send(embed=emb(
                "📒 Issue",
                f"There are only {len(listing)} issue(s) in your last listing.",
                C_RED,
            ))
            return
        issue_id = listing[n - 1]
        try:
            await soft_delete_issue(issue_id)
        except Exception as e:
            logging.error(f"[issue] soft-delete of id={issue_id} failed: {e}", exc_info=True)
            await ctx.send(embed=emb("📒 Issue", "Could not delete that issue — see logs.", C_RED))
            return
        # Drop from the cached listing so subsequent !issue delete N+1 still
        # lines up with what's left.
        del listing[n - 1]
        await ctx.send(embed=emb("📒 Issue", f"Deleted issue **#{n}** from the listing.", C_GREEN))

    async def _submit_issue(self, ctx: commands.Context, *, kind: str, report: str | None):
        meta = _ISSUE_KINDS[kind]
        title = f"{meta['emoji']} {meta['title']}"

        if report is None or not report.strip():
            values = await open_form(
                ctx, title=title, description=f"Usage: {meta['usage']} — or fill in the form.",
                fields=[Field("report", meta["report_label"], kind="paragraph", max_length=1500)], button="Write it…",
            )
            if not values or not values.get("report"):
                return
            report = values["report"]

        chan_id = state.bot_settings.get("internal_issue_channel")
        if not chan_id:
            await ctx.send(embed=emb(
                title,
                f"{meta['title']} submission is not configured on this bot.",
                C_GREY,
            ))
            return

        try:
            channel = self.bot.get_channel(int(chan_id)) or await self.bot.fetch_channel(int(chan_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
            channel = None
        if channel is None:
            await ctx.send(embed=emb(title, f"Could not reach the {meta['title'].lower()} channel.", C_RED))
            return

        guild_name = ctx.guild.name if ctx.guild else "DM"
        guild_id_str = str(ctx.guild.id) if ctx.guild else "—"
        chan_ref = ctx.channel.mention if hasattr(ctx.channel, "mention") else str(ctx.channel)
        source_link = _source_command_jumplink(ctx)
        desc_lines = [
            f"**Time:** <t:{int(time.time())}:f>",
            f"**User:** {ctx.author.display_name} (`{ctx.author.id}`)",
            f"**Guild:** {guild_name} (`{guild_id_str}`)",
            f"**Channel:** {chan_ref}",
            f"**Source command:** {source_link}",
            "",
            f"**{meta['report_label']}:**\n{report[:1500]}",
        ]

        if meta["include_history"]:
            history_lines = []
            try:
                async for msg in ctx.channel.history(limit=6):
                    if msg.id == ctx.message.id:
                        continue
                    if len(history_lines) >= 5:
                        break
                    history_lines.append(f"[{msg.author.display_name}]: {_msg_text(msg)[:200]}")
                history_lines.reverse()
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                pass
            if history_lines:
                log_block = "\n".join(history_lines)
                if len(log_block) > 1500:
                    log_block = log_block[-1500:]
                desc_lines.append(f"\n**Last 5 messages:**\n```\n{log_block}\n```")

        # Bake the initial status footer into the description at creation so
        # admins see "Status: Not started" without waiting for a reaction.
        seeded_footer = _issue_status_footer("not_started")
        if seeded_footer:
            desc_lines.append(f"\n{seeded_footer}")

        try:
            report_msg = await channel.send(embed=emb(
                title, "\n".join(desc_lines), _ISSUE_STATUS_TO_COLOR["not_started"],
            ))
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(embed=emb(title, f"Could not post the {meta['title'].lower()} — please try again later.", C_RED))
            return

        try:
            await insert_issue(
                guild_id=ctx.guild.id if ctx.guild else None,
                channel_id=report_msg.channel.id,
                message_id=report_msg.id,
                reporter_id=ctx.author.id,
                report=report[:1500],
                kind=kind,
                source_channel_id=ctx.channel.id if hasattr(ctx.channel, "id") else None,
                source_message_id=ctx.message.id if getattr(ctx, "message", None) else None,
            )
        except Exception as e:
            logging.error(f"[issue:{kind}] failed to persist issue row: {e}", exc_info=True)
            # Still seed the reactions — admins can mark it during the same
            # uptime via the message cache even without a DB row. (Persistence
            # only matters across restarts.)

        await seed_reactions(report_msg, _ISSUE_STATUS_EMOJIS, what=f"issue:{kind}")

        await ctx.send(embed=emb(title, meta["ack"], C_GREEN))

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """Reaction handling on issue and feature-request embeds.

        - In a guild's `feature_request_channel`, 👀 from *anyone* watches the
          request (DM on completion / rejection); ✅ from a bot admin accepts
          it (spawns a feature issue + links it, or un-rejects it) and ❌
          rejects it.
        - In `internal_issue_channel` (bot admins): ✅/🛑/⚙️/❌ flip the issue
          status (any kind); 🔇 mutes the error key for kind='error'.

        Uses raw events so reactions after a restart still resolve to the
        persisted row.
        """
        if self.bot.user and payload.user_id == self.bot.user.id:
            return

        emoji = str(payload.emoji)

        # 👀 is the one reaction open to non-admins, so it runs before the
        # admin gate. It means nothing outside a feature-request channel.
        if emoji == _FEATURE_REQUEST_WATCH_EMOJI:
            if self._is_feature_request_channel(payload):
                await self._set_feature_request_watch(payload, watching=True)
            return

        # is_bot_admin_id, not a bare state.bot_admins lookup: a !setperm
        # bot_admin override must reach triage like every other bot-admin command.
        if not is_bot_admin_id(payload.user_id, payload.guild_id):
            return

        # Feature-request channel branch — short-circuit before falling through
        # to the issue triage logic.
        if emoji in _FEATURE_REQUEST_EMOJI_TO_DECISION and self._is_feature_request_channel(payload):
            await self._handle_feature_request_reaction(payload, emoji)
            return

        if emoji not in _ISSUE_EMOJI_TO_STATUS and emoji != _ISSUE_MUTE_EMOJI:
            return

        chan_id = state.bot_settings.get("internal_issue_channel")
        if not chan_id or str(payload.channel_id) != str(chan_id):
            return

        issue = await get_issue_by_message(payload.message_id)
        if issue is None or issue.get("deleted"):
            return

        if emoji == _ISSUE_MUTE_EMOJI:
            await self._toggle_issue_mute(payload, issue, mute=True)
            return

        new_status = _ISSUE_EMOJI_TO_STATUS[emoji]
        if issue["status"] == new_status:
            return

        try:
            channel = self.bot.get_channel(int(chan_id)) or await self.bot.fetch_channel(int(chan_id))
            message = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        muted = bool(issue.get("mute_key")) and issue["mute_key"] in state.error_mutes
        new_embed = _render_issue_status_embed(
            message.embeds[0] if message.embeds else None,
            new_status,
            muted=muted,
        )
        if new_embed is None:
            return
        try:
            await message.edit(embed=new_embed)
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.error(f"[bug] failed to edit issue embed {payload.message_id}: {e}")
            return

        try:
            await update_issue_status(payload.message_id, new_status, payload.user_id)
        except Exception as e:
            logging.error(f"[bug] failed to persist status {new_status} for {payload.message_id}: {e}", exc_info=True)

        # A completed issue is done with triage — clear its reaction bar so it
        # reads as closed and can't be re-triaged with a stale reaction.
        if new_status == "completed":
            try:
                await message.clear_reactions()
            except (discord.Forbidden, discord.HTTPException) as e:
                logging.error(f"[bug] failed to clear reactions on {payload.message_id}: {e}")

        # A spawned feature mirrors its status onto the originating request;
        # completing or rejecting it resolves the request too, so the requester
        # and 👀 watchers hear about it. Bug reports DM the !bugreport author on
        # completion; admin-filed kinds (feature/task/improvement/error) don't DM.
        if issue.get("kind") == "feature":
            request = await self._refresh_feature_request_for_issue(issue["id"], feature_status=new_status)
            if request is not None and new_status in ("completed", "rejected"):
                await self._notify_feature_request(request, outcome=new_status)
        elif new_status == "completed":
            await self._dm_reporter_on_completion(issue)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        """Pulling 👀 off a feature request stops watching it; a bot admin
        unreacting 🔇 unmutes the error.

        No other removal means anything — pulling a status reaction is just
        moving between options and doesn't roll back the issue status (the
        next status reaction wins).
        """
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        emoji = str(payload.emoji)
        if emoji == _FEATURE_REQUEST_WATCH_EMOJI:
            if self._is_feature_request_channel(payload):
                await self._set_feature_request_watch(payload, watching=False)
            return
        if emoji != _ISSUE_MUTE_EMOJI:
            return
        # is_bot_admin_id for !setperm overrides — see on_raw_reaction_add.
        if not is_bot_admin_id(payload.user_id, payload.guild_id):
            return

        chan_id = state.bot_settings.get("internal_issue_channel")
        if not chan_id or str(payload.channel_id) != str(chan_id):
            return

        issue = await get_issue_by_message(payload.message_id)
        if issue is None or issue.get("deleted"):
            return
        await self._toggle_issue_mute(payload, issue, mute=False)

    async def _toggle_issue_mute(
        self,
        payload: discord.RawReactionActionEvent,
        issue: dict,
        *,
        mute: bool,
    ) -> None:
        """Add/remove the mute_key from `state.error_mutes` + DB, then re-render
        the embed footer to reflect the new mute state.

        No-op when the issue isn't an error report (no mute_key to toggle), or
        when the mute is already in the desired state.
        """
        if issue.get("kind") != "error":
            return
        mute_key = issue.get("mute_key")
        if not mute_key:
            return

        currently_muted = mute_key in state.error_mutes
        if mute and currently_muted:
            return
        if not mute and not currently_muted:
            return

        if mute:
            state.error_mutes.add(mute_key)
            try:
                await insert_error_mute(mute_key, payload.user_id)
            except Exception as e:
                state.error_mutes.discard(mute_key)
                logging.error(f"[mute] failed to persist mute {mute_key!r}: {e}", exc_info=True)
                return
        else:
            state.error_mutes.discard(mute_key)
            try:
                await delete_error_mute(mute_key)
            except Exception as e:
                state.error_mutes.add(mute_key)
                logging.error(f"[mute] failed to delete mute {mute_key!r}: {e}", exc_info=True)
                return

        try:
            channel = self.bot.get_channel(int(payload.channel_id)) or await self.bot.fetch_channel(int(payload.channel_id))
            message = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        new_embed = _render_issue_status_embed(
            message.embeds[0] if message.embeds else None,
            issue["status"],
            muted=mute,
        )
        if new_embed is None:
            return
        try:
            await message.edit(embed=new_embed)
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.error(f"[mute] failed to edit embed for {payload.message_id}: {e}")

    def _is_feature_request_channel(self, payload: discord.RawReactionActionEvent) -> bool:
        """True when the reaction landed in this guild's feature_request_channel.

        Keyed by guild so two servers using the same channel id (unlikely but
        possible) don't collide.
        """
        if payload.guild_id is None:
            return False
        fr_chan_id = get_guild_cfg(payload.guild_id).get("feature_request_channel")
        return bool(fr_chan_id) and str(payload.channel_id) == str(fr_chan_id)

    async def _set_feature_request_watch(
        self, payload: discord.RawReactionActionEvent, *, watching: bool,
    ) -> None:
        """Add (👀 added) or drop (👀 removed) a watcher row for the request
        under `payload`.

        Open to every user, not just admins, and gated on `is_silenced` like
        every other reaction handler that writes on a user's behalf. Reactions
        on messages that aren't a persisted request (the pinned hint, chatter
        in the channel) are ignored.
        """
        if is_silenced(payload.user_id, payload.guild_id):
            return
        request = await get_feature_request_by_message(payload.message_id)
        if request is None:
            return
        try:
            if watching:
                await add_feature_request_watcher(payload.message_id, payload.user_id)
            else:
                await remove_feature_request_watcher(payload.message_id, payload.user_id)
        except Exception as e:
            logging.error(
                f"[featurerequest] failed to {'add' if watching else 'remove'} watcher "
                f"{payload.user_id} on {payload.message_id}: {e}", exc_info=True,
            )

    async def _linked_feature_issue(self, request: dict) -> dict | None:
        """The live kind='feature' issue spawned for `request`, or None.

        None when the request was never accepted, the spawn failed, or the
        issue was since soft-deleted — in each case a fresh accept spawns a
        new one.
        """
        feature_issue_id = request.get("feature_issue_id")
        if not feature_issue_id:
            return None
        try:
            issue = await get_issue_by_id(int(feature_issue_id))
        except Exception as e:
            logging.error(f"[featurerequest] lookup of linked issue {feature_issue_id} failed: {e}", exc_info=True)
            return None
        if issue is None or issue.get("deleted"):
            return None
        return issue

    async def _set_linked_issue_status(self, issue: dict, status: str, resolved_by: int) -> bool:
        """Persist `status` on a spawned feature issue and re-render its embed
        in the issue channel, so a decision taken on the request shows on the
        ticket too.

        Returns False (nothing changed) if the row couldn't be saved. A failed
        embed edit is logged but still counts as success — the row is what
        the next reaction reads.
        """
        try:
            await update_issue_status(issue["message_id"], status, resolved_by)
        except Exception as e:
            logging.error(
                f"[featurerequest] failed to persist status={status} on linked issue "
                f"{issue['id']}: {e}", exc_info=True,
            )
            return False
        try:
            chan = self.bot.get_channel(int(issue["channel_id"])) or await self.bot.fetch_channel(int(issue["channel_id"]))
            message = await chan.fetch_message(int(issue["message_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
            return True
        muted = bool(issue.get("mute_key")) and issue["mute_key"] in state.error_mutes
        new_embed = _render_issue_status_embed(
            message.embeds[0] if message.embeds else None, status, muted=muted,
        )
        if new_embed is None:
            return True
        try:
            await message.edit(embed=new_embed)
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.error(f"[featurerequest] failed to edit linked issue embed {issue['message_id']}: {e}")
        return True

    async def _handle_feature_request_reaction(
        self,
        payload: discord.RawReactionActionEvent,
        emoji: str,
    ) -> None:
        """Apply an accept/reject decision to a feature_request row.

        On accept: persist status='accepted', spawn a kind='feature' issue row
        in `internal_issue_channel`, link the two, and re-render the request
        embed with the linked feature's status. On reject: persist
        status='rejected', re-render, and DM the requester + 👀 watchers.

        A request reads as rejected either from ❌ here or from 🛑 on its
        linked issue. ✅ on a rejected request un-rejects it: a live linked
        issue goes back to Not started (no duplicate spawned); a request
        without one spawns as a fresh accept. ❌ on an accepted request
        rejects the linked issue too, so ticket and request never disagree.

        Same-status re-reacts are no-ops (no duplicate feature issue spawned),
        as is ❌ on a request whose feature already shipped.
        """
        request = await get_feature_request_by_message(payload.message_id)
        if request is None:
            return
        decision = _FEATURE_REQUEST_EMOJI_TO_DECISION[emoji]

        issue = await self._linked_feature_issue(request)
        issue_status = issue["status"] if issue is not None else None
        is_rejected = request["status"] == "rejected" or issue_status == "rejected"

        if decision == "rejected":
            if is_rejected or issue_status == "completed":
                return
        elif request["status"] == "accepted" and not is_rejected:
            return

        # Fetch the request embed up front; if we can't, bail before mutating.
        try:
            req_channel = self.bot.get_channel(int(payload.channel_id)) or await self.bot.fetch_channel(int(payload.channel_id))
            req_message = await req_channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        feature_status: str | None = None
        feature_issue_id: int | None = None

        if decision == "accepted" and issue is not None:
            # Un-reject: the request keeps its ticket, which goes back to
            # Not started in the issue channel.
            if not await self._set_linked_issue_status(issue, "not_started", payload.user_id):
                return
            feature_status = "not_started"
        elif decision == "accepted":
            # Spawn a kind='feature' issue in the internal_issue_channel.
            issue_chan_id = state.bot_settings.get("internal_issue_channel")
            if not issue_chan_id:
                logging.warning(
                    "[featurerequest] accepted but internal_issue_channel unset; "
                    "skipping spawn of linked feature issue."
                )
            else:
                try:
                    issue_chan = self.bot.get_channel(int(issue_chan_id)) or await self.bot.fetch_channel(int(issue_chan_id))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
                    issue_chan = None
                if issue_chan is not None:
                    feature_issue_id = await self._spawn_feature_from_request(issue_chan, request)
                    if feature_issue_id is not None:
                        feature_status = "not_started"
        elif issue is not None:
            # Rejecting an accepted request rejects its ticket too.
            if not await self._set_linked_issue_status(issue, "rejected", payload.user_id):
                return

        try:
            await update_feature_request_status(payload.message_id, decision, payload.user_id)
        except Exception as e:
            logging.error(
                f"[featurerequest] failed to persist status={decision} for "
                f"message_id={payload.message_id}: {e}", exc_info=True,
            )

        if feature_issue_id is not None:
            try:
                await link_feature_to_request(payload.message_id, feature_issue_id)
            except Exception as e:
                logging.error(f"[featurerequest] failed to link feature {feature_issue_id}: {e}", exc_info=True)

        new_embed = _render_feature_request_embed(
            req_message.embeds[0] if req_message.embeds else None,
            decision,
            feature_status=feature_status,
        )
        if new_embed is not None:
            try:
                await req_message.edit(embed=new_embed)
            except (discord.Forbidden, discord.HTTPException) as e:
                logging.error(f"[featurerequest] failed to edit embed for {payload.message_id}: {e}")

        if decision == "rejected":
            await self._notify_feature_request(request, outcome="rejected")

    async def _spawn_feature_from_request(self, issue_chan, request: dict) -> int | None:
        """Post a kind='feature' issue embed mirroring the feature_request,
        seed the standard issue reactions, and return the inserted issue id.

        Returns None on any failure so the caller can persist the request
        status without forcing a link to a non-existent issue.
        """
        title = "📖 Feature"
        desc_lines = [
            f"**Time:** <t:{int(time.time())}:f>",
            f"**Reporter:** <@{request['reporter_id']}> (`{request['reporter_id']}`)",
            f"**From request:** [Jump to request](https://discord.com/channels/{request['guild_id']}/{request['channel_id']}/{request['message_id']})",
            "",
            f"**Description:**\n{(request['description'] or '')[:1500]}",
        ]
        try:
            issue_msg = await issue_chan.send(embed=emb(
                title, "\n".join(desc_lines), _ISSUE_STATUS_TO_COLOR["not_started"],
            ))
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.error(f"[featurerequest] could not post linked feature issue: {e}")
            return None

        try:
            issue_id = await insert_issue(
                guild_id=request.get("guild_id"),
                channel_id=issue_msg.channel.id,
                message_id=issue_msg.id,
                reporter_id=request["reporter_id"],
                report=(request["description"] or "")[:1500],
                kind="feature",
            )
        except Exception as e:
            logging.error(f"[featurerequest] failed to insert spawned feature issue row: {e}", exc_info=True)
            return None

        await seed_reactions(issue_msg, _ISSUE_STATUS_EMOJIS, what="feature issue")
        return issue_id

    async def _refresh_feature_request_for_issue(
        self, feature_issue_id: int, *, feature_status: str,
    ) -> dict | None:
        """Re-render the originating feature_request embed (if any) to reflect
        a status change on its spawned feature issue.

        Returns the request row whenever one points at this issue id (even
        if the embed couldn't be reached — the caller still notifies on it),
        or None when no feature_request links back.
        """
        try:
            request = await get_feature_request_by_feature_id(feature_issue_id)
        except Exception as e:
            logging.error(f"[featurerequest] lookup by feature_issue_id={feature_issue_id} failed: {e}", exc_info=True)
            return None
        if request is None:
            return None
        try:
            req_chan = self.bot.get_channel(int(request["channel_id"])) or await self.bot.fetch_channel(int(request["channel_id"]))
            req_message = await req_chan.fetch_message(int(request["message_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
            return request
        new_embed = _render_feature_request_embed(
            req_message.embeds[0] if req_message.embeds else None,
            request["status"],
            feature_status=feature_status,
        )
        if new_embed is None:
            return request
        try:
            await req_message.edit(embed=new_embed)
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.error(f"[featurerequest] failed to mirror status to request {request['message_id']}: {e}")

        # When the linked feature issue is completed, the request is done too —
        # clear its reaction bar to match the completed issue embed.
        if feature_status == "completed":
            try:
                await req_message.clear_reactions()
            except (discord.Forbidden, discord.HTTPException) as e:
                logging.error(f"[featurerequest] failed to clear reactions on request {request['message_id']}: {e}")
        return request

    async def _dm_reporter_on_completion(self, issue: dict) -> None:
        """DM the original !bugreport author that their bug has been resolved.

        The jumplink targets the command message that produced the report
        (`source_*` columns) — a channel the reporter can see — never the
        admin-only bug-report embed. Spawned features go through
        `_notify_feature_request` instead, which also covers 👀 watchers;
        admin-filed kinds don't DM.

        Best-effort: DM failures (Forbidden / closed DMs) are logged and
        swallowed so the status change still completes cleanly.
        """
        if issue.get("kind") != "bug":
            return
        reporter_id = issue.get("reporter_id")
        if not reporter_id:
            return
        try:
            user = self.bot.get_user(int(reporter_id)) or await self.bot.fetch_user(int(reporter_id))
        except (discord.NotFound, discord.HTTPException):
            return
        if user is None:
            return

        origin_chan = issue.get("source_channel_id")
        origin_msg = issue.get("source_message_id")
        if origin_chan and origin_msg:
            jumplink = f"https://discord.com/channels/{issue.get('guild_id') or '@me'}/{origin_chan}/{origin_msg}"
            body = f"Your bug report has been marked **completed**.\n\n[Jump to your submission]({jumplink})"
        else:
            # Older rows (pre-source-columns) or any case where the source
            # coords weren't captured — DM without a link rather than
            # leading the user to the admin-only bug-report channel.
            body = "Your bug report has been marked **completed**."
        try:
            await send_dm(user, embed=emb("✅ Resolved", body, C_GREEN))
        except (discord.Forbidden, discord.HTTPException) as e:
            logging.info(f"[notify-complete] could not DM reporter {reporter_id}: {e}")

    async def _notify_feature_request(self, request: dict, *, outcome: str) -> None:
        """DM the requester and every 👀 watcher that `request` reached
        `outcome` ('completed' | 'rejected').

        The requester needs no watcher row, and one who also reacted 👀 gets
        a single DM. The jumplink targets the request embed in the per-guild
        request channel — never `internal_issue_channel`, which non-admins
        can't see. Best-effort: DM failures (Forbidden / closed DMs) are
        logged and swallowed so the status change still completes cleanly.
        """
        reporter_id = int(request["reporter_id"]) if request.get("reporter_id") else None
        recipients: list[int] = [reporter_id] if reporter_id else []
        try:
            watchers = await list_feature_request_watchers(int(request["message_id"]))
        except Exception as e:
            logging.error(f"[featurerequest] watcher lookup for {request['message_id']} failed: {e}", exc_info=True)
            watchers = []
        for uid in watchers:
            if uid not in recipients:
                recipients.append(uid)
        if not recipients:
            return

        if outcome == "completed":
            title, color, verb = "✅ Resolved", C_GREEN, "been marked **completed**"
        else:
            title, color, verb = "🛑 Rejected", C_RED, "been **rejected**"
        excerpt = _feature_request_excerpt(request.get("description"))
        jumplink = (
            f"https://discord.com/channels/{request.get('guild_id') or '@me'}/"
            f"{request['channel_id']}/{request['message_id']}"
        )
        for uid in recipients:
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            except (discord.NotFound, discord.HTTPException):
                continue
            if user is None:
                continue
            if uid == reporter_id:
                body = f"Your feature request has {verb}."
                link_label = "Jump to your submission"
            else:
                body = f"A feature request you're watching has {verb}."
                link_label = "Jump to the request"
            if excerpt:
                body += f"\n\n> {excerpt}"
            body += f"\n\n[{link_label}]({jumplink})"
            try:
                await send_dm(user, embed=emb(title, body, color))
            except (discord.Forbidden, discord.HTTPException) as e:
                logging.info(f"[featurerequest] could not DM {uid} about {outcome}: {e}")

# Per-kind metadata for !bugreport / !issue. The emoji prefixes the embed
# title and the rest drives the usage/ack copy and whether to include the
# last-5 in-channel messages (only bug reports get the history block).
_ISSUE_KINDS: dict[str, dict] = {
    "bug": {
        "emoji": "⚠️",
        "title": "Bug Report",
        "report_label": "Description",
        "usage": "`!bugreport <description of the bug>`",
        "ack": "Thanks — your bug report has been sent to the bot admins.",
        "include_history": True,
    },
    "feature": {
        "emoji": "📖",
        "title": "Feature",
        "report_label": "Description",
        "usage": "`!issue feature <description of the feature>`",
        "ack": "Feature logged.",
        "include_history": False,
    },
    "task": {
        "emoji": "☑️",
        "title": "Task",
        "report_label": "Description",
        "usage": "`!issue task <description of the task>`",
        "ack": "Task logged.",
        "include_history": False,
    },
    "improvement": {
        "emoji": "⬆️",
        "title": "Improvement",
        "report_label": "Description",
        "usage": "`!issue improvement <description of the improvement>`",
        "ack": "Improvement suggestion logged.",
        "include_history": False,
    },
}

# Statuses accepted as a filter argument to `!issues`. 'open' is the legacy
# initial status (new rows start 'not_started'); the rest are set by triage.
_ISSUE_VALID_STATUSES: tuple[str, ...] = (
    "open", "not_started", "wip", "completed", "rejected",
)
# Max rows returned by !issues. Keep below Discord's 4096-char embed cap; at
# ~120 chars per line that's ~30 rows safely.
_ISSUES_LIST_LIMIT = 25

# Short single-line status indicator used in the !issues listing.
_ISSUE_STATUS_GLYPHS: dict[str, str] = {
    "open":        "🆕",
    "not_started": "❌",
    "wip":         "⚙️",
    "completed":   "✅",
    "rejected":    "🛑",
}


def _source_command_jumplink(ctx) -> str:
    """Render a jumplink to the command message that produced this issue.

    Returns a fallback string if the link can't be composed (e.g. DM
    invocation has no guild id). The link goes to Discord's web routing,
    which works in-app on every client.
    """
    # A slash Context carries a synthetic message (its id is the
    # interaction's) that doesn't exist on Discord, so a link would 404.
    if getattr(ctx, "interaction", None) is not None:
        return "— (slash command)"
    msg = getattr(ctx, "message", None)
    if msg is None or not getattr(msg, "id", None):
        return "—"
    chan = getattr(ctx, "channel", None)
    chan_id = getattr(chan, "id", None)
    if chan_id is None:
        return "—"
    guild_id = ctx.guild.id if getattr(ctx, "guild", None) else "@me"
    return f"[Jump to message](https://discord.com/channels/{guild_id}/{chan_id}/{msg.id})"


def _format_issue_listing_line(n: int, row: dict) -> str:
    """One row in `!issues` output: `N. <status> <kind> — <snippet> <jumplink>`.

    Snippet is the first 80 chars of `report` with newlines collapsed; the
    jumplink lets a bot admin go straight to the embed in the bug-report
    channel without copy-pasting an id.
    """
    status = row.get("status") or "open"
    glyph = _ISSUE_STATUS_GLYPHS.get(status, "•")
    kind = (row.get("kind") or "bug").lower()
    snippet = (row.get("report") or "").replace("\n", " ").strip()
    if len(snippet) > 80:
        snippet = snippet[:77] + "…"
    guild_id = row.get("guild_id") or "@me"
    chan_id = row.get("channel_id")
    msg_id = row.get("message_id")
    link = f"https://discord.com/channels/{guild_id}/{chan_id}/{msg_id}"
    return f"`{n:>2}.` {glyph} **{kind}** — {snippet} [↗]({link})"


# Emojis the bot seeds onto each new issue embed. Order is the order
# they appear in Discord's reaction bar.
_ISSUE_STATUS_EMOJIS: tuple[str, ...] = ("❌", "⚙️", "✅", "🛑")
_ISSUE_EMOJI_TO_STATUS: dict[str, str] = {
    "❌": "not_started",
    "⚙️": "wip",
    "✅": "completed",
    "🛑": "rejected",
}
# Untouched issues (not_started, and the legacy 'open') are grey so they
# read differently from a red rejected one at a glance — red is reserved
# for rejected. Fresh issue posts take their color from here too.
_ISSUE_STATUS_TO_COLOR: dict[str, int] = {
    "open":        C_GREY,
    "not_started": C_GREY,
    "completed":   C_GREEN,
    "wip":         C_GOLD,
    "rejected":    C_RED,
}
# Human-readable label per stored status. The legacy "open" has none, so it
# renders no status footer.
_ISSUE_STATUS_LABEL: dict[str, str] = {
    "not_started": "Not started",
    "completed":   "Completed",
    "wip":         "Work in progress",
    "rejected":    "Rejected",
}


def _issue_status_footer(status: str) -> str | None:
    """Render the status-line footer for non-'open' statuses, or None."""
    label = _ISSUE_STATUS_LABEL.get(status)
    return f"**Status:** {label}" if label else None


_ISSUE_MUTED_FOOTER = "**This error has been muted and will not be reported again**"

# Mute reaction for auto-filed error reports. The triage emojis (❌/⚙️/✅/🛑) apply
# to every kind; 🔇 only does anything on kind='error' issues.
_ISSUE_MUTE_EMOJI = "\U0001F507"  # 🔇

# Match the current `Status: <Label>` footer OR the older per-status sentences
# at the tail of an embed description, so embeds posted before this refactor
# still get cleanly re-rendered when their status changes.
_ISSUE_STATUS_FOOTER_RE = re.compile(
    r"\n\n\*\*Status:\*\*\s*[^\n]+\s*$"
    r"|\n\n\*\*This issue (?:has not been started|has been marked completed|is a work in progress|was rejected)\*\*\s*$"
)
_ISSUE_MUTED_FOOTER_RE = re.compile(
    r"\n\n\*\*This error has been muted and will not be reported again\*\*\s*$"
)


def _strip_issue_footers(desc: str) -> str:
    """Strip any combination of trailing muted + status footers, in either
    order, so a fresh render starts from the canonical description.
    """
    prev = None
    while desc != prev:
        prev = desc
        desc = _ISSUE_STATUS_FOOTER_RE.sub("", desc)
        desc = _ISSUE_MUTED_FOOTER_RE.sub("", desc)
    return desc


def _render_issue_status_embed(
    original: discord.Embed | None,
    status: str,
    *,
    muted: bool = False,
) -> discord.Embed | None:
    """Rebuild the bug-report embed with the current status + mute footers.

    Canonical footer order is `<status>` (if any) then `<muted>` (if any),
    each on its own blank-line-separated bold line. Returning a fresh Embed
    avoids mutating the input.
    """
    if original is None:
        return None
    desc = _strip_issue_footers(original.description or "")
    status_footer = _issue_status_footer(status)
    if status_footer:
        desc = f"{desc}\n\n{status_footer}"
    if muted:
        desc = f"{desc}\n\n{_ISSUE_MUTED_FOOTER}"
    new_embed = emb(
        str(original.title) if original.title else "📒 Issue",
        desc,
        _ISSUE_STATUS_TO_COLOR.get(status, C_RED),
    )
    return new_embed


# ── Feature requests ─────────────────────────────────────────────────────────

# Seed reactions on a fresh !featurerequest embed. ✅ accepts and spawns a
# feature issue; ❌ rejects; 👀 lets anyone watch the request (DM on
# completion / rejection, like the requester gets). No 'not started' / 'wip'
# here — those statuses live on the spawned feature issue and are mirrored
# back via _render_feature_request_embed when the issue's status changes.
_FEATURE_REQUEST_WATCH_EMOJI = "👀"
_FEATURE_REQUEST_REACTIONS: tuple[str, ...] = ("✅", "❌", _FEATURE_REQUEST_WATCH_EMOJI)
_FEATURE_REQUEST_EMOJI_TO_DECISION: dict[str, str] = {
    "✅": "accepted",
    "❌": "rejected",
}
# Longest slice of a request's description quoted in the watcher / requester
# DMs, so the notification reads on its own without following the jumplink.
_FEATURE_REQUEST_DM_EXCERPT_CHARS = 200


def _feature_request_excerpt(description: str | None) -> str:
    """One-line excerpt of a request description for the notification DMs."""
    text = " ".join((description or "").split())
    if len(text) > _FEATURE_REQUEST_DM_EXCERPT_CHARS:
        text = text[:_FEATURE_REQUEST_DM_EXCERPT_CHARS].rstrip() + "…"
    return text

_FEATURE_REQUEST_FOOTER_RE = re.compile(
    r"\n\n\*\*Status:\*\*\s*[^\n]+\s*$"
)


def _render_feature_request_embed(
    original: discord.Embed | None,
    decision: str,
    *,
    feature_status: str | None = None,
) -> discord.Embed | None:
    """Re-render the feature-request embed with the current status footer.

    `decision` is 'open' | 'accepted' | 'rejected'. While accepted the embed
    mirrors the linked feature issue's status:

      accepted + not_started → yellow, **Status:** Not started
      accepted + wip         → yellow, **Status:** Work in progress
      accepted + completed   → green,  **Status:** Completed
      accepted + rejected    → red,    **Status:** Rejected
      accepted + (None)      → yellow, **Status:** Accepted
                               (only seen if the spawn step failed)
      rejected               → red,    **Status:** Rejected
      open                   → gold,   no footer
    """
    if original is None:
        return None
    desc = (original.description or "")
    # Strip any prior status footer first so transitions don't stack.
    prev = None
    while desc != prev:
        prev = desc
        desc = _FEATURE_REQUEST_FOOTER_RE.sub("", desc)

    footer: str | None
    color: int
    if decision == "accepted":
        if feature_status == "completed":
            footer = "**Status:** Completed"
            color = C_GREEN
        elif feature_status == "rejected":
            footer = "**Status:** Rejected"
            color = C_RED
        elif feature_status in ("not_started", "wip"):
            label = _ISSUE_STATUS_LABEL.get(feature_status, feature_status)
            footer = f"**Status:** {label}"
            color = C_GOLD
        else:
            # No linked feature yet (spawn failed) — fall back to a generic ack.
            footer = "**Status:** Accepted"
            color = C_GOLD
    elif decision == "rejected":
        footer = "**Status:** Rejected"
        color = C_RED
    else:
        footer = None
        color = C_GOLD

    if footer:
        desc = f"{desc}\n\n{footer}"
    title = str(original.title) if original.title else "📖 Feature Request"
    return emb(title, desc, color)


async def setup(bot):
    await bot.add_cog(UtilityCog(bot))
