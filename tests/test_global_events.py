"""Global events (src/global_events.py): the roll, each event's effect, and
the dailies-channel announcement. See AGENTS.md: Global events."""
import asyncio
import random
import time
from types import SimpleNamespace

import discord
import pytest

import src.state as _state
import src.global_events as ge
from src.artifacts import ARTIFACTS, artifact_price, property_upgrade_cost, steal_success_chance
from src.cogs.assets_cog import AssetsCog
from src.cogs.dailies_cog import DAILIES_TITLE, refresh_dailies_channel
from src.cogs.economy_cog import EconomyCog
from src.cogs.shop_cog import ShopCog, _artifact_sell_price
from src.economy import _ensure_user, add_balance, get_balance
from src.properties import (
    PROPERTIES_BY_ID, PROPERTY_UPGRADES, claimable_property_revenue, daily_revenue, property_value,
)
from src.property_theft import success_chance
from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember
from tests.test_dailies import TODAY, FakeDailiesChannel, _make_cog, _pin_today, _StubBot

DAY = 86400.0
GID = 42


def _unroll():
    for key in (ge.DAY_KEY, ge.EVENT_KEY):
        _state.bot_settings.pop(key, None)


def _set_event(key: str | None, now: float | None = None):
    _state.bot_settings[ge.DAY_KEY] = ge._day(now)
    _state.bot_settings[ge.EVENT_KEY] = key or ge.NONE


def _set_level(uid: int, display_level: int):
    _state.leveling.setdefault(str(GID), {})[str(uid)] = {"level": display_level - 1}


async def _give_property(uid: int, pid: str, *, paid_days_ago: float):
    await _ensure_user(uid)
    now = time.time()
    _state.property_owners[pid] = {
        "owner_id": uid, "acquired_at": now - 10 * DAY, "list_price": None,
        "listed_at": None, "upgraded": False, "custom_name": None,
    }
    _state.economy["users"][str(uid)]["property_paid_at"] = now - paid_days_ago * DAY


# ── the roll ──────────────────────────────────────────────────────────────────

def test_one_day_in_event_day_odds_has_an_event():
    rng = random.Random(7)
    rolls = [ge.roll(rng) for _ in range(20_000)]
    share = sum(r is not None for r in rolls) / len(rolls)
    assert share == pytest.approx(1 / ge.EVENT_DAY_ODDS, abs=0.01)


def _retire(monkeypatch, key: str):
    """Take an event out of the roll, as `live=False` does in the catalog."""
    event = ge.EVENTS[key]
    monkeypatch.setitem(ge.EVENTS, key, event.__class__(**{**event.__dict__, "live": False}))


def test_the_roll_never_picks_an_event_that_isnt_live(monkeypatch):
    _retire(monkeypatch, "visitors")
    assert not ge.EVENTS["visitors"].live
    rng = random.Random(3)
    picked = {ge.roll(rng) for _ in range(20_000)} - {None}
    assert picked == {e.key for e in ge.EVENTS.values() if ge.can_run(e)}


def test_sales_are_rare():
    sales = [ge.EVENTS[k].weight for k in ("artifact_sale", "upgrade_sale")]
    others = [e.weight for e in ge.EVENTS.values() if e.live and e.key not in ("artifact_sale", "upgrade_sale")]
    assert max(sales) < min(others)


async def test_ensure_rolled_rolls_once_a_day(db):
    _unroll()
    always = SimpleNamespace(random=lambda: 0.0, choices=lambda keys, weights: ["surge"])
    never = SimpleNamespace(random=lambda: 0.99, choices=lambda keys, weights: ["crime_wave"])
    assert (await ge.ensure_rolled(rng=always)).key == "surge"
    assert (await ge.ensure_rolled(rng=never)).key == "surge"  # same day: kept
    assert ge.current(time.time() + DAY) is None              # tomorrow isn't rolled yet


