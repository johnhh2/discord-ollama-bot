"""Self-cleaning chess channels (src/games/chess_lobby.py, `!settings chess-clean`)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

import src.state as _state
from src.cogs.settings_cog import SettingsCog
from src.games import chess_lobby
from src.games.chess import ChessCog
from src.games.chess_lobby import (
    DELETE, KEEP, LATER, MENU_TITLE, NOTATION_LINKS, QuickPlayView,
    refresh_chess_channel, refresh_chess_channels, sweep_later, verdict,
)
from src.guild_config import get_guild_cfg

from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember

GID = 42
CH = 500


class _Resp:
    status = 404
    reason = "Not Found"


def _msg(mid, *, ch=CH, thread_of=None):
    return SimpleNamespace(
        id=mid, guild=SimpleNamespace(id=GID), channel=SimpleNamespace(id=ch),
        type=discord.MessageType.thread_created if thread_of else discord.MessageType.default,
        reference=SimpleNamespace(channel_id=thread_of) if thread_of else None,
        delete=AsyncMock(),
    )


class FakeChannel:
    def __init__(self, ch_id=CH):
        self.id = ch_id
        self.messages: dict = {}
        self.sent: list = []
        self._next = 9000

    def add(self, msg):
        self.messages[msg.id] = msg
        return msg

    async def purge(self, limit=None, check=None, bulk=True):
        for mid in [m for m, msg in self.messages.items() if check(msg)]:
            del self.messages[mid]

    async def send(self, content=None, *, embed=None, view=None, **kw):
        self._next += 1
        msg = _msg(self._next, ch=self.id)
        msg.embed, msg.view = embed, view
        self.sent.append(msg)
        return self.add(msg)

    async def fetch_message(self, mid):
        if mid in self.messages:
            return self.messages[mid]
        raise discord.NotFound(_Resp(), "gone")

    def get_partial_message(self, mid):
        async def _delete():
            self.messages.pop(mid, None)
        return SimpleNamespace(delete=_delete)


class _Bot:
    def __init__(self, *channels):
        self.channels = {c.id: c for c in channels}
        self.user = SimpleNamespace(id=999)

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def fetch_channel(self, cid):
        raise discord.NotFound(_Resp(), "gone")

    def add_view(self, view):
        self.view = view


def _clean_cfg(**extra):
    cfg = get_guild_cfg(GID)
    cfg.update(chess_channels=[CH], chess_clean=True, **extra)
    return cfg


# ── what stays ────────────────────────────────────────────────────────────────

def test_verdict_keeps_the_menu_and_live_games_only():
    cfg = _clean_cfg(chess_menu_ids={str(CH): 1})
    assert verdict(cfg, CH, _msg(1)) == KEEP
    assert verdict(cfg, CH, _msg(2)) == DELETE
    _state.active_chess_games[700] = {"current_id": 5}
    assert verdict(cfg, CH, _msg(3, thread_of=700)) == LATER
    assert verdict(cfg, CH, _msg(4, thread_of=701)) == DELETE  # its game is over
    # An invite (or a thread-less game) keyed by the channel holds everything.
    _state.active_chess_games[CH] = {"pending": True}
    assert verdict(cfg, CH, _msg(5)) == LATER


def test_verdict_leaves_other_channels_and_switched_off_ones_alone():
    cfg = _clean_cfg()
    assert verdict(cfg, 501, _msg(1, ch=501)) == KEEP
    cfg["chess_clean"] = False
    assert verdict(cfg, CH, _msg(2)) == KEEP


def test_the_game_channel_fallback_is_never_cleaned():
    cfg = get_guild_cfg(GID)
    cfg.update(game_channels=[CH], chess_clean=True)
    assert verdict(cfg, CH, _msg(1)) == KEEP


async def test_sweep_waits_for_the_game_to_end(monkeypatch):
    monkeypatch.setattr(chess_lobby, "CHESS_CLEAN_TTL", 0.0)
    _clean_cfg()
    _state.active_chess_games[700] = {"current_id": 5}
    notice = _msg(1, thread_of=700)
    task = asyncio.create_task(sweep_later(notice))
    await asyncio.sleep(0.01)
    notice.delete.assert_not_awaited()
    del _state.active_chess_games[700]
    await asyncio.wait_for(task, 1)
    notice.delete.assert_awaited_once()


async def test_listener_schedules_only_clean_channels(monkeypatch):
    monkeypatch.setattr(chess_lobby, "CHESS_CLEAN_TTL", 0.0)
    _clean_cfg()
    cog = ChessCog(bot=None)
    chatter, elsewhere = _msg(1), _msg(2, ch=501)
    await cog.sweep_clean_channel(chatter)
    await cog.sweep_clean_channel(elsewhere)
    await asyncio.sleep(0.01)
    chatter.delete.assert_awaited_once()
    elsewhere.delete.assert_not_awaited()


# ── refresh ───────────────────────────────────────────────────────────────────

async def test_refresh_purges_and_posts_the_menu_once(db):
    cfg = _clean_cfg()
    channel = FakeChannel()
    channel.add(_msg(1))
    _state.active_chess_games[700] = {"current_id": 5}
    channel.add(_msg(2, thread_of=700))
    bot = _Bot(channel)

    await refresh_chess_channel(bot, GID, CH)
    menu_id = cfg["chess_menu_ids"][str(CH)]
    assert set(channel.messages) == {2, menu_id}
    assert channel.sent[0].embed.title == MENU_TITLE
    assert isinstance(channel.sent[0].view, QuickPlayView)

    await refresh_chess_channel(bot, GID, CH)
    assert len(channel.sent) == 1


async def test_refresh_removes_the_menu_where_cleaning_stopped(db):
    cfg = _clean_cfg()
    channel = FakeChannel()
    bot = _Bot(channel)
    await refresh_chess_channels(bot, GID)
    menu_id = cfg["chess_menu_ids"][str(CH)]
    cfg["chess_clean"] = False
    await refresh_chess_channels(bot, GID)
    assert menu_id not in channel.messages
    assert cfg["chess_menu_ids"] == {}


# ── the menu ──────────────────────────────────────────────────────────────────

async def test_quick_play_view_is_persistent_and_offers_notation():
    view = QuickPlayView(bot=None)
    assert view.is_persistent()
    ids = {item.custom_id for item in view.children}
    assert ids == {"chesslobby:bot", "chesslobby:challenge", "chesslobby:notation"}


async def test_notation_button_replies_privately_with_both_links():
    view = QuickPlayView(bot=None)
    button = next(i for i in view.children if i.custom_id == "chesslobby:notation")
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await button.callback(interaction)
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert {b.url for b in kwargs["view"].children} == {url for _, url in NOTATION_LINKS}


async def test_silenced_users_cannot_press(monkeypatch):
    monkeypatch.setattr(chess_lobby, "is_silenced", lambda uid, gid: True)
    view = QuickPlayView(bot=None)
    interaction = SimpleNamespace(user=SimpleNamespace(id=1), guild=SimpleNamespace(id=GID),
                                  response=SimpleNamespace(defer=AsyncMock()))
    assert await view.interaction_check(interaction) is False


async def test_typed_chess_notation_shows_the_links():
    cog = ChessCog(bot=None)
    ctx = FakeCtx(guild=FakeGuild(gid=GID), command_name="chess")
    await cog.cmd_chess.callback(cog, ctx, "notation")
    assert "notation" in ctx.sent_embeds[-1].title.lower()
    assert {b.url for b in ctx.sent_views[-1].children} == {url for _, url in NOTATION_LINKS}


# ── !settings chess-clean ─────────────────────────────────────────────────────

async def test_setting_needs_chess_channels_then_toggles_the_menu(db):
    channel = FakeChannel()
    cog = SettingsCog(bot=_Bot(channel))
    ctx = FakeCtx(author=FakeMember(1, administrator=True), guild=FakeGuild(gid=GID),
                  command_name="settings chess-clean")
    await cog.settings_chess_clean.callback(cog, ctx, "on")
    assert not get_guild_cfg(GID).get("chess_clean")
    assert "first" in ctx.sent_embeds[-1].description

    get_guild_cfg(GID)["chess_channels"] = [CH]
    await cog.settings_chess_clean.callback(cog, ctx, "on")
    cfg = get_guild_cfg(GID)
    assert cfg["chess_clean"] is True
    menu_id = cfg["chess_menu_ids"][str(CH)]
    assert menu_id in channel.messages

    await cog.settings_chess_clean.callback(cog, ctx, "off")
    assert cfg["chess_clean"] is False
    assert menu_id not in channel.messages

    await cog.settings_chess_clean.callback(cog, ctx, "maybe")
    assert "Usage:" in ctx.sent_embeds[-1].description
