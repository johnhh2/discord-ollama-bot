"""Giving a deed away (`!assets gift`, reached by `!give <property>` too):
what goes with it, the confirm prompt, the recipient's gates, one day's rent
for one owner, and that `!give` still pays coins."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

import src.state as _state
import src.cogs.assets_cog as _assets_cog
from src.cogs.assets_cog import AssetsCog, gift_terms, split_gift
from src.cogs.economy_cog import EconomyCog
from src.economy import add_balance, gameplay_day, get_balance
from src.features import set_feature
from src.properties import (
    GAMBLE_NAME, PROPERTIES_BY_ID, PROPERTY_BASE_MAX_OWNED, PROPERTY_UPGRADES,
    claimable_property_revenue, gift_start, property_daily_revenue, property_value,
)
from tests.fakes.discord import FakeChannel, FakeGuild, FakeMember
from tests.test_properties import GID, _ctx, _give_property, _named_deeds, _read_db_owner, _set_level
from tests.test_property_gamble import _read_db_gamble

pytestmark = pytest.mark.asyncio

PID = "movie_theater"
NAME = "Movie Theater"
COST = PROPERTIES_BY_ID[PID]["cost"]
DAY = 86400.0


@pytest.fixture(autouse=True)
def _builtin_member_converter(monkeypatch):
    """discord.py's converter needs a real Guild; resolve mentions and ids
    here and let the project's name matching run for real."""
    async def _convert(self, ctx, argument):
        digits = argument.strip("<@!>")
        member = ctx.guild.get_member(int(digits)) if digits.isdigit() else None
        if member is None:
            raise commands.BadArgument(f"Member '{argument}' not found.")
        return member
    monkeypatch.setattr(commands.MemberConverter, "convert", _convert)


def _member(uid: int, name: str = "Bob", level: int = 50) -> FakeMember:
    _set_level(uid, level)
    return FakeMember(uid=uid, display_name=name)


async def _gift(uid: int, recipient: FakeMember, name: str = NAME):
    ctx = _ctx(uid)
    ctx.guild.members.append(recipient)
    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), ctx, *name.split(), recipient.mention)
    return ctx


def _prompt(monkeypatch, answer=True, during=None):
    """Stand in for the confirm prompt; returns the descriptions it was shown."""
    seen = []

    async def _confirm(ctx, *, description, **kwargs):
        seen.append(description)
        if during is not None:
            during()
        return answer
    monkeypatch.setattr(_assets_cog, "confirm_prompt", _confirm)
    return seen


# ── what goes with it ────────────────────────────────────────────────────────

async def test_a_gift_moves_the_deed_with_its_upgrades_but_not_the_campaign(db):
    giver, bob = 9401, _member(9402)
    await _give_property(giver, PID)
    _state.property_owners[PID].update(
        upgraded=True, secured=True, gamble_pct=44, custom_name="The Bijou", list_price=COST, listed_at=1.0)

    ctx = await _gift(giver, bob)

    row = _state.property_owners[PID]
    assert row["owner_id"] == bob.id
    assert row["upgraded"] is True and row["secured"] is True and row["custom_name"] == "The Bijou"
    assert row["gamble_pct"] is None
    assert row["list_price"] is None and row["listed_at"] is None
    assert await _read_db_owner(PID) == (bob.id, None)
    assert await _read_db_gamble(PID) is None
    assert ctx.sent_embeds[-1].title == "🎁 Property Gifted"
    assert GAMBLE_NAME.lower() in ctx.sent_embeds[-1].description


async def test_a_retired_deed_is_given_like_any_other(db):
    giver, bob = 9441, _member(9442)
    await _give_property(giver, "coffee_cart")
    _state.property_owners["coffee_cart"]["upgraded"] = True

    await _gift(giver, bob, name="Coffee Cart")

    row = _state.property_owners["coffee_cart"]
    assert row["owner_id"] == bob.id and row["upgraded"] is True
    assert property_value("coffee_cart", row) == 24_000 + 24_000


