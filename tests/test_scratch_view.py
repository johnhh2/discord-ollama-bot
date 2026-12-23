"""Scratchoffs revealed by button (`!daily instant off`), and the ⚙️ panel.

The bets and the lottery ticket under a finished day are covered from the
dailies claim in test_dailies.py.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.components import _component_factory
from discord.ui.view import ViewStore

import src.economy as _economy
import src.persistence as _persistence
import src.state as _state
from src.config import DAILY_REWARD
from src.dailies import DAILIES_MESSAGE_TTL, release_dailies_message
from src.dailies_settings import SETTINGS, DailySettingsView
from src.gambling.scratch_day import get_day, open_cards
from src.gambling.scratch_view import BASE_TITLE, BONUS_TITLE, SCRATCH_ITEMS, ScratchButton
from src.gambling.scratchoff import play_scratchoffs

from tests.fakes.discord import FakeGuild, FakeMember
from tests.fakes.layout import (
    FakePress, button_ids, card_lines, layout_text, layout_titles, partial_messageable, press,
)

TODAY = "2026-05-02"
UID = 1
GID = 42
DAILIES = 500


class _Channel:
    def __init__(self, ch_id: int = DAILIES):
        self.id = ch_id
        self.messages: dict = {}
        self.sent: list = []

    async def send(self, content=None, *, embed=None, view=None, **kwargs):
        msg = SimpleNamespace(id=9000 + len(self.messages), content=content, embed=embed, view=view,
                              kwargs=kwargs, delete=AsyncMock(), edit=AsyncMock())
        self.messages[msg.id] = msg
        self.sent.append(msg)
        return msg


class _Bot:
    def __init__(self, channel):
        self.user = SimpleNamespace(id=999, display_name="Bot")
        self.cogs: dict = {}
        self._channel = channel

    def get_command(self, name):
        return SimpleNamespace(name=name, qualified_name=name)

    def get_cog(self, name):
        return self.cogs.get(name)

    def get_partial_messageable(self, ch_id, *, guild_id=None):
        return partial_messageable(self._channel)


def _pin_today(monkeypatch, today):
    for module in ("scratchoff", "scratch_view"):
        monkeypatch.setattr(f"src.gambling.{module}._ct_today", lambda: today)


@pytest.fixture
async def table(db, monkeypatch):
    """A player who reveals cards by hand, in the dailies channel, with two
    bonus cards. Every card is a one-match (100 🪙)."""
    _pin_today(monkeypatch, TODAY)
    monkeypatch.setattr("src.gambling.scratch_day.scratchoff_daily_cap", lambda uid: 5)
    draws = {"n": 0}

    def _choices(pop, k):
        draws["n"] += 1
        return [pop[0]] * k if draws["n"] == 1 else [pop[0], pop[1], pop[1], pop[1]]
    monkeypatch.setattr("src.gambling.scratch_day.random.choices", _choices)

    await _economy._ensure_user(UID)
    user = _state.economy["users"][str(UID)]
    user.update(daily_instant=False, scratchoff_seen_rewards=True)
    _state.guild_settings[str(GID)] = {"dailies_channel": DAILIES}
    channel = _Channel()
    t = SimpleNamespace(bot=_Bot(channel), channel=channel, guild=FakeGuild(gid=GID), user=user,
                        member=FakeMember(uid=UID, display_name="player"))
    t.play = lambda **kw: play_scratchoffs(t.bot, t.member, t.channel, t.guild, **kw)
    t.press = lambda msg, prefix, who=None: press(t.bot, msg, who or t.member, t.guild, t.channel, prefix)
    return t


def _claim(total=DAILY_REWARD, prop_rev=0):
    return SimpleNamespace(total=total, prop_rev=prop_rev, text="Daily coins ready!", embed=object())


def _card_id(idx) -> str:
    return f"scratch:{UID}:{TODAY}:{idx}"


def _cards_sent(table) -> list:
    return [m for m in table.channel.sent if m.view is not None]


# ── revealing ────────────────────────────────────────────────────────────────

async def test_nothing_is_drawn_or_paid_until_pressed(table):
    await table.play(claim=_claim())

    msg, = _cards_sent(table)
    # One message; each group keeps its own heading and card numbers.
    assert layout_titles(msg.view) == [BASE_TITLE, BONUS_TITLE]
    assert card_lines(msg.view) == ["**Card 1:**", "**Card 2:**", "**Card 3:**", "**Card 1:**", "**Card 2:**"]
    text = layout_text(msg.view)
    assert text.index(BASE_TITLE) < text.index("Daily Goal") < text.index("---\n### " + BONUS_TITLE)
    assert text.count("Daily Goal") == 1
    # Scratch all is under the cards, and no bet shows yet.
    assert button_ids(msg.view) == [_card_id(0), _card_id(1), _card_id(2), _card_id(3), _card_id(4), _card_id("all")]
    assert table.user["scratch_used"] == 0 and table.user["balance"] == 0
    # A V2 message's text would ping a mention in the player's name.
    assert msg.kwargs["allowed_mentions"].users is False


async def test_a_press_reveals_and_pays_only_its_card(table):
    await table.play()
    msg, = _cards_sent(table)

    done = await table.press(msg, _card_id(1))

    assert card_lines(done.view) == [
        "**Card 1:**", "**Card 2:** 🍒 🍋 🍋 🍋 (⭐ 1 Match! +100 🪙)", "**Card 3:**", "**Card 1:**", "**Card 2:**",
    ]
    assert button_ids(done.view) == [_card_id(0), _card_id(2), _card_id(3), _card_id(4), _card_id("all")]
    assert "Left to scratch: 4" in layout_text(done.view)
    assert table.user["balance"] == 100 and table.user["scratch_used"] == 1
    msg.edit.assert_not_awaited()  # the press edits its own message


async def test_bets_show_under_the_cards_once_all_are_revealed(table):
    await table.play(claim=_claim())
    msg, = _cards_sent(table)
    for idx in (3, 4, 0, 1):
        pressed = await table.press(msg, _card_id(idx))
        assert not any(cid.startswith("scratchbet:") for cid in button_ids(pressed.view))

    last = await table.press(msg, _card_id(2))

    stake = DAILY_REWARD + 500
    assert button_ids(last.view) == [f"scratchbet:{UID}:{TODAY}:{kind}:{stake}" for kind in ("flip", "slots", "race")]
    assert layout_titles(last.view) == [BASE_TITLE, BONUS_TITLE]


async def test_without_bonus_cards_there_is_no_bonus_heading(table, monkeypatch):
    monkeypatch.setattr("src.gambling.scratch_day.scratchoff_daily_cap", lambda uid: 3)
    await table.play()
    msg, = _cards_sent(table)
    assert layout_titles(msg.view) == [BASE_TITLE]
    assert button_ids(msg.view)[-1] == _card_id("all")
    done = await table.press(msg, _card_id("all"))
    assert all(cid.startswith("scratchbet:") and cid.endswith(":300") for cid in button_ids(done.view))


async def test_scratch_all_reveals_the_rest(table):
    await table.play()
    msg, = _cards_sent(table)
    await table.press(msg, _card_id(0))
    done = await table.press(msg, _card_id("all"))
    assert table.user["balance"] == 500 and table.user["scratch_used"] == 5
    assert layout_titles(done.view) == [BASE_TITLE, BONUS_TITLE]
    assert not any(cid.startswith("scratch:") for cid in button_ids(done.view))
    assert "**player** won **500** 🪙!" in layout_text(done.view)


async def test_double_presses_pay_once(table, monkeypatch):
    await table.play()
    msg, = _cards_sent(table)
    import src.gambling.scratchoff as _scratchoff
    real = _scratchoff.add_balance

    async def _yielding(*args, **kwargs):
        await asyncio.sleep(0)
        return await real(*args, **kwargs)
    monkeypatch.setattr("src.gambling.scratchoff.add_balance", _yielding)

    await asyncio.gather(*(table.press(msg, _card_id(0)) for _ in range(3)),
                         table.press(msg, _card_id("all")), table.press(msg, _card_id("all")))

    assert table.user["balance"] == 500
    assert table.user["scratch_used"] == 5


async def test_double_bets_stake_once(table, monkeypatch):
    await table.play()
    msg, = _cards_sent(table)
    msg.view = (await table.press(msg, _card_id("all"))).view
    played = []

    async def _flip(member, channel, guild, stake, record_exclude=0):
        played.append(stake)

    async def _yielding_save(*args, **kwargs):
        await asyncio.sleep(0)
    monkeypatch.setattr("src.gambling.scratch_view.play_flip", _flip)
    monkeypatch.setattr("src.gambling.scratch_view.save_economy", _yielding_save)

    bet = f"scratchbet:{UID}:{TODAY}:flip"
    await asyncio.gather(table.press(msg, bet), table.press(msg, bet))
    assert played == [500]


async def test_bet_needs_the_coins_and_the_amount_shown(table, monkeypatch):
    await table.play(claim=_claim(600, 100))
    msg, = _cards_sent(table)
    msg.view = (await table.press(msg, _card_id("all"))).view
    flip = AsyncMock()
    monkeypatch.setattr("src.gambling.scratch_view.play_flip", flip)
    bet = f"scratchbet:{UID}:{TODAY}:flip"

    # The claim's coins were never credited here, so the wallet has only the 500 won.
    short = await table.press(msg, bet)
    assert "you have **500 🪙**" in short.told

    # Opting property revenue in changes the stake under the button.
    table.user.update(balance=5_000, daily_gamble_property=True)
    changed = await table.press(msg, bet)
    assert "updated the buttons" in changed.told
    assert f"{bet}:1100" in button_ids(changed.view)
    flip.assert_not_awaited()

    msg.view = changed.view
    await table.press(msg, bet)
    assert flip.await_args.args[3] == 1_100 and flip.await_args.kwargs == {"record_exclude": 100}
    assert get_day(UID, TODAY)["stake"] == get_day(UID, TODAY)["prop"] == 0


# ── who can press, and when ──────────────────────────────────────────────────

async def test_refused_presses_reveal_nothing(table, monkeypatch):
    await table.play()
    base, = _cards_sent(table)

    other = await table.press(base, _card_id(0), FakeMember(uid=2))
    assert "Not your scratchoffs" in other.told

    _state.blocklist[(GID, UID)] = {"reason": None, "banned_by": 2, "banned_at": None}
    assert (await table.press(base, _card_id(0))).told is None
    _state.blocklist.clear()

    cfg = _state.guild_settings[str(GID)]
    cfg["features"] = {"gambling": False}
    assert "Gambling" in (await table.press(base, _card_id(0))).told
    cfg["features"] = {}

    # The dailies channel needn't be a game channel, but any other one must.
    cfg["game_channels"] = [777]
    cfg["dailies_channel"] = 1
    assert "isn't allowed" in (await table.press(base, _card_id(0))).told

    cfg["dailies_channel"] = DAILIES
    _pin_today(monkeypatch, "2026-05-03")
    assert "expired" in (await table.press(base, _card_id(0))).told

    assert table.user["scratch_used"] == 0 and table.user["balance"] == 0


async def test_day_rolling_over_during_the_press_reveals_nothing(table, monkeypatch):
    await table.play()
    base, = _cards_sent(table)
    interaction = FakePress(table.bot, base, table.member, table.guild, table.channel)
    interaction.response.defer = AsyncMock(side_effect=lambda: _pin_today(monkeypatch, "2026-05-03"))
    await ScratchButton(UID, TODAY, "0").callback(interaction)
    assert table.user["scratch_used"] == 0


async def test_a_redraw_that_outlives_its_day_leaves_the_new_one_alone(table, monkeypatch):
    tomorrow = "2026-05-03"
    await table.play()
    _pin_today(monkeypatch, tomorrow)
    table.user["daily_instant"] = True
    await table.play()
    new_day = table.user["scratch_day"]

    assert open_cards(UID, TODAY) == []

    assert table.user["scratch_day"] is new_day and new_day["day"] == tomorrow
    assert table.user["scratch_date"] == tomorrow and table.user["scratch_used"] == 5
    assert open_cards(UID, tomorrow) == []


async def test_the_reward_stays_on_top_through_presses_and_reposts(table):
    await table.play(claim=_claim())
    msg, = _cards_sent(table)
    top = "### 🪙 Daily Reward\nDaily coins ready!\n---\n### " + BASE_TITLE
    assert layout_text(msg.view).startswith(top)
    assert layout_text(msg.view).count("Daily Reward") == 1

    pressed = await table.press(msg, _card_id(0))
    assert layout_text(pressed.view).startswith(top)

    await table.play()
    new_msg, = _cards_sent(table)[1:]
    assert layout_text(new_msg.view).startswith(top)
    assert len(table.channel.sent) == 2  # only ever the cards

    _state.economy["users"].clear()
    await _persistence.init_db_state()
    after_restart = await table.press(new_msg, _card_id(1))
    assert layout_text(after_restart.view).startswith(top)


async def test_reward_is_posted_alone_when_there_are_no_cards_to_show(table):
    table.user.update(scratch_date=TODAY, scratch_used=5)  # used before the day's record existed
    claim = _claim()
    await table.play(claim=claim)
    assert table.channel.sent[0].embed is claim.embed
    assert not _cards_sent(table)


# ── typed !scratches ─────────────────────────────────────────────────────────

async def _type(table, monkeypatch, text: str, *, author=None):
    """Send `text` through the real on_message, with process_commands running
    the real !scratches."""
    import src.events as _events
    from src.gambling.scratchoff import ScratchoffCog
    from tests.fakes.discord import FakeCtx
    monkeypatch.setattr("src.events._ct_today", lambda: TODAY)
    monkeypatch.setattr(_events, "_grant_xp", AsyncMock(return_value=(0, False)))
    author = author or table.member
    ctx = FakeCtx(author=author, guild=table.guild, channel=table.channel)
    ctx.bot = table.bot

    async def _process(message):
        if text.lower().startswith("!scratch"):
            await ScratchoffCog.cmd_scratches.callback(None, ctx)
    table.bot.process_commands = _process
    message = SimpleNamespace(content=text, author=author, guild=table.guild, channel=table.channel,
                              mentions=[], attachments=[], reference=None, id=1)
    cog = _events.EventsCog(table.bot)
    monkeypatch.setattr(cog, "_handle_ai_routing", table.bot.process_commands)
    await cog.on_message(message)
    return ctx


async def test_first_scratches_of_the_day_shows_the_reward_and_bets_it(table, monkeypatch):
    table.user["daily_instant"] = True
    await _type(table, monkeypatch, "!Scratch 3")

    msg, = _cards_sent(table)
    # Whatever else was posted (a record), the reward isn't a message of its own.
    assert "🪙 Daily Reward" not in [m.embed.title for m in table.channel.sent if m.embed is not None]
    assert layout_text(msg.view).startswith("### 🪙 Daily Reward\n")
    assert table.user["daily_date"] == TODAY
    assert table.user["balance"] == DAILY_REWARD + 500
    assert f"scratchbet:{UID}:{TODAY}:flip:{DAILY_REWARD + 500}" in button_ids(msg.view)


async def test_scratches_after_another_command_still_shows_the_reward_and_bets_it(table, monkeypatch):
    table.user["daily_instant"] = True
    await _type(table, monkeypatch, "!balance")
    assert not table.channel.sent
    assert table.user.get("daily_date") is None and table.user["balance"] == 0

    await _type(table, monkeypatch, "!scratches")
    msg, = _cards_sent(table)
    assert layout_text(msg.view).startswith("### 🪙 Daily Reward\n")
    assert f"scratchbet:{UID}:{TODAY}:flip:{DAILY_REWARD + 500}" in button_ids(msg.view)


async def test_refused_scratches_claims_nothing(table, monkeypatch):
    monkeypatch.setattr("src.gambling.scratchoff.check_game_channel", AsyncMock(return_value=True))
    await _type(table, monkeypatch, "!scratches")
    assert not table.channel.sent
    assert table.user.get("daily_date") is None and table.user["balance"] == 0


async def test_two_quick_first_scratches_claim_and_pay_once(table, monkeypatch):
    table.user["daily_instant"] = True
    real = _economy.save_economy

    async def _yielding_save(*args, **kwargs):
        await asyncio.sleep(0)
        return await real(*args, **kwargs)
    monkeypatch.setattr("src.economy.save_economy", _yielding_save)

    await asyncio.gather(*(_type(table, monkeypatch, "!scratches") for _ in range(2)))

    assert table.user["balance"] == DAILY_REWARD + 500
    assert get_day(UID, TODAY)["stake"] == DAILY_REWARD + 500
    # Whichever ran first, the reward is on the cards.
    assert get_day(UID, TODAY)["reward"]
    assert "🪙 Daily Reward" not in [m.embed.title for m in table.channel.sent if m.embed is not None]


async def test_typed_scratches_buys_the_ticket_with_autoticket_on(table, monkeypatch):
    from src.cogs.lottery_cog import DAILY_TICKET_PRICE
    from tests.test_dailies import _add_lottery_cog
    _add_lottery_cog(table.bot, monkeypatch, TODAY)
    _state.guild_settings[str(GID)]["lottery_channel"] = 600
    table.user.update(daily_instant=True, daily_ticket_auto=True, balance=5_000)

    await _type(table, monkeypatch, "!scratches")

    msg, = _cards_sent(table)
    assert table.user["balance"] == 5_000 + DAILY_REWARD + 500 - DAILY_TICKET_PRICE
    assert layout_text(msg.view).splitlines()[-1].startswith("🎟️ Bought today's lottery ticket")
    assert not any(cid.startswith("scratchticket:") for cid in button_ids(msg.view))


async def test_another_bots_scratches_claims_no_daily(table, monkeypatch):
    other = FakeMember(uid=UID)
    other.bot = True
    await _type(table, monkeypatch, "!scratches", author=other)
    assert _cards_sent(table)
    assert table.user.get("daily_date") is None and table.user["balance"] == 0


# ── reposting, restarts and settings changes ─────────────────────────────────

async def test_reposting_replaces_the_message_and_stale_copies_pay_nothing(table):
    await table.play()
    old, = _cards_sent(table)
    await table.press(old, _card_id(0))

    await table.play()

    new, = _cards_sent(table)[1:]
    old.delete.assert_awaited_once()
    assert card_lines(new.view)[0].endswith("(⭐ 1 Match! +100 🪙)")
    stale = await table.press(old, _card_id(0))
    assert table.user["balance"] == 100
    assert button_ids(stale.view)[:2] == [_card_id(1), _card_id(2)]
    # A press on an old copy brings the day's own message up to date too.
    assert button_ids(new.edit.await_args.kwargs["view"]) == button_ids(stale.view)


async def test_a_day_saved_with_two_messages_is_reposted_as_one(table):
    """A day posted before the groups shared a message keeps one per group."""
    await table.play()
    old_base, = _cards_sent(table)
    old_bonus = await table.channel.send(content="bonus")
    day = get_day(UID, TODAY)
    day["messages"] = {
        group: {"guild": GID, "channel": DAILIES, "message": m.id, "goal": group == "base"}
        for group, m in (("base", old_base), ("bonus", old_bonus))
    }
    del day["message"]

    await table.play()

    old_base.delete.assert_awaited_once()
    old_bonus.delete.assert_awaited_once()
    assert "messages" not in day and day["message"]["message"] == _cards_sent(table)[-1].id


async def test_turning_instant_on_reveals_what_was_left(table):
    await table.play()
    base, = _cards_sent(table)
    await table.press(base, _card_id(0))
    table.user["daily_instant"] = True
    await table.play()
    assert table.user["balance"] == 500
    assert open_cards(UID, TODAY) == []


async def test_the_day_survives_a_restart(table):
    await table.play(claim=_claim())
    base, = _cards_sent(table)
    await table.press(base, _card_id(1))
    before = get_day(UID, TODAY)

    _state.economy["users"].clear()
    await _persistence.init_db_state()

    user = _state.economy["users"][str(UID)]
    assert user["daily_instant"] is False
    assert get_day(UID, TODAY) == before
    assert open_cards(UID, TODAY) == [0, 2, 3, 4]
    await table.press(base, _card_id(1))
    assert user["balance"] == 100
    await table.press(base, _card_id(0))
    assert user["balance"] == 200


async def test_selling_a_bonus_artifact_cannot_add_cards(table, monkeypatch):
    """Revealing the bonus cards first, then dropping to the base cap, leaves
    one attempt, not all three base cards."""
    await table.play()
    msg, = _cards_sent(table)
    await table.press(msg, _card_id(3))
    await table.press(msg, _card_id(4))
    monkeypatch.setattr("src.gambling.scratch_day.scratchoff_daily_cap", lambda uid: 3)
    assert open_cards(UID, TODAY) == [0]


async def test_daily_reset_keeps_a_day_already_started(table, monkeypatch):
    await table.play()
    monkeypatch.setattr("src.economy._ct_today", lambda: TODAY)
    await _economy.do_daily_reset()
    assert table.user["scratch_day"]["day"] == TODAY
    monkeypatch.setattr("src.economy._ct_today", lambda: "2026-05-03")
    await _economy.do_daily_reset()
    assert table.user["scratch_day"] is None


# ── the dailies channel's cleanup ────────────────────────────────────────────

async def test_unfinished_cards_are_kept_then_released(table, monkeypatch):
    released = []
    monkeypatch.setattr("src.gambling.scratch_view.release_dailies_message",
                        lambda bot, gid, cid, mid: released.append((gid, cid, mid)))
    await table.play()
    msg, = _cards_sent(table)
    assert _state.guild_settings[str(GID)]["dailies_keep_ids"] == [msg.id]

    await table.press(msg, _card_id(0))
    assert released == []
    await table.press(msg, _card_id("all"))
    assert released == [(GID, DAILIES, msg.id)]


async def test_release_waits_before_deleting(table, monkeypatch):
    cfg = _state.guild_settings[str(GID)]
    msg = await table.channel.send(content="cards")
    cfg["dailies_keep_ids"] = [msg.id, 1234]
    slept = []
    real_sleep = asyncio.sleep

    async def _sleep(secs):
        slept.append((secs, list(cfg["dailies_keep_ids"])))
        await real_sleep(0)
    monkeypatch.setattr("src.dailies.asyncio.sleep", _sleep)

    release_dailies_message(table.bot, GID, DAILIES, msg.id)
    release_dailies_message(table.bot, None, DAILIES, msg.id)  # a DM has no channel to clean
    for _ in range(5):
        await real_sleep(0)

    # Still kept while it waits, so the sweep can't take it early.
    assert slept[0] == (DAILIES_MESSAGE_TTL, [msg.id, 1234])
    msg.delete.assert_awaited_once()
    assert cfg["dailies_keep_ids"] == [1234]


# ── through discord.py itself ────────────────────────────────────────────────

async def test_buttons_dispatch_from_a_raw_message_after_a_restart(table, monkeypatch):
    """A fresh ViewStore knows only the registered classes. It has to find
    the button inside a Section or row of the message Discord sends back."""
    await table.play()
    msg, = _cards_sent(table)
    store = ViewStore(SimpleNamespace())
    store.add_dynamic_items(*SCRATCH_ITEMS)

    async def _click(message, custom_id):
        raw = [_component_factory(c) for c in message.view.to_components()]
        sent = SimpleNamespace(id=message.id, components=raw, flags=SimpleNamespace(components_v2=True))
        interaction = FakePress(table.bot, sent, table.member, table.guild, table.channel)
        interaction.data = {"custom_id": custom_id, "component_type": 2}
        factory, match = next((cls, m) for pattern, cls in store._dynamic_items.items()
                              if (m := pattern.fullmatch(custom_id)))
        await store.schedule_dynamic_item_call(2, factory, interaction, custom_id, match)
        return interaction

    await _click(msg, _card_id(1))
    assert table.user["balance"] == 100
    done = await _click(msg, _card_id("all"))
    assert table.user["balance"] == 500

    flip = AsyncMock()
    monkeypatch.setattr("src.gambling.scratch_view.play_flip", flip)
    msg.view = done.view
    await _click(msg, f"scratchbet:{UID}:{TODAY}:flip:500")
    assert flip.await_args.args[3] == 500


# ── ⚙️ panel ─────────────────────────────────────────────────────────────────

async def test_settings_panel_runs_the_typed_commands(table):
    from src.cogs.economy_cog import EconomyCog
    cog = EconomyCog(bot=table.bot)
    commands = {"daily instant": cog.cmd_daily_instant, "daily property": cog.cmd_daily_property,
                "daily tickets": cog.cmd_daily_tickets, "daily autoticket": cog.cmd_daily_autoticket}
    for command in commands.values():
        command.cog = cog  # add_cog would
    table.bot.get_command = commands.get
    view = DailySettingsView(table.bot, table.member)
    shown = {}

    async def _edit(**kwargs):
        shown.update(kwargs)
    interaction = SimpleNamespace(
        id=1, user=table.member, guild=table.guild, channel=table.channel,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), edit_original_response=_edit,
    )

    picks = ["daily instant|on", "daily property|on", "daily tickets|off", "daily autoticket|on"]
    assert [o.value for o in view.children[0].options] == picks
    for value in picks:
        view.children[0]._values = [value]
        await view.pick(interaction, *value.split("|"))

    assert table.user["daily_instant"] is True and table.user["daily_gamble_property"] is True
    assert table.user["daily_ticket_everywhere"] is False and table.user["daily_ticket_auto"] is True
    assert [o.value for o in view.children[0].options] == [
        "daily instant|off", "daily property|off", "daily tickets|on", "daily autoticket|off",
    ]
    assert shown["embed"].fields[0].name == "🛒 Automatic Lottery Ticket"
    assert table.channel.sent == []  # replies land in the panel

    interaction.user = FakeMember(uid=2)
    assert await view.interaction_check(interaction) is False
    view.stop()


def test_settings_fit_the_dropdown():
    for s in SETTINGS:
        assert len(s.on) <= 100 and len(s.off) <= 100
