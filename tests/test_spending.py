"""Covering a price from savings (src/spending.py), and amounts given as a
share of the wallet, which never do. See AGENTS.md: Spending from savings."""
import ast
import asyncio
import random
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import src.confirm_view as _confirm_view
import src.spending as spending
import src.state as _state
from src.economy import get_savings_value
from src.forwarding import CapturingContext
from src.helpers import parse_amount, shop_charge
from tests.fakes.discord import FakeCtx, FakeGuild, FakeMember

pytestmark = pytest.mark.asyncio

GID = 42
UID = 7
SRC = Path(__file__).resolve().parent.parent / "src"


def _player(uid: int = UID, wallet: int = 300, savings: int = 1_000, level: int = 20) -> FakeMember:
    _state.economy["users"][str(uid)] = {
        "balance": wallet, "last_daily": 0.0, "crime_eligible": True,
        "savings": [{"amount": savings, "deposited_at": time.time()}] if savings else [],
    }
    _state.leveling.setdefault(str(GID), {})[str(uid)] = {"xp": 0, "level": level}
    return FakeMember(uid=uid, display_name=f"p{uid}")


def _ctx(member) -> FakeCtx:
    guild = FakeGuild(gid=GID)
    guild.members.append(member)
    ctx = FakeCtx(author=member, guild=guild)
    ctx.bot = SimpleNamespace(user=SimpleNamespace(id=999))
    return ctx


async def _coins(uid: int = UID) -> tuple[int, int]:
    return _state.economy["users"][str(uid)]["balance"], int(await get_savings_value(uid))


@pytest.fixture
def asked(monkeypatch):
    """Every savings or purchase prompt shown, answered by `asked.answer`."""
    log = SimpleNamespace(prompts=[], answer=lambda payer: True, meanwhile=lambda: None)

    async def _prompt(ctx, *, title, description, payer, **kwargs):
        log.prompts.append(SimpleNamespace(ctx=ctx, title=title, text=description, uid=payer.id))
        log.meanwhile()
        await asyncio.sleep(0)
        return log.answer(payer)
    monkeypatch.setattr(spending, "confirm_prompt", _prompt)
    monkeypatch.setattr(_confirm_view, "confirm_prompt", _prompt)
    return log


def _titles(ctx) -> list:
    return [e.title for e in ctx.sent_embeds]


# ── the offer and the charge ─────────────────────────────────────────────────

async def test_a_yes_takes_the_wallet_then_only_the_rest_from_savings(db, asked):
    ctx = _ctx(_player())
    assert await spending.offer_savings(ctx, UID, 500)
    assert await _coins() == (300, 1_000)  # nothing moves until the charge
    assert await shop_charge(ctx, UID, 500)
    assert await _coins() == (0, 800)
    assert "**200 🪙** from your savings" in asked.prompts[0].text


async def test_a_no_stops_the_caller_and_moves_nothing(db, asked):
    asked.answer = lambda payer: False
    ctx = _ctx(_player())
    assert not await spending.offer_savings(ctx, UID, 500)
    assert not await shop_charge(ctx, UID, 500)
    assert await _coins() == (300, 1_000)


@pytest.mark.parametrize("wallet, savings, cost", [(500, 1_000, 500), (300, 100, 500), (300, 0, 500)])
async def test_no_prompt_when_the_wallet_covers_it_or_savings_cant(db, asked, wallet, savings, cost):
    ctx = _ctx(_player(wallet=wallet, savings=savings))
    assert await spending.offer_savings(ctx, UID, cost)
    assert asked.prompts == []
    assert await shop_charge(ctx, UID, cost) is (wallet >= cost)


async def test_no_offer_where_withdrawing_is_off_or_locked(db, asked):
    ctx = _ctx(_player())
    _state.guild_settings[str(GID)] = {"features": {"savings": False}}
    await spending.offer_savings(ctx, UID, 500)
    _state.guild_settings[str(GID)] = {}
    _state.leveling[str(GID)][str(UID)]["level"] = 0
    await spending.offer_savings(ctx, UID, 500)
    assert asked.prompts == []


async def test_an_approval_covers_one_charge_and_no_more_than_was_shown(db, asked):
    ctx = _ctx(_player())
    await spending.offer_savings(ctx, UID, 500)
    _state.economy["users"][str(UID)]["balance"] = 100  # spent elsewhere meanwhile
    assert not await shop_charge(ctx, UID, 500)
    assert await _coins() == (100, 1_000)

    await spending.offer_savings(ctx, UID, 500)
    assert await shop_charge(ctx, UID, 500)
    assert not await shop_charge(ctx, UID, 100)
    assert await _coins() == (0, 600)


