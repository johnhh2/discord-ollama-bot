"""The gamble upgrade (migration 0096): a roll of GAMBLE_MIN_PCT..GAMBLE_MAX_PCT
points of base revenue, on sale where gambling is on, owned by the owner
rather than the deed. Covers the math, the purchase and re-rolls, the
gambling switch, and that every sale clears it."""
import pytest

import src.state as _state
import src.persistence as _persistence
import src.cogs.assets_cog as _assets_cog
from src.economy import add_balance, get_balance
from src.features import set_feature
from src.helpers import C_RED
from src.properties import (
    GAMBLE_MAX_PCT, GAMBLE_MIN_PCT, GAMBLE_NAME, PROPERTIES_BY_ID, PROPERTY_UPGRADES, gamble_outcome,
    bank_buyback_offer, daily_revenue, has_upgrade, property_daily_revenue, property_value, roll_gamble,
)
from src.cogs.assets_cog import AssetsCog, buyable_properties
from tests.test_properties import GID, _ctx, _give_property, _set_level

PID = "movie_theater"
NAME = "Movie Theater"
COST = PROPERTIES_BY_ID[PID]["cost"]
BASE = daily_revenue(COST)


@pytest.fixture
def rolls(monkeypatch):
    """Queue the next rolls instead of rolling."""
    queue = []
    monkeypatch.setattr(_assets_cog, "roll_gamble", lambda: queue.pop(0))
    return queue


async def _gamble(uid: int, ctx=None, word="marketing"):
    ctx = ctx or _ctx(uid)
    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name=f"{word} {NAME}")
    return ctx


async def _read_db_gamble(pid: str):
    pool = await _persistence.get_pool()
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT gamble_pct FROM property_owners WHERE property_id=?", (pid,))
            row = await cur.fetchone()
    return row[0] if row else None


# ── the math ─────────────────────────────────────────────────────────────────

def test_the_roll_adds_to_the_revenue_boost_instead_of_multiplying():
    boost = PROPERTY_UPGRADES[PID][2]
    for pct in (GAMBLE_MIN_PCT, -13, 0, 29, GAMBLE_MAX_PCT):
        row = {"owner_id": 1, "upgraded": True, "gamble_pct": pct}
        assert property_daily_revenue(PID, row) == BASE * (100 + boost + pct) // 100
    assert property_daily_revenue(PID, {"owner_id": 1, "gamble_pct": -50}) == BASE // 2
    assert property_daily_revenue(PID, {"owner_id": 1, "gamble_pct": -100}) == 0
    assert property_daily_revenue(PID, {"owner_id": 1, "gamble_pct": 100}) == 2 * BASE


def test_the_gamble_adds_nothing_to_value_or_the_buyback():
    plain = {"owner_id": 1, "upgraded": True}
    rolled = {**plain, "gamble_pct": 40}
    assert property_value(PID, rolled) == property_value(PID, plain)
    assert bank_buyback_offer(PID, rolled) == bank_buyback_offer(PID, plain)


def test_a_zero_roll_still_counts_as_bought():
    assert has_upgrade({"gamble_pct": 0}, "gamble")
    assert not has_upgrade({"gamble_pct": None}, "gamble")


def test_every_roll_has_one_outcome_and_the_extremes_their_own():
    for pct in range(GAMBLE_MIN_PCT, GAMBLE_MAX_PCT + 1):
        gamble_outcome(pct)
    assert gamble_outcome(-100)[1] == "Condemned" and gamble_outcome(-99)[1] == "Devastated"
    assert gamble_outcome(-75)[1] == "Devastated" and gamble_outcome(-74)[1] == "Gutted"
    assert gamble_outcome(0)[2] == "Nothing to Report"
    assert gamble_outcome(75)[1] == "Streamlined" and gamble_outcome(99)[1] == "Streamlined"
    assert gamble_outcome(100)[2] == "Empire Built"


def test_rolls_cover_the_whole_range():
    seen = {roll_gamble() for _ in range(5000)}
    assert min(seen) == GAMBLE_MIN_PCT and max(seen) == GAMBLE_MAX_PCT


# ── buying it ────────────────────────────────────────────────────────────────

async def test_buying_charges_the_catalog_cost_and_persists_the_roll(db, rolls):
    uid = 9301
    await _give_property(uid, PID)
    await add_balance(uid, COST + 7)
    rolls.append(-37)

    ctx = await _gamble(uid)

    assert _state.property_owners[PID]["gamble_pct"] == -37
    assert await get_balance(uid) == 7
    assert await _read_db_gamble(PID) == -37
    assert ctx.sent_embeds[-1].title == '📉 "Sales Slump"'
    assert "−37%" in ctx.sent_embeds[-1].description


