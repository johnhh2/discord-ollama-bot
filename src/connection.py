"""The bot's own internet connection, and what it means for the game monitors.

When the bot is offline its server checks all fail, which says nothing about
the servers. So:

- Each failed check is followed by `ConnectionWatch.check()` and a lookup of
  the server's hostname. If either fails, the poll is *unknown*: the monitor
  keeps its state (`unknown_poll`) and records nothing.
- An outage starts at the first failed connection check. Until it has been
  over for SETTLE_SECS, every poll is held, successful ones included.
- Then, if it lasted SUMMARY_MIN_SECS, the servers that share the bot's
  connection are re-checked and reported in one summary, which replaces their
  own notices. Remote servers, and all servers after a shorter outage, go back
  to normal polling, which posts only what changed.
- For GUARD_SECS after reconnecting, a server needs GUARD_FAILURES failed
  polls in a row to count as offline.

The outage's start is kept in `state.bot_settings`, so a restart mid-outage
doesn't lose it. GameServersCog runs `tick` once a minute.
"""
import asyncio
import contextlib
import dataclasses
import ipaddress
import logging
import time
from typing import Any, Awaitable, Callable, Sequence

from src import server_notices, state
# Accessed as an attribute so the test suite's stubs reach the calls here.
import src.persistence as persistence
from src.server_addresses import LOOKUP_TIMEOUT_SECS, bot_public_ip, resolve_ipv4

logger = logging.getLogger(__name__)

# Any one connecting means the bot is online. The IPs need no DNS; Discord is
# there for networks that block them, and being down itself changes nothing.
CHECK_TARGETS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("discord.com", 443))
CHECK_TIMEOUT_SECS = 3.0

SETTLE_SECS = 120
SUMMARY_MIN_SECS = 300
GUARD_SECS = 900
GUARD_FAILURES = 5

# The summary reports a server as down only after this many misses.
RECHECK_TRIES = 3
RECHECK_GAP_SECS = 5.0

NETWORK_REFRESH_SECS = 900

DOWN_SINCE_KEY = "connection_down_since"


@dataclasses.dataclass
class Outage:
    start: float
    end: "float | None" = None  # None while the connection is still down


@dataclasses.dataclass(frozen=True)
class Target:
    """One monitored server, as its cog hands it to `tick`."""
    key: str
    game: str
    host: str
    network: str  # "same", "remote", or anything else to detect it
    probe: Callable[[], Awaitable[Any]]  # → status, or None if it didn't answer
    # Records a confirmed status without posting; → (previous state, events).
    apply: Callable[[Any], Awaitable[tuple[Any, list[str]]]]

    @property
    def shared_key(self) -> str:
        return f"{self.key}_shares_connection"


async def _connects(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), CHECK_TIMEOUT_SECS)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def internet_up() -> bool:
    checks = [asyncio.ensure_future(_connects(*target)) for target in CHECK_TARGETS]
    try:
        for done in asyncio.as_completed(checks):
            if await done:
                return True
        return False
    finally:
        for check in checks:
            check.cancel()


async def resolves(host: str) -> bool:
    try:
        await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None), LOOKUP_TIMEOUT_SECS)
    except (OSError, UnicodeError, asyncio.TimeoutError):
        return False
    return True


async def _save_settings():
    try:
        await persistence.save_bot_settings()
    except Exception:
        logger.exception("[connection] failed to save bot settings")


