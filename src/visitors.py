"""Daily visitors: a stranger, an auditor or a found briefcase that some
🗓️ clicks in a dailies channel bring, each with a gamble and a safe choice.
Claiming the daily any other way brings nobody. src/stranger.py holds the
offer maths; this is the lifecycle. See AGENTS.md: Daily visitors.

A player's record is `economy_users.visitor`: `offer` (today's, waiting for
an answer), `ignored` (an unanswered one still to settle), `rig` (the
scenario `!rig visitor` set for their next click) and `rolled` (the gameplay
day whose roll is spent). An offer's amounts, its damage target and the
insurance tiers that cover it are fixed when it rolls; only the draw waits
for the answer, so nothing stored can spoil it.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

import discord
from discord import ui

from src import global_events, state, stranger
from src.helpers import emb, C_GOLD, C_GREEN, C_GREY, C_RED

VISITOR_ODDS = 5            # one day's roll in this many brings a visitor
SETTING = "visitors"        # state.bot_settings: "on" / "off", missing means on
FREE_CAMPAIGN_MAX = 25      # the best a stranger's free Marketing Campaign rolls
# Flips to True with the consumables; until then no offer carries that row.
CONSUMABLES_LIVE = False

GAMBLE, SAFE = "gamble", "safe"


@dataclass(frozen=True)
class Scenario:
    key: str
    name: str
    emoji: str
    pitch: str                  # formatted with name and amount
    labels: dict                # choice -> button label
    words: dict                 # choice -> what `!visitor <word>` accepts
    first: str                  # the choice whose button comes first
    short: str                  # said when the gamble's worst loss is no longer on hand
    ignored: str | None = None  # the choice an unanswered offer counts as
    ignored_as: str = ""        # how the prompt and the settlement name that


SCENARIOS: dict[str, Scenario] = {s.key: s for s in (
    Scenario(
        "stranger", "Mysterious Stranger", "🕴️",
        "A stranger in a long coat stops **{name}** and taps a battered case. "
        "*\"One draw, **{amount} 🪙**. Could change your day.\"* He won't say what's inside.",
        {GAMBLE: "Take the deal", SAFE: "Walk away"},
        {GAMBLE: ("accept", "deal", "take", "pay", "yes"), SAFE: ("decline", "walk", "leave", "no", "pass")},
        GAMBLE, "He looks you over and shakes his head. *\"You had more on you this morning.\"*",
    ),
    Scenario(
        "auditor", "The Auditor", "🧾",
        "A man with a clipboard has questions about **{name}**'s books. "
        "*\"**{amount} 🪙** and this goes away. Or we do it the long way.\"*",
        {GAMBLE: "Refuse", SAFE: "Pay the fee"},
        {GAMBLE: ("refuse", "no", "decline"), SAFE: ("pay", "fee", "yes")},
        SAFE, "He checks his clipboard. *\"These aren't the books I saw this morning.\"*",
        ignored=GAMBLE, ignored_as="a refusal",
    ),
    Scenario(
        "briefcase", "Found Briefcase", "💼",
        "**{name}** finds a locked briefcase under a bench. A tag on the handle offers "
        "**{amount} 🪙** for its return.",
        {GAMBLE: "Keep it", SAFE: "Return it"},
        {GAMBLE: ("keep", "open"), SAFE: ("return", "give")},
        SAFE, "Whoever lost it saw what you were carrying this morning, and you aren't carrying it now.",
    ),
)}


# ── the record ───────────────────────────────────────────────────────────────

def enabled() -> bool:
    return state.bot_settings.get(SETTING, "on") != "off"


def _today() -> str:
    from src.economy import _ct_today
    return _ct_today()


def record(uid: int) -> dict:
    user = state.economy["users"][str(uid)]
    if not user.get("visitor"):
        user["visitor"] = {}
    return user["visitor"]


def _expire(rec: dict) -> None:
    """Drop yesterday's offer; one whose scenario counts silence as an
    answer moves to `ignored` for the next claim to settle."""
    offer = rec.get("offer")
    if offer is None or offer["day"] == _today():
        return
    del rec["offer"]
    if SCENARIOS[offer["scenario"]].ignored and "ignored" not in rec:
        rec["ignored"] = offer


def pending(uid: int) -> dict | None:
    """Today's offer still waiting for `uid`'s answer."""
    user = state.economy["users"].get(str(uid))
    if not user or not user.get("visitor"):
        return None
    _expire(user["visitor"])
    return user["visitor"].get("offer")


def rigged(uid: int) -> str | None:
    user = state.economy["users"].get(str(uid)) or {}
    return (user.get("visitor") or {}).get("rig")


def set_rig(uid: int, key: str | None) -> None:
    """Synchronous; the caller saves the economy row."""
    rec = record(uid)
    if key is None:
        rec.pop("rig", None)
    else:
        rec["rig"] = key


# ── building an offer ────────────────────────────────────────────────────────

def _active_tier(uid: int, kind: str) -> str | None:
    from src.economy import get_insurance_expiry, get_insurance_tier
    return get_insurance_tier(uid, kind) if get_insurance_expiry(uid, kind) is not None else None


def _owned(uid: int) -> list[tuple[str, dict]]:
    from src.properties import PROPERTIES_BY_ID
    return [(pid, row) for pid, row in state.property_owners.items()
            if row["owner_id"] == int(uid) and pid in PROPERTIES_BY_ID]


def _damage_target(uid: int, rng) -> tuple[str | None, int]:
    """A deed a break-in could hit and its repair bill, or (None, 0)."""
    from src.property_theft import is_damaged, theft_take
    bills = [(pid, theft_take(pid, row)) for pid, row in _owned(uid) if not is_damaged(row)]
    bills = [(pid, bill) for pid, bill in bills if bill > 0]
    return rng.choice(sorted(bills)) if bills else (None, 0)


def _campaign_room(uid: int) -> bool:
    return any((row.get("gamble_pct") is None or row["gamble_pct"] < FREE_CAMPAIGN_MAX) for _, row in _owned(uid))


def build_offer(uid: int, key: str, guild_id: int | None = None, rng=random) -> dict | None:
    """The scenario's offer from the player's own numbers right now, as the
    stored record; None when they hold too little for it to be worth making.
    Property rows are left out where `assets` is off."""
    from src.economy import insurance_exposure
    from src.features import feature_enabled
    from src.properties import portfolio_daily_revenue
    user = state.economy["users"][str(uid)]
    wallet = int(user.get("balance", 0) or 0)
    savings = insurance_exposure(uid, "personal") - wallet
    pid = None
    if key == "stranger":
        assets = guild_id is None or feature_enabled(guild_id, "assets")
        pid, bill = _damage_target(uid, rng) if assets else (None, 0)
        offer = stranger.stranger_offer(
            wallet=wallet, savings=savings, rent=portfolio_daily_revenue(uid), repair_bill=bill,
            campaign=assets and _campaign_room(uid), consumables=CONSUMABLES_LIVE)
    elif key == "auditor":
        offer = stranger.auditor_offer(wallet=wallet, savings=savings)
    else:
        offer = stranger.briefcase_offer(wallet=wallet, savings=savings, consumables=CONSUMABLES_LIVE)
    if offer is None:
        return None
    return {
        "day": _today(), "scenario": key, "price": offer.price, "sure": offer.sure,
        "rows": [[r.kind, r.weight, r.gain, r.loss, r.cover] for r in offer.rows],
        "tiers": {kind: _active_tier(uid, kind) for kind in ("personal", "property")},
        "pid": pid, "message": None,
    }


def _rows(offer: dict) -> tuple[stranger.Row, ...]:
    return tuple(stranger.Row(*r) for r in offer["rows"])


def _row(offer: dict, kind: str) -> stranger.Row | None:
    return next((r for r in _rows(offer) if r.kind == kind), None)


def amount(offer: dict) -> int:
    """The price, fee or reward the prompt shows."""
    return offer["price"] or abs(offer["sure"])


def _roll_due(rec: dict, guild_id: int | None) -> bool:
    """Whether a click may roll: once a gameplay day, or again for a rig, and
    never over a visitor still waiting. Where `gambling` is off the roll
    waits for a click in a server that allows it."""
    from src.features import feature_enabled
    _expire(rec)
    if guild_id is not None and not feature_enabled(guild_id, "gambling"):
        return False
    if "offer" in rec:
        return False
    return rec.get("rolled") != _today() or rec.get("rig") is not None


def roll(uid: int, guild_id: int | None, rng=random) -> dict | None:
    """Maybe bring `uid` a visitor. Synchronous, and the day's roll is spent
    before it returns, visitor or not; the caller saves the row. Only
    `dailies_click` calls it. A rig forces its scenario, the switch off or
    not; Visitor Day (a global event) makes the roll certain."""
    rec = record(uid)
    if not _roll_due(rec, guild_id):
        return None
    rec["rolled"] = _today()
    rig = rec.get("rig")
    if rig is None:
        if not enabled():
            return None
        if not global_events.visitor_day() and rng.random() >= 1 / VISITOR_ODDS:
            return None
    for key in ([rig] if rig else rng.sample(sorted(SCENARIOS), len(SCENARIOS))):
        offer = build_offer(uid, key, guild_id, rng)
        if offer is not None:
            rec.pop("rig", None)
            rec["offer"] = offer
            return offer
    return None


# ── the prompt ───────────────────────────────────────────────────────────────

class VisitorButton(ui.DynamicItem[ui.Button], template=r"visitor:(?P<choice>gamble|safe):(?P<uid>\d+)"):
    """Forwards to `!visitor <choice>` for the player the visitor came to."""

    def __init__(self, choice: str, uid: int, label: str = "…", primary: bool = False):
        style = discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
        super().__init__(ui.Button(label=label, style=style, custom_id=f"visitor:{choice}:{uid}"))
        self.choice, self.uid = choice, uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["choice"], int(match["uid"]))

    async def callback(self, interaction: discord.Interaction):
        from src.forwarding import button_context, forward, refusal_for
        from src.permissions import is_silenced
        guild = interaction.guild
        if is_silenced(interaction.user.id, guild.id if guild else None):
            await interaction.response.defer()
            return
        if interaction.user.id != self.uid:
            await interaction.response.send_message("This visitor isn't here for you.", ephemeral=True)
            return
        # The custom_id names only the player, so an old prompt's button
        # would otherwise answer whichever visitor is waiting today.
        offer = pending(self.uid)
        if offer is None or (offer.get("message") or [0, 0, 0])[2] != interaction.message.id:
            await interaction.response.send_message("This visitor has moved on.", ephemeral=True)
            return
        command = interaction.client.get_command("visitor")
        ctx = button_context(interaction.client, interaction, command, content=f"!visitor {self.choice}")
        refused = refusal_for(ctx, command)
        if refused:
            await interaction.response.send_message(refused, ephemeral=True)
            return
        await interaction.response.defer()
        await forward(ctx, command, self.choice)


def offer_embed(name: str, offer: dict) -> discord.Embed:
    from src.economy import next_daily_reset_ts
    scenario = SCENARIOS[offer["scenario"]]
    lines = [scenario.pitch.format(name=name, amount=f"{amount(offer):,}"), ""]
    if scenario.ignored:
        lines.append(f"Leave him waiting and he takes it as **{scenario.ignored_as}** "
                     f"at the reset <t:{next_daily_reset_ts()}:R>.")
    else:
        lines.append(f"The offer is gone at the reset <t:{next_daily_reset_ts()}:R>.")
    words = " or ".join(f"`!visitor {scenario.words[c][0]}`" for c in _order(scenario))
    lines.append(f"-# Typed: {words}.")
    return emb(f"{scenario.emoji} {scenario.name}", "\n".join(lines), C_GOLD)


def _order(scenario: Scenario) -> tuple[str, str]:
    return (scenario.first, SAFE if scenario.first == GAMBLE else GAMBLE)


def offer_view(uid: int, offer: dict) -> ui.View:
    scenario = SCENARIOS[offer["scenario"]]
    view = ui.View(timeout=None)
    for i, choice in enumerate(_order(scenario)):
        view.add_item(VisitorButton(choice, uid, scenario.labels[choice], primary=i == 0))
    return view


async def _post_offer(member, channel, guild, offer: dict):
    """Post the prompt and remember where. The claim on `message` is taken
    before the send, so two callers post one prompt."""
    from src.dailies import keep_message_in_dailies_channel
    from src.persistence import save_economy
    prior = offer.get("message")
    offer["message"] = [guild.id if guild else None, channel.id, 0]
    try:
        msg = await channel.send(embed=offer_embed(member.display_name, offer),
                                 view=offer_view(member.id, offer), silent=True)
    except Exception:
        offer["message"] = prior
        raise
    offer["message"][2] = msg.id
    if record(member.id).get("offer") is not offer:
        # Answered or replaced during the send: its buttons lead nowhere.
        await _retire_prompt(channel, offer)
        return msg
    await keep_message_in_dailies_channel(guild, channel, msg)
    await save_economy(uid=member.id)
    return msg


async def dailies_click(member, channel, guild, rng=random) -> None:
    """The 🗓️ click on the dailies embed, once its claim and scratchoffs have
    posted: the only thing that brings a visitor. Does nothing outside the
    guild's dailies channel."""
    from src.dailies import is_dailies_channel
    from src.economy import _ensure_user
    from src.persistence import save_economy
    if not is_dailies_channel(guild, channel):
        return
    await _ensure_user(member.id)
    # No await between the check and the roll that spends the day.
    due = _roll_due(record(member.id), guild.id)
    roll(member.id, guild.id, rng)
    if due:
        await save_economy(uid=member.id)
    await greet(member, channel, guild)


