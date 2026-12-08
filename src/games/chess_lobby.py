"""Self-cleaning chess channels (`!settings chess-clean`).

With the setting on, every channel in `cfg["chess_channels"]` keeps only a
quick-play menu at the top and what live games need: the "started a thread"
notice of each running game thread, and everything while a game is set up
or played in the channel itself (an invite, a thread-less fallback board).
Anything else is deleted CHESS_CLEAN_TTL after it was posted; a kept message
is checked again every TTL until its game ends.

The menu's buttons are persistent (registered in ChessCog.cog_load) and run
the typed `!chessbot` / `!chess @user` for the presser (see CLAUDE.md:
Buttons that run commands). Notation help is a private reply.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import discord
from discord import ui

from src import state
from src.command_menu import Action, Call, CommandMenu, member as picked_member
from src.guild_config import get_guild_cfg
from src.helpers import emb, C_BLUE
from src.permissions import is_silenced
from src.persistence import save_guild_settings
from src.settings_views import Field
from src.games import chess_bot

CHESS_CLEAN_TTL = 300.0

MENU_TITLE = "♟️ Quick play"

NOTATION_LINKS = (
    ("Video guide", "https://www.youtube.com/watch?v=8TsAugAZu-k"),
    ("Chess.com: chess notation", "https://www.chess.com/terms/chess-notation"),
)


# ── buttons ──────────────────────────────────────────────────────────────────

def _challenge(values: dict, guild) -> "Call | str":
    opponent = picked_member(guild, values)
    if opponent is None:
        return "Pick someone in this server."
    wager = values.get("wager") or ""
    args = (opponent.mention, wager) if wager else (opponent.mention,)
    # `!chess` reads the opponent off ctx.message.mentions.
    return Call(args=args, mentions=(opponent,), content=f"!chess {' '.join(args)}")


def play_bot_action() -> Action:
    elo_hint = f"{chess_bot.ELO_MIN}–{chess_bot.ELO_MAX}; empty shows your ladder"
    return Action(label="Play the bot", emoji="🤖", command="chessbot", style=discord.ButtonStyle.primary,
                  title="Play the chess bot",
                  fields=(Field("elo", "Bot Elo (optional)", required=False, max_length=4, description=elo_hint),),
                  build=lambda v, g: Call(args=(v["elo"],) if v.get("elo") else (),
                                          content=f"!chessbot {v.get('elo') or ''}".strip()))


def challenge_action() -> Action:
    return Action(label="Challenge a player", emoji="⚔️", command="chess", style=discord.ButtonStyle.primary,
                  title="Challenge a player",
                  fields=(Field("user", "Opponent", kind="users"),
                          Field("wager", "Wager (optional)", required=False, max_length=12,
                                placeholder="e.g. 500 or 2.5k; empty for a friendly")),
                  build=_challenge)


def notation_embed() -> discord.Embed:
    links = "\n".join(f"• [{label}]({url})" for label, url in NOTATION_LINKS)
    return emb(
        "♟️ Chess notation",
        "Type moves in **SAN** (`e4`, `Nf3`, `exd5`, `O-O`, `Qxh4#`) or **UCI** "
        "(`e2e4`, `g1f3`, `e1g1`). Both work everywhere, typed alone in the game's "
        "thread or after `!move`.\n\n"
        f"**Learn to read and write it**\n{links}",
        C_BLUE,
    )


def notation_links_view() -> ui.View:
    view = ui.View(timeout=None)
    for label, url in NOTATION_LINKS:
        view.add_item(ui.Button(label=label, url=url))
    return view


class _NotationButton(ui.Button):
    def __init__(self):
        super().__init__(label="Notation help", emoji="📖", style=discord.ButtonStyle.secondary,
                         custom_id="chesslobby:notation")

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=notation_embed(), view=notation_links_view(), ephemeral=True)


class QuickPlayView(CommandMenu):
    """The menu on top of a clean chess channel: anyone may press, so only
    the blocklist is checked here; the forwarded command does the rest."""

    def __init__(self, bot):
        actions = [replace(play_bot_action(), custom_id="chesslobby:bot"),
                   replace(challenge_action(), custom_id="chesslobby:challenge")]
        super().__init__(bot, 0, actions, timeout=None)
        self.add_item(_NotationButton())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_silenced(interaction.user.id, interaction.guild.id if interaction.guild else None):
            await interaction.response.defer()
            return False
        return True


def _menu_embed() -> discord.Embed:
    return emb(
        MENU_TITLE,
        "Start a game below; each one plays out in its own thread.\n\n"
        "🤖 **Play the bot** at any Elo (leave it empty to see your ladder)\n"
        "⚔️ **Challenge a player**, with an optional wager\n"
        "📖 **Notation help**: how to write moves\n\n"
        f"This channel cleans itself: messages go after {int(CHESS_CLEAN_TTL // 60)} minutes, "
        "except the threads of games still being played.",
        C_BLUE,
    )


# ── what stays ───────────────────────────────────────────────────────────────

KEEP, LATER, DELETE = "keep", "later", "delete"


def clean_channel_ids(cfg: dict) -> list[int]:
    """The channels being cleaned: the explicit chess channels, never the
    game-channel fallback, which hosts other games too."""
    return list(cfg.get("chess_channels") or []) if cfg.get("chess_clean") else []


def _game_dicts():
    return (state.active_chess_games, state.active_ttt_games, state.active_c4_games, state.active_hangman_games)


def _thread_id_of(message) -> "int | None":
    if getattr(message, "type", None) != discord.MessageType.thread_created:
        return None
    ref = getattr(message, "reference", None)
    return getattr(ref, "channel_id", None)


def verdict(cfg: dict, channel_id: int, message) -> str:
    """KEEP for good, LATER to look again after another TTL, or DELETE."""
    if channel_id not in clean_channel_ids(cfg):
        return KEEP  # switched off since: leave it alone
    if message.id == (cfg.get("chess_menu_ids") or {}).get(str(channel_id)):
        return KEEP
    # A game keyed by the channel itself is being set up (its invite) or
    # couldn't get a thread: its messages are all live.
    if any(channel_id in games for games in _game_dicts()):
        return LATER
    thread_id = _thread_id_of(message)
    if thread_id is not None and any(thread_id in games for games in _game_dicts()):
        return LATER
    return DELETE


async def sweep_later(message: discord.Message) -> None:
    """Delete `message` once nothing keeps it. Decided at deletion time,
    because the menu's id is recorded only after its MESSAGE_CREATE arrives."""
    while True:
        await asyncio.sleep(CHESS_CLEAN_TTL)
        cfg = state.guild_settings.get(str(message.guild.id)) or {}
        result = verdict(cfg, message.channel.id, message)
        if result == KEEP:
            return
        if result == DELETE:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return


