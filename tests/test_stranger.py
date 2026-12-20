import random

import pytest

from src import stranger
from src.config import DAILY_REWARD
from src.stranger import auditor_offer, briefcase_offer, draw, expected_value, stranger_offer

TIERS = (None, "basic", "standard", "premium")

PROFILES = {
    "mixed": dict(wallet=40_000, savings=100_000, rent=5_000, repair_bill=4_000, campaign=True),
    "cash only": dict(wallet=30_000, savings=0, rent=0),
    "saver": dict(wallet=2_000, savings=400_000, rent=0),
    "landlord short of cash": dict(wallet=3_000, savings=0, rent=5_000, repair_bill=10_000),
    "every deed damaged": dict(wallet=20_000, savings=50_000, rent=8_000, repair_bill=0),
    # Thefts and the bill all pass the basic refund caps.
    "whale": dict(wallet=5_000_000, savings=20_000_000, rent=300_000, repair_bill=250_000, campaign=True),
}


def _cash(profile):
    return dict(wallet=profile["wallet"], savings=profile["savings"])


OFFERS = {f"{scenario} / {name}": build(profile)
          for name, profile in PROFILES.items()
          for scenario, build in (("stranger", lambda p: stranger_offer(**p)),
                                  ("auditor", lambda p: auditor_offer(**_cash(p))),
                                  ("briefcase", lambda p: briefcase_offer(**_cash(p))))}


def _evs(offer):
    return [expected_value(offer, tier, tier) for tier in TIERS]


def test_stranger_worked_example():
    offer = stranger_offer(**PROFILES["mixed"])
    assert sum(r.weight for r in offer.rows) == 100
    assert (offer.price, offer.sure) == (2_210, 0)
    assert _evs(offer) == pytest.approx([-490, -70, 140, 350])


def test_auditor_worked_example():
    offer = auditor_offer(wallet=40_000, savings=100_000)
    assert (offer.price, offer.sure) == (0, -3_400)
    assert _evs(offer) == pytest.approx([-1_400, -200, 400, 1_000])


def test_briefcase_worked_example():
    offer = briefcase_offer(wallet=40_000, savings=100_000)
    assert (offer.price, offer.sure) == (0, 9_438)
    assert _evs(offer) == pytest.approx([-438, -63, 124.5, 312])


@pytest.mark.parametrize("name", OFFERS)
def test_lowest_tier_loses_a_little_and_better_tiers_win(name):
    none, basic, standard, premium = _evs(OFFERS[name])
    assert none < basic < 0 < standard < premium
    # ceil() on the solved amount can cost the gamble up to one coin.
    step = standard - basic
    assert basic == pytest.approx(-step * float(stranger.BASIC_SHORTFALL), abs=1)


@pytest.mark.parametrize("name", OFFERS)
def test_better_cover_of_either_type_never_hurts(name):
    offer = OFFERS[name]
    for fixed in TIERS:
        personal = [expected_value(offer, tier, fixed) for tier in TIERS]
        prop = [expected_value(offer, fixed, tier) for tier in TIERS]
        assert personal == sorted(personal)
        assert prop == sorted(prop)


def test_rows_with_nothing_to_pay_or_take_are_left_out():
    kinds = {r.kind for r in stranger_offer(wallet=30_000, savings=0, rent=0).rows}
    assert kinds == {"windfall", "wallet_theft", "consumable", "vanish"}
    assert {r.kind for r in auditor_offer(wallet=30_000, savings=0).rows} == {"wallet_theft", "bluff"}


def test_double_pays_the_reward_and_the_rent_again():
    offer = stranger_offer(**PROFILES["mixed"])
    double = next(r for r in offer.rows if r.kind == "double")
    assert double.gain == DAILY_REWARD + 5_000


def test_no_offer_when_the_amount_is_too_small():
    assert stranger_offer(wallet=0, savings=0, rent=0) is None
    assert stranger_offer(wallet=500, savings=0, rent=0) is None
    assert auditor_offer(wallet=0, savings=0) is None
    assert auditor_offer(wallet=1_000, savings=0) is None


def test_a_broke_player_still_finds_a_briefcase():
    offer = briefcase_offer(wallet=0, savings=0)
    assert offer.sure == 667
    assert len(set(_evs(offer))) == 1


def test_draw_follows_the_weights():
    offer = stranger_offer(**PROFILES["mixed"])
    rng = random.Random(7)
    counts = {}
    for _ in range(20_000):
        kind = draw(offer, rng).kind
        counts[kind] = counts.get(kind, 0) + 1
    for row in offer.rows:
        assert counts[row.kind] / 20_000 == pytest.approx(row.weight / 100, abs=0.015)