async def test_damage_travels_with_a_gift(db):
    giver, bob = 9403, _member(9404)
    await _give_property(giver, PID)
    _state.property_owners[PID].update(damaged_at=time.time(), repair_cost=900, repair_cover_pct=50, repair_cover_cap=300)

    await _gift(giver, bob)

    row = _state.property_owners[PID]
    assert row["owner_id"] == bob.id
    assert (row["repair_cost"], row["repair_cover_pct"], row["repair_cover_cap"]) == (900, 50, 300)


async def test_a_gift_offers_the_recipients_records(db):
    from src.persistence.records import load_records
    giver, bob = 9405, _member(9406)
    await _give_property(giver, PID)

    await _gift(giver, bob)

    assert (await load_records(GID))["total_assets"]["holder_id"] == bob.id


# ── the confirm prompt ───────────────────────────────────────────────────────

async def test_the_prompt_names_the_upgrades_that_go_and_the_campaign_that_doesnt(db, monkeypatch):
    giver, bob = 9411, _member(9412)
    await _give_property(giver, PID)
    _state.property_owners[PID].update(upgraded=True, secured=True, gamble_pct=44, custom_name="The Bijou", list_price=COST)
    seen = _prompt(monkeypatch)

    await _gift(giver, bob)

    goes, stays = seen[0].split("**Doesn't go with it:**")
    assert "**Goes with it:**" in goes
    assert PROPERTY_UPGRADES[PID][0] in goes and "Security" in goes and "the name **The Bijou**" in goes
    assert GAMBLE_NAME in stays.splitlines()[0] and GAMBLE_NAME not in goes
    assert "Bob" in goes and "can't be undone" in goes
    assert f"listing at **{COST:,} 🪙** is removed" in stays


async def test_the_prompt_shows_the_revenue_without_the_campaign():
    row = {"owner_id": 1, "acquired_at": 0.0, "upgraded": True, "gamble_pct": 80}
    plain = property_daily_revenue(PID, {**row, "gamble_pct": None}, current=True)
    rolled = property_daily_revenue(PID, row, current=True)

    terms = gift_terms(PROPERTIES_BY_ID[PID], row, FakeMember(uid=2), time.time())

    assert rolled != plain
    assert f"**{plain:,} 🪙/day**" in terms and f"{rolled:,} 🪙/day" not in terms


async def test_the_prompt_for_a_plain_deed_mentions_no_campaign():
    row = {"owner_id": 1, "acquired_at": 0.0}
    terms = gift_terms(PROPERTIES_BY_ID[PID], row, FakeMember(uid=2), time.time())
    assert "no upgrades" in terms and GAMBLE_NAME not in terms


async def test_declining_the_prompt_gives_nothing(db, monkeypatch):
    giver, bob = 9413, _member(9414)
    await _give_property(giver, PID)
    _state.property_owners[PID]["gamble_pct"] = 12
    _prompt(monkeypatch, answer=False)

    ctx = await _gift(giver, bob)

    row = _state.property_owners[PID]
    assert row["owner_id"] == giver and row["gamble_pct"] == 12
    assert ctx.sent_embeds == []


@pytest.mark.parametrize("change, title", [
    (lambda row: row.update(owner_id=9499), "❌ Not Yours"),              # a market buyer took it
    (lambda row: row.update(upgraded=True), "🎁 Gift Changed"),
    (lambda row: row.update(damaged_at=1.0, repair_cost=500), "🎁 Gift Changed"),
    (lambda row: row.update(list_price=5), "🎁 Gift Changed"),
    (lambda row: _state.property_owners.pop(PID), "❌ Not Yours"),        # sold to the bank
])
async def test_nothing_is_given_when_the_deed_changes_during_the_prompt(db, monkeypatch, change, title):
    giver, bob = 9415, _member(9416)
    await _give_property(giver, PID)
    row = _state.property_owners[PID]
    _prompt(monkeypatch, during=lambda: change(row))

    ctx = await _gift(giver, bob)

    assert ctx.sent_embeds[-1].title == title
    assert row["owner_id"] != bob.id


async def test_a_failed_save_leaves_the_deed_and_its_campaign_with_the_giver(db, monkeypatch):
    giver, bob = 9417, _member(9418)
    await _give_property(giver, PID)
    _state.property_owners[PID].update(gamble_pct=44, list_price=COST)
    monkeypatch.setattr(_assets_cog, "save_property_owner", AsyncMock(side_effect=RuntimeError("db down")))

    with pytest.raises(RuntimeError):
        await _gift(giver, bob)

    row = _state.property_owners[PID]
    assert (row["owner_id"], row["gamble_pct"], row["list_price"]) == (giver, 44, COST)


