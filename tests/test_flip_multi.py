"""!flip <amount> [n] — multi-coin behavior.

Pins the parts that are easy to silently regress when refactoring:
- total cost is amount * n (charged once via shop_charge)
- each rigged-flip entry is consumed per-coin (single-use, not per command)
- net P/L and final balance reflect every coin
"""
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import src.state as _state
import src.economy as _economy
from src.gambling.flip import FlipCog, play_flip
from src.gambling.play_again import PlayAgainView

from tests.fakes.discord import FakeCtx, FakeMember, FakeGuild


class _StubBot:
    def __init__(self):
        self.user = type("U", (), {"id": 999_999_999})()


def _ctx(uid: int = 1):
    author = FakeMember(uid=uid, display_name="player")
    ctx = FakeCtx(author=author, guild=FakeGuild(gid=42))
    ctx.bot = _StubBot()
    return ctx


@pytest.mark.asyncio
async def test_flip_n_consumes_one_rigged_per_coin_and_settles_net(db, monkeypatch):
    """3 rigged flips + 2 fair losses on a 5-coin flip:
    - rigged_flips entry is consumed exactly 3 times (1 per coin, not 1 per command)
    - balance = start - 5*bet + 3 wins * 2*bet
    """
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=77)
    start = 100_000
    await _economy.add_balance(77, start)

    _state.rigged_flips[77] = 3
    # Force the non-rigged coins to lose.
    monkeypatch.setattr(random, "random", lambda: 0.99)

    bet = 1_000
    n = 5
    await cog.cmd_flip.callback(cog, ctx, amount=str(bet), n=n)

    # 3 wins out of 5: net = 3*2*bet - 5*bet = bet
    expected_balance = start - n * bet + 3 * (2 * bet)
    assert await _economy.get_balance(77) == expected_balance
    # All 3 rigged uses were consumed and the entry was removed.
    assert 77 not in _state.rigged_flips

    # Gambling event recorded the signed net (gained=bet, since net > 0),
    # keyed (guild_id, uid_str) — the ctx guild is 42.
    rec = _state.gambling_today_by_user.get((42, "77"), {})
    assert rec.get("gained") == bet
    assert rec.get("lost", 0) == 0


# ── Flip Again / 2x buttons ───────────────────────────────────────────────────
#
# A hand-typed !flip result carries two buttons: "Flip Again" (same stake) and
# "2x" (double the per-coin stake, same n and side). The dailies 🪙 claim goes
# through play_flip's default and gets none. The view's own contract is pinned
# in test_play_again_view.py.


class _FakeInteraction:
    def __init__(self, user):
        self.user = user
        self.response = SimpleNamespace(
            send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock(),
        )


def _result_views(ctx) -> list:
    return [c.kwargs["view"] for c in ctx.channel.send.call_args_list
            if c.kwargs.get("view") is not None]


@pytest.mark.asyncio
async def test_flip_offers_again_and_double_buttons(db, monkeypatch):
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=80)
    await _economy.add_balance(80, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)   # tails → heads loses

    await cog.cmd_flip.callback(cog, ctx, amount="1000")

    views = _result_views(ctx)
    assert len(views) == 1
    view = views[0]
    assert isinstance(view, PlayAgainView)
    assert view.message is not None
    assert [b.label for b in view.children] == ["Flip Again · 1,000 🪙", "2x · 2,000 🪙"]
    assert [b.stake for b in view.children] == [1000, 2000]
    view.stop()


@pytest.mark.asyncio
async def test_flip_multi_coin_buttons_show_per_coin_stake(db, monkeypatch):
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=81)
    await _economy.add_balance(81, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)

    await cog.cmd_flip.callback(cog, ctx, amount="1000", n=5)

    view = _result_views(ctx)[0]
    assert [b.label for b in view.children] == ["Flip Again · 5 × 1,000 🪙", "2x · 5 × 2,000 🪙"]
    assert [b.stake for b in view.children] == [1000, 2000]
    view.stop()


@pytest.mark.asyncio
async def test_flip_declined_bet_offers_no_buttons(db, monkeypatch):
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=82)
    await _economy.add_balance(82, 500)

    await cog.cmd_flip.callback(cog, ctx, amount="1000")

    assert _result_views(ctx) == []


@pytest.mark.asyncio
async def test_play_flip_default_has_no_buttons(db, monkeypatch):
    """play_flip's default (the dailies 🪙 claim path) attaches nothing."""
    ctx = _ctx(uid=83)
    await _economy.add_balance(83, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)

    await play_flip(ctx.author, ctx.channel, ctx.guild, 1000)

    # One result embed (a first loss also posts the biggest-loss record
    # announcement after it) and no buttons on anything.
    results = [c for c in ctx.channel.send.call_args_list
               if c.kwargs["embed"].title.startswith("🪙")]
    assert len(results) == 1
    assert _result_views(ctx) == []


