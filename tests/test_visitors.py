"""Daily visitors (src/visitors.py): the roll on a dailies click, the prompt
and its two buttons, every outcome, and `!rig visitor`."""
import asyncio
import datetime
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import src.state as _state
import src.visitors as visitors
from src import global_events as ge
from src.cogs.economy_cog import EconomyCog
from src.cogs.visitors_cog import VisitorsCog
from src.config import DAILY_REWARD
from src.economy import _ensure_user, get_balance, get_savings_value
from src.events import claim_daily, post_daily_claim
from src.features import disabled_feature_for, set_feature
from src.gambling.slots import SlotsCog
from src.properties import PROPERTIES_BY_ID, gamble_outcome
from src.property_theft import is_damaged, repair_split
from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember
from tests.test_properties import _give_property

pytestmark = pytest.mark.asyncio

GID, UID = 42, 9_001
DAY = 86_400
PID = "lemonade_stand"


class _Channel:
    """A channel whose sends come back as messages with ids and an `edit`."""

    def __init__(self, cid: int = 600, guild=None):
        self.id, self.guild = cid, guild
        self.sent: list = []
        self._next = 9_100

    async def send(self, content=None, *, embed=None, view=None, **kwargs):
        self._next += 1
        msg = SimpleNamespace(id=self._next, content=content, embed=embed, view=view, edit=AsyncMock())
        self.sent.append(msg)
        return msg

    def get_partial_message(self, mid: int):
        return next(m for m in self.sent if m.id == mid)


class _Rng:
    """`random()` is fixed; scenarios keep their sorted order; picks take the first."""

    def __init__(self, value: float = 0.0, roll: int = 20):
        self.value, self.roll = value, roll

    def random(self):
        return self.value

    def sample(self, seq, k):
        return list(seq)[:k]

    def choice(self, seq):
        return seq[0]

    def randint(self, low, high):
        return self.roll


@pytest.fixture(autouse=True)
def _visitors_on():
    _state.bot_settings[visitors.SETTING] = "on"


async def _player(wallet: int = 40_000, savings: int = 100_000, uid: int = UID):
    await _ensure_user(uid)
    user = _state.economy["users"][str(uid)]
    user["balance"] = wallet
    user["savings"] = [{"amount": savings, "deposited_at": time.time()}] if savings else []
    return FakeMember(uid=uid, display_name="player")


def _insure(kind: str, tier: str, uid: int = UID):
    store = _state.insurance if kind == "personal" else _state.property_insurance
    store[uid] = {"expires_at": time.time() + DAY, "protected_from": [], "tier": tier}


def _ctx(member, channel=None):
    guild = FakeGuild(gid=GID)
    guild.members.append(member)
    return FakeCtx(author=member, guild=guild, channel=channel or _Channel(guild=guild))


def _dailies(channel, gid: int = GID):
    """Make `channel` the guild's dailies channel, where a 🗓️ click lands."""
    _state.guild_settings.setdefault(str(gid), {})["dailies_channel"] = channel.id
    return FakeGuild(gid=gid)


async def _click(member, rng=None, channel=None):
    """The visitors' part of a 🗓️ click in the guild's dailies channel."""
    channel = channel or _Channel()
    await visitors.dailies_click(member, channel, _dailies(channel), rng or _Rng())
    return channel


def _force(monkeypatch, kind: str):
    monkeypatch.setattr("src.stranger.draw", lambda offer, rng=None: next(r for r in offer.rows if r.kind == kind))


def _give_offer(key: str, uid: int = UID) -> dict:
    offer = visitors.build_offer(uid, key, GID, _Rng())
    visitors.record(uid)["offer"] = offer
    return offer


def _row(offer: dict, kind: str):
    return visitors._row(offer, kind)


def _text(ctx) -> str:
    return ctx.sent_embeds[-1].description


# ── the roll ─────────────────────────────────────────────────────────────────

async def test_one_roll_in_visitor_odds_brings_a_visitor(db):
    await _player()
    await _player(uid=UID + 1)
    assert visitors.roll(UID, GID, _Rng(1 / visitors.VISITOR_ODDS)) is None
    offer = visitors.roll(UID + 1, GID, _Rng(1 / visitors.VISITOR_ODDS - 0.001))
    assert offer["scenario"] == "auditor"                    # first in sorted order
    assert visitors.pending(UID + 1) is offer


async def test_a_player_gets_one_roll_a_gameplay_day(db):
    await _player()
    assert visitors.roll(UID, GID, _Rng(0.99)) is None       # nobody came, and the day's roll is spent
    assert visitors.roll(UID, GID, _Rng()) is None
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    assert visitors.roll(UID, GID, _Rng()) is None           # Visitor Day gives no second one
    rec = visitors.record(UID)
    rec["rolled"] = (datetime.date.fromisoformat(rec["rolled"]) - datetime.timedelta(days=1)).isoformat()
    assert visitors.roll(UID, GID, _Rng()) is not None