@pytest.mark.parametrize("word", ["campaign", "gamble"])
async def test_the_other_type_words_also_buy_it(db, rolls, word):
    uid = 9308
    await _give_property(uid, PID)
    await add_balance(uid, COST)
    rolls.append(80)

    ctx = await _gamble(uid, word=word)

    assert _state.property_owners[PID]["gamble_pct"] == 80
    assert ctx.sent_embeds[-1].title == '⚙️ "Streamlined to Perfection"'


async def test_the_prompt_is_red_and_says_it_can_go_either_way(db, rolls, monkeypatch):
    uid = 9302
    await _give_property(uid, PID)
    await add_balance(uid, COST)
    seen = {}

    async def _capture(ctx, **kwargs):
        seen.update(kwargs)
        return False
    monkeypatch.setattr(_assets_cog, "confirm_purchase", _capture)

    await _gamble(uid)

    assert seen["color"] == C_RED and seen["cost"] == COST
    assert "```diff\n- ⚠️ RISK" in seen["description"]
    assert "**The outcome is random and can be NEGATIVE or POSITIVE" in seen["description"]
    assert _state.property_owners[PID].get("gamble_pct") is None
    assert await get_balance(uid) == COST


async def test_buying_again_rerolls_even_to_a_worse_roll(db, rolls):
    uid = 9303
    await _give_property(uid, PID)
    await add_balance(uid, 2 * COST)
    rolls += [45, -20]

    await _gamble(uid)
    ctx = await _gamble(uid)

    assert _state.property_owners[PID]["gamble_pct"] == -20
    assert await get_balance(uid) == 0
    assert ctx.sent_embeds[-1].title == '😬 "Quiet Week"'


async def test_the_reroll_prompt_names_the_roll_it_replaces(db, monkeypatch):
    uid = 9305
    await _give_property(uid, PID)
    _state.property_owners[PID]["gamble_pct"] = 12
    seen = {}

    async def _capture(ctx, **kwargs):
        seen.update(kwargs)
        return False
    monkeypatch.setattr(_assets_cog, "confirm_purchase", _capture)

    await _gamble(uid)

    assert "**replaces** your current roll of **+12%**" in seen["description"]


async def test_the_best_roll_is_locked_in(db, rolls):
    uid = 9306
    await _give_property(uid, PID)
    await add_balance(uid, 2 * COST)
    rolls += [GAMBLE_MAX_PCT, 5]

    await _gamble(uid)
    ctx = await _gamble(uid)

    assert _state.property_owners[PID]["gamble_pct"] == GAMBLE_MAX_PCT
    assert await get_balance(uid) == COST
    assert ctx.sent_embeds[-1].title == "👑 Best Roll"


async def test_a_failed_charge_restores_the_previous_roll(db, rolls):
    uid = 9304
    await _give_property(uid, PID)
    _state.property_owners[PID]["gamble_pct"] = -60
    rolls.append(30)

    await _gamble(uid)

    assert _state.property_owners[PID]["gamble_pct"] == -60


async def test_a_reroll_landing_during_the_prompt_is_not_charged_twice(db, rolls, monkeypatch):
    uid = 9307
    await _give_property(uid, PID)
    await add_balance(uid, 2 * COST)
    rolls.append(-5)

    async def _other_reroll_lands(ctx, **kwargs):
        _state.property_owners[PID]["gamble_pct"] = 70
        return True
    monkeypatch.setattr(_assets_cog, "confirm_purchase", _other_reroll_lands)

    ctx = await _gamble(uid)

    assert ctx.sent_embeds[-1].title == "🎲 Roll Changed"
    assert _state.property_owners[PID]["gamble_pct"] == 70
    assert await get_balance(uid) == 2 * COST


# ── the gambling switch ──────────────────────────────────────────────────────

async def test_refused_where_gambling_is_off(db, rolls):
    uid = 9311
    set_feature(GID, "gambling", False)
    await _give_property(uid, PID)
    await add_balance(uid, COST)

    ctx = await _gamble(uid)

    assert ctx.sent_embeds[-1].title == f"🎲 {GAMBLE_NAME}"
    assert await get_balance(uid) == COST
    assert _state.property_owners[PID].get("gamble_pct") is None


async def test_unlisted_where_gambling_is_off(db):
    uid = 9312
    set_feature(GID, "gambling", False)
    await _give_property(uid, PID)
    ctx = _ctx(uid)

    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name=None)

    assert GAMBLE_NAME not in ctx.sent_embeds[-1].description