async def test_two_gifts_of_one_deed_give_it_once(db, monkeypatch):
    giver, bob, cat = 9419, _member(9420, "Bob"), _member(9421, "Cat")
    await _give_property(giver, PID)

    async def _yielding_confirm(ctx, **kwargs):
        await asyncio.sleep(0)
        return True
    monkeypatch.setattr(_assets_cog, "confirm_prompt", _yielding_confirm)

    first, second = await asyncio.gather(_gift(giver, bob), _gift(giver, cat))

    titles = [first.sent_embeds[-1].title, second.sent_embeds[-1].title]
    assert sorted(titles) == ["❌ Not Yours", "🎁 Property Gifted"]
    assert _state.property_owners[PID]["owner_id"] == (bob.id if titles[0] == "🎁 Property Gifted" else cat.id)


# ── who can be given one ─────────────────────────────────────────────────────

async def _refused(monkeypatch, giver: int, recipient: FakeMember) -> str:
    confirm = AsyncMock(return_value=True)
    monkeypatch.setattr(_assets_cog, "confirm_prompt", confirm)
    ctx = await _gift(giver, recipient)
    assert confirm.await_count == 0
    assert _state.property_owners[PID]["owner_id"] == giver
    return ctx.sent_embeds[-1].title


async def test_a_recipient_below_the_deeds_level_is_refused(db, monkeypatch):
    await _give_property(9431, PID)
    low = _member(9432, level=PROPERTIES_BY_ID[PID]["level"] - 1)
    assert await _refused(monkeypatch, 9431, low) == "🔒 Level Locked"


async def test_a_recipient_with_a_full_portfolio_is_refused(db, monkeypatch):
    await _give_property(9433, PID)
    bob = _member(9434)
    for p in [p for p in PROPERTIES_BY_ID.values() if p["id"] != PID][:PROPERTY_BASE_MAX_OWNED]:
        await _give_property(bob.id, p["id"])
    assert await _refused(monkeypatch, 9433, bob) == "🏘️ Portfolio Full"


async def test_a_portfolio_that_fills_during_the_prompt_is_refused(db, monkeypatch):
    giver, bob = 9435, _member(9436)
    await _give_property(giver, PID)
    others = [p["id"] for p in PROPERTIES_BY_ID.values() if p["id"] != PID][:PROPERTY_BASE_MAX_OWNED]

    def _fill():
        for pid in others:
            _state.property_owners[pid] = {"owner_id": bob.id, "acquired_at": 0.0}
    _prompt(monkeypatch, during=_fill)

    ctx = await _gift(giver, bob)

    assert ctx.sent_embeds[-1].title == "🏘️ Portfolio Full"
    assert _state.property_owners[PID]["owner_id"] == giver


async def test_you_cant_give_a_deed_to_yourself_or_to_a_bot(db, monkeypatch):
    await _give_property(9437, PID)
    me = _member(9437, "Me")
    assert await _refused(monkeypatch, 9437, me) == "❌ Invalid Recipient"
    robot = _member(9438, "Robot")
    robot.bot = True
    assert await _refused(monkeypatch, 9437, robot) == "❌ Invalid Recipient"


async def test_you_cant_give_a_deed_you_dont_own(db):
    await _give_property(9439, PID)
    ctx = await _gift(9440, _member(9441))
    assert ctx.sent_embeds[-1].title == "❌ Not Yours"
    assert _state.property_owners[PID]["owner_id"] == 9439


async def test_an_unknown_property_is_named_without_the_user(db):
    bob = _member(123456789012345678)                    # a real id's length, which is what marks a user
    ctx = await _gift(9443, bob, name="Green Bay Packers")
    assert ctx.sent_embeds[-1].title == "❌ Unknown Property"
    assert "`Green Bay Packers`" in ctx.sent_embeds[-1].description


# ── asking for the missing piece ─────────────────────────────────────────────