async def test_a_roll_never_replaces_a_visitor_still_waiting(db):
    await _player()
    waiting = _give_offer("auditor")                         # sent by `!rig visitor … now` before the day's click
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    assert visitors.roll(UID, GID, _Rng()) is None
    assert visitors.pending(UID) is waiting and "rolled" not in visitors.record(UID)


async def test_no_visitor_while_switched_off_or_where_gambling_is_off(db):
    await _player()
    set_feature(GID, "gambling", False)
    assert visitors.roll(UID, GID, _Rng()) is None
    assert "rolled" not in visitors.record(UID)              # that roll waits for a server that allows it
    assert disabled_feature_for("visitor", GID).key == "gambling"
    set_feature(GID, "gambling", True)
    _state.bot_settings[visitors.SETTING] = "off"
    assert visitors.roll(UID, GID, _Rng()) is None
    assert visitors.pending(UID) is None


async def test_visitor_day_makes_the_roll_certain(db):
    await _player()
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    assert visitors.roll(UID, GID, _Rng(0.99)) is not None


async def test_visitor_day_cant_run_while_visitors_are_switched_off(db):
    _state.bot_settings[visitors.SETTING] = "off"
    rng = random.Random(3)
    assert "visitors" not in {ge.roll(rng) for _ in range(5_000)}
    with pytest.raises(ValueError):
        await ge.set_today("visitors")
    _state.bot_settings.update({ge.DAY_KEY: ge._day(None), ge.EVENT_KEY: "visitors"})
    assert ge.current() is None
    _state.bot_settings[visitors.SETTING] = "on"
    assert ge.current().key == "visitors"


async def test_a_broke_player_only_ever_finds_the_briefcase(db):
    await _player(wallet=0, savings=0)
    assert visitors.build_offer(UID, "stranger", GID, _Rng()) is None
    assert visitors.build_offer(UID, "auditor", GID, _Rng()) is None
    offer = visitors.roll(UID, GID, _Rng())
    assert offer["scenario"] == "briefcase"                  # free to take part
    assert visitors.refusal(UID, offer, visitors.GAMBLE) is None


async def test_an_offer_fixes_its_amounts_its_deed_and_the_tiers_that_cover_it(db):
    await _player()
    await _give_property(UID, PID)
    _insure("personal", "standard")
    offer = visitors.build_offer(UID, "stranger", GID, _Rng())
    assert offer["tiers"] == {"personal": "standard", "property": None}
    assert offer["pid"] == PID and _row(offer, "damage").loss > 0
    assert _row(offer, "wallet_theft").loss == 4_000 and _row(offer, "savings_theft").loss == 10_000
    assert offer["price"] >= 100 and offer["message"] is None
    assert _row(offer, "consumable") is None                 # until the consumables exist


async def test_property_rows_are_left_out_where_assets_is_off(db):
    await _player()
    await _give_property(UID, PID)
    set_feature(GID, "assets", False)
    offer = visitors.build_offer(UID, "stranger", GID, _Rng())
    assert offer["pid"] is None and _row(offer, "damage") is None and _row(offer, "campaign") is None


# ── only the dailies click ───────────────────────────────────────────────────

async def _claim_daily(member, ctx):
    assert await claim_daily(member) is not None


async def _post_daily_claim(member, ctx):
    await post_daily_claim(member, ctx.channel)


async def _typed_daily(member, ctx):
    cog = EconomyCog(bot=None)
    await cog.cmd_daily.callback(cog, ctx)


async def _typed_scratches(member, ctx):
    from src.gambling.scratchoff import ScratchoffCog
    ctx.bot = None
    await ScratchoffCog.cmd_scratches.callback(None, ctx)


@pytest.mark.parametrize("claim", [_claim_daily, _post_daily_claim, _typed_daily, _typed_scratches])
async def test_claiming_the_daily_brings_no_visitor_even_in_the_dailies_channel(db, monkeypatch, claim):
    member = await _player()
    _state.bot_settings[ge.EVENT_KEY] = "visitors"           # a roll would be certain
    ctx = _ctx(member)
    _dailies(ctx.channel)
    monkeypatch.setattr("src.gambling.scratchoff.play_scratchoffs", AsyncMock())

    await claim(member, ctx)

    assert await get_balance(UID) == 40_000 + DAILY_REWARD   # the daily was claimed
    assert visitors.pending(UID) is None and "rolled" not in visitors.record(UID)
    assert all(m.view is None for m in ctx.channel.sent)

    await visitors.dailies_click(member, ctx.channel, ctx.guild)   # the day's roll is still there for the click
    assert visitors.pending(UID)["message"][2] == ctx.channel.sent[-1].id