async def test_an_approval_stays_in_its_own_command(db, asked):
    ctx = _ctx(_player())

    async def _approve():
        await spending.offer_savings(ctx, UID, 500)
    await asyncio.create_task(_approve())
    assert not await shop_charge(ctx, UID, 500)


async def test_two_charges_at_once_cant_spend_the_same_savings(db, asked):
    ctx = _ctx(_player(wallet=0, savings=500))

    async def _buy():
        return await spending.offer_savings(ctx, UID, 400) and await shop_charge(ctx, UID, 400)
    assert sorted(await asyncio.gather(_buy(), _buy())) == [False, True]
    assert await _coins() == (0, 100)


async def test_a_purchase_prompt_carries_the_offer_itself(db, asked):
    member = _player()
    ctx = _ctx(member)
    assert await _confirm_view.confirm_purchase(ctx, title="Buy", description="A thing", cost=500, payer=member)
    assert await spending.offer_savings(ctx, UID, 500)  # already approved
    assert len(asked.prompts) == 1 and "**200 🪙** from your savings" in asked.prompts[0].text
    assert await shop_charge(ctx, UID, 500)
    assert await _coins() == (0, 800)


async def test_the_prompt_escapes_a_panel_that_captures_replies(db, asked):
    ctx = _ctx(_player())
    await spending.offer_savings(CapturingContext(ctx), UID, 500)
    assert asked.prompts[0].ctx is ctx


# ── shares of the wallet ─────────────────────────────────────────────────────

@pytest.mark.parametrize("word, amount", [("all", 300), ("ALL", 300), ("100%", 300), ("50%", 150)])
async def test_a_share_reads_the_wallet_only(db, word, amount):
    assert await parse_amount(_ctx(_player()), word) == amount


async def test_a_share_of_an_empty_wallet_is_refused_even_where_zero_is_allowed(db):
    assert await parse_amount(_ctx(_player(wallet=0)), "all", min_val=0) is None


@pytest.mark.parametrize("word", ["all", "100%"])
async def test_a_share_never_offers_savings(db, asked, word):
    from src.gambling.flip import FlipCog
    cog, ctx = FlipCog(bot=None), _ctx(_player())
    await cog.cmd_flip.callback(cog, ctx, amount=word, n="2")
    assert asked.prompts == [] and await _coins() == (300, 1_000)
    assert ctx.channel.send.call_args.kwargs["embed"].title == "💸 Insufficient Funds"


async def test_all_is_a_price_when_selling_and_an_amount_when_giving(db):
    from src.cogs.assets_cog import _reads_as_amount, _reads_as_price
    assert _reads_as_price("all") and _reads_as_amount("ALL")


async def test_withdraw_all_still_empties_savings(db):
    from src.cogs.economy_cog import EconomyCog
    cog, ctx = EconomyCog(bot=None), _ctx(_player())
    await cog.cmd_savings.callback(cog, ctx, "remove", "all")
    assert await _coins() == (1_300, 0)


# ── commands ─────────────────────────────────────────────────────────────────

async def test_flip_asks_then_bets_wallet_and_savings(db, asked, monkeypatch):
    from src.gambling.flip import FlipCog
    monkeypatch.setattr(random, "random", lambda: 0.99)
    cog, ctx = FlipCog(bot=None), _ctx(_player())
    await cog.cmd_flip.callback(cog, ctx, amount="500")
    assert len(asked.prompts) == 1 and await _coins() == (0, 800)


async def test_pay_declined_pays_nobody(db, asked):
    from src.cogs.economy_cog import EconomyCog
    asked.answer = lambda payer: False
    friend = _player(uid=8, wallet=0, savings=0)
    ctx = _ctx(_player())
    cog = EconomyCog(bot=ctx.bot)
    await cog.cmd_pay.callback(cog, ctx, friend, "500")
    assert await _coins(8) == (0, 0) and await _coins() == (300, 1_000)
    asked.answer = lambda payer: True
    await cog.cmd_pay.callback(cog, ctx, friend, "500")
    assert await _coins(8) == (500, 0) and await _coins() == (0, 800)


async def test_bail_keeps_the_player_jailed_while_it_asks(db, asked, monkeypatch):
    import src.cogs.economy_cog as economy_cog
    monkeypatch.setattr(economy_cog, "confirm_purchase", _confirm_view.confirm_purchase)
    member = _player(wallet=4_000, savings=50_000)
    user = _state.economy["users"][str(UID)]
    user.update(jail_until=time.time() + 600, bail_amount=0)
    jailed = []
    asked.meanwhile = lambda: jailed.append(user["jail_until"] > time.time())
    ctx = _ctx(member)
    cog = economy_cog.EconomyCog(bot=ctx.bot)
    await cog.cmd_bail.callback(cog, ctx, target=None)
    assert jailed == [True] and user["jail_until"] == 0
    assert await _coins() == (0, 44_000)