async def greet(member, channel, guild) -> None:
    """Settle a visitor the player left unanswered, then show today's. Safe
    to repeat: each part happens once. Where `gambling` is off it does
    nothing, and both wait for a click in a server that allows them."""
    from src.features import feature_enabled
    from src.persistence import save_economy
    user = state.economy["users"].get(str(member.id))
    if not user or not user.get("visitor"):
        return
    if guild is not None and not feature_enabled(guild.id, "gambling"):
        return
    rec = user["visitor"]
    _expire(rec)
    ignored = rec.pop("ignored", None)   # claimed before the awaits below
    if ignored is not None:
        scenario = SCENARIOS[ignored["scenario"]]
        lines = await _play(member, guild, ignored, scenario.ignored, random)
        lines.insert(0, f"**{member.display_name}** left {scenario.name.lower()} waiting, "
                        f"and he took it as {scenario.ignored_as}.")
        await save_economy(uid=member.id)
        await _show_result(member, channel, guild, ignored, lines)
    offer = rec.get("offer")
    if offer is not None and offer.get("message") is None:
        await _post_offer(member, channel, guild, offer)


# ── answering ────────────────────────────────────────────────────────────────

def choice_for(offer: dict, word: str) -> str | None:
    word = word.lower()
    if word in (GAMBLE, SAFE):
        return word
    scenario = SCENARIOS[offer["scenario"]]
    return next((c for c in (GAMBLE, SAFE) if word in scenario.words[c]), None)