async def test_no_user_typed_asks_who(db, monkeypatch):
    giver, bob = 9451, _member(9452)
    await _give_property(giver, PID)
    asked = []

    async def _pick(ctx, *, description, **kwargs):
        asked.append(description)
        return bob
    monkeypatch.setattr(_assets_cog, "pick_one_user", _pick)
    ctx = _ctx(giver)

    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), ctx, "Movie", "Theater")

    assert NAME in asked[0]
    assert _state.property_owners[PID]["owner_id"] == bob.id


async def test_a_dismissed_user_picker_gives_nothing(db):
    giver = 9453
    await _give_property(giver, PID)
    ctx = _ctx(giver)

    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), ctx, "Movie", "Theater")   # conftest dismisses it

    assert _state.property_owners[PID]["owner_id"] == giver and ctx.sent_embeds == []


async def test_a_dm_with_no_user_asks_for_one_in_words(db, monkeypatch):
    giver = 9454
    await _give_property(giver, PID)
    picker = AsyncMock()
    monkeypatch.setattr(_assets_cog, "pick_one_user", picker)
    ctx = _ctx(giver)
    ctx.guild = None

    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), ctx, "Movie", "Theater")

    assert picker.await_count == 0 and "@user" in ctx.sent_embeds[-1].description


async def test_bare_gift_offers_your_own_deeds(db, monkeypatch):
    giver, bob = 9455, _member(9456)
    await _give_property(giver, PID)
    offered = []

    async def _pick_deed(ctx, *, options, **kwargs):
        offered.extend(value for _, value in options)
        return [PID]

    async def _pick_user(ctx, **kwargs):
        return bob
    monkeypatch.setattr(_assets_cog, "pick_from_list", _pick_deed)
    monkeypatch.setattr(_assets_cog, "pick_one_user", _pick_user)

    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), _ctx(giver))

    assert offered == [PID] and _state.property_owners[PID]["owner_id"] == bob.id


async def test_bare_gift_with_nothing_to_give_says_so(db):
    ctx = _ctx(9457)
    await AssetsCog.assets_gift.callback(AssetsCog(bot=None), ctx)
    assert "don't own any" in ctx.sent_embeds[-1].description


# ── one day's rent, one owner ────────────────────────────────────────────────

def _claimed(uid: int, at: float):
    _state.economy["users"][str(uid)]["property_paid_at"] = at


async def test_a_deed_that_paid_its_giver_today_pays_the_next_owner_from_tomorrow(db):
    giver, bob = 9461, _member(9462)
    await _give_property(giver, PID)
    now = time.time()
    _claimed(giver, now)

    await _gift(giver, bob)

    rent = property_daily_revenue(PID, _state.property_owners[PID])
    assert gameplay_day(_state.property_owners[PID]["acquired_at"]) == gameplay_day(now) + 1
    assert claimable_property_revenue(bob.id, time.time()) == 0
    assert claimable_property_revenue(bob.id, now + DAY) == rent


async def test_a_deed_whose_rent_is_unclaimed_pays_its_new_owner_today(db):
    giver, bob = 9463, _member(9464)
    await _give_property(giver, PID)
    _claimed(giver, time.time() - 2 * DAY)

    await _gift(giver, bob)

    assert claimable_property_revenue(bob.id, time.time()) == property_daily_revenue(PID, _state.property_owners[PID])


async def test_passing_a_paid_deed_on_again_doesnt_restart_its_rent(db):
    giver, bob, cat = 9465, _member(9466, "Bob"), _member(9467, "Cat")
    await _give_property(giver, PID)
    now = time.time()
    _claimed(giver, now)

    await _gift(giver, bob)
    await _gift(bob.id, cat)

    assert _state.property_owners[PID]["owner_id"] == cat.id
    assert claimable_property_revenue(cat.id, time.time()) == 0
    assert claimable_property_revenue(cat.id, now + DAY) == property_daily_revenue(PID, _state.property_owners[PID])


async def test_a_deed_bought_after_todays_claim_hasnt_paid_and_starts_now(db):
    now = time.time()
    await _give_property(9468, PID, acquired_at=now)
    _claimed(9468, now - 60)                       # claimed, then bought it
    assert gift_start(_state.property_owners[PID], now + 1) == now + 1