@pytest.mark.asyncio
async def test_flip_double_click_flips_double_same_n_and_side(db, monkeypatch):
    """2x on a `!flip 1000 2 tails` result charges 2 × 2,000, keeps n and
    side, and offers a fresh pair scaled to the new stake."""
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=84)
    await _economy.add_balance(84, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.01)   # heads → tails loses

    await cog.cmd_flip.callback(cog, ctx, amount="1000", n=2, side="tails")
    first = _result_views(ctx)[0]
    bal_after_first = await _economy.get_balance(84)
    assert bal_after_first == 100_000 - 2 * 1000

    interaction = _FakeInteraction(ctx.author)
    await first.children[1].callback(interaction)   # 2x

    interaction.response.edit_message.assert_awaited_once_with(view=None)
    assert await _economy.get_balance(84) == bal_after_first - 2 * 2000
    views = _result_views(ctx)
    assert len(views) == 2
    assert [b.stake for b in views[1].children] == [2000, 4000]
    assert views[1].children[0].label == "Flip Again · 2 × 2,000 🪙"
    # Same side carried over: with random → heads, tails still loses. (The
    # last send is the biggest-loss record announcement, so find the result.)
    flips = [c.kwargs["embed"] for c in ctx.channel.send.call_args_list
             if c.kwargs["embed"].title.startswith("🪙 Flipped")]
    assert "0/2" in flips[-1].description
    for v in views:
        v.stop()


@pytest.mark.asyncio
async def test_flip_again_click_replays_same_stake(db, monkeypatch):
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=85)
    await _economy.add_balance(85, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)

    await cog.cmd_flip.callback(cog, ctx, amount="1000")
    first = _result_views(ctx)[0]
    bal_after_first = await _economy.get_balance(85)

    await first.children[0].callback(_FakeInteraction(ctx.author))   # Flip Again

    assert await _economy.get_balance(85) == bal_after_first - 1000
    views = _result_views(ctx)
    assert len(views) == 2
    assert [b.stake for b in views[1].children] == [1000, 2000]
    for v in views:
        v.stop()


@pytest.mark.asyncio
async def test_flip_default_sets_the_side_untyped_flips_call(db, monkeypatch):
    """`!flip default tails` makes `!flip 1000` and the dailies flip call
    tails; a typed side still wins, and `heads` goes back to the default."""
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=90)
    await _economy.add_balance(90, 100_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)   # every coin lands tails

    await cog.cmd_flip_default.callback(cog, ctx, side="t")
    assert _state.economy["users"]["90"]["flip_side"] == "tails"

    await cog.cmd_flip.callback(cog, ctx, amount="1000")
    assert await _economy.get_balance(90) == 101_000
    await play_flip(ctx.author, ctx.channel, ctx.guild, 1000)
    assert await _economy.get_balance(90) == 102_000
    await cog.cmd_flip.callback(cog, ctx, amount="1000", side="heads")
    assert await _economy.get_balance(90) == 101_000

    await cog.cmd_flip_default.callback(cog, ctx, side="heads")
    assert _state.economy["users"]["90"]["flip_side"] is None
    await cog.cmd_flip.callback(cog, ctx, amount="1000")
    assert await _economy.get_balance(90) == 100_000
    for v in _result_views(ctx):
        v.stop()


@pytest.mark.asyncio
async def test_flip_default_rejects_other_sides(db):
    cog = FlipCog(bot=_StubBot())
    ctx = _ctx(uid=91)
    await cog.cmd_flip_default.callback(cog, ctx, side="edge")
    assert ctx.sent_messages == ["Side must be `heads` or `tails`."]
    assert "flip_side" not in _state.economy["users"].get("91", {})


async def _typed(content: str, monkeypatch):
    """Run `content` through discord.py's real parsing and on_command_error;
    returns (play_flip calls, usage replies)."""
    import discord
    from discord.ext import commands
    from discord.ext.commands.view import StringView
    from src import events as _events
    import src.gambling.flip as _flip

    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    await bot.add_cog(FlipCog(bot))
    calls, sent = [], []

    async def _play(author, channel, guild, amount, n=1, side=None, **kw):
        calls.append((amount, n, side, kw["ratio"]) if kw.get("ratio") else (amount, n, side))
    monkeypatch.setattr(_flip, "play_flip", _play)
    monkeypatch.setattr(_flip, "check_game_channel", AsyncMock(return_value=False))

    author = FakeMember(uid=95, display_name="player")
    guild = FakeGuild(gid=42)
    guild.me = SimpleNamespace(id=999, display_name="bot")   # read by ctx.clean_prefix
    message = SimpleNamespace(content=content, author=author, guild=guild,
                              channel=SimpleNamespace(id=1), mentions=[], attachments=[], _state=None)
    view = StringView(content)
    ctx = commands.Context(message=message, bot=bot, view=view, prefix="!")
    view.skip_string("!")
    ctx.invoked_with = view.get_word()
    ctx.command = bot.all_commands[ctx.invoked_with]

    async def _send(msg=None, **kw):
        sent.append(msg)
    ctx.send = _send
    try:
        await ctx.command.invoke(ctx)
    except commands.UserInputError as e:
        monkeypatch.setattr(_events, "_log_command_error", lambda *a: None)
        await _events.EventsCog(bot=bot).on_command_error(ctx, e)
    return calls, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("content, expected", [
    ("!flip 50k tails", (50_000, 1, "tails")),
    ("!flip 50k", (50_000, 1, None)),
    ("!flip 50k 3", (50_000, 3, None)),
    ("!flip 50k 3 t", (50_000, 3, "tails")),
    ("!coinflip 1k h", (1_000, 1, "heads")),
    ("!flip 1:20 2k", (2_000, 1, None, 20)),
    ("!flip 2k 1:20", (2_000, 1, None, 20)),
    ("!flip 1:4 all", (1_000_000, 1, None, 4)),
])
async def test_typed_flip_forms_parse(db, monkeypatch, content, expected):
    await _economy.add_balance(95, 1_000_000)
    calls, sent = await _typed(content, monkeypatch)
    assert calls == [expected], sent


