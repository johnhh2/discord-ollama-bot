"""One player's scratchoffs for one gameplay-day.

`user["scratch_day"]` (column `economy_users.scratch_day`) is the record of
the day, so a card can be revealed minutes after it was posted, after a
restart, or from any copy of its message, and still pay once:

    day       the gameplay-day it belongs to; any other day's is ignored
    goal      the symbols to match
    first     cards used before this record existed (they have no result)
    cards     {"<card index>": {"card", "matches", "payout"}}, revealed only
    stake     daily reward + winnings not yet bet
    prop      property revenue claimed with it, bet only if opted in
    messages  {group: {"guild", "channel", "message", "goal"}}: where each
              group is shown (in different servers, possibly: cards are
              global) and whether it shows the goal

    reward    {"group", "text"}: the daily reward claimed with the cards, and
              the group whose message shows it
    tickets   {guild id: the line saying a ticket was bought there}, once
              the 🎟️ button has been used

Card indexes below SCRATCHOFF_MAX_DAILY are the base cards and the rest come
from artifacts; each lot is a group with its own message. Everything here is
synchronous: a caller that checks `open_cards` and then calls `draw_card`
with no await between can't reveal a card twice.
"""
import hashlib
import random

from src import state
from src.artifacts import scratchoff_daily_cap
from src.config import SCRATCH_SYMBOLS, SCRATCHOFF_MAX_DAILY, SCRATCHOFF_PAYOUTS

# !scratches and its aliases. EventsCog.on_message holds the auto-daily back
# for these, so the command can show the reward with its cards.
SCRATCH_COMMANDS = ("scratches", "scratch", "scratchoff", "scratchoffs")

BASE = "base"
BONUS = "bonus"
GROUPS = (BASE, BONUS)


def is_scratch_command(content: str) -> bool:
    """Whether `content` is typed as `!scratches`, in any spelling and case."""
    words = content[1:].split(maxsplit=1) if content.startswith("!") else []
    return bool(words) and words[0].lower() in SCRATCH_COMMANDS


def scratchoff_attempts_remaining(user: dict, today: str, cap: int = SCRATCHOFF_MAX_DAILY) -> int:
    """Return how many scratchoff attempts the user has left today.

    Mutates `user`: a stale or missing `scratch_date` rolls the daily
    counters to `today` (zeroing `scratch_used` and `scratch_won_today`),
    and `scratch_used` is always set so the caller can `+=` it. Pass the
    user's artifact-adjusted cap (scratchoff_daily_cap) for the real limit.
    """
    if user.get("scratch_date") != today:
        user["scratch_date"] = today
        user["scratch_used"] = 0
        user["scratch_won_today"] = 0
    elif "scratch_used" not in user:
        user["scratch_used"] = 0
    return max(0, cap - user["scratch_used"])


def _daily_goal(today: str) -> list[str]:
    # Seeded by date, so it's the same for everyone. hashlib, not hash():
    # str hashing is randomized per process (PYTHONHASHSEED), so a mid-day
    # redeploy would silently change everyone's goal.
    random.seed(int(hashlib.sha256(today.encode()).hexdigest(), 16) % (2**31))
    goal = random.choices(SCRATCH_SYMBOLS, k=4)
    random.seed()
    return goal


def get_day(uid: int, today: str) -> dict:
    """The user's record for `today`, started if there isn't one."""
    user = state.economy["users"][str(uid)]
    scratchoff_attempts_remaining(user, today)
    day = user.get("scratch_day")
    if not day or day["day"] != today:
        day = user["scratch_day"] = {
            "day": today, "goal": _daily_goal(today), "first": user["scratch_used"],
            "cards": {}, "stake": 0, "prop": 0, "messages": {},
        }
    return day


def open_cards(uid: int, today: str) -> list[int]:
    """The indexes of the cards the user can still reveal today."""
    if today < (state.economy["users"][str(uid)].get("scratch_date") or ""):
        # A redraw that outlived its day. Looking that day up would roll the
        # counters back and wipe the new day's cards.
        return []
    day = get_day(uid, today)
    cap = scratchoff_daily_cap(uid)
    remaining = scratchoff_attempts_remaining(state.economy["users"][str(uid)], today, cap)
    # Cut to `remaining`: a cap that shrank mid-day (an artifact sold after
    # its bonus card was revealed) leaves more blank indexes than attempts.
    return [i for i in range(day["first"], cap) if str(i) not in day["cards"]][:remaining]


def group_of(idx: int) -> str:
    return BASE if idx < SCRATCHOFF_MAX_DAILY else BONUS


def revealed(day: dict, group: str) -> list[int]:
    return sorted(i for i in map(int, day["cards"]) if group_of(i) == group)


def winnings(day: dict, group: str) -> int:
    return sum(day["cards"][str(i)]["payout"] for i in revealed(day, group))


def day_groups(day: dict, todo: list[int]) -> list[str]:
    """The groups that have any card, revealed or not."""
    return [g for g in GROUPS if revealed(day, g) or any(group_of(i) == g for i in todo)]


def last_group(day: dict, todo: list[int]) -> str:
    """The group whose message carries the buttons for the whole day."""
    return (day_groups(day, todo) or [BASE])[-1]


def draw_card(uid: int, day: dict, idx: int) -> bool:
    """Reveal card `idx` and use up its attempt. Doesn't pay. Returns whether
    it used the user's rig, which the caller then has to save."""
    user = state.economy["users"][str(uid)]
    goal = day["goal"]
    rig_matches = None
    if uid in state.rigged_scratch:
        # Fire on a uniformly random one of the user's remaining cards
        # today: P = 1/(cards left including this one), so the last
        # card of the day is guaranteed if it hasn't fired earlier.
        cards_left = scratchoff_daily_cap(uid) - user["scratch_used"]
        if cards_left <= 1 or random.random() < 1.0 / cards_left:
            rig_matches = state.rigged_scratch.pop(uid)

    if rig_matches is not None:
        # Build a card with exactly rig_matches positions matching the goal
        positions = list(range(4))
        random.shuffle(positions)
        match_positions = set(positions[:rig_matches])
        card = [
            goal[pos] if pos in match_positions
            else random.choice([s for s in SCRATCH_SYMBOLS if s != goal[pos]])
            for pos in range(4)
        ]
    else:
        card = random.choices(SCRATCH_SYMBOLS, k=4)

    matches = sum(c == g for c, g in zip(card, goal))
    payout = SCRATCHOFF_PAYOUTS.get(matches, 0)
    day["cards"][str(idx)] = {"card": card, "matches": matches, "payout": payout}
    day["stake"] += payout
    user["scratch_used"] += 1
    # Kept per card so the "best scratchoff day" record sees every reveal,
    # whichever order they settle in.
    user["scratch_won_today"] = int(user.get("scratch_won_today", 0) or 0) + payout
    return rig_matches is not None


def bet_stake(uid: int, day: dict) -> tuple[int, int]:
    """(stake, record_exclude) for a bet now. Property revenue joins the stake
    only for users who opted in with `!daily property`, and even then stays
    out of the gambling records: auto-staked property income mustn't hand
    property owners those."""
    if state.economy["users"][str(uid)].get("daily_gamble_property", False):
        return day["stake"] + day["prop"], day["prop"]
    return day["stake"], 0


def take_stake(day: dict) -> None:
    """Close today's stake to further bets. Property revenue goes with it, so
    opting in afterwards can't offer it as a second bet."""
    day["stake"] = day["prop"] = 0
