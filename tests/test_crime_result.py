"""The buttons under a finished `!steal` / `!mug` (src/crime_result.py)."""
import asyncio
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import src.state as _state
import src.cogs.economy_cog as _economy_cog
import src.economy as _economy
import src.steal_view as _steal_view
from src import property_theft as pt
from src.cogs.economy_cog import EconomyCog
from src.economy import add_balance, get_balance
from src.properties import PROPERTIES_BY_ID

from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember, FakeMessage
from tests.test_money_flows import _grant_level
from tests.test_properties import _give_property
from tests.test_property_theft import _insure

GID = 42
THIEF, VICTIM = 7_201, 7_202
PID = "movie_theater"
real_sleep = asyncio.sleep  # `stage` stubs it out


@pytest.fixture
def stage(db, monkeypatch):
    """A cog whose bot resolves its commands, and the message the result lands on."""
    async def _noop(*a, **kw):
        return None
    monkeypatch.setattr(asyncio, "sleep", _noop)
    monkeypatch.setattr(random, "randint", lambda a, b: a)

    bot = SimpleNamespace(user=SimpleNamespace(id=999))
    cog = EconomyCog(bot=bot)
    commands = {c.qualified_name: c for c in cog.walk_commands()}
    for command in commands.values():
        command.cog = cog  # add_cog does this on a real bot
    bot.get_command = commands.get

    guild = FakeGuild(gid=GID)
    thief, victim = FakeMember(uid=THIEF, display_name="thief"), FakeMember(uid=VICTIM, display_name="victim")
    guild.members.extend([thief, victim])
    ctx = FakeCtx(author=thief, guild=guild)
    ctx.bot = bot
    message = FakeMessage()
    real_send = ctx.send

    async def _send(*args, **kwargs):
        await real_send(*args, **kwargs)
        return message
    ctx.send = _send

    # A press's command replies on this ctx, not through a real channel.
    pressed = []

    def _button_context(bot, interaction, command, *, content="", mentions=()):
        new = FakeCtx(author=interaction.user, guild=guild)
        new.bot = bot
        new.message.content = content
        pressed.append(new)
        return new
    monkeypatch.setattr("src.command_menu.button_context", _button_context)
    return SimpleNamespace(cog=cog, ctx=ctx, guild=guild, victim=victim, message=message, pressed=pressed)


async def _fund(thief=100_000, victim=100_000):
    _grant_level(VICTIM, 12)
    _grant_level(THIEF, 20)
    await _economy._ensure_user(THIEF)
    await add_balance(THIEF, thief)
    await add_balance(VICTIM, victim)


def _rolls(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr(random, "random", lambda: next(it))


def _view(stage):
    return stage.message.edit.await_args.kwargs.get("view")


def _labels(stage):
    view = _view(stage)
    return [b.label for b in view.children] if view else []


def _press(stage, uid=THIEF):
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False)
    return SimpleNamespace(user=FakeMember(uid=uid, display_name="thief"), guild=stage.guild, response=response)


async def _steal(stage):
    stage.ctx.message.content = f"!steal {stage.victim.mention} 2"
    await stage.cog.cmd_steal.callback(stage.cog, stage.ctx, target=stage.victim)


async def _steal_property(stage):
    await stage.cog.cmd_steal.callback(stage.cog, stage.ctx, target=PROPERTIES_BY_ID[PID])


async def _mug(stage):
    await stage.cog.cmd_mug.callback(stage.cog, stage.ctx, target=stage.victim, amount="1k")


# ── which buttons show ───────────────────────────────────────────────────────

@pytest.mark.parametrize("rolls, labels", [
    ((0.0,), []),
    ((0.99, 0.99), ["Try again"]),
    ((0.99, 0.0), ["Jailbreak", "Bail"]),
])
async def test_wallet_steal_buttons(stage, monkeypatch, rolls, labels):
    await _fund()
    _rolls(monkeypatch, *rolls)
    await _steal(stage)
    assert _labels(stage) == labels


@pytest.mark.parametrize("rolls, labels", [
    ((0.0, 0.99), []),
    ((0.99, 0.99), ["Try again"]),
    ((0.99, 0.0), ["Jailbreak", "Bail"]),
    ((0.0, 0.0), ["Jailbreak", "Bail"]),  # robbed it, then traced by investigators
])
async def test_property_theft_buttons(stage, monkeypatch, rolls, labels):
    await _fund()
    await _give_property(VICTIM, PID)
    _state.property_owners[PID]["secured"] = True
    _insure(VICTIM)
    _rolls(monkeypatch, *rolls)
    await _steal_property(stage)
    assert pt.is_damaged(_state.property_owners[PID]) == (rolls[0] == 0.0)
    assert _labels(stage) == labels