def _liquid(uid: int) -> tuple[int, int]:
    from src.economy import insurance_exposure
    wallet = int(state.economy["users"][str(uid)].get("balance", 0) or 0)
    return wallet, insurance_exposure(uid, "personal") - wallet


def refusal(uid: int, offer: dict, choice: str, guild=None) -> str | None:
    """Why the player can't make this choice right now, or None. A gamble
    needs its price and its worst loss still on hand, or handing coins to
    someone else before the draw would dodge the losing rows."""
    from src.spending import can_cover
    wallet, savings = _liquid(uid)
    if choice == GAMBLE:
        worst = max((r.loss for r in _rows(offer) if r.cover == "personal"), default=0)
        if not can_cover(uid, offer["price"], guild):
            return f"You need **{offer['price']:,} 🪙** in your wallet for this."
        if wallet + savings < offer["price"] + worst:
            return (f"{SCENARIOS[offer['scenario']].short} "
                    f"Come back with **{offer['price'] + worst:,} 🪙** between your wallet and savings.")
    if choice == SAFE and offer["sure"] < 0 and wallet + savings < -offer["sure"]:
        return f"You can't cover the **{-offer['sure']:,} 🪙** fee."
    return None


async def _take(uid: int, loss: int, first: str) -> int:
    """Take up to `loss` from the wallet and savings, `first` first. Returns
    what was taken; moving coins between the two dodges nothing."""
    from src.economy import deduct_balance, get_balance, seize_from_savings
    taken = 0
    for source in (first, "savings" if first == "wallet" else "wallet"):
        left = loss - taken
        if left <= 0:
            break
        if source == "wallet":
            part = min(left, await get_balance(uid))
            if part > 0 and await deduct_balance(uid, part):
                taken += part
        else:
            taken += await seize_from_savings(uid, left)
    return taken