async def test_concurrent_rolls_roll_once(monkeypatch):
    _unroll()
    saves = []

    async def _yielding_save():
        await asyncio.sleep(0)
        saves.append(dict(_state.bot_settings))
    monkeypatch.setattr("src.persistence.save_bot_settings", _yielding_save)
    surge = SimpleNamespace(random=lambda: 0.0, choices=lambda keys, weights: ["surge"])
    wave = SimpleNamespace(random=lambda: 0.0, choices=lambda keys, weights: ["crime_wave"])
    first, second = await asyncio.gather(ge.ensure_rolled(rng=surge), ge.ensure_rolled(rng=wave))
    assert first.key == second.key == "surge"
    assert all(s[ge.EVENT_KEY] == "surge" for s in saves)


async def test_a_failed_save_is_logged_and_retried(monkeypatch):
    _unroll()
    calls = []

    async def _flaky_save():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
    monkeypatch.setattr("src.persistence.save_bot_settings", _flaky_save)
    always = SimpleNamespace(random=lambda: 0.0, choices=lambda keys, weights: ["surge"])
    assert (await ge.ensure_rolled(rng=always)).key == "surge"   # not raised
    assert ge._unsaved
    await ge.ensure_rolled()
    assert len(calls) == 2 and not ge._unsaved
    await ge.ensure_rolled()
    assert len(calls) == 2


def test_a_quiet_day_and_a_retired_key_are_no_event():
    _set_event(None)
    assert ge.rolled_for() and ge.current() is None
    _state.bot_settings[ge.EVENT_KEY] = "gone_event"
    assert ge.current() is None


def test_yesterdays_event_is_over():
    _set_event("crime_wave", time.time() - DAY)
    assert not ge.active("crime_wave")


# ── Economy Surge ─────────────────────────────────────────────────────────────

async def test_surge_doubles_todays_rent_only(db):
    uid = 8801
    await _give_property(uid, "car_wash", paid_days_ago=3)   # today + two skipped days
    rent = daily_revenue(PROPERTIES_BY_ID["car_wash"]["cost"])
    plain = claimable_property_revenue(uid)
    assert plain == 3 * rent
    _set_event("surge")
    assert claimable_property_revenue(uid) == plain + rent * (ge.SURGE_RENT_MULT - 1)


async def test_surge_claim_message_says_why(db):
    from src.events import claim_daily
    uid = 8802
    await _give_property(uid, "car_wash", paid_days_ago=1)
    _set_event("surge")
    claim = await claim_daily(FakeMember(uid=uid))
    assert ge.label("surge") in claim.text


# ── Crime Wave ────────────────────────────────────────────────────────────────

def test_crime_wave_raises_steal_and_property_theft_odds():
    base = 0.4
    row = {"owner_id": 1, "secured": False}
    plain_steal, plain_deed = steal_success_chance(5, base), success_chance(5, "car_wash", row)
    _set_event("crime_wave")
    assert steal_success_chance(5, base) == pytest.approx(plain_steal * 1.5)
    assert success_chance(5, "car_wash", row) == pytest.approx(min(1.0, plain_deed * 1.5))
    assert steal_success_chance(5, 0.9) == 1.0


def test_crime_wave_raises_the_heist_but_keeps_its_cap():
    cog = EconomyCog.__new__(EconomyCog)
    crew = [FakeMember(uid=u) for u in (811, 812, 813)]
    plain = cog._bankheist_chance(FakeMember(uid=810), crew, GID)
    _set_event("crime_wave")
    assert cog._bankheist_chance(FakeMember(uid=810), crew, GID) == pytest.approx(plain * 1.5)
    assert ge.crime_chance(0.9, cap=0.95) == 0.95


# ── the sales ─────────────────────────────────────────────────────────────────

async def test_artifact_sale_charges_less_and_sells_back_at_half_the_catalog(db):
    uid = 8810
    _set_level(uid, 100)
    art = ARTIFACTS[0]
    _set_event("artifact_sale")
    price = artifact_price(art)
    assert price == art["cost"] - art["cost"] * ge.SALE_PCT // 100
    assert _artifact_sell_price(art) == art["cost"] // 2
    await add_balance(uid, price)
    cog = ShopCog(bot=None)
    await cog.shop_artifacts.callback(cog, FakeCtx(author=FakeMember(uid=uid), guild=FakeGuild(gid=GID)), "buy", "1")
    assert _state.user_artifacts[uid][art["id"]] == 1
    assert await get_balance(uid) == 0


