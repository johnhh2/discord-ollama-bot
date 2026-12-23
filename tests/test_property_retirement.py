"""Retired deeds: the bank stops selling them, an owner's stays as it was
(see AGENTS.md: Real estate, rule 15)."""
import time

import pytest

import src.economy as _economy
import src.state as _state
from src.cogs.assets_cog import AssetsCog, buyable_properties
from src.economy import add_balance, get_balance
from src.properties import (
    PROPERTIES, PROPERTIES_BY_ID, PROPERTY_RELEASE_ORDER, PROPERTY_SALE_FEE_PCT, TIER_ORIGINALS,
    bank_property_revenue, copy_id, daily_revenue, find_property, is_released, is_retired, owned_properties,
    portfolio_value, property_daily_revenue, property_value, register_copy, released_properties,
)
from src.property_supply import RELEASE_THRESHOLDS, deeds_due, run_property_release
from tests.test_properties import DAY, _ctx, _give_property, _read_db_owner, _set_level

pytestmark = pytest.mark.asyncio

# What each retired deed was worth when it left the shelf: (price, revenue
# upgrade price, upgrade boost %). An owner's deed must keep these numbers.
RETIRED = {
    "newspaper_kiosk": (14_000, 17_000, 56),
    "vending_route": (16_000, 19_000, 35),
    "barber_shop": (22_000, 21_000, 67),
    "coffee_cart": (24_000, 24_000, 36),
    "thrift_shop": (19_000, 16_000, 42),
    "pet_groomer": (25_000, 25_000, 65),
    "taco_stand": (27_000, 30_000, 39),
    "bakery": (34_000, 36_000, 71),
    "pawn_shop": (90_000, 72_000, 44),
    "motel": (96_000, 93_000, 43),
    "sushi_bar": (49_000, 45_000, 71),
    "pool_hall": (72_000, 77_000, 71),
}


def _by_tier(props) -> dict[int, int]:
    counts: dict[int, int] = {}
    for p in props:
        counts[p["tier"]] = counts.get(p["tier"], 0) + 1
    return dict(sorted(counts.items()))


# ── the distribution ─────────────────────────────────────────────────────────

async def test_the_shelf_holds_fewer_low_tier_deeds_and_more_of_tiers_three_and_four():
    assert _by_tier(released_properties()) == {1: 8, 2: 8, 3: 11, 4: 6, 5: 3}


async def test_the_whole_catalog_shifts_from_tiers_one_and_two_to_three_and_four():
    sold = [p for p in PROPERTIES if not p.get("retired")]
    assert _by_tier(sold) == {1: 16, 2: 16, 3: 20, 4: 12, 5: 8}
    assert _by_tier(p for p in PROPERTIES if p.get("retired")) == {1: 8, 2: 4}


async def test_every_retired_deed_has_its_old_numbers_on_record():
    assert {p["id"] for p in PROPERTIES if p.get("retired")} == set(RETIRED)


# ── unowned: gone ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pid", sorted(RETIRED))
async def test_an_unowned_retired_deed_does_not_exist_to_players(pid):
    # In the released set too: a pool deed admitted before it was retired.
    _state.released_properties.add(pid)
    assert is_retired(pid) and not is_released(pid)
    assert find_property(PROPERTIES_BY_ID[pid]["name"]) is None and find_property(pid) is None
    assert pid not in {p["id"] for p in released_properties()}
    assert pid not in {row[0] for row in buyable_properties(1)}


async def test_the_bank_refuses_to_sell_a_retired_deed(db):
    _set_level(5, 50)
    await add_balance(5, 100_000)
    ctx = _ctx(5)
    await AssetsCog.assets_buy.callback(AssetsCog(bot=None), ctx, name="Coffee Cart")
    assert "coffee_cart" not in _state.property_owners
    assert "Unknown Property" in ctx.sent_embeds[-1].title
    assert await get_balance(5) == 100_000


async def test_browse_leaves_unowned_retired_deeds_out(db):
    _set_level(5, 50)
    ctx = _ctx(5)
    await AssetsCog.assets_browse.callback(AssetsCog(bot=None), ctx, tier=1)
    text = ctx.sent_embeds[-1].description
    assert "Lemonade Stand" in text
    assert "Coffee Cart" not in text and "Barber Shop" not in text