async def _theft(member, guild, offer: dict, loss: int, first: str) -> tuple[int, int]:
    """(taken, refunded). The refund is capped at the tier held when the
    offer rolled, and logged by insurance_refund for the claims surcharge."""
    from src.economy import insurance_refund, record_crime_event
    gid = guild.id if guild else None
    taken = await _take(member.id, loss, first)
    cap = offer["tiers"].get("personal")
    refund = 0
    if taken and cap is not None:
        refund = await insurance_refund(member.id, taken, guild_id=gid, holder_name=member.display_name, tier_cap=cap)
    if taken:
        await record_crime_event(gid or 0, member.id, lost=taken - refund)
    return taken, refund


def _refund_line(refund: int) -> str:
    return f" 🛡️ Your insurance refunded **{refund:,} 🪙**." if refund else ""


async def _damage(member, offer: dict) -> str | None:
    """Damage the deed the offer named, covered as when it rolled. None when
    the deed has since been sold or damaged."""
    from src.economy import insurance_tier_info, lower_insurance_tier, record_insurance_claim
    from src.persistence import save_property_owner
    from src.properties import PROPERTIES_BY_ID
    from src.property_repair import auto_repair
    from src import property_theft
    pid, uid = offer["pid"], member.id
    row = state.property_owners.get(pid)
    if row is None or row["owner_id"] != uid or property_theft.is_damaged(row) or pid not in PROPERTIES_BY_ID:
        return None
    bill = _row(offer, "damage").loss
    property_theft.damage(row, bill, time.time())
    tier = lower_insurance_tier(offer["tiers"].get("property"), _active_tier(uid, "property"), "property")
    if tier is None:
        row.update(repair_cover_pct=0, repair_cover_cap=0)
    else:
        info = insurance_tier_info(tier, "property")
        row.update(repair_cover_pct=int(info["refund_pct"]), repair_cover_cap=int(info["refund_cap"]))
    covered, share = property_theft.repair_split(row)
    record_insurance_claim(uid, "property", covered)
    await save_property_owner(pid, row)
    name = row.get("custom_name") or PROPERTIES_BY_ID[pid]["name"]
    text = (f"He was casing the place. **{name}** was broken into: its income is down "
            f"{property_theft.DAMAGE_PCT}% until it's repaired.")
    fixed, spent = await auto_repair(uid, [pid])
    if fixed:
        return text + f" Auto-repair fixed it for **{spent:,} 🪙**."
    cover = f", **{covered:,} 🪙** of it covered by your insurance" if covered else ""
    return text + f" The repair bill is **{bill:,} 🪙**{cover}: `!assets repair`."