async def test_artifact_price_change_during_the_prompt_refuses(db, monkeypatch):
    uid = 8811
    _set_level(uid, 100)
    art = ARTIFACTS[0]
    _set_event("artifact_sale")
    await add_balance(uid, art["cost"])

    async def _sale_ends_then_yes(*a, **k):
        _set_event(None)
        return True
    monkeypatch.setattr("src.cogs.shop_cog.confirm_purchase", _sale_ends_then_yes)
    ctx = FakeCtx(author=FakeMember(uid=uid), guild=FakeGuild(gid=GID))
    cog = ShopCog(bot=None)
    await cog.shop_artifacts.callback(cog, ctx, "buy", "1")
    assert art["id"] not in _state.user_artifacts.get(uid, {})
    assert await get_balance(uid) == art["cost"]
    assert "Price Changed" in ctx.sent_embeds[-1].title


async def test_renovation_sale_charges_less_but_folds_full_cost(db):
    uid = 8820
    _set_level(uid, 50)
    await _give_property(uid, "tattoo_parlor", paid_days_ago=0)
    _, up_cost, _ = PROPERTY_UPGRADES["tattoo_parlor"]
    _set_event("upgrade_sale")
    cut = up_cost - up_cost * ge.SALE_PCT // 100
    assert property_upgrade_cost(uid, up_cost) == cut
    await add_balance(uid, cut)
    ctx = FakeCtx(author=FakeMember(uid=uid), guild=FakeGuild(gid=GID), command_name="assets")
    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name="Tattoo Parlor")
    row = _state.property_owners["tattoo_parlor"]
    assert row["upgraded"] is True and await get_balance(uid) == 0
    assert property_value("tattoo_parlor", row) == PROPERTIES_BY_ID["tattoo_parlor"]["cost"] + up_cost


@pytest.mark.parametrize("artifact", [False, True])
@pytest.mark.parametrize("sale", [False, True])
def test_stacked_upgrade_discounts_never_undercut_the_buyback(artifact, sale):
    from src.properties import PROPERTY_BANK_BUYBACK_PCT, PROPERTY_SECURITY_UPGRADES
    uid = 8830
    if artifact:
        _state.user_artifacts.setdefault(uid, {})["property_upgrade_discount"] = 1
    _set_event("upgrade_sale" if sale else None)
    costs = [c for _, c, _ in PROPERTY_UPGRADES.values()] + list(PROPERTY_SECURITY_UPGRADES.values())
    for cost in costs:
        assert property_upgrade_cost(uid, cost) * 100 >= cost * PROPERTY_BANK_BUYBACK_PCT, cost


async def test_upgrade_price_change_during_the_prompt_refuses(db, monkeypatch):
    uid = 8821
    _set_level(uid, 50)
    await _give_property(uid, "tattoo_parlor", paid_days_ago=0)
    _, up_cost, _ = PROPERTY_UPGRADES["tattoo_parlor"]
    await add_balance(uid, up_cost)

    async def _sale_starts_then_yes(*a, **k):
        _set_event("upgrade_sale")
        return True
    monkeypatch.setattr("src.cogs.assets_cog.confirm_purchase", _sale_starts_then_yes)
    ctx = FakeCtx(author=FakeMember(uid=uid), guild=FakeGuild(gid=GID), command_name="assets")
    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name="Tattoo Parlor")
    assert _state.property_owners["tattoo_parlor"]["upgraded"] is False
    assert await get_balance(uid) == up_cost
    assert "Price Changed" in ctx.sent_embeds[-1].title