async def test_the_prompt_warns_a_giver_who_hasnt_claimed_today(db):
    await _give_property(9469, PID)
    row = _state.property_owners[PID]
    bob = FakeMember(uid=9470)
    now = time.time()

    assert "haven't claimed your daily" in gift_terms(PROPERTIES_BY_ID[PID], row, bob, now)
    _claimed(9469, now)
    paid = gift_terms(PROPERTIES_BY_ID[PID], row, bob, now)
    assert "haven't claimed" not in paid and "from the next daily reset" in paid


# ── which words are a gift ───────────────────────────────────────────────────

OWNER, STRANGER = 9120, 9129
USER_ID = "123456789012345678"


@pytest.mark.parametrize("words, uid, expected", [
    ("Car Wash", OWNER, ("Car Wash", None)),
    ("Car Wash bob", OWNER, ("Car Wash", "bob")),
    ("<@5> Car Wash", OWNER, ("Car Wash", "<@5>")),
    ("Chicago Bears <@5>", OWNER, ("Chicago Bears", "<@5>")),
    ("Studio 54", OWNER, ("Studio 54", None)),               # their own deed, not 54 coins for "Studio"
    ("Studio 54 <@5>", OWNER, ("Studio 54", "<@5>")),
    ("Car Wash 2", OWNER, ("Car Wash 2", None)),
    (f"Car Wash {USER_ID}", OWNER, ("Car Wash", USER_ID)),   # a bare id is a user, not an amount
    ("<@5> 54", OWNER, None),
    ("bob 5k", OWNER, None),
    ("<@5> 50%", OWNER, None),
    ("Nowhere Special", OWNER, None),
    ("Car Wash <@5>", STRANGER, ("Car Wash", "<@5>")),       # not theirs: the gift says so
    ("Studio 54", STRANGER, None),                           # reads as `<user> <amount>`
    ("Studio 54 <@5>", STRANGER, None),
])
async def test_give_reads_a_property_only_where_it_isnt_a_payment(db, words, uid, expected):
    await _named_deeds(OWNER)
    assert split_gift(tuple(words.split()), uid, payable=True) == expected


async def test_a_business_named_like_a_payment_cant_take_over_give(db):
    await _named_deeds(OWNER)
    _state.property_owners["car_wash"]["custom_name"] = "bob 5k"
    _state.property_owners["tattoo_parlor"]["custom_name"] = "5k"
    assert split_gift(("bob", "5k"), STRANGER, payable=True) is None
    assert split_gift(("<@5>", "5k"), STRANGER, payable=True) is None
    assert split_gift(("<@5>", "5k"), OWNER, payable=True) is None       # an amount is an amount, even to its owner


async def test_assets_gift_reads_any_property_name(db):
    await _named_deeds(OWNER)
    assert split_gift(("Studio", "54"), STRANGER) == ("Studio 54", None)
    assert split_gift(("Nowhere",), OWNER) is None


# ── typed through discord.py's own parsing ───────────────────────────────────

@pytest.fixture
def typed(monkeypatch):
    """Run a typed message through real parsing with both cogs loaded;
    returns what was sent as (content, embed) pairs."""
    async def _no_loop(self):
        return None
    monkeypatch.setattr(EconomyCog, "cog_load", _no_loop)     # the insurance sweep loop

    async def _run(content: str, author: FakeMember, *members: FakeMember) -> list:
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        await bot.add_cog(AssetsCog(bot))
        await bot.add_cog(EconomyCog(bot))
        guild = FakeGuild(gid=GID)
        guild.me = SimpleNamespace(id=999, display_name="bot")   # read by ctx.clean_prefix
        guild.members.extend(members)
        message = SimpleNamespace(content=content, author=author, guild=guild, channel=FakeChannel(guild=guild),
                                  mentions=[], attachments=[], _state=None)
        view = StringView(content)
        ctx = commands.Context(message=message, bot=bot, view=view, prefix="!")
        view.skip_string("!")
        ctx.invoked_with = view.get_word()
        ctx.command = bot.all_commands[ctx.invoked_with]
        sent = []

        async def _send(content=None, *, embed=None, **kwargs):
            sent.append((content, embed))
        ctx.send = _send
        await ctx.command.invoke(ctx)
        return sent
    return _run