async def _campaign(member, rng) -> str | None:
    """A free Marketing Campaign on the deed it helps most; None when the
    roll beats none of the player's deeds."""
    from src.persistence import save_property_owner
    from src.properties import GAMBLE_NAME, PROPERTIES_BY_ID, daily_revenue, gamble_outcome
    pct = rng.randint(1, FREE_CAMPAIGN_MAX)
    best = None
    for pid, row in sorted(_owned(member.id)):
        current = row.get("gamble_pct")
        gain = (pct - (current or 0)) * daily_revenue(PROPERTIES_BY_ID[pid]["cost"])
        if (current is None or current < pct) and (best is None or gain > best[0]):
            best = (gain, pid, row)
    if best is None:
        return None
    _, pid, row = best
    row["gamble_pct"] = pct
    await save_property_owner(pid, row)
    name = row.get("custom_name") or PROPERTIES_BY_ID[pid]["name"]
    emoji, _, headline = gamble_outcome(pct)
    return (f"He was an ad man with a favour to burn. **{name}** gets a free {GAMBLE_NAME}: "
            f"{emoji} *\"{headline}\"* (**{pct:+d}%** of base revenue).")


async def _jail(member, offer: dict) -> str:
    from src.cogs.economy_cog import crime_jail_seconds
    from src.persistence import save_economy
    take = getattr(_row(offer, "cash"), "gain", 0)
    user = state.economy["users"][str(member.id)]
    until = time.time() + crime_jail_seconds(take)
    serving = float(user.get("jail_until") or 0)
    if serving >= until:
        # Never swap a longer sentence, or its bail, for this one.
        return ("It was evidence, and the police find it on you. "
                f"You're already serving longer than it carries, until <t:{int(serving)}:R>.")
    user["jail_until"] = until
    user["jail_reason"] = "Caught carrying a stolen briefcase"
    user["bail_amount"] = take
    user["bail_price"] = None
    await save_economy(uid=member.id)
    return f"It was evidence, and the police find it on you. Jailed until <t:{int(until)}:F> (<t:{int(until)}:R>)."