async def test_campaign_price_change_during_the_prompt_refuses(db, monkeypatch):
    from src.properties import gamble_cost
    uid = 8822
    _set_level(uid, 50)
    await _give_property(uid, "tattoo_parlor", paid_days_ago=0)
    await add_balance(uid, gamble_cost("tattoo_parlor"))

    async def _sale_starts_then_yes(*a, **k):
        _set_event("upgrade_sale")
        return True
    monkeypatch.setattr("src.cogs.assets_cog.confirm_purchase", _sale_starts_then_yes)
    ctx = FakeCtx(author=FakeMember(uid=uid), guild=FakeGuild(gid=GID), command_name="assets")
    await AssetsCog.assets_upgrade.callback(AssetsCog(bot=None), ctx, name="marketing Tattoo Parlor")
    assert _state.property_owners["tattoo_parlor"].get("gamble_pct") is None
    assert await get_balance(uid) == gamble_cost("tattoo_parlor")
    assert "Price Changed" in ctx.sent_embeds[-1].title


# ── the announcement ──────────────────────────────────────────────────────────

async def test_event_posts_after_the_claim_embed_and_is_kept(db, monkeypatch):
    _pin_today(monkeypatch)
    _set_event("crime_wave")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)

    await refresh_dailies_channel(bot, GID)
    await refresh_dailies_channel(bot, GID)   # a second sweep doesn't repost

    cfg = _state.guild_settings[str(GID)]
    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("crime_wave")]
    assert cfg["dailies_keep_ids"] == [channel.sent[1].id]
    assert set(channel.messages) == {m.id for m in channel.sent}
    assert cfg["global_event_posted_day"] == TODAY


async def test_no_post_on_a_quiet_day_or_where_the_feature_is_off(db, monkeypatch):
    _pin_today(monkeypatch)
    _state.guild_settings[str(GID)] = {"dailies_channel": 500, "features": {"artifacts": False}}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)
    _set_event("artifact_sale")
    await refresh_dailies_channel(bot, GID)
    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE]
    assert _state.guild_settings[str(GID)]["global_event_posted_day"] == TODAY


async def test_an_unrolled_day_is_left_for_the_next_tick(db, monkeypatch):
    _pin_today(monkeypatch)
    _unroll()
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    await refresh_dailies_channel(_StubBot(channel=channel), GID)
    assert "global_event_posted_day" not in _state.guild_settings[str(GID)]


async def test_a_lost_claim_embed_brings_the_event_back(db, monkeypatch):
    _pin_today(monkeypatch)
    _set_event("surge")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)
    channel.messages.pop(_state.guild_settings[str(GID)]["dailies_message_id"])
    channel.sent.clear()

    await refresh_dailies_channel(bot, GID)

    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("surge")]
    assert set(channel.messages) == {m.id for m in channel.sent}


async def test_the_tick_posts_a_missing_event_without_purging(db, monkeypatch):
    _pin_today(monkeypatch)
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)                  # a quiet day: nothing posted
    _set_event("crime_wave")
    _state.guild_settings[str(GID)].pop("global_event_posted_day")
    result = await channel.send(content="a fresh flip result")
    purges = len(channel.purge_calls)

    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)

    assert len(channel.purge_calls) == purges
    assert result.id in channel.messages
    assert channel.sent[-1].embed.title == ge.label("crime_wave")
    assert channel.sent[-1].id in _state.guild_settings[str(GID)]["dailies_keep_ids"]


# ── !rig event ────────────────────────────────────────────────────────────────

def _rig_ctx():
    return FakeCtx(author=FakeMember(uid=7_401), guild=FakeGuild(gid=GID))


async def _rig(name=None):
    from src.gambling.slots import SlotsCog
    from tests.test_money_flows import _StubBot as _MoneyBot
    cog = SlotsCog(bot=_MoneyBot())
    ctx = _rig_ctx()
    await cog.cmd_rig_event.callback(cog, ctx, name=name)
    return ctx


async def test_rig_event_is_global_admin_and_hidden():
    import json
    from src.permissions import get_command_perm
    with open("src/command_perms.json", encoding="utf-8") as f:
        _state.command_perms.update(json.load(f))
    assert get_command_perm("rig event") == {"tier": "global_admin", "hidden": True}


