"""Global events: one bot-wide event on some gameplay days.

Balances, deeds and artifacts have no guild, so an event is rolled once per
gameplay day for the whole bot and applies to everyone, whether or not they
claim. Events about the daily claim reach only those who claim that day.
DailiesCog's minute loop and boot, and both daily claim paths, roll it
(`ensure_rolled`); DailiesCog posts it under each dailies channel's claim
embed. Every effect reads `active` through the helpers below.
See AGENTS.md: Global events.
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass

from src import state

# One day in EVENT_DAY_ODDS has an event (user, 2026-12-21: "1 in 5 for now").
EVENT_DAY_ODDS = 5
SURGE_RENT_MULT = 2
CRIME_WAVE_PCT = 50
SALE_PCT = 10
# bot_settings is a TEXT column: the gameplay-day ordinal and the event key
# (NONE on a quiet day) are stored as strings.
DAY_KEY = "global_event_day"
EVENT_KEY = "global_event"
NONE = "none"
# `!rig event … tomorrow`: "<day>:<key>", used by that day's roll instead of
# rolling. The day is in the value so a queue the bot slept through expires.
NEXT_KEY = "global_event_next"
# A roll whose save failed: kept in memory and saved again by the next
# ensure_rolled, so a restart can't re-roll a day players already saw.
_unsaved = False


@dataclass(frozen=True)
class GlobalEvent:
    key: str
    name: str
    emoji: str
    weight: int
    feature: str        # not announced in a guild where this feature is off
    body: str
    live: bool = True   # False keeps it out of the roll until its effect exists


EVENTS: dict[str, GlobalEvent] = {e.key: e for e in (
    GlobalEvent("surge", "Economy Surge", "📈", 40, "assets",
                f"Property rent pays **{SURGE_RENT_MULT}x** with today's daily claim."),
    GlobalEvent("crime_wave", "Crime Wave", "🚨", 40, "economy",
                f"Steals, property thefts and bank heists succeed **{CRIME_WAVE_PCT}% more often** today."),
    GlobalEvent("artifact_sale", "Artifact Sale", "🏺", 10, "artifacts",
                f"Every artifact is **{SALE_PCT}% off** today."),
    GlobalEvent("upgrade_sale", "Renovation Sale", "🔨", 10, "assets",
                f"Every property upgrade is **{SALE_PCT}% off** today."),
    GlobalEvent("visitors", "Visitor Day", "🚪", 20, "gambling",
                "Everyone's first 🗓️ click in a dailies channel today brings a visitor."),
)}


def why_not(event: GlobalEvent) -> str | None:
    """Why the event can't run right now, as the tail of "<event> …", or None.
    An event whose effect is switched off is as absent as one not built:
    announcing it would promise what nobody gets."""
    if not event.live:
        return "has no effect yet"
    if event.key == "visitors":
        from src import visitors  # at call time: visitors imports this module
        if not visitors.enabled():
            return "needs the daily visitors switched on (`!settings visitors on`)"
    return None


def can_run(event: GlobalEvent) -> bool:
    return why_not(event) is None


def roll(rng=random) -> str | None:
    """Today's event key, or None for a quiet day."""
    if rng.random() >= 1 / EVENT_DAY_ODDS:
        return None
    live = [e for e in EVENTS.values() if can_run(e)]
    return rng.choices([e.key for e in live], weights=[e.weight for e in live])[0]


def _day(now: float | None) -> str:
    from src.economy import gameplay_day
    return str(gameplay_day(time.time() if now is None else now))


def rolled_for(now: float | None = None) -> bool:
    return state.bot_settings.get(DAY_KEY) == _day(now)


def current(now: float | None = None) -> GlobalEvent | None:
    """The event of the gameplay day `now` falls in. None before the day is
    rolled, on a quiet day, or for a key no longer in EVENTS."""
    if not rolled_for(now):
        return None
    event = EVENTS.get(state.bot_settings.get(EVENT_KEY, NONE))
    return event if event is not None and can_run(event) else None


def active(key: str, now: float | None = None) -> bool:
    event = current(now)
    return event is not None and event.key == key