async def test_the_dailies_click_rolls_after_its_claim_and_keeps_the_visitor_from_the_sweep(db, monkeypatch):
    from tests.test_dailies import _claim_setup, _make_cog, _payload
    bot, guild, channel, member = await _claim_setup(monkeypatch)
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    _state.economy["users"]["1"]["balance"] = 50_000
    seen = {}
    real = visitors.build_offer

    def _build(uid, key, guild_id=None, rng=None):
        seen.setdefault("wallet", _state.economy["users"][str(uid)]["balance"])
        return real(uid, key, guild_id, rng)
    monkeypatch.setattr(visitors, "build_offer", _build)
    cog = _make_cog(bot)

    await cog.on_raw_reaction_add(_payload(message_id=777, member=member))

    assert seen["wallet"] >= 50_000 + DAILY_REWARD
    offer = visitors.pending(1)
    scenario = visitors.SCENARIOS[offer["scenario"]]
    title = f"{scenario.emoji} {scenario.name}"
    prompt = channel.sent[-1]                                # after the scratchoffs
    assert prompt.embed.title == title and offer["message"] == [42, channel.id, prompt.id]
    assert [b.item.label for b in prompt.view.children] == [scenario.labels[c] for c in visitors._order(scenario)]
    assert prompt.id in _state.guild_settings["42"]["dailies_keep_ids"]

    await cog.on_raw_reaction_add(_payload(message_id=777, member=member))
    assert visitors.pending(1) is offer
    assert [m.embed.title for m in channel.sent if m.embed is not None].count(title) == 1


async def test_a_click_spends_the_days_roll_whether_or_not_a_visitor_comes(db):
    from src.db import with_cursor
    member = await _player()
    channel = await _click(member, _Rng(0.99))
    assert channel.sent == [] and visitors.pending(UID) is None
    async with with_cursor() as cur:
        await cur.execute("SELECT visitor FROM economy_users WHERE user_id=%s", (UID,))
        assert visitors.record(UID)["rolled"] in (await cur.fetchone())[0]

    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    await _click(member, channel=channel)
    assert channel.sent == [] and visitors.pending(UID) is None


async def test_a_click_outside_the_dailies_channel_brings_nothing(db):
    member = await _player()
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    guild = _dailies(_Channel(cid=601))
    channel = _Channel()

    await visitors.dailies_click(member, channel, guild)

    assert channel.sent == [] and visitors.pending(UID) is None and "rolled" not in visitors.record(UID)


class _CountingRng(_Rng):
    rolls = 0

    def random(self):
        self.rolls += 1
        return self.value


@pytest.mark.parametrize("value, prompts", [(0.99, 0), (0.0, 1)])
async def test_two_clicks_at_once_roll_once(db, monkeypatch, value, prompts):
    import src.persistence as _persistence
    member = await _player()
    channel = _Channel()
    guild = _dailies(channel)
    _slow(channel)
    real_save = _persistence.save_economy

    async def _yielding_save(*args, **kwargs):
        await asyncio.sleep(0)
        return await real_save(*args, **kwargs)
    monkeypatch.setattr(_persistence, "save_economy", _yielding_save)
    rng = _CountingRng(value)

    await asyncio.gather(visitors.dailies_click(member, channel, guild, rng),
                         visitors.dailies_click(member, channel, guild, rng))

    assert rng.rolls == 1 and len(channel.sent) == prompts


async def test_two_greets_at_once_post_one_prompt(db):
    member = await _player()
    _give_offer("auditor")
    channel = _Channel()
    real_send = channel.send

    async def _slow_send(*args, **kwargs):
        await asyncio.sleep(0)
        return await real_send(*args, **kwargs)
    channel.send = _slow_send

    await asyncio.gather(visitors.greet(member, channel, None), visitors.greet(member, channel, None))
    assert len(channel.sent) == 1


# ── the buttons ──────────────────────────────────────────────────────────────

PROMPT_ID = 555


def _press(uid: int, guild=None, message_id: int = PROMPT_ID):
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    client = SimpleNamespace(get_command=lambda name: SimpleNamespace(name=name, qualified_name=name))
    return SimpleNamespace(user=FakeMember(uid=uid), guild=guild, response=response, client=client,
                           message=SimpleNamespace(id=message_id))


def _give_posted_offer(key: str) -> dict:
    offer = _give_offer(key)
    offer["message"] = [GID, 600, PROMPT_ID]
    return offer


@pytest.fixture
def forwarded(monkeypatch):
    calls = []

    async def _forward(ctx, command, *args, **kwargs):
        calls.append((command.name, args))
    monkeypatch.setattr("src.forwarding.forward", _forward)
    monkeypatch.setattr("src.forwarding.button_context", lambda bot, interaction, command, **kw: SimpleNamespace())
    monkeypatch.setattr("src.forwarding.refusal_for", lambda ctx, command, **kw: None)
    return calls


async def test_a_button_runs_the_typed_command_for_its_player_only(db, forwarded):
    await _player()
    _give_posted_offer("stranger")
    button = visitors.VisitorButton("gamble", UID)
    stranger_press = _press(UID + 1)
    await button.callback(stranger_press)
    assert forwarded == [] and stranger_press.response.send_message.await_args.kwargs["ephemeral"] is True

    await button.callback(_press(UID))
    assert forwarded == [("visitor", ("gamble",))]