@pytest.mark.parametrize("typed", ["crime wave", "Crime_Wave", "crimewave"])
async def test_rig_event_sets_todays_event_by_name_or_key(db, typed):
    ctx = await _rig(name=f"{typed} today")
    assert ge.active("crime_wave")
    assert "Rigged" in ctx.sent_embeds[-1].title


async def test_rig_event_none_makes_a_quiet_day(db):
    _set_event("surge")
    await _rig(name="none today")
    assert ge.rolled_for() and ge.current() is None


async def test_rig_event_refuses_unknown_and_not_live_events(db, monkeypatch):
    _retire(monkeypatch, "visitors")
    _set_event("surge")
    ctx = await _rig(name="meteor shower today")
    assert "Unknown" in ctx.sent_embeds[-1].title
    ctx = await _rig(name="visitor day today")
    assert "Not Available" in ctx.sent_embeds[-1].title
    assert ge.active("surge")                               # neither changed anything


def _answer_day(monkeypatch, when):
    seen = {}

    async def _choose(ctx, *, choices, **kwargs):
        seen["choices"] = choices
        return when
    monkeypatch.setattr("src.gambling.slots.confirm_choice", _choose)
    return seen


@pytest.mark.parametrize("when, extra", [("today", []), ("tomorrow", ["roll"])])
async def test_bare_rig_event_asks_the_day_then_picks_from_the_live_events(db, monkeypatch, when, extra):
    seen = {}

    async def _pick(ctx, *, options, **kwargs):
        seen["options"] = [v for _, v in options]
        return ["artifact_sale"]
    monkeypatch.setattr("src.gambling.slots.pick_from_list", _pick)
    _answer_day(monkeypatch, when)
    await _rig()
    assert seen["options"] == [e.key for e in ge.EVENTS.values() if ge.can_run(e)] + ["none"] + extra
    assert ge.active("artifact_sale") == (when == "today")
    assert ge.queued() == (None if when == "today" else "artifact_sale")


async def test_rig_event_without_a_day_asks_with_tomorrow_highlighted(db, monkeypatch):
    seen = _answer_day(monkeypatch, None)                  # the prompt cancelled
    await _rig(name="surge")
    assert [c["value"] for c in seen["choices"] if c.get("default")] == ["tomorrow"]
    assert ge.current() is None and ge.queued() is None


async def test_rig_event_answered_tomorrow_queues_it(db, monkeypatch):
    _answer_day(monkeypatch, "tomorrow")
    ctx = await _rig(name="surge")
    assert ge.current() is None and ge.queued() == "surge"
    assert "Tomorrow's event" in ctx.sent_embeds[-1].description


# ── a rig for tomorrow ────────────────────────────────────────────────────────

_ROLLS_CRIME = SimpleNamespace(random=lambda: 0.0, choices=lambda keys, weights: ["crime_wave"])
_ROLLS_QUIET = SimpleNamespace(random=lambda: 0.99, choices=lambda keys, weights: ["crime_wave"])


async def test_tomorrows_rig_leaves_today_and_replaces_the_next_roll(db):
    _set_event("upgrade_sale")
    await _rig(name="surge tomorrow")
    assert ge.active("upgrade_sale")                        # today untouched
    tomorrow = time.time() + DAY
    assert (await ge.ensure_rolled(tomorrow, rng=_ROLLS_CRIME)).key == "surge"
    assert ge.NEXT_KEY not in _state.bot_settings           # used once
    assert ge.current(tomorrow + DAY) is None
    assert (await ge.ensure_rolled(tomorrow + DAY, rng=_ROLLS_CRIME)).key == "crime_wave"


async def test_a_quiet_tomorrow_beats_a_roll_that_would_have_an_event(db):
    await _rig(name="none tomorrow")
    assert ge.queued() == ge.NONE
    assert await ge.ensure_rolled(time.time() + DAY, rng=_ROLLS_CRIME) is None