async def test_a_wager_asks_the_challenger_first_and_the_opponent_once_they_accept(db, asked, monkeypatch):
    import src.games.ttt_c4 as ttt
    order = []

    async def _accept(ctx, invited, **kwargs):
        order.append("invite")
        return {u.id for u in invited}
    monkeypatch.setattr(ttt, "_wait_for_confirmations", _accept)
    asked.answer = lambda payer: order.append(payer.id) or True
    ctx, foe = _ctx(_player()), _player(uid=8)
    assert await ttt._setup_pvp_game(ctx, foe, 500, "Invite")
    assert order == [UID, "invite", 8]
    assert await _coins() == (0, 800) and await _coins(8) == (0, 800)


async def test_an_opponent_who_keeps_their_savings_costs_the_challenger_nothing(db, asked, monkeypatch):
    import src.games.ttt_c4 as ttt
    monkeypatch.setattr(ttt, "_wait_for_confirmations", AsyncMock(return_value={8}))
    asked.answer = lambda payer: payer.id == UID
    ctx, foe = _ctx(_player()), _player(uid=8)
    assert not await ttt._setup_pvp_game(ctx, foe, 500, "Invite")
    assert await _coins() == (300, 1_000) and await _coins(8) == (300, 1_000)
    assert _titles(ctx)[-1] == "❌ Wager Declined"


@pytest.mark.parametrize("willing", [True, False])
async def test_a_race_takes_all_and_asks_each_racer_before_charging_any(db, asked, monkeypatch, willing):
    import src.games.race as race
    monkeypatch.setattr(race, "_wait_for_confirmations", AsyncMock(return_value={8}))
    monkeypatch.setattr(race, "_run_race", AsyncMock())
    asked.answer = lambda payer: willing
    ctx, foe = _ctx(_player(wallet=500)), _player(uid=8)
    ctx.message.mentions = [foe]
    cog = race.RaceCog(bot=ctx.bot)
    await cog.cmd_race.callback(cog, ctx, "<@8>", "all")
    assert [p.uid for p in asked.prompts] == [8]
    assert (await _coins(), await _coins(8)) == (((0, 1_000), (0, 800)) if willing
                                                 else ((500, 1_000), (300, 1_000)))
    assert bool(_state.active_race_games) is willing


async def test_a_double_leaves_the_hand_playable_when_declined(db, asked, monkeypatch):
    import src.games.blackjack as bj
    asked.answer = lambda payer: False
    member = _player()
    ctx = _ctx(member)
    card = {"rank": "5", "suit": "♠"}
    game = {"amount": 500, "player_hand": [card, card], "dealer_hand": [card, card],
            "deck": [card] * 10, "channel_id": ctx.channel.id}
    _state.active_blackjack_games[UID] = game
    await bj.blackjack_double(member, ctx.channel, ctx.guild)
    assert game["amount"] == 500 and len(game["player_hand"]) == 2 and "pending" not in game
    assert ctx.channel.send.call_args.kwargs["view"] is game["view"]
    assert await _coins() == (300, 1_000)


async def test_a_hand_that_moved_during_the_prompt_isnt_doubled(db, asked):
    import src.games.blackjack as bj
    member = _player()
    ctx = _ctx(member)
    card = {"rank": "2", "suit": "♠"}
    game = {"amount": 500, "player_hand": [card, card], "dealer_hand": [card, card],
            "deck": [card] * 10, "channel_id": ctx.channel.id}
    _state.active_blackjack_games[UID] = game
    asked.meanwhile = lambda: game["player_hand"].append(card)  # a typed `hit`
    await bj.blackjack_double(member, ctx.channel, ctx.guild)
    assert game["amount"] == 500 and await _coins() == (300, 1_000)


async def test_insurance_claims_nothing_until_the_player_answers(db, asked):
    from src.cogs.shop_cog import ShopCog
    asked.answer = lambda payer: False
    ctx = _ctx(_player(wallet=0, savings=100_000))
    asked.meanwhile = lambda: covered.append(UID in _state.insurance_subs or UID in _state.insurance)
    covered: list = []
    cog = ShopCog(bot=None)
    await cog._insurance_apply(ctx, "personal", "basic")
    assert covered == [False] and UID not in _state.insurance_subs
    asked.answer = lambda payer: True
    due = cog._insurance_due(UID, "personal", "basic")
    await cog._insurance_apply(ctx, "personal", "basic")
    assert _state.insurance_subs[UID] == "basic" and await _coins() == (0, 100_000 - due)