# ── owned: unchanged ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("pid", sorted(RETIRED))
async def test_an_owned_retired_deed_is_worth_what_it_was(db, pid):
    cost, upgrade_cost, boost = RETIRED[pid]
    await _give_property(7, pid)
    row = _state.property_owners[pid]
    assert is_released(pid) and find_property(PROPERTIES_BY_ID[pid]["name"])["id"] == pid
    assert [p["id"] for p in owned_properties(7)] == [pid]
    assert property_value(pid, row) == cost and portfolio_value(7) == cost
    assert property_daily_revenue(pid, row) == cost * 11 // 1000

    row["upgraded"] = True
    assert property_value(pid, row) == cost + upgrade_cost
    assert property_daily_revenue(pid, row) == (cost * 11 // 1000) * (100 + boost) // 100


async def test_an_owned_retired_deed_still_pays_rent(db):
    await _give_property(7, "coffee_cart")
    now = time.time()
    _state.economy["users"]["7"]["property_paid_at"] = now - DAY
    assert await bank_property_revenue(7, now) == daily_revenue(24_000)
    assert await get_balance(7) == daily_revenue(24_000)


async def test_an_owned_retired_deed_can_still_be_upgraded(db):
    _set_level(7, 50)
    await _give_property(7, "coffee_cart")
    await add_balance(7, 24_000)
    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), _ctx(7), name="Coffee Cart")
    assert _state.property_owners["coffee_cart"]["upgraded"] is True
    assert property_value("coffee_cart") == 24_000 + 24_000


async def test_an_owned_retired_deed_sells_to_another_player_with_its_upgrade(db):
    seller, buyer = 7, 8
    _set_level(seller, 50)
    _set_level(buyer, 50)
    await _give_property(seller, "pawn_shop")
    _state.property_owners["pawn_shop"]["upgraded"] = True
    await add_balance(buyer, 200_000)

    cog = AssetsCog(bot=None)
    await AssetsCog.assets_sell.callback(cog, _ctx(seller), "Pawn", "Shop", "150k")
    assert "pawn_shop" in {row[0] for row in buyable_properties(buyer)}
    await AssetsCog.assets_buy.callback(cog, _ctx(buyer), name="Pawn Shop")

    row = _state.property_owners["pawn_shop"]
    assert row["owner_id"] == buyer and row["upgraded"] is True
    assert property_value("pawn_shop", row) == 90_000 + 72_000
    assert await get_balance(seller) == 150_000 - 150_000 * PROPERTY_SALE_FEE_PCT // 100
    assert int((await _read_db_owner("pawn_shop"))[0]) == buyer


# ── the bank buyback ends it ─────────────────────────────────────────────────

async def test_selling_a_retired_deed_to_the_bank_pays_in_full_and_ends_it(db, monkeypatch):
    prompts = []

    async def _accept(ctx, **kwargs):
        prompts.append(kwargs["description"])
        return True
    monkeypatch.setattr("src.cogs.assets_cog.confirm_prompt", _accept)
    await _give_property(7, "coffee_cart")

    ctx = _ctx(7)
    await AssetsCog.assets_sell.callback(AssetsCog(bot=None), ctx, "Coffee", "Cart", "18000")
    assert await get_balance(7) == 18_000
    assert "leaves the market for good" in prompts[0]
    assert "off the market for good" in ctx.sent_embeds[-1].description
    assert "coffee_cart" not in _state.property_owners and await _read_db_owner("coffee_cart") is None
    assert find_property("Coffee Cart") is None


async def test_the_bank_never_sells_a_retired_deed_sold_back_during_a_purchase(db, monkeypatch):
    _set_level(8, 50)
    await add_balance(8, 100_000)
    await _give_property(7, "coffee_cart")
    _state.property_owners["coffee_cart"]["list_price"] = 20_000

    async def _sold_back_meanwhile(uid):
        _state.property_owners.pop("coffee_cart")
    monkeypatch.setattr("src.cogs.assets_cog._ensure_user", _sold_back_meanwhile)

    ctx = _ctx(8)
    await AssetsCog.assets_buy.callback(AssetsCog(bot=None), ctx, name="Coffee Cart")
    assert "coffee_cart" not in _state.property_owners
    assert await get_balance(8) == 100_000
    assert "No Longer Sold" in ctx.sent_embeds[-1].title