@pytest.mark.asyncio
async def test_typed_flip_usage_names_the_command_once(db, monkeypatch):
    from discord.ext import commands

    async def _bad(self, ctx, *a, **kw):
        raise commands.BadArgument("x")
    monkeypatch.setattr(commands.Group, "_parse_arguments", _bad)
    _, sent = await _typed("!flip 50k tails", monkeypatch)
    assert sent == ["❌ Usage: `!flip [amount] [n|1:ratio] [heads|tails]`"]


# ── Ratio flips (!flip 1:20 2k) ──────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("content, reply", [
    ("!flip 1:20", "Add the coins to bet"),
    ("!flip 1:1 2k", "A ratio goes from"),
    ("!flip 1:0 2k", "A ratio goes from"),
    ("!flip 1:1001 2k", "A ratio goes from"),
    ("!flip 3:4 2k", "A ratio goes from"),
    ("!flip 1:2.5 2k", "A ratio goes from"),
    ("!flip 1:20 1:20", "Please provide a positive"),
    ("!flip 1:20 2k tails", "A ratio is a single flip"),
    ("!flip 1:20 2k 5", "A ratio is a single flip"),
])
async def test_bad_ratio_forms_are_refused(db, monkeypatch, content, reply):
    await _economy.add_balance(95, 1_000_000)
    calls, sent = await _typed(content, monkeypatch)
    assert calls == [] and len(sent) == 1 and sent[0].startswith(reply), sent


@pytest.mark.asyncio
@pytest.mark.parametrize("roll, balance", [(0.0499, 10_000 - 2_000 + 40_000), (0.05, 10_000 - 2_000)])
async def test_ratio_flip_pays_20x_on_a_5_percent_roll(db, monkeypatch, roll, balance):
    ctx = _ctx(uid=96)
    await _economy.add_balance(96, 10_000)
    monkeypatch.setattr(random, "random", lambda: roll)
    await FlipCog(bot=_StubBot()).cmd_flip.callback(FlipCog(bot=_StubBot()), ctx, amount="1:20", n="2k")
    assert await _economy.get_balance(96) == balance
    view = _result_views(ctx)[0]
    assert [b.label for b in view.children] == ["Flip Again · 2,000 🪙 at 1:20", "2x · 4,000 🪙 at 1:20"]
    view.stop()


@pytest.mark.asyncio
async def test_ratio_flip_replay_keeps_the_ratio(db, monkeypatch):
    ctx = _ctx(uid=97)
    await _economy.add_balance(97, 10_000)
    rolls = iter([0.99, 0.01])
    monkeypatch.setattr(random, "random", lambda: next(rolls))
    await play_flip(ctx.author, ctx.channel, ctx.guild, 1_000, play_again=True, ratio=20)
    await _result_views(ctx)[0].children[1].callback(_FakeInteraction(ctx.author))   # 2x
    assert await _economy.get_balance(97) == 10_000 - 1_000 - 2_000 + 40_000
    for v in _result_views(ctx):
        v.stop()


@pytest.mark.asyncio
async def test_ratio_flip_records_carry_the_payout_and_the_odds(db, monkeypatch):
    from src.persistence import load_records
    ctx = _ctx(uid=98)
    await _economy.add_balance(98, 10_000)
    monkeypatch.setattr(random, "random", lambda: 0.99)
    await play_flip(ctx.author, ctx.channel, ctx.guild, 2_000, ratio=20)
    loss = (await load_records(42))["gambling_loss"]
    assert loss["value"] == 2_000
    assert _economy.format_loss_record_detail(loss) == "Flip • Bet: 2,000 🪙 • Odds: 1:20"

    _state.rigged_flips[98] = 1   # a rig wins at any odds, once
    await play_flip(ctx.author, ctx.channel, ctx.guild, 2_000, ratio=20)
    assert 98 not in _state.rigged_flips
    assert (await load_records(42))["flip"]["value"] == 40_000