async def test_roll_tomorrow_clears_the_rig(db):
    await _rig(name="surge tomorrow")
    ctx = await _rig(name="roll tomorrow")
    assert ge.queued() is None and "Unrigged" in ctx.sent_embeds[-1].title
    assert (await ge.ensure_rolled(time.time() + DAY, rng=_ROLLS_CRIME)).key == "crime_wave"


async def test_roll_today_is_refused(db):
    _set_event("surge")
    ctx = await _rig(name="roll today")
    assert "Already Rolled" in ctx.sent_embeds[-1].title and ge.active("surge")


async def test_a_rig_the_bot_slept_through_expires(db):
    await _rig(name="surge tomorrow")
    assert await ge.ensure_rolled(time.time() + 2 * DAY, rng=_ROLLS_QUIET) is None
    assert ge.NEXT_KEY not in _state.bot_settings


async def test_a_rig_made_before_todays_roll_survives_it(db):
    _unroll()                                               # just after 5am: today not rolled yet
    await ge.set_tomorrow("surge")                          # its own ensure_rolled rolls today
    assert ge.rolled_for() and ge.queued() == "surge"
    assert (await ge.ensure_rolled(time.time() + DAY, rng=_ROLLS_QUIET)).key == "surge"


async def test_a_rigged_event_retired_by_its_day_rolls_as_usual(db, monkeypatch):
    await ge.set_tomorrow("surge")
    _retire(monkeypatch, "surge")
    assert (await ge.ensure_rolled(time.time() + DAY, rng=_ROLLS_CRIME)).key == "crime_wave"


async def test_a_day_prompt_answered_after_5am_rigs_nothing(db, monkeypatch):
    days = iter(["100", "101"])                              # the prompt straddles the reset
    real_day = ge._day
    monkeypatch.setattr(ge, "_day", lambda now: next(days) if now is None else real_day(now))
    _answer_day(monkeypatch, "tomorrow")
    ctx = await _rig(name="surge")
    assert "Rolled Over" in ctx.sent_embeds[-1].title
    assert ge.NEXT_KEY not in _state.bot_settings


async def test_a_dropped_rig_is_logged(db, caplog):
    await ge.set_tomorrow("surge")
    with caplog.at_level("WARNING"):
        await ge.ensure_rolled(time.time() + 2 * DAY, rng=_ROLLS_QUIET)
    assert "dropped surge" in caplog.text


async def test_tomorrows_rig_survives_a_restart_and_roll_clears_its_row(db, monkeypatch):
    from src.persistence.settings import save_bot_settings as real_save
    from tests.test_admin_log_channel import _read_bot_setting
    monkeypatch.setattr("src.persistence.save_bot_settings", real_save)
    await ge.set_tomorrow("crime_wave")
    assert await _read_bot_setting(ge.NEXT_KEY) == f"{ge.tomorrow()}:crime_wave"
    await ge.clear_tomorrow()
    assert await _read_bot_setting(ge.NEXT_KEY) is None


async def test_set_tomorrow_refuses_an_event_that_isnt_live(db, monkeypatch):
    _retire(monkeypatch, "visitors")
    with pytest.raises(ValueError):
        await ge.set_tomorrow("visitors")
    assert ge.queued() is None


async def _submit_rig_form(monkeypatch, picked):
    from src.gambling.slots import SlotsCog
    from tests.test_money_flows import _StubBot as _MoneyBot

    async def _form(ctx, **kwargs):
        return picked
    monkeypatch.setattr("src.gambling.slots.open_forms", _form)
    cog = SlotsCog(bot=_MoneyBot())
    ctx = _rig_ctx()
    await cog.cmd_rig.callback(cog, ctx)                      # bare `!rig`
    return ctx


async def test_bare_rig_offers_the_global_event_without_a_player(db, monkeypatch):
    _answer_day(monkeypatch, "tomorrow")

    async def _pick(ctx, **kwargs):
        return ["crime_wave"]
    monkeypatch.setattr("src.gambling.slots.pick_from_list", _pick)
    await _submit_rig_form(monkeypatch, ("event", {}))
    assert ge.queued() == "crime_wave"