async def test_selling_any_other_deed_to_the_bank_puts_it_back_on_the_shelf(db, monkeypatch):
    prompts = []

    async def _accept(ctx, **kwargs):
        prompts.append(kwargs["description"])
        return True
    monkeypatch.setattr("src.cogs.assets_cog.confirm_prompt", _accept)
    await _give_property(7, "car_wash")

    ctx = _ctx(7)
    await AssetsCog.assets_sell.callback(AssetsCog(bot=None), ctx, "Car", "Wash", "15000")
    assert "for good" not in prompts[0]
    assert "back on the open market" in ctx.sent_embeds[-1].description
    assert find_property("Car Wash")["id"] == "car_wash"


# ── the release pass and copies ──────────────────────────────────────────────

async def test_no_index_ever_releases_a_retired_pool_deed():
    past_every_pool = max(th[-1] for th in RELEASE_THRESHOLDS.values())
    due = set(deeds_due(past_every_pool))
    assert not due & set(RETIRED)
    for ids in PROPERTY_RELEASE_ORDER.values():
        assert {pid for pid in ids if pid not in RETIRED} <= due


async def test_a_retired_slot_slows_its_tier_and_leaves_the_others_alone():
    # 0.7 is past bakery's and sushi_bar's thresholds, both retired.
    due = deeds_due(0.7)
    assert [pid for pid in due if pid in PROPERTY_RELEASE_ORDER[1]] == ["ice_cream_truck", "print_shop", "pretzel_stand"]
    assert [pid for pid in due if pid in PROPERTY_RELEASE_ORDER[2]] == ["karaoke_bar", "hardware_store"]
    assert [pid for pid in due if pid in PROPERTY_RELEASE_ORDER[3]] == ["zoo", "golf_course"]


async def test_the_reset_never_admits_a_retired_pool_deed(db, monkeypatch):
    _state.economy["last_property_release"] = "2026-12-23"
    monkeypatch.setattr(_economy, "_ct_today", lambda: "2026-12-24")
    monkeypatch.setattr("src.property_supply.development_index", lambda owned, worth: 2.0)
    new, _ = await run_property_release()
    assert "bike_repair" in new and "ice_rink" in new
    assert not set(new) & set(RETIRED)
    assert not _state.released_properties & set(RETIRED)


async def test_numbered_copies_never_bring_a_retired_deed_back():
    for tier, originals in TIER_ORIGINALS.items():
        assert not set(originals) & set(RETIRED)
        copies = {copy_id(tier, k).split("__")[0] for k in range(3 * len(originals))}
        assert copies == set(originals)
    assert "lemonade_stand" in TIER_ORIGINALS[1] and "aquarium" in TIER_ORIGINALS[3]


async def test_a_copy_of_a_retired_deed_is_retired_with_it(db):
    register_copy("coffee_cart__2")
    _state.released_properties.add("coffee_cart__2")
    assert find_property("Coffee Cart #2") is None
    await _give_property(7, "coffee_cart__2")
    assert find_property("Coffee Cart #2")["id"] == "coffee_cart__2"
    assert property_value("coffee_cart__2") == 24_000


# ── the deeds that took their place ──────────────────────────────────────────

@pytest.mark.parametrize("name, pid, cost", [
    ("Aquarium", "aquarium", 135_000),
    ("Distillery", "distillery", 180_000),
    ("Car Dealership", "car_dealership", 230_000),
    ("Museum", "museum", 290_000),
    ("Shipyard", "shipyard", 500_000),
    ("Gold Mine", "gold_mine", 750_000),
])
async def test_a_new_deed_is_bought_from_the_bank_like_any_other(db, name, pid, cost):
    _set_level(5, 50)
    await add_balance(5, cost)
    await AssetsCog.assets_buy.callback(AssetsCog(bot=None), _ctx(5), name=name)
    assert _state.property_owners[pid]["owner_id"] == 5
    assert await get_balance(5) == 0
    assert property_value(pid) == cost