async def _play(member, guild, offer: dict, choice: str, rng) -> list[str]:
    """Carry out a choice on an offer already taken off the record (and
    its price already paid), and return what happened. The draw happens
    here, never earlier."""
    from src.economy import add_balance
    uid, gid = member.id, guild.id if guild else None
    key = offer["scenario"]
    if choice == SAFE:
        if key == "stranger":
            return ["You keep walking. He tips his hat and is gone."]
        if key == "auditor":
            paid = await _take(uid, -offer["sure"], "wallet")
            return [f"You pay **{paid:,} 🪙** and he closes the file."]
        await add_balance(uid, offer["sure"], guild_id=gid, holder_name=member.display_name)
        return [f"Its owner is relieved and pays the reward: **+{offer['sure']:,} 🪙**."]

    lines = [f"You hand over **{offer['price']:,} 🪙**."] if offer["price"] else []
    row = stranger.draw(stranger.Offer(key, _rows(offer), offer["price"], offer["sure"]), rng)
    kind = row.kind
    if kind == "damage":
        text = await _damage(member, offer)
        kind = "vanish" if text is None else kind
        if text:
            lines.append(text)
    if kind == "campaign":
        text = await _campaign(member, rng)
        windfall = _row(offer, "windfall")
        if text:
            lines.append(text)
        elif windfall is not None:
            row, kind = windfall, "windfall"
        else:
            kind = "vanish"
    if kind in ("double", "windfall", "cash"):
        await add_balance(uid, row.gain, guild_id=gid, holder_name=member.display_name)
        lines.append({
            "double": f"The case holds a second payday, your daily and a day's rent: **+{row.gain:,} 🪙**.",
            "windfall": f"The case is stuffed with cash: **+{row.gain:,} 🪙**.",
            "cash": f"You force the lock. It's full of cash: **+{row.gain:,} 🪙**.",
        }[kind])
    elif kind in ("wallet_theft", "savings_theft"):
        first = "wallet" if kind == "wallet_theft" else "savings"
        taken, refund = await _theft(member, guild, offer, row.loss, first)
        lines.append({
            ("stranger", "wallet"): "It was a distraction. His partner lifted **{n} 🪙** from your wallet.",
            ("stranger", "savings"): "The case held forged papers, and **{n} 🪙** left your savings before the bank caught on.",
            ("auditor", "wallet"): "He wasn't bluffing. **{n} 🪙** is seized from your wallet.",
            ("auditor", "savings"): "He wasn't bluffing. **{n} 🪙** is seized from your savings.",
            ("briefcase", "wallet"): "Its owner's people find you first and take **{n} 🪙** for the trouble.",
        }[(key, first)].format(n=f"{taken:,}") + _refund_line(refund))
    elif kind == "jail":
        lines.append(await _jail(member, offer))
    elif kind == "bluff":
        lines.append("He blinks first. There was no audit, and he leaves without a coin.")
    elif kind == "vanish":
        lines.append("When you look up, he's gone, and so is the case.")
    return lines