async def test_a_roll_from_elsewhere_shows_without_a_reroll_offer_where_gambling_is_off(db):
    uid = 9315
    set_feature(GID, "gambling", False)
    await _give_property(uid, PID)
    _state.property_owners[PID]["gamble_pct"] = -40
    ctx = _ctx(uid)

    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name=None)

    desc = ctx.sent_embeds[-1].description
    assert '📉 *"Sales Slump"* (−40%)' in desc and "Re-run" not in desc


async def test_listed_with_its_warning_where_gambling_is_on(db):
    uid = 9313
    await _give_property(uid, PID)
    ctx = _ctx(uid)

    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name=None)

    desc = ctx.sent_embeds[-1].description
    assert f"🎲 **{GAMBLE_NAME}**" in desc and "can LOWER" in desc


async def test_the_asset_cards_use_the_short_label(db):
    uid = 9316
    await _give_property(uid, PID)
    _state.property_owners[PID]["gamble_pct"] = -82
    cog = AssetsCog(bot=None)
    member = _ctx(uid).author

    assert "🏚️ **Devastated** (−82%)" in cog.portfolio_embed(member).description
    manage = cog.manage_embed(member, PID).description
    assert f"**{GAMBLE_NAME}:** 🏚️ **Devastated** (−82%)" in manage and "re-roll with" in manage


async def test_on_sale_in_dms(db, rolls):
    uid = 9314
    await _give_property(uid, PID)
    await add_balance(uid, COST)
    rolls.append(12)
    ctx = _ctx(uid)
    ctx.guild = None

    await _gamble(uid, ctx)

    assert _state.property_owners[PID]["gamble_pct"] == 12


# ── sales clear it ───────────────────────────────────────────────────────────

async def test_a_listing_shows_revenue_without_the_roll(db):
    seller, buyer = 9321, 9322
    _set_level(buyer, 50)
    await _give_property(seller, PID)
    row = _state.property_owners[PID]
    row.update(gamble_pct=50, list_price=COST)

    detail = next(d for pid, _, d, _ in buyable_properties(buyer) if pid == PID)
    browse = AssetsCog(bot=None).browse_embed(buyer).description

    plain = property_daily_revenue(PID, {**row, "gamble_pct": None}, current=True)
    rolled = property_daily_revenue(PID, row, current=True)
    assert rolled != plain
    assert f"{plain:,}/day" in detail and f"{rolled:,}/day" not in detail
    # Its own line: another deed's rent can equal the rolled figure.
    listing = next(line for line in browse.splitlines() if PROPERTIES_BY_ID[PID]["name"] in line)
    assert f"{plain:,} 🪙/day" in listing and f"{rolled:,} 🪙/day" not in listing


async def test_a_market_sale_clears_the_roll(db):
    seller, buyer = 9323, 9324
    _set_level(buyer, 50)
    await _give_property(seller, PID)
    _state.property_owners[PID].update(gamble_pct=44, upgraded=True, list_price=COST)
    await add_balance(buyer, COST)

    await AssetsCog.assets_buy.callback(AssetsCog(bot=None), _ctx(buyer), name=NAME)

    row = _state.property_owners[PID]
    assert row["owner_id"] == buyer
    assert row["gamble_pct"] is None and row["upgraded"] is True
    assert await _read_db_gamble(PID) is None


async def test_selling_to_the_bank_and_rebuying_allows_another_roll(db, rolls):
    uid = 9325
    _set_level(uid, 50)
    await _give_property(uid, PID)
    await add_balance(uid, COST)
    rolls += [-45, 33]
    cog = AssetsCog(bot=None)

    await _gamble(uid)
    await AssetsCog.assets_sell.callback(cog, _ctx(uid), NAME, "1")
    assert PID not in _state.property_owners
    await add_balance(uid, 2 * COST)
    await AssetsCog.assets_buy.callback(cog, _ctx(uid), name=NAME)
    assert _state.property_owners[PID]["gamble_pct"] is None
    await _gamble(uid)

    assert _state.property_owners[PID]["gamble_pct"] == 33


# ── persistence ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pct", [GAMBLE_MIN_PCT, 0, GAMBLE_MAX_PCT, None])
async def test_the_roll_survives_a_reload(db, pct):
    await _give_property(9331, PID)
    _state.property_owners[PID]["gamble_pct"] = pct
    await _persistence.save_property_owner(PID, _state.property_owners[PID])

    _state.property_owners.clear()
    await _persistence.init_db_state()

    assert _state.property_owners[PID]["gamble_pct"] == pct