async def test_an_old_prompts_button_never_answers_todays_visitor(db, forwarded):
    await _player()
    _give_posted_offer("auditor")
    stale = _press(UID, message_id=PROMPT_ID - 1)            # yesterday's stranger, still in the channel
    await visitors.VisitorButton("gamble", UID).callback(stale)
    assert forwarded == [] and stale.response.send_message.await_args.kwargs["ephemeral"] is True

    del visitors.record(UID)["offer"]
    answered = _press(UID)
    await visitors.VisitorButton("gamble", UID).callback(answered)
    assert forwarded == [] and "moved on" in answered.response.send_message.await_args.args[0]


async def test_a_silenced_players_press_does_nothing(db, forwarded, monkeypatch):
    await _player()
    _give_posted_offer("stranger")
    monkeypatch.setitem(_state.global_blocklist, UID, {})
    press = _press(UID)
    await visitors.VisitorButton("safe", UID).callback(press)
    assert forwarded == [] and press.response.defer.await_count == 1
    assert press.response.send_message.await_count == 0


async def test_the_buttons_are_registered_so_old_prompts_survive_a_restart():
    bot = SimpleNamespace(add_dynamic_items=lambda *items: registered.extend(items))
    registered: list = []
    await VisitorsCog(bot).cog_load()
    assert registered == [visitors.VisitorButton]
    match = visitors.VisitorButton.__discord_ui_compiled_template__.fullmatch(f"visitor:safe:{UID}")
    button = await visitors.VisitorButton.from_custom_id(None, None, match)
    assert (button.choice, button.uid) == ("safe", UID)


# ── answering ────────────────────────────────────────────────────────────────

async def test_bare_visitor_says_nobody_is_waiting(db):
    member = await _player()
    ctx = _ctx(member)
    await visitors.answer(ctx, None)
    assert ctx.sent_embeds[-1].title == "🚪 No Visitor"


async def test_bare_visitor_reposts_the_prompt_and_retires_the_old_one(db):
    member = await _player()
    _give_offer("stranger")
    ctx = _ctx(member)
    await visitors.greet(member, ctx.channel, ctx.guild)
    first = ctx.channel.sent[-1]

    await visitors.answer(ctx, None)

    assert first.edit.await_args.kwargs == {"view": None}
    assert visitors.pending(UID)["message"][2] == ctx.channel.sent[-1].id != first.id


def _slow(channel):
    real_send = channel.send

    async def _slow_send(*args, **kwargs):
        await asyncio.sleep(0)
        return await real_send(*args, **kwargs)
    channel.send = _slow_send


async def test_two_bare_visitors_at_once_repost_once(db):
    member = await _player()
    _give_offer("stranger")
    ctx = _ctx(member)
    await visitors.greet(member, ctx.channel, ctx.guild)
    _slow(ctx.channel)

    await asyncio.gather(visitors.answer(ctx, None), visitors.answer(ctx, None))

    assert len(ctx.channel.sent) == 2


async def test_a_prompt_posted_while_its_offer_is_answered_loses_its_buttons(db):
    member = await _player()
    _give_offer("stranger")
    ctx = _ctx(member)
    real_send = ctx.channel.send

    async def _answered_meanwhile(*args, **kwargs):
        del visitors.record(UID)["offer"]
        return await real_send(*args, **kwargs)
    ctx.channel.send = _answered_meanwhile

    await visitors.greet(member, ctx.channel, ctx.guild)

    assert ctx.channel.sent[-1].edit.await_args.kwargs == {"view": None}


async def test_rig_now_and_a_clicks_greet_at_once_post_one_prompt(db):
    member = await _player()
    _give_offer("auditor")
    ctx = _ctx(member)
    await visitors.greet(member, ctx.channel, ctx.guild)
    _slow(ctx.channel)

    async def _slow_edit(**kwargs):
        await asyncio.sleep(0)
    ctx.channel.sent[0].edit = _slow_edit

    await asyncio.gather(visitors.send_now(member, ctx.channel, ctx.guild, "stranger"),
                         visitors.greet(member, ctx.channel, ctx.guild))

    assert [m.embed.title for m in ctx.channel.sent] == ["🧾 The Auditor", "🕴️ Mysterious Stranger"]


async def test_an_unknown_word_asks_for_one_of_the_two_answers(db):
    member = await _player()
    _give_offer("briefcase")
    ctx = _ctx(member)
    await visitors.answer(ctx, "juggle")
    assert "`!visitor return`" in _text(ctx) and "`!visitor keep`" in _text(ctx)
    assert visitors.pending(UID) is not None


async def test_walking_away_from_the_stranger_costs_nothing(db):
    member = await _player()
    _give_offer("stranger")
    ctx = _ctx(member)
    await visitors.answer(ctx, "walk")
    assert await get_balance(UID) == 40_000 and visitors.pending(UID) is None


