"""Returning player gift (src/returning_gift.py) through the dailies channel."""
import asyncio
import time

import pytest

import src.state as _state
from src.cogs.settings_cog import SettingsCog
from src.config import DAILY_REWARD, RETURNING_GIFT, RETURNING_GIFT_DAYS
from src.db import with_cursor
from src.events import claim_daily
from src.gambling.scratch_view import BASE_TITLE
from src.returning_gift import GIFT_TITLE, SETTING_KEY

from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember
from tests.fakes.layout import press
from tests.test_dailies import _card_msgs, _claim_setup, _make_cog, _payload, _titles

DAY = 86_400


async def _setup(monkeypatch, days_away=RETURNING_GIFT_DAYS + 1):
    bot, guild, channel, member = await _claim_setup(monkeypatch)
    _state.economy["users"]["1"]["property_paid_at"] = time.time() - days_away * DAY
    cog = _make_cog(bot)
    bot.cogs["DailiesCog"] = cog
    return cog, guild, channel, member


def _gift_msg(channel):
    return next(m for m in channel.sent if m.embed is not None and m.embed.title == GIFT_TITLE)


async def _click(cog, member):
    await cog.on_raw_reaction_add(_payload(message_id=777, member=member))


@pytest.mark.asyncio
async def test_click_offers_the_gift_before_the_dailies(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)

    await _click(cog, member)

    assert GIFT_TITLE in _titles(channel)
    assert not _card_msgs(channel)
    user = _state.economy["users"]["1"]
    assert user["daily_date"] is None and user["balance"] == 0


@pytest.mark.asyncio
async def test_accept_pays_once_then_runs_the_dailies(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)
    await _click(cog, member)
    gift = _gift_msg(channel)

    pressed = await press(cog.bot, gift, member, guild, channel, "returninggift:")

    user = _state.economy["users"]["1"]
    assert pressed.told is None
    assert user["returning_gift"] is False
    assert user["balance"] >= RETURNING_GIFT + DAILY_REWARD
    assert user["scratch_used"] == 3
    assert BASE_TITLE in _titles(channel)
    assert gift.edit.await_args.kwargs["view"] is None
    async with with_cursor() as cur:
        await cur.execute("SELECT returning_gift FROM economy_users WHERE user_id=1")
        assert not (await cur.fetchone())[0]

    balance = user["balance"]
    again = await press(cog.bot, gift, member, guild, channel, "returninggift:")
    assert again.told == "There's no gift waiting for you."
    assert user["balance"] == balance


@pytest.mark.asyncio
async def test_a_double_press_pays_once(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)
    await _click(cog, member)
    import src.economy as _economy
    real_add = _economy.add_balance

    async def _yielding_add(*args, **kwargs):
        await asyncio.sleep(0)
        return await real_add(*args, **kwargs)

    async def _no_dailies(*args):
        return None
    monkeypatch.setattr("src.economy.add_balance", _yielding_add)
    monkeypatch.setattr(cog, "_run_dailies", _no_dailies)
    gift = _gift_msg(channel)
    await asyncio.gather(*(press(cog.bot, gift, member, guild, channel, "returninggift:") for _ in range(2)))

    assert _state.economy["users"]["1"]["balance"] == RETURNING_GIFT


@pytest.mark.asyncio
async def test_only_the_returning_player_can_accept(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)
    await _click(cog, member)

    other = FakeMember(uid=2, display_name="other")
    pressed = await press(cog.bot, _gift_msg(channel), other, guild, channel, "returninggift:")

    assert pressed.told == "This gift isn't yours."
    assert _state.economy["users"]["1"]["returning_gift"] is True


@pytest.mark.asyncio
async def test_a_recent_or_first_claim_gets_no_gift(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch, days_away=RETURNING_GIFT_DAYS - 1)
    await _click(cog, member)
    assert GIFT_TITLE not in _titles(channel)
    assert _card_msgs(channel)

    user = _state.economy["users"]["1"]
    user.update(daily_date=None, property_paid_at=0.0, last_daily=0.0, scratch_used=0, scratch_day=None)
    channel.sent.clear()
    await _click(cog, member)
    assert GIFT_TITLE not in _titles(channel)


@pytest.mark.asyncio
async def test_an_earlier_auto_daily_keeps_the_gift_waiting(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)

    assert await claim_daily(member) is not None   # e.g. the auto-daily on a chat message
    assert _state.economy["users"]["1"]["returning_gift"] is True

    await _click(cog, member)
    await press(cog.bot, _gift_msg(channel), member, guild, channel, "returninggift:")

    user = _state.economy["users"]["1"]
    assert user["returning_gift"] is False
    assert user["balance"] >= RETURNING_GIFT + DAILY_REWARD


@pytest.mark.asyncio
async def test_the_global_switch_turns_it_off_everywhere(db, monkeypatch):
    cog, guild, channel, member = await _setup(monkeypatch)
    await _click(cog, member)
    gift = _gift_msg(channel)

    settings = SettingsCog(bot=cog.bot)
    ctx = FakeCtx(author=FakeMember(uid=9, administrator=True), guild=FakeGuild(gid=77))
    await settings.settings_returning_gift.callback(settings, ctx, "off")
    assert _state.bot_settings[SETTING_KEY] == "off"

    pressed = await press(cog.bot, gift, member, guild, channel, "returninggift:")
    assert pressed.told == "There's no gift waiting for you."
    channel.sent.clear()
    await _click(cog, member)
    assert GIFT_TITLE not in _titles(channel)
    assert _state.economy["users"]["1"]["balance"] < RETURNING_GIFT

    await settings.settings_returning_gift.callback(settings, ctx, "on")
    assert _state.bot_settings[SETTING_KEY] == "on"