class ConnectionWatch:
    def __init__(self):
        self.outage: "Outage | None" = None
        self._summarizing = False
        self._guard_until = 0.0
        self._restored = False
        self.network_checked_at = 0.0
        # Serialised so a slow "down" result can't land after a newer "up".
        self._lock = asyncio.Lock()

    @property
    def holding(self) -> bool:
        """Whether every poll counts as unknown right now."""
        return self.outage is not None or self._summarizing

    @property
    def guarded(self) -> bool:
        return time.time() < self._guard_until

    def offline_after(self, normal: int) -> int:
        """How many failed polls in a row mean a server is offline."""
        return max(normal, GUARD_FAILURES) if self.guarded else normal

    def restore(self):
        """Resume an outage the last run saved. Every monitor calls this
        before its first poll, whichever starts first."""
        if self._restored:
            return
        self._restored = True
        with contextlib.suppress(KeyError, ValueError):
            self.outage = self.outage or Outage(float(state.bot_settings[DOWN_SINCE_KEY]))

    async def check(self):
        async with self._lock:
            up = await internet_up()
            now = time.time()
            started = False
            if not up:
                if self.outage is None:
                    self.outage = Outage(now)
                    state.bot_settings[DOWN_SINCE_KEY] = str(now)
                    started = True
                    logger.warning("[connection] internet connection lost")
                # Dropping again before it settles continues the same outage.
                self.outage.end = None
            elif self.outage is not None and self.outage.end is None:
                self.outage.end = now
                self._guard_until = now + GUARD_SECS
                logger.info("[connection] internet connection back")
        if started:
            await _save_settings()

    async def is_unknown(self, host: str, status) -> bool:
        """Whether a poll of `host` says nothing about the server. Nothing may
        be awaited between this returning and the poll being recorded, or an
        outage can start in between; re-read `holding` if something must be."""
        if status is None and not self.holding:
            await self.check()
            if not self.holding and not await resolves(host):
                logger.debug("[connection] %s doesn't resolve; poll ignored", host)
                return True
        return self.holding

    @contextlib.contextmanager
    def closing(self):
        """Close the outage, but keep holding polls until the summary has
        recorded each server. A new drop meanwhile starts its own outage."""
        self.outage = None
        state.bot_settings.pop(DOWN_SINCE_KEY, None)
        self._summarizing = True
        try:
            yield
        finally:
            self._summarizing = False


watch = ConnectionWatch()


# ── Which servers share the bot's connection ─────────────────────────────────
def shares_connection(target: Target) -> bool:
    """Unsure counts as remote, so a server is never wrongly reported down."""
    if target.network in ("same", "remote"):
        return target.network == "same"
    return state.bot_settings.get(target.shared_key) == "yes"


async def _refresh_networks(targets: Sequence[Target]):
    """Save whether each server shares the bot's connection, since it can't be
    looked up during an outage. Skipped just after one, when a DDNS name may
    still point at the old IP."""
    now = time.time()
    if watch.guarded or now - watch.network_checked_at < NETWORK_REFRESH_SECS:
        return
    targets = [t for t in targets if t.network not in ("same", "remote")]
    if not targets:
        return
    watch.network_checked_at = now
    own_ip = None
    changed = False
    for target in targets:
        try:
            ips = await resolve_ipv4(target.host)
            shared = any(ipaddress.ip_address(ip).is_private for ip in ips)
            if not shared:
                own_ip = own_ip or await bot_public_ip()
                shared = own_ip in ips
        except Exception as exc:
            # Keeps the last answer.
            logger.debug("[connection] network lookup for %s failed: %s", target.key, exc)
            continue
        if watch.holding:
            return
        value = "yes" if shared else "no"
        if state.bot_settings.get(target.shared_key) != value:
            state.bot_settings[target.shared_key] = value
            changed = True
    if changed:
        await _save_settings()


# ── After an outage ──────────────────────────────────────────────────────────
async def _recheck(target: Target) -> tuple[bool, Any]:
    """(whether the result means anything, the status)."""
    for attempt in range(RECHECK_TRIES):
        if attempt:
            await asyncio.sleep(RECHECK_GAP_SECS)
        status = await target.probe()
        if status is not None:
            return True, status
    await watch.check()
    return await resolves(target.host), None


async def _finish_outage(bot, targets: Sequence[Target], outage: Outage):
    start, end = outage.start, outage.end
    shared = [t for t in targets if shares_connection(t)] if end - start >= SUMMARY_MIN_SECS else []
    results = await asyncio.gather(*(_recheck(t) for t in shared))
    if outage.end != end:
        return  # dropped again during the re-checks
    lines = []
    with watch.closing():
        for target, (known, status) in zip(shared, results):
            prev, events = None, []
            if known:
                try:
                    prev, events = await target.apply(status)
                except Exception:
                    logger.exception("[connection] recording %s failed", target.key)
            lines.append(server_notices.summary_line(target.game, known, status, prev, events))
    await _save_settings()
    if lines:
        await server_notices.announce_outage(bot, start, end, lines, [t.game for t in shared])


async def tick(bot, targets: Sequence[Target]):
    await watch.check()
    outage = watch.outage
    if outage is None:
        await server_notices.flush(bot)
        await _refresh_networks(targets)
    elif outage.end is not None and time.time() - outage.end >= SETTLE_SECS:
        await _finish_outage(bot, targets, outage)