# ── keeping channels in shape ────────────────────────────────────────────────

async def _fetch_channel(bot, channel_id: int):
    try:
        return bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    except discord.HTTPException:
        logging.warning("[chess-clean] channel %s unavailable", channel_id)
        return None


async def refresh_chess_channel(bot, guild_id: int, channel_id: int) -> None:
    """Purge everything `verdict` doesn't keep, then post the menu if it's
    missing. Idempotent: boot, the setting and channel changes all call it."""
    cfg = get_guild_cfg(guild_id)
    if channel_id not in clean_channel_ids(cfg):
        return
    channel = await _fetch_channel(bot, channel_id)
    if channel is None:
        return
    menus = cfg.setdefault("chess_menu_ids", {})
    menu = None
    if menus.get(str(channel_id)):
        try:
            menu = await channel.fetch_message(menus[str(channel_id)])
        except discord.HTTPException:
            menus.pop(str(channel_id), None)
    try:
        await channel.purge(limit=None, check=lambda m: verdict(cfg, channel_id, m) == DELETE, bulk=True)
    except discord.HTTPException:
        logging.warning("[chess-clean] guild=%s purge failed (missing Manage Messages?)", guild_id)
    if menu is None:
        try:
            menu = await channel.send(embed=_menu_embed(), view=QuickPlayView(bot), silent=True)
        except discord.HTTPException:
            logging.warning("[chess-clean] guild=%s couldn't post the quick-play menu", guild_id)
            return
        menus[str(channel_id)] = menu.id
        await save_guild_settings()


async def refresh_chess_channels(bot, guild_id: int) -> None:
    """Bring every clean channel in shape and take the menu out of channels
    that no longer are."""
    cfg = get_guild_cfg(guild_id)
    clean = clean_channel_ids(cfg)
    menus = cfg.get("chess_menu_ids") or {}
    dropped = {key: menus.pop(key) for key in [k for k in menus if int(k) not in clean]}
    if dropped:
        await save_guild_settings()
    for key, msg_id in dropped.items():
        channel = await _fetch_channel(bot, int(key))
        if channel is None:
            continue
        try:
            await channel.get_partial_message(msg_id).delete()
        except discord.HTTPException:
            pass
    for channel_id in clean:
        await refresh_chess_channel(bot, guild_id, channel_id)