async def test_the_rig_form_shows_tomorrows_rig(db, monkeypatch):
    from src.gambling.slots import SlotsCog
    from tests.test_money_flows import _StubBot as _MoneyBot
    seen = {}

    async def _form(ctx, *, description, **kwargs):
        seen["description"] = description
    monkeypatch.setattr("src.gambling.slots.open_forms", _form)
    await ge.set_tomorrow("crime_wave")
    cog = SlotsCog(bot=_MoneyBot())
    await cog._rig_form(_rig_ctx(), kind=None, target=None, qty=None)
    assert f"**Tomorrow's global event (rigged):** {ge.label('crime_wave')}" in seen["description"]


async def test_a_rigged_event_replaces_the_announcement(db, monkeypatch):
    _pin_today(monkeypatch)
    _set_event("surge")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)
    surge_post = channel.sent[-1]

    await _rig(name="crime wave today")
    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)
    await cog._reset_task.coro(cog)                         # settled: no second post

    cfg = _state.guild_settings[str(GID)]
    assert surge_post.delete.await_count == 1
    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("surge"), ge.label("crime_wave")]
    assert cfg["dailies_keep_ids"] == [channel.sent[-1].id]


async def test_set_today_refuses_an_event_that_isnt_live(db, monkeypatch):
    _retire(monkeypatch, "visitors")
    _set_event("surge")
    with pytest.raises(ValueError):
        await ge.set_today("visitors")
    assert ge.active("surge")


def test_rig_event_is_gated_by_the_economy_not_gambling():
    from src.features import command_features
    assert command_features("rig event") == ("economy",)
    assert command_features("rig slots") == ("gambling",)


async def _posted_surge(monkeypatch, features=None):
    _pin_today(monkeypatch)
    _set_event("surge")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500, "features": features or {}}
    channel = FakeDailiesChannel(500)
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)
    return channel, bot


async def test_a_rig_to_an_event_switched_off_here_only_removes_the_post(db, monkeypatch):
    channel, bot = await _posted_surge(monkeypatch, features={"artifacts": False})
    surge_post = channel.sent[-1]
    await ge.set_today("artifact_sale")
    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)

    cfg = _state.guild_settings[str(GID)]
    assert surge_post.delete.await_count == 1
    assert channel.sent[-1] is surge_post                    # nothing new posted
    assert cfg["global_event_posted_key"] == "artifact_sale"
    assert surge_post.id not in cfg.get("dailies_keep_ids", [])


async def test_overlapping_posts_replace_once(db, monkeypatch):
    from src.cogs.dailies_cog import post_global_event
    channel, bot = await _posted_surge(monkeypatch)
    real_fetch = channel.fetch_message

    async def _yielding_fetch(mid):
        await asyncio.sleep(0)
        return await real_fetch(mid)
    channel.fetch_message = _yielding_fetch
    await ge.set_today("crime_wave")
    await asyncio.gather(post_global_event(bot, GID), post_global_event(bot, GID))
    assert [m.embed.title for m in channel.sent].count(ge.label("crime_wave")) == 1


class _Resp503:
    status = 503
    reason = "Service Unavailable"


class _ManyChannelsBot(_StubBot):
    def __init__(self, channels):
        super().__init__()
        self._channels = {c.id: c for c in channels}

    def get_channel(self, ch_id):
        return self._channels.get(ch_id)


async def test_the_event_posts_in_every_servers_dailies_channel(db, monkeypatch):
    _pin_today(monkeypatch)
    channels = [FakeDailiesChannel(500 + i) for i in range(3)]
    for i, channel in enumerate(channels):
        _state.guild_settings[str(GID + i)] = {"dailies_channel": channel.id}
    bot = _ManyChannelsBot(channels)
    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)                         # the 5am reset: a quiet day
    _set_event("crime_wave")                                # then rigged for today
    await cog._reset_task.coro(cog)

    for i, channel in enumerate(channels):
        assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("crime_wave")]
        assert channel.sent[-1].id in _state.guild_settings[str(GID + i)]["dailies_keep_ids"]