@pytest.mark.parametrize("roll, labels", [(0.99, []), (0.0, ["Jailbreak", "Bail"])])
async def test_mug_buttons(stage, monkeypatch, roll, labels):
    await _fund()
    _rolls(monkeypatch, roll)
    await _mug(stage)
    assert _labels(stage) == labels


async def _mug_emptied_target(stage, monkeypatch):
    """The target spends everything during the animation."""
    async def _drain(*a, **kw):
        await _economy.deduct_balance(VICTIM, await get_balance(VICTIM))
    monkeypatch.setattr(_economy_cog.asyncio, "sleep", _drain)
    monkeypatch.setattr(random, "random", lambda: 0.99)
    await _mug(stage)

    async def _noop(*a, **kw):
        return None
    monkeypatch.setattr(_economy_cog.asyncio, "sleep", _noop)


# ── presses ──────────────────────────────────────────────────────────────────

async def test_steal_try_again_reopens_the_panel_on_the_same_pick(stage, monkeypatch):
    await _fund()
    _rolls(monkeypatch, 0.99, 0.99)
    await _steal(stage)
    view = _view(stage)
    before = await get_balance(THIEF)

    monkeypatch.setattr(_economy_cog, "open_steal_panel", _steal_view.open_steal_panel)
    await view.children[0].callback(_press(stage))

    panel = stage.pressed[0].sent_views[-1]
    assert (panel.target.id, panel.mode, panel.tier) == (VICTIM, "wallet", 2)
    assert await get_balance(THIEF) == before
    assert _labels(stage) == []  # the old row is gone


async def test_property_try_again_reopens_the_panel_on_that_deed(stage, monkeypatch):
    await _fund()
    await _give_property(VICTIM, PID)
    _rolls(monkeypatch, 0.99, 0.99)
    await _steal_property(stage)

    monkeypatch.setattr(_economy_cog, "open_steal_panel", _steal_view.open_steal_panel)
    await _view(stage).children[0].callback(_press(stage))

    panel = stage.pressed[0].sent_views[-1]
    assert (panel.mode, panel.pid) == ("property", PID)


async def test_a_failed_mug_retries_once_however_often_its_pressed(stage, monkeypatch):
    await _fund()
    await _mug_emptied_target(stage, monkeypatch)
    assert _labels(stage) == ["Try again"]
    button = _view(stage).children[0]
    await add_balance(VICTIM, 100_000)

    async def _yielding_edit(*a, **kw):
        await real_sleep(0)
    stage.message.edit.side_effect = _yielding_edit
    await asyncio.gather(button.callback(_press(stage)), button.callback(_press(stage)))

    assert len([c for c in stage.pressed if c.sent_embeds]) == 1
    assert await get_balance(THIEF) == 98_000  # two fees: the first mug and one retry
    assert await get_balance(VICTIM) == 99_000


async def test_try_again_on_someone_who_left_is_refused_and_keeps_the_button(stage, monkeypatch):
    await _fund()
    _rolls(monkeypatch, 0.99, 0.99)
    await _steal(stage)
    view = _view(stage)
    stage.guild.members.remove(stage.victim)

    press = _press(stage)
    await view.children[0].callback(press)

    assert "isn't in this server" in press.response.send_message.await_args.args[0]
    assert not stage.pressed and not view.is_finished()


async def test_jail_buttons_stay_until_the_player_is_out(stage, monkeypatch):
    await _fund()
    _rolls(monkeypatch, 0.0)
    await _mug(stage)
    view = _view(stage)
    jailbreak, bail = view.children

    _rolls(monkeypatch, 0.99)  # the escape fails
    await jailbreak.callback(_press(stage))
    assert "Failed Escape" in stage.pressed[0].sent_embeds[-1].title
    assert _view(stage) is view

    async def _confirm(*a, **kw):
        return True
    monkeypatch.setattr(_economy_cog, "confirm_purchase", _confirm)
    await bail.callback(_press(stage))
    assert _state.economy["users"][str(THIEF)]["jail_until"] < time.time()
    assert _view(stage) is None and view.is_finished()


async def test_only_the_thief_can_press_and_not_while_silenced(stage, monkeypatch):
    await _fund()
    _rolls(monkeypatch, 0.0)
    await _mug(stage)
    view = _view(stage)

    assert await view.interaction_check(_press(stage, uid=VICTIM)) is False
    assert await view.interaction_check(_press(stage)) is True
    _state.global_blocklist[THIEF] = {"reason": None, "banned_by": 2, "banned_at": None}
    try:
        assert await view.interaction_check(_press(stage)) is False
    finally:
        _state.global_blocklist.pop(THIEF)
