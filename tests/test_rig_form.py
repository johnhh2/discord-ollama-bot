"""`!rig` without a game or a player opens its card: a button per kind, each
with its own form. A submit runs the typed subcommand."""
import discord
import pytest

import src.gambling.slots as _slots
import src.state as _state
from src.gambling.slots import SlotsCog

from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember
from tests.test_money_flows import _StubBot

pytestmark = pytest.mark.asyncio

GID = 42
ADMIN, PLAYER = 7_301, 7_302


def _ctx():
    guild = FakeGuild(gid=GID)
    guild.members.append(FakeMember(uid=PLAYER, display_name="player"))
    return FakeCtx(author=FakeMember(uid=ADMIN, display_name="admin"), guild=guild)


def _form(monkeypatch, answer):
    seen = {}

    async def _open_forms(ctx, *, choices, **kwargs):
        seen["choices"] = {c.key: c for c in choices}
        return answer
    monkeypatch.setattr(_slots, "open_forms", _open_forms)
    return seen


def _fields(choice):
    return {f.key: f for f in choice.fields}


async def test_bare_rig_offers_a_button_per_kind_and_rigs_the_one_submitted(db, monkeypatch):
    seen = _form(monkeypatch, ("flip", {"user": [PLAYER], "qty": "5"}))
    cog = SlotsCog(bot=_StubBot())
    await cog.cmd_rig.callback(cog, _ctx())
    choices = seen["choices"]
    assert list(choices) == [kind for _, kind in _slots.RIG_KINDS]
    fields = _fields(choices["flip"])
    assert fields["user"].kind == "users" and fields["user"].required and not fields["qty"].required
    assert _state.rigged_flips[PLAYER] == 5


async def test_the_global_event_button_has_no_player_to_fill_in(db, monkeypatch):
    seen = _form(monkeypatch, None)
    cog = SlotsCog(bot=_StubBot())
    await cog.cmd_rig.callback(cog, _ctx())
    assert seen["choices"]["event"].fields == ()
    assert all(_fields(c)["user"].required for key, c in seen["choices"].items() if key not in _slots.RIG_EVERYONE)


async def test_a_subcommand_without_a_player_highlights_its_game_and_keeps_its_quantity(db, monkeypatch):
    seen = _form(monkeypatch, ("steal", {"user": [PLAYER], "qty": ""}))
    cog = SlotsCog(bot=_StubBot())
    await cog.cmd_rig_steal.callback(cog, _ctx(), None, "3")
    choices = seen["choices"]
    assert choices["steal"].style is discord.ButtonStyle.primary
    assert choices["flip"].style is discord.ButtonStyle.secondary
    assert _fields(choices["steal"])["qty"].default == "3" and _fields(choices["flip"])["qty"].default is None
    assert _state.rigged_steal[PLAYER] == 1  # the submit left quantity empty: the default


async def test_a_player_typed_with_bare_rig_is_filled_in_on_every_game(db, monkeypatch):
    seen = _form(monkeypatch, None)
    cog = SlotsCog(bot=_StubBot())
    await cog.cmd_rig.callback(cog, _ctx(), FakeMember(uid=PLAYER))
    assert _fields(seen["choices"]["slots"])["user"].defaults == (PLAYER,)


async def test_a_dismissed_form_rigs_nothing(db, monkeypatch):
    _form(monkeypatch, None)
    cog = SlotsCog(bot=_StubBot())
    await cog.cmd_rig_slots.callback(cog, _ctx(), None)
    assert PLAYER not in _state.rigged_slots