async def test_the_strangers_price_can_come_from_savings(db, asked, monkeypatch):
    from src import visitors
    member = _player(wallet=40_000, savings=1_000_000)
    offer = visitors.build_offer(UID, "stranger", GID, random)
    visitors.record(UID)["offer"] = offer
    monkeypatch.setattr("src.stranger.draw", lambda o, rng=None: next(r for r in o.rows if r.kind == "windfall"))
    _state.economy["users"][str(UID)]["balance"] = 0
    asked.answer = lambda payer: False
    await visitors.answer(_ctx(member), "deal")
    assert visitors.pending(UID) is offer
    asked.answer = lambda payer: True
    await visitors.answer(_ctx(member), "deal")
    gain = visitors._row(offer, "windfall").gain
    assert visitors.pending(UID) is None and await _coins() == (gain, 1_000_000 - offer["price"])


async def test_a_bet_button_takes_the_stake_only_after_a_yes(db, asked, monkeypatch):
    import src.gambling.scratch_view as sv
    today = "2026-05-02"
    member = _player(wallet=100)
    day = {"day": today, "stake": 500, "prop": 0}
    monkeypatch.setattr(sv, "_ct_today", lambda: today)
    monkeypatch.setattr(sv, "_admit", AsyncMock(return_value=True))
    monkeypatch.setattr(sv, "get_day", lambda uid, d: day)
    monkeypatch.setattr(sv, "open_cards", lambda uid, d: [])
    monkeypatch.setattr(sv, "redraw", AsyncMock())
    flip = AsyncMock()
    monkeypatch.setattr(sv, "play_flip", flip)
    ctx = _ctx(member)
    press = SimpleNamespace(user=member, channel=ctx.channel, guild=ctx.guild, followup=SimpleNamespace(send=AsyncMock()))
    button = sv.ScratchBetButton(UID, today, "flip", 500)

    asked.answer = lambda payer: False
    await button.callback(press)
    assert day["stake"] == 500 and not flip.called
    asked.answer = lambda payer: True
    await asyncio.gather(button.callback(press), button.callback(press))
    assert day["stake"] == 0 and flip.await_count == 1


async def test_an_ai_command_asks_too(db, asked):
    from src.ai import FEATURE_COSTS, enforce_cost
    ctx = _ctx(_player(wallet=0))
    assert await enforce_cost(ctx, "ask")
    assert await _coins() == (0, 1_000 - FEATURE_COSTS["ask"])


# ── every charge site ────────────────────────────────────────────────────────

ASKS = {"confirm_purchase", "offer_savings"}
CHARGES = {"shop_charge", "spend"}
# Charges whose asking is done by their callers.
ASKED_BY_CALLER = {"shop_charge", "_execute_purchase"}
# The wallet debits nobody is there to be asked about, and crime's takings.
UNASKED = {
    ("economy.py", "renew_insurance_subs"), ("economy.py", "add_savings"),
    ("property_repair.py", "auto_repair"), ("events.py", "_handle_tax"),
    ("visitors.py", "_take"),
    ("cogs/economy_cog.py", "_run_steal"), ("cogs/economy_cog.py", "_run_property_theft"),
    ("cogs/economy_cog.py", "cmd_mug"),
}


def _calls(fn) -> list[tuple[int, str]]:
    return sorted((n.lineno, getattr(n.func, "id", getattr(n.func, "attr", "")))
                  for n in ast.walk(fn) if isinstance(n, ast.Call))


def _functions():
    for path in sorted(SRC.rglob("*.py")):
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(fn, ast.AsyncFunctionDef):
                yield path.relative_to(SRC).as_posix(), fn


async def test_every_charge_asks_about_savings_first():
    late, seen = [], 0
    for path, fn in _functions():
        calls = _calls(fn)
        charge = next((line for line, name in calls if name in CHARGES), None)
        if charge is None or fn.name in ASKED_BY_CALLER:
            continue
        seen += 1
        if not any(name in ASKS and line < charge for line, name in calls):
            late.append(f"{path}:{charge} {fn.name}")
    assert seen > 30 and late == []


async def test_a_wallet_only_debit_is_a_deliberate_one():
    found = {(path, fn.name) for path, fn in _functions()
             if any(name == "deduct_balance" for _line, name in _calls(fn))}
    assert found == UNASKED