@pytest.mark.parametrize("content", [
    "!give Movie Theater <@9482>",
    "!give <@9482> Movie Theater",
    "!give Movie Theater Bob",
    '!give "Movie Theater" <@9482>',
    "!gift movie_theater <@9482>",
    "!pay Movie Theater <@9482>",
    "!assets gift Movie Theater <@9482>",
    "!assets give <@9482> Movie Theater",
])
async def test_typed_forms_give_the_property(db, typed, content):
    giver, bob = FakeMember(uid=9481, display_name="Ann"), _member(9482)
    await _give_property(giver.id, PID)
    _state.property_owners[PID].update(upgraded=True, gamble_pct=30)

    sent = await typed(content, giver, bob)

    row = _state.property_owners[PID]
    assert (row["owner_id"], row["upgraded"], row["gamble_pct"]) == (bob.id, True, None)
    assert sent[-1][1].title == "🎁 Property Gifted" and sent[-1][0] == bob.mention


async def test_give_with_no_user_asks_who(db, typed, monkeypatch):
    giver, bob = FakeMember(uid=9483), _member(9484)
    await _give_property(giver.id, PID)

    async def _pick(ctx, **kwargs):
        return bob
    monkeypatch.setattr(_assets_cog, "pick_one_user", _pick)

    await typed("!give Movie Theater", giver, bob)

    assert _state.property_owners[PID]["owner_id"] == bob.id


async def test_give_still_pays_coins(db, typed):
    giver, bob = FakeMember(uid=9485), _member(9486)
    await _give_property(giver.id, PID)
    await add_balance(giver.id, 5000)

    sent = await typed("!give <@9486> 1.5k", giver, bob)

    assert await get_balance(bob.id) == 1500 and await get_balance(giver.id) == 3500
    assert sent[-1][1].title == "💸 Payment Sent"
    assert _state.property_owners[PID]["owner_id"] == giver.id


async def test_someone_elses_business_name_cant_block_a_payment(db, typed):
    giver, bob, griefer = FakeMember(uid=9487), _member(9488), 9489
    await _give_property(griefer, PID)
    _state.property_owners[PID]["custom_name"] = "Bob 5k"
    await add_balance(giver.id, 9000)

    await typed("!give Bob 5k", giver, bob)

    assert await get_balance(bob.id) == 5000
    assert _state.property_owners[PID]["owner_id"] == griefer


async def test_give_a_property_you_dont_own_says_so(db, typed):
    giver, bob = FakeMember(uid=9490), _member(9491)
    await _give_property(9492, PID)

    sent = await typed("!give Movie Theater <@9491>", giver, bob)

    assert sent[-1][1].title == "❌ Not Yours"
    assert _state.property_owners[PID]["owner_id"] == 9492


async def test_give_a_property_is_refused_where_assets_are_off(db, typed):
    giver, bob = FakeMember(uid=9493), _member(9494)
    await _give_property(giver.id, PID)
    set_feature(GID, "assets", False)
    try:
        sent = await typed("!give Movie Theater <@9494>", giver, bob)
    finally:
        set_feature(GID, "assets", True)

    assert "Assets" in sent[-1][0] and sent[-1][1] is None
    assert _state.property_owners[PID]["owner_id"] == giver.id


async def test_bare_give_still_shows_the_usage(db, typed):
    sent = await typed("!give", FakeMember(uid=9495))
    assert sent[-1][0].startswith("Usage: `!give @user <amount>`")


# ── the manage card ──────────────────────────────────────────────────────────

async def test_the_manage_card_has_a_gift_button_on_its_own_row(db):
    from src.assets_view import AssetsView
    owner = FakeMember(uid=9496)
    await _give_property(owner.id, PID)
    _state.property_owners[PID].update(list_price=1, damaged_at=time.time(), repair_cost=500)
    view = AssetsView(AssetsCog(bot=None), owner, mode="manage")
    view.choice = PID
    view.build()

    rows: dict[int, list[str]] = {}
    for item in view.children:
        if isinstance(item, discord.ui.Button):
            rows.setdefault(item.row, []).append(item.label)

    assert rows[2] == ["Gift"]
    assert all(len(labels) <= 5 for labels in rows.values())