async def test_the_strangers_double_pays_the_daily_and_rent_again_less_the_price(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    offer = _give_offer("stranger")
    _force(monkeypatch, "double")
    ctx = _ctx(member)

    await visitors.answer(ctx, "deal")

    gain = _row(offer, "double").gain
    assert gain > DAILY_REWARD
    assert await get_balance(UID) == 40_000 - offer["price"] + gain
    assert f"+{gain:,}" in _text(ctx) and "Take the deal" in _text(ctx)


async def test_a_theft_is_refunded_at_the_tier_held_when_the_offer_rolled(db, monkeypatch):
    member = await _player()
    _insure("personal", "basic")
    offer = _give_offer("stranger")
    _insure("personal", "premium")                           # upgraded after seeing the stranger
    _force(monkeypatch, "wallet_theft")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    loss = _row(offer, "wallet_theft").loss
    assert await get_balance(UID) == 40_000 - offer["price"] - loss + loss // 2
    assert _state.economy["users"][str(UID)]["insurance_claims"]["personal"]   # logged for the surcharge
    assert f"refunded **{loss // 2:,}" in _text(ctx)


async def test_a_theft_from_someone_uninsured_at_the_roll_refunds_nothing(db, monkeypatch):
    member = await _player()
    offer = _give_offer("stranger")
    _insure("personal", "premium")
    _force(monkeypatch, "savings_theft")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    assert await get_balance(UID) == 40_000 - offer["price"]
    assert int(await get_savings_value(UID)) in (89_999, 90_000)
    assert "refunded" not in _text(ctx)


async def test_cover_downgraded_since_the_roll_refunds_at_todays_tier(db, monkeypatch):
    member = await _player()
    _insure("personal", "premium")
    offer = _give_offer("stranger")
    _insure("personal", "basic")
    _force(monkeypatch, "wallet_theft")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    loss = _row(offer, "wallet_theft").loss
    assert await get_balance(UID) == 40_000 - offer["price"] - loss + loss // 2


async def test_a_loss_follows_coins_moved_between_wallet_and_savings(db, monkeypatch):
    member = await _player()
    offer = _give_offer("auditor")
    user = _state.economy["users"][str(UID)]
    user["balance"] = 1_000                                  # the rest moved to savings
    user["savings"] = [{"amount": 139_000, "deposited_at": time.time()}]
    _force(monkeypatch, "wallet_theft")
    ctx = _ctx(member)

    await visitors.answer(ctx, "refuse")

    loss = _row(offer, "wallet_theft").loss
    assert await get_balance(UID) == 0
    assert int(await get_savings_value(UID)) in (139_000 - (loss - 1_000) - 1, 139_000 - (loss - 1_000))


async def test_the_strangers_damage_hits_the_deed_named_at_the_roll_with_that_days_cover(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    _insure("property", "basic")
    offer = _give_offer("stranger")
    _insure("property", "premium")
    _force(monkeypatch, "damage")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    row = _state.property_owners[PID]
    bill = _row(offer, "damage").loss
    assert is_damaged(row) and row["repair_cost"] == bill
    assert repair_split(row) == (bill // 2, bill - bill // 2)
    assert _state.economy["users"][str(UID)]["insurance_claims"]["property"]
    assert PROPERTIES_BY_ID[PID]["name"] in _text(ctx)


async def test_property_cover_dropped_since_the_roll_pays_nothing(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    _insure("property", "basic")
    offer = _give_offer("stranger")
    del _state.property_insurance[UID]
    _force(monkeypatch, "damage")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    bill = _row(offer, "damage").loss
    assert repair_split(_state.property_owners[PID]) == (0, bill)


async def test_damage_to_a_deed_sold_since_the_roll_does_nothing(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    _give_offer("stranger")
    _state.property_owners[PID]["owner_id"] = UID + 1
    _force(monkeypatch, "damage")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    assert not is_damaged(_state.property_owners[PID])
    assert "he's gone" in _text(ctx)


async def test_a_free_campaign_only_ever_raises_a_deeds_roll(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    _state.property_owners[PID]["gamble_pct"] = 10
    monkeypatch.setattr(visitors.random, "randint", lambda low, high: 20)
    text = await visitors._campaign(member, visitors.random)
    assert gamble_outcome(20)[2] in text and "+20%" in text
    assert _state.property_owners[PID]["gamble_pct"] == 20

    monkeypatch.setattr(visitors.random, "randint", lambda low, high: 15)
    assert (await visitors._campaign(member, visitors.random)) is None
    assert _state.property_owners[PID]["gamble_pct"] == 20


async def test_a_campaign_that_improves_nothing_pays_the_windfall(db, monkeypatch):
    member = await _player()
    await _give_property(UID, PID)
    offer = _give_offer("stranger")
    _state.property_owners[PID]["gamble_pct"] = 100
    _force(monkeypatch, "campaign")
    ctx = _ctx(member)

    await visitors.answer(ctx, "gamble")

    assert await get_balance(UID) == 40_000 - offer["price"] + _row(offer, "windfall").gain


async def test_paying_the_auditor_costs_the_fee(db):
    member = await _player()
    offer = _give_offer("auditor")
    ctx = _ctx(member)
    await visitors.answer(ctx, "pay")
    assert await get_balance(UID) == 40_000 + offer["sure"] and offer["sure"] < 0


async def test_refusing_an_auditor_who_bluffs_costs_nothing(db, monkeypatch):
    member = await _player()
    _give_offer("auditor")
    _force(monkeypatch, "bluff")
    ctx = _ctx(member)
    await visitors.answer(ctx, "refuse")
    assert await get_balance(UID) == 40_000 and "no audit" in _text(ctx)


async def test_a_fee_the_player_cant_cover_is_refused_and_the_auditor_stays(db):
    member = await _player()
    _give_offer("auditor")
    user = _state.economy["users"][str(UID)]
    user["balance"], user["savings"] = 0, []
    ctx = _ctx(member)
    await visitors.answer(ctx, "pay")
    assert "can't cover" in _text(ctx) and visitors.pending(UID) is not None


async def test_returning_the_briefcase_pays_the_reward(db):
    member = await _player()
    offer = _give_offer("briefcase")
    ctx = _ctx(member)
    await visitors.answer(ctx, "return")
    assert await get_balance(UID) == 40_000 + offer["sure"] and offer["sure"] > 0


async def test_keeping_the_briefcase_can_land_the_player_in_jail(db, monkeypatch):
    member = await _player()
    _give_offer("briefcase")
    _force(monkeypatch, "jail")
    ctx = _ctx(member)
    user = _state.economy["users"][str(UID)]
    user["bail_price"] = 5_000                               # left by an earlier property theft

    await visitors.answer(ctx, "keep")

    assert user["jail_until"] > time.time() and user["bail_price"] is None
    assert user["bail_amount"] == 21_000                     # the cash it held: 15% of 140k
    assert await get_balance(UID) == 40_000


async def test_the_briefcase_never_shortens_a_sentence_already_being_served(db, monkeypatch):
    member = await _player()
    _give_offer("briefcase")
    _force(monkeypatch, "jail")
    user = _state.economy["users"][str(UID)]
    serving = time.time() + 30 * DAY
    user.update(jail_until=serving, jail_reason="Bank heist", bail_amount=900_000, bail_price=1_800_000)
    ctx = _ctx(member)

    await visitors.answer(ctx, "keep")

    assert (user["jail_until"], user["jail_reason"], user["bail_amount"], user["bail_price"]) == (
        serving, "Bank heist", 900_000, 1_800_000)
    assert "already serving" in _text(ctx)


@pytest.mark.parametrize("key, word, win", [("briefcase", "keep", "cash"), ("auditor", "refuse", "bluff")])
async def test_an_unpaid_gamble_needs_its_worst_loss_still_on_hand(db, monkeypatch, key, word, win):
    member = await _player()
    offer = _give_offer(key)
    user = _state.economy["users"][str(UID)]
    user["balance"], user["savings"] = 0, []                 # everything handed to a friend
    _force(monkeypatch, win)
    ctx = _ctx(member)

    await visitors.answer(ctx, word)

    worst = max(r.loss for r in visitors._rows(offer))
    assert await get_balance(UID) == 0 and visitors.pending(UID) is offer
    assert f"{worst:,}" in _text(ctx)


async def test_the_stranger_wont_deal_with_a_player_who_moved_their_coins_out(db, monkeypatch):
    member = await _player()
    offer = _give_offer("stranger")
    user = _state.economy["users"][str(UID)]
    user["balance"], user["savings"] = offer["price"], []    # everything else handed to a friend
    _force(monkeypatch, "windfall")
    ctx = _ctx(member)

    await visitors.answer(ctx, "deal")

    assert "this morning" in _text(ctx)
    assert await get_balance(UID) == offer["price"] and visitors.pending(UID) is offer


async def test_two_presses_at_once_draw_once(db, monkeypatch):
    member = await _player()
    offer = _give_offer("stranger")
    _force(monkeypatch, "windfall")
    import src.economy as _economy
    real = _economy.deduct_balance

    async def _yielding(uid, n):
        await asyncio.sleep(0)
        return await real(uid, n)
    monkeypatch.setattr(_economy, "deduct_balance", _yielding)
    first, second = _ctx(member), _ctx(member)

    await asyncio.gather(visitors.answer(first, "deal"), visitors.answer(second, "deal"))

    assert await get_balance(UID) == 40_000 - offer["price"] + _row(offer, "windfall").gain
    assert second.sent_embeds[-1].title == "🚪 No Visitor"


async def test_a_price_that_cant_be_charged_puts_the_offer_back(db, monkeypatch):
    member = await _player()
    offer = _give_offer("stranger")

    async def _fails(uid, n):
        return False
    monkeypatch.setattr("src.economy.deduct_balance", _fails)
    ctx = _ctx(member)
    await visitors.answer(ctx, "deal")
    assert visitors.pending(UID) is offer and await get_balance(UID) == 40_000


async def test_a_result_in_the_dailies_channel_is_kept_until_the_reset(db, monkeypatch):
    member = await _player()
    _give_offer("auditor")
    _force(monkeypatch, "bluff")
    ctx = _ctx(member)
    _state.guild_settings[str(GID)] = {"dailies_channel": ctx.channel.id}
    sent = []
    real_send = ctx.send

    async def _send(*args, **kwargs):
        msg = await real_send(*args, **kwargs)
        sent.append(msg)
        return msg
    ctx.send = _send

    await visitors.answer(ctx, "refuse")

    assert _state.guild_settings[str(GID)]["dailies_keep_ids"] == [sent[-1].id]


# ── the day after ────────────────────────────────────────────────────────────

def _age(uid: int = UID):
    offer = visitors.record(uid)["offer"]
    offer["day"] = (datetime.date.fromisoformat(offer["day"]) - datetime.timedelta(days=1)).isoformat()


async def test_a_stranger_left_unanswered_is_gone_the_next_day(db):
    await _player()
    _give_offer("stranger")
    _age()
    assert visitors.pending(UID) is None and "ignored" not in visitors.record(UID)


async def test_an_auditor_left_waiting_counts_as_a_refusal_at_the_next_dailies_click(db, monkeypatch):
    member = await _player()
    offer = _give_offer("auditor")
    _age()
    _force(monkeypatch, "wallet_theft")
    ctx = _ctx(member)
    cog = EconomyCog(bot=None)
    await cog.cmd_daily.callback(cog, ctx)                   # a typed claim settles nothing
    assert ctx.channel.sent == [] and await get_balance(UID) == 40_000 + DAILY_REWARD

    channel = await _click(member, _Rng(0.99))

    loss = _row(offer, "wallet_theft").loss
    assert await get_balance(UID) == 40_000 + DAILY_REWARD - loss
    assert "took it as a refusal" in channel.sent[-1].embed.description
    assert _state.guild_settings[str(GID)]["dailies_keep_ids"] == [channel.sent[-1].id]
    await _click(member, channel=channel)                    # settled once
    assert await get_balance(UID) == 40_000 + DAILY_REWARD - loss and len(channel.sent) == 1


async def test_a_click_where_gambling_is_off_neither_rolls_settles_nor_posts(db, monkeypatch):
    member = await _player()
    _give_offer("auditor")
    _age()
    assert visitors.pending(UID) is None                     # yesterday's auditor now waits in `ignored`
    _force(monkeypatch, "wallet_theft")
    _state.bot_settings[ge.EVENT_KEY] = "visitors"
    channel = _Channel()
    elsewhere = _dailies(channel, 77)
    set_feature(77, "gambling", False)

    await visitors.dailies_click(member, channel, elsewhere)
    assert channel.sent == [] and await get_balance(UID) == 40_000
    assert "ignored" in visitors.record(UID) and "rolled" not in visitors.record(UID)

    await _click(member, channel=channel)                    # the settlement, then the day's visitor
    assert len(channel.sent) == 2 and await get_balance(UID) < 40_000


async def test_the_prompt_warns_what_silence_means(db):
    await _player()
    assert "takes it as **a refusal**" in visitors.offer_embed("p", _give_offer("auditor")).description
    assert "refusal" not in visitors.offer_embed("p", _give_offer("briefcase")).description


# ── persistence ──────────────────────────────────────────────────────────────

async def test_the_record_survives_a_restart(db):
    from src.db import with_cursor
    from src.persistence import init_db_state, save_economy
    await _player()
    offer = _give_offer("auditor")
    visitors.set_rig(UID, "stranger")
    await save_economy(uid=UID)
    async with with_cursor() as cur:
        await cur.execute("SELECT visitor FROM economy_users WHERE user_id=%s", (UID,))
        assert "auditor" in (await cur.fetchone())[0]
    _state.economy["users"].clear()

    await init_db_state()

    assert visitors.pending(UID) == offer and visitors.rigged(UID) == "stranger"


# ── !visitor, !rig visitor, the switch ───────────────────────────────────────

async def test_the_typed_command_answers(db, monkeypatch):
    member = await _player()
    _give_offer("auditor")
    _force(monkeypatch, "bluff")
    ctx = _ctx(member)
    cog = VisitorsCog(bot=None)
    await cog.cmd_visitor.callback(cog, ctx, "refuse")
    assert visitors.pending(UID) is None and "no audit" in _text(ctx)


def _admin_ctx(channel=None):
    guild = FakeGuild(gid=GID)
    return FakeCtx(author=FakeMember(uid=7, display_name="admin"), guild=guild, channel=channel or _Channel(guild=guild))


async def test_a_rigged_visitor_comes_with_the_next_dailies_click_even_while_switched_off(db):
    from tests.test_money_flows import _StubBot
    member = await _player()
    _state.bot_settings[visitors.SETTING] = "off"
    cog = SlotsCog(bot=_StubBot())
    ctx = _admin_ctx()

    await cog.cmd_rig_visitor.callback(cog, ctx, member, "briefcase", "next")
    assert visitors.rigged(UID) == "briefcase" and "Found Briefcase" in _text(ctx)
    assert "next dailies click" in _text(ctx)

    assert await claim_daily(member) is not None             # not a click: the rig waits
    assert visitors.rigged(UID) == "briefcase" and visitors.pending(UID) is None
    await _click(member, _Rng(0.99))
    assert visitors.pending(UID)["scenario"] == "briefcase" and visitors.rigged(UID) is None


async def test_a_rig_comes_after_the_days_roll_but_never_over_a_visitor_still_waiting(db):
    member = await _player()
    channel = await _click(member, _Rng(0.99))               # today's roll: nobody came
    visitors.set_rig(UID, "stranger")
    await _click(member, _Rng(0.99), channel)
    assert visitors.pending(UID)["scenario"] == "stranger"

    visitors.set_rig(UID, "auditor")
    await _click(member, _Rng(0.99), channel)
    assert visitors.pending(UID)["scenario"] == "stranger" and visitors.rigged(UID) == "auditor"


async def test_rig_now_posts_the_visitor_here_and_replaces_the_one_waiting(db):
    from tests.test_money_flows import _StubBot
    member = await _player()
    _give_offer("auditor")
    cog = SlotsCog(bot=_StubBot())
    ctx = _admin_ctx()

    await cog.cmd_rig_visitor.callback(cog, ctx, member, "stranger", "now")

    assert visitors.pending(UID)["scenario"] == "stranger"
    assert ctx.channel.sent[-1].embed.title == "🕴️ Mysterious Stranger"
    assert visitors.rigged(UID) is None


async def test_rig_now_says_so_when_theres_no_offer_to_make(db):
    from tests.test_money_flows import _StubBot
    member = await _player(wallet=0, savings=0)
    cog = SlotsCog(bot=_StubBot())
    ctx = _admin_ctx()
    await cog.cmd_rig_visitor.callback(cog, ctx, member, "auditor", "now")
    assert ctx.sent_embeds[-1].title == "❌ No Offer" and ctx.channel.sent == []


async def test_rig_visitor_cancel_unknown_and_unrig(db):
    from tests.test_money_flows import _StubBot
    member = await _player()
    cog = SlotsCog(bot=_StubBot())
    ctx = _admin_ctx()
    await cog.cmd_rig_visitor.callback(cog, ctx, member, "dragon", "next")
    assert ctx.sent_embeds[-1].title == "❌ Unknown Visitor" and visitors.rigged(UID) is None

    await cog.cmd_rig_visitor.callback(cog, ctx, member, "auditor", "next")
    await cog.cmd_rig_visitor.callback(cog, ctx, member, "cancel")
    assert visitors.rigged(UID) is None and ctx.sent_embeds[-1].title == "👤 Rig Cancelled"

    await cog.cmd_rig_visitor.callback(cog, ctx, member, "auditor", "next")
    await cog.cmd_unrig.callback(cog, ctx, member)
    assert visitors.rigged(UID) is None and "👤 visitor" in _text(ctx)


async def test_the_rig_card_sends_a_player_event_with_its_visitor_and_time(db, monkeypatch):
    from tests.test_money_flows import _StubBot
    member = await _player()
    seen = {}

    async def _forms(ctx, *, choices, **kwargs):
        seen.update({c.key: c for c in choices})
        return "visitor", {"user": [UID], "visitor": ["auditor"], "when": ["next"]}
    monkeypatch.setattr("src.gambling.slots.open_forms", _forms)
    cog = SlotsCog(bot=_StubBot())
    ctx = _admin_ctx()
    ctx.guild.members.append(member)

    await cog.cmd_rig.callback(cog, ctx)

    fields = {f.key: f for f in seen["visitor"].fields}
    assert fields["user"].required and [v for _, v in fields["visitor"].options][:3] == list(visitors.SCENARIOS)
    assert seen["event"].fields == ()                        # the global one still asks for no player
    assert visitors.rigged(UID) == "auditor"


async def test_the_switch_turns_visitors_off_and_on(db):
    from src.cogs.settings_cog import SettingsCog
    cog = SettingsCog(bot=None)
    ctx = _admin_ctx()
    ctx.command = SimpleNamespace(name="visitors", qualified_name="settings visitors")
    await cog.settings_visitors.callback(cog, ctx, "off")
    assert not visitors.enabled()
    await cog.settings_visitors.callback(cog, ctx, "on")
    assert visitors.enabled()