async def _show_result(member, channel, guild, offer: dict, lines: list[str], *, send=None):
    """Post the result (kept until the reset in the dailies channel) and
    retire the prompt it answers."""
    from src.dailies import keep_message_in_dailies_channel
    from src.economy import get_balance
    scenario = SCENARIOS[offer["scenario"]]
    body = "\n".join(lines) + f"\nBalance: **{await get_balance(member.id):,} 🪙**"
    embed = emb(f"{scenario.emoji} {scenario.name}", body, C_GREEN)
    msg = await send(embed=embed) if send else await channel.send(embed=embed, silent=True)
    await keep_message_in_dailies_channel(guild, channel, msg)
    await _retire_prompt(channel, offer)


async def _retire_prompt(channel, offer: dict) -> None:
    ref = offer.get("message")
    if not ref or not ref[2]:
        return
    target = channel if channel.id == ref[1] else None
    if target is None and getattr(channel, "guild", None) is not None:
        target = channel.guild.get_channel(ref[1]) or channel.guild.get_thread(ref[1])
    if target is None:
        return  # in another server: its buttons answer "moved on" (VisitorButton)
    try:
        await target.get_partial_message(ref[2]).edit(view=None)
    except discord.HTTPException:
        pass  # the prompt may be gone; the answer stands


async def answer(ctx, word: str | None) -> None:
    """`!visitor [word]`: bare shows today's visitor again; a word answers."""
    from src.persistence import save_economy
    from src.spending import offer_savings, spend
    member, guild = ctx.author, ctx.guild
    offer = pending(member.id)
    if offer is None:
        await ctx.send(embed=emb("🚪 No Visitor", "Nobody is waiting for you today.", C_GREY))
        return
    scenario = SCENARIOS[offer["scenario"]]
    if word is None:
        old = offer.get("message")
        if old is not None and not old[2]:
            return  # a prompt for it is being posted right now
        # _post_offer claims `message` before its send; the old prompt goes after.
        await _post_offer(member, ctx.channel, guild, offer)
        await _retire_prompt(ctx.channel, {"message": old})
        return
    choice = choice_for(offer, word)
    if choice is None:
        options = " or ".join(f"`!visitor {scenario.words[c][0]}`" for c in _order(scenario))
        await ctx.send(embed=emb(f"{scenario.emoji} {scenario.name}", f"Answer with {options}.", C_RED))
        return
    refused = refusal(member.id, offer, choice, guild)
    if refused is None:
        # A fee for the safe choice is a price too.
        if not await offer_savings(ctx, member.id, offer["price"] if choice == GAMBLE else -offer["sure"]):
            return
        # The prompt is a long await: the offer may be answered or expired.
        if pending(member.id) is not offer:
            await ctx.send(embed=emb("🚪 No Visitor", "Nobody is waiting for you any more. You were not charged.", C_GREY))
            return
        refused = refusal(member.id, offer, choice, guild)
    if refused:
        await ctx.send(embed=emb(f"{scenario.emoji} {scenario.name}", refused, C_RED))
        return
    # Taken off the record before any await: a second press finds nothing.
    rec = record(member.id)
    del rec["offer"]
    if choice == GAMBLE and offer["price"] and not await spend(member.id, offer["price"]):
        rec["offer"] = offer
        await ctx.send(embed=emb(f"{scenario.emoji} {scenario.name}",
                                 f"You need **{offer['price']:,} 🪙** in your wallet for this.", C_RED))
        return
    lines = await _play(member, guild, offer, choice, random)
    lines.insert(0, f"**{member.display_name}**: {scenario.labels[choice]}.")
    await save_economy(uid=member.id)
    await _show_result(member, ctx.channel, guild, offer, lines, send=ctx.send)


async def send_now(member, channel, guild, key: str) -> bool:
    """`!rig visitor … now`: bring the scenario to `member` at once,
    replacing any offer they have. False when it has no offer to make."""
    offer = build_offer(member.id, key, guild.id if guild else None)
    if offer is None:
        return False
    rec = record(member.id)
    old = rec.get("offer")
    rec["offer"] = offer
    # Posted first: _post_offer claims `message` before any await, so a
    # claim's greet can't post the new offer too.
    await _post_offer(member, channel, guild, offer)
    if old is not None:
        await _retire_prompt(channel, old)
    return True
