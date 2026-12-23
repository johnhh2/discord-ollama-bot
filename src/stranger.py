"""Daily visitors: each scenario's offer, its rows and its solved amount.

Every offer is a gamble against a safe choice. The stranger's gamble costs
`price` and walking away is free; the auditor's gamble is refusing a fee
(`sure` below zero); the briefcase's is keeping it over the finder's reward
(`sure` above zero). Rows are built from the player's own numbers, so every
amount is fixed in coins. A row's loss is gross; the insurance type in
`cover` pays its share back, and half of that returns to the insurer through
the claims surcharge (INSURANCE_SURCHARGE_PCT), which is why the maths counts
only the part of a refund the player keeps.

The price, fee or reward is solved, not tuned. It puts the gamble
BASIC_SHORTFALL of a tier step behind the safe choice at the lowest
insurance tier, so the lowest tier loses a little by gambling, every better
one wins, and no cover loses more, whatever mix of rent and cash the player
holds. Consumables, the campaign and jail count as zero coins.

Everything here is pure; randomness comes through a passed-in `rng`.
src/visitors.py rolls an offer on a dailies click and plays it out (see
AGENTS.md: Daily visitors).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from fractions import Fraction

from src.config import DAILY_REWARD, INSURANCE_SURCHARGE_PCT, INSURANCE_TYPES

STRANGER_WEIGHTS = {
    "double": 25,
    "windfall": 15,
    "consumable": 15,
    "vanish": 13,
    "wallet_theft": 12,
    "damage": 10,
    "savings_theft": 8,
    "campaign": 2,
}
AUDITOR_WEIGHTS = {"bluff": 50, "wallet_theft": 30, "savings_theft": 20}
BRIEFCASE_WEIGHTS = {"cash": 50, "wallet_theft": 25, "jail": 15, "consumable": 10}

WINDFALL_PCT = 10
THEFT_PCT = 10
SEIZURE_PCT = 15
BRIEFCASE_PCT = 15
BRIEFCASE_MIN = 1_000
BASIC_SHORTFALL = Fraction(1, 3)
MIN_AMOUNT = 100


@dataclass(frozen=True)
class Row:
    kind: str
    weight: int
    gain: int = 0
    loss: int = 0
    cover: str | None = None


@dataclass(frozen=True)
class Offer:
    scenario: str
    rows: tuple[Row, ...]
    price: int = 0
    sure: int = 0


def _tier(kind: str, rank: int) -> str:
    """The type's tier by rank; the catalogs run cheapest to dearest."""
    return list(INSURANCE_TYPES[kind]["tiers"])[rank]


def kept_refund(loss: int, kind: str | None, tier: str | None) -> Fraction:
    """What the tier refunds of `loss`, less the surcharge that follows it."""
    if not loss or kind is None or tier is None:
        return Fraction(0)
    info = INSURANCE_TYPES[kind]["tiers"][tier]
    refund = min(loss * int(info["refund_pct"]) // 100, int(info["refund_cap"]))
    return Fraction(refund * (100 - INSURANCE_SURCHARGE_PCT), 100)


def _mean(rows: tuple[Row, ...], tiers: dict[str, str | None]) -> Fraction:
    total = sum(r.weight for r in rows)
    return sum((r.weight * (r.gain - r.loss + kept_refund(r.loss, r.cover, tiers.get(r.cover))) for r in rows),
               Fraction(0)) / total


def expected_value(offer: Offer, personal: str | None = None, property: str | None = None) -> float:
    """Coins a player on these tiers expects from the gamble over the safe choice."""
    return float(_mean(offer.rows, {"personal": personal, "property": property}) - offer.price - offer.sure)


def _solve(rows: tuple[Row, ...]) -> int | None:
    """What the safe choice must be worth against these rows, or None when
    it is too small to offer. Rounded up, in the safe choice's favour."""
    lowest = _mean(rows, {kind: _tier(kind, 0) for kind in ("personal", "property")})
    step = _mean(rows, {kind: _tier(kind, 1) for kind in ("personal", "property")}) - lowest
    amount = math.ceil(lowest + step * BASIC_SHORTFALL)
    return amount if abs(amount) >= MIN_AMOUNT else None


def _live(rows: tuple[Row, ...]) -> tuple[Row, ...]:
    return tuple(r for r in rows if r.gain or r.loss)


def stranger_offer(*, wallet: int, savings: int, rent: int, repair_bill: int = 0,
                   campaign: bool = False, consumables: bool = True) -> Offer | None:
    """Pay a price for one draw. `rent` is today's rent across the player's
    deeds, `repair_bill` the bill of the deed a damage row would hit (0 for
    none), `campaign` whether a free campaign could improve a deed,
    `consumables` whether there is an item to hand over. Rows with nothing
    to pay or take are left out; the others keep their weights.
    """
    w = STRANGER_WEIGHTS
    rows = _live((
        Row("double", w["double"], gain=DAILY_REWARD + rent if rent else 0),
        Row("windfall", w["windfall"], gain=(wallet + savings) * WINDFALL_PCT // 100),
        Row("wallet_theft", w["wallet_theft"], loss=wallet * THEFT_PCT // 100, cover="personal"),
        Row("savings_theft", w["savings_theft"], loss=savings * THEFT_PCT // 100, cover="personal"),
        Row("damage", w["damage"], loss=repair_bill, cover="property"),
    )) + (Row("vanish", w["vanish"]),)
    if consumables:
        rows += (Row("consumable", w["consumable"]),)
    if campaign:
        rows += (Row("campaign", w["campaign"]),)
    price = _solve(rows)
    if price is None or price < 0:
        return None
    return Offer("stranger", rows, price=price)


def auditor_offer(*, wallet: int, savings: int) -> Offer | None:
    """Pay the fee (`-sure`), or refuse and risk a seizure."""
    w = AUDITOR_WEIGHTS
    rows = _live((
        Row("wallet_theft", w["wallet_theft"], loss=wallet * SEIZURE_PCT // 100, cover="personal"),
        Row("savings_theft", w["savings_theft"], loss=savings * SEIZURE_PCT // 100, cover="personal"),
    )) + (Row("bluff", w["bluff"]),)
    sure = _solve(rows)
    if sure is None:
        return None
    return Offer("auditor", rows, sure=sure)


def briefcase_offer(*, wallet: int, savings: int, consumables: bool = True) -> Offer | None:
    """Return it for the reward (`sure`), or keep it and risk its owner."""
    w = BRIEFCASE_WEIGHTS
    cash = max(BRIEFCASE_MIN, (wallet + savings) * BRIEFCASE_PCT // 100)
    rows = _live((
        Row("cash", w["cash"], gain=cash),
        Row("wallet_theft", w["wallet_theft"], loss=wallet * BRIEFCASE_PCT // 100, cover="personal"),
    )) + (Row("jail", w["jail"]),)
    if consumables:
        rows += (Row("consumable", w["consumable"]),)
    sure = _solve(rows)
    if sure is None:
        return None
    return Offer("briefcase", rows, sure=sure)


def draw(offer: Offer, rng=random) -> Row:
    return rng.choices(offer.rows, weights=[r.weight for r in offer.rows])[0]