async def ensure_rolled(now: float | None = None, rng=random) -> GlobalEvent | None:
    """Roll today's event once. Claimed before the save's await, so two
    callers can't both roll. A failed save is logged, not raised: the daily
    claim calls this, and the roll still holds in memory."""
    global _unsaved
    if not rolled_for(now):
        day = _day(now)
        rigged = _take_queued(day)
        state.bot_settings[DAY_KEY] = day
        state.bot_settings[EVENT_KEY] = rigged if rigged is not None else roll(rng) or NONE
        _unsaved = True
    if _unsaved:
        from src.persistence import save_bot_settings
        try:
            await save_bot_settings()
            _unsaved = False
        except Exception:
            logging.exception("[global_events] couldn't save today's roll; retrying on the next call")
    return current(now)


def _take_queued(day: str) -> str | None:
    """The key rigged for `day`, if it can still run. Pops the queue unless
    it is for a later day (rigged just after 5am, before today rolled)."""
    day_text, _, key = state.bot_settings.get(NEXT_KEY, "").partition(":")
    if day_text.isdigit() and int(day_text) > int(day):
        return None
    state.bot_settings.pop(NEXT_KEY, None)
    if not day_text:
        return None
    if day_text != day:
        logging.warning("[global_events] dropped %s rigged for day %s: rolling day %s", key, day_text, day)
        return None
    if key == NONE or (key in EVENTS and can_run(EVENTS[key])):
        return key
    logging.warning("[global_events] dropped %s rigged for day %s: it can't run", key, day)
    return None


def _check_live(key: str | None) -> None:
    if key is not None and not can_run(EVENTS[key]):
        raise ValueError(f"{key} {why_not(EVENTS[key])}")


async def set_today(key: str | None) -> GlobalEvent | None:
    """Replace today's event (`!rig event`), None for a quiet day. Only live
    events: one that isn't live has no effect to run."""
    global _unsaved
    _check_live(key)
    state.bot_settings[DAY_KEY] = _day(None)
    state.bot_settings[EVENT_KEY] = key or NONE
    _unsaved = True
    return await ensure_rolled()


def tomorrow() -> str:
    return str(int(_day(None)) + 1)


async def set_tomorrow(key: str | None) -> None:
    """Make the next gameplay day's event `key` (`!rig event … tomorrow`),
    None for a quiet day, instead of rolling it."""
    global _unsaved
    _check_live(key)
    state.bot_settings[NEXT_KEY] = f"{tomorrow()}:{key or NONE}"
    _unsaved = True
    await ensure_rolled()


async def clear_tomorrow() -> None:
    """Let the next gameplay day roll as usual."""
    global _unsaved
    if state.bot_settings.pop(NEXT_KEY, None) is not None:
        _unsaved = True
    await ensure_rolled()


def queued() -> str | None:
    """The key rigged for the next gameplay day (NONE for a quiet one), or
    None when it will roll as usual."""
    day_text, _, key = state.bot_settings.get(NEXT_KEY, "").partition(":")
    return key if day_text == tomorrow() else None


def find(text: str) -> GlobalEvent | None:
    """An event by key or name, ignoring case, spaces and underscores."""
    def norm(s: str) -> str:
        return s.lower().replace(" ", "").replace("_", "")
    want = norm(text)
    return next((e for e in EVENTS.values() if want in (norm(e.key), norm(e.name))), None)


# ── Effects ──────────────────────────────────────────────────────────────────

def rent_mult(now: float | None = None) -> int:
    """What today's rent is multiplied by at the daily claim."""
    return SURGE_RENT_MULT if active("surge", now) else 1


def rent_note() -> str:
    """The claim message's tail on its property revenue."""
    return f" ({label('surge')}: today's rent x{SURGE_RENT_MULT})" if active("surge") else ""


def crime_chance(chance: float, cap: float = 1.0) -> float:
    """A crime's success chance after any Crime Wave, never above `cap`."""
    if not active("crime_wave"):
        return chance
    return min(cap, chance * (100 + CRIME_WAVE_PCT) / 100)


def visitor_day(now: float | None = None) -> bool:
    """Whether the day's visitor roll is certain (src/visitors.py)."""
    return active("visitors", now)


def sale_price(key: str, cost: int) -> int:
    """`cost` less SALE_PCT while the sale `key` is on."""
    return cost - cost * SALE_PCT // 100 if active(key) else cost


def label(key: str) -> str:
    """'🔨 Renovation Sale', for lines naming an event's effect."""
    event = EVENTS[key]
    return f"{event.emoji} {event.name}"