async def test_the_event_post_outlives_the_five_minute_sweep(db, monkeypatch):
    from src.cogs.dailies_cog import _delete_unless_kept
    from tests.test_dailies import _sweeper_msg
    channel, _ = await _posted_surge(monkeypatch)
    probe = _sweeper_msg(channel.sent[-1].id)
    await _delete_unless_kept(probe, 0)
    probe.delete.assert_not_awaited()


async def test_a_failed_post_is_retried_next_tick(db, monkeypatch):
    _pin_today(monkeypatch)
    _set_event("surge")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    real_send = channel.send

    async def _send(*args, embed=None, **kwargs):
        if embed is not None and embed.title == ge.label("surge"):
            raise discord.HTTPException(_Resp503(), "unavailable")
        return await real_send(*args, embed=embed, **kwargs)
    channel.send = _send
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)
    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE]

    channel.send = real_send
    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)
    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("surge")]


async def test_a_failed_post_keeps_a_stamp_another_refresh_wrote(db, monkeypatch):
    from src.cogs.dailies_cog import _post_global_event
    _pin_today(monkeypatch)
    _set_event("surge")
    cfg = _state.guild_settings.setdefault(str(GID), {"dailies_channel": 500})
    channel = FakeDailiesChannel(500)
    real_send = channel.send

    async def _send(*args, embed=None, **kwargs):
        # The settings refresh posts while this send is in flight.
        cfg["global_event_message_id"] = (await real_send(embed=embed)).id
        raise discord.HTTPException(_Resp503(), "unavailable")
    channel.send = _send
    await _post_global_event(channel, cfg, GID, TODAY)
    assert cfg["global_event_posted_day"] == TODAY


async def test_a_forbidden_post_is_not_retried_every_minute(db, monkeypatch):
    _pin_today(monkeypatch)
    _set_event("surge")
    _state.guild_settings[str(GID)] = {"dailies_channel": 500}
    channel = FakeDailiesChannel(500)
    real_send = channel.send
    attempts = []

    async def _send(*args, embed=None, **kwargs):
        if embed is not None and embed.title == ge.label("surge"):
            attempts.append(1)
            raise discord.Forbidden(_Resp503(), "missing access")
        return await real_send(*args, embed=embed, **kwargs)
    channel.send = _send
    bot = _StubBot(channel=channel)
    await refresh_dailies_channel(bot, GID)
    cog = _make_cog(bot)
    await cog._reset_task.coro(cog)
    assert len(attempts) == 1


async def test_a_deleted_event_post_comes_back_on_the_next_refresh(db, monkeypatch):
    channel, bot = await _posted_surge(monkeypatch)
    cfg = _state.guild_settings[str(GID)]
    gone = channel.sent[-1].id
    channel.messages.pop(gone)                              # a mod deleted it
    await refresh_dailies_channel(bot, GID)                 # the boot sweep

    assert [m.embed.title for m in channel.sent] == [DAILIES_TITLE, ge.label("surge"), ge.label("surge")]
    assert channel.sent[-1].id in channel.messages
    assert cfg["dailies_keep_ids"] == [channel.sent[-1].id]
    assert cfg["global_event_message_id"] == channel.sent[-1].id
    await refresh_dailies_channel(bot, GID)
    assert len(channel.sent) == 3                           # present now: not posted again


async def test_disabling_the_dailies_channel_removes_the_event_post(db, monkeypatch):
    from src.cogs.settings_cog import SettingsCog
    channel, bot = await _posted_surge(monkeypatch)
    surge_post = channel.sent[-1]
    cog = SettingsCog(bot=bot)
    ctx = FakeCtx(author=FakeMember(uid=1, administrator=True), guild=FakeGuild(gid=GID))
    ctx.bot = bot
    ctx.command.qualified_name = "settings dailies-channel"
    ctx.message.channel_mentions = []
    await cog.settings_dailies_channel.callback(cog, ctx, "clear")
    surge_post.delete.assert_awaited_once()
    assert "global_event_message_id" not in _state.guild_settings[str(GID)]
