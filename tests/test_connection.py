"""The bot's own outages vs. its game monitors (src/connection.py), and the
retry queue behind the notices (src/server_notices.py)."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

import src.cogs.game_servers_cog as gs_mod
import src.cogs.minecraft_cog as mc_mod
import src.connection as connection
import src.persistence as persistence
import src.server_notices as notices
import src.state as _state
from src.cogs.game_servers_cog import GameServer, GameServersCog, ServerStatus
from src.cogs.minecraft_cog import MinecraftCog, McStatus, MonitorState
from tests.fakes.discord import FakeGuild, FakeTextChannel

T0 = 1_700_000_000.0


def _mc_status(players=0, version="1.21"):
    return McStatus(players=players, max_players=10, latency_ms=40, version=version,
                    motd="", gamemode="", map_name="")


class _World:
    """Minecraft + V Rising, polled once a simulated minute."""

    def __init__(self, monkeypatch, networks=("same", "same")):
        self.now = T0
        self.online = True
        self.mc = _mc_status()
        self.vrising = ServerStatus(0, 20, "1.1")
        self.saved = []
        self.channel = FakeTextChannel(ch_id=1)
        self.guilds = [FakeGuild(gid=10)]
        _state.guild_settings["10"] = {"game_servers_channel": 1}
        monkeypatch.setattr(_state, "bot_settings", {})
        monkeypatch.setattr(connection.time, "time", lambda: self.now)
        monkeypatch.setattr(connection, "RECHECK_GAP_SECS", 0)

        async def _up():
            return self.online
        monkeypatch.setattr(connection, "internet_up", _up)

        async def _fetch():
            return self.mc if self.online else None
        monkeypatch.setattr(mc_mod, "fetch_mc_status", _fetch)

        async def _probe(host, port):
            if not self.online or self.vrising is None:
                raise OSError("no reply")
            return self.vrising

        async def _sample(ts, online, latency_ms):
            self.saved.append(online)
        monkeypatch.setattr(persistence, "save_mc_ping_sample", _sample)

        monkeypatch.setattr(mc_mod, "MC_SERVER_HOST", "")
        monkeypatch.setattr(gs_mod, "configured_servers", lambda: [])
        self.mc_cog = MinecraftCog(self)
        self.gs_cog = GameServersCog(self)
        monkeypatch.setattr(mc_mod, "MC_SERVER_HOST", "mc.example.com")
        monkeypatch.setattr(mc_mod, "MC_SERVER_NETWORK", networks[0])
        self.gs_cog.servers = [GameServer("vrising", "V Rising", "vr.example.com", 9877, _probe,
                                          joins_key="vrising_join_notices", network=networks[1])]

    async def wait_until_ready(self):
        pass

    def get_cog(self, name):
        return self.mc_cog if name == "MinecraftCog" else None

    def get_channel(self, cid):
        return self.channel

    async def minutes(self, n):
        for _ in range(n):
            await self.mc_cog.mc_monitor.coro(self.mc_cog)
            await self.gs_cog.game_monitor.coro(self.gs_cog)
            await self.gs_cog.connection_monitor.coro(self.gs_cog)
            self.now += 60

    async def outage(self, minutes):
        self.online = False
        await self.minutes(minutes)
        self.online = True

    @property
    def embeds(self):
        return [c.kwargs["embed"] for c in self.channel.send.call_args_list]

    @property
    def titles(self):
        return [e.title for e in self.embeds]


# ── Outages ──────────────────────────────────────────────────────────────────

async def test_long_outage_posts_one_summary(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    online_since = world.mc_cog._online_since
    await world.outage(400)
    assert world.titles == []
    world.mc = _mc_status(players=2)
    world.vrising = ServerStatus(0, 20, "1.2")
    await world.minutes(5)

    (embed,) = world.embeds
    assert embed.title == "🌐 Internet Connection Restored"
    # The outage runs from the first failed check to the first good one.
    start, end = int(T0 + 60), int(T0 + 60 + 400 * 60)
    assert embed.description.split("\n") == [
        f"The connection was down for about **6h 40m** (<t:{start}:f> – <t:{end}:f>). "
        "Players outside the local network couldn't reach these servers.",
        "",
        "🟢 **Minecraft**: online (2/10 players)",
        "🟢 **V Rising**: online, updated **1.1** → **1.2**",
    ]
    assert connection.DOWN_SINCE_KEY not in _state.bot_settings
    # Nothing counted against uptime or the online stretch.
    assert world.saved and all(world.saved)
    assert world.mc_cog._online_since == online_since

    world.mc = _mc_status(players=3)
    await world.minutes(1)
    assert world.titles[1:] == ["🟢 Player Joined"]


async def test_server_still_down_is_in_the_summary_then_its_return_is_posted(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(30)
    world.vrising = None
    await world.minutes(10)
    (embed,) = world.embeds
    assert embed.description.endswith("🟢 **Minecraft**: online\n🔴 **V Rising**: still not responding")

    world.vrising = ServerStatus(0, 20, "1.1")
    await world.minutes(1)
    # No "after about": the outage hides how long it was really down.
    assert world.embeds[-1].description == "The V Rising server is back up."


async def test_remote_servers_stay_out_of_the_summary(monkeypatch):
    world = _World(monkeypatch, networks=("same", "remote"))
    await world.minutes(1)
    await world.outage(30)
    world.vrising = ServerStatus(4, 20, "1.1")   # joins during the outage aren't news
    await world.minutes(5)
    (embed,) = world.embeds
    assert "Minecraft" in embed.description and "V Rising" not in embed.description


async def test_all_remote_posts_only_real_changes(monkeypatch):
    world = _World(monkeypatch, networks=("remote", "remote"))
    await world.minutes(1)
    await world.outage(30)
    world.vrising = None
    await world.minutes(15)
    assert world.titles == ["🔴 V Rising Server Offline"]


async def test_short_outage_posts_nothing(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(3)
    await world.minutes(20)
    assert world.titles == []
    assert not connection.watch.holding


async def test_dropping_again_before_it_settles_is_one_outage(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(10)
    await world.minutes(1)
    await world.outage(10)
    await world.minutes(5)
    (embed,) = world.embeds
    assert "about **21m**" in embed.description


async def test_dropping_during_the_rechecks_posts_nothing_yet(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(10)
    await world.minutes(2)
    # tick's own check passes, then the line drops under the re-checks.
    checks = iter([True])

    async def _up():
        return next(checks, False)
    monkeypatch.setattr(connection, "internet_up", _up)

    async def _silent():
        return None
    monkeypatch.setattr(mc_mod, "fetch_mc_status", _silent)
    await world.gs_cog.connection_monitor.coro(world.gs_cog)
    assert world.titles == []
    assert connection.watch.outage.start == T0 + 60 and connection.watch.outage.end is None


async def test_polls_are_held_while_the_summary_records(monkeypatch):
    """A poll landing between two servers' records must not post its own
    notice for what the summary is about to say."""
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(10)
    world.vrising = ServerStatus(0, 20, "1.2")
    record = world.mc_cog._record

    async def _slow_record(status, offline_after):
        result = await record(status, offline_after)
        await world.gs_cog.game_monitor.coro(world.gs_cog)
        return result
    world.mc_cog._record = _slow_record
    await world.minutes(4)
    assert world.titles == ["🌐 Internet Connection Restored"]
    assert "updated **1.1** → **1.2**" in world.embeds[0].description


async def test_outage_survives_a_restart(monkeypatch):
    world = _World(monkeypatch)
    _state.bot_settings[connection.DOWN_SINCE_KEY] = str(T0 - 3600)
    await world.mc_cog._before_monitor()
    assert connection.watch.holding
    await world.minutes(4)
    (embed,) = world.embeds
    assert "about **1h**" in embed.description

    connection.watch.restore()   # only the first call restores
    assert not connection.watch.holding


async def test_unresolvable_server_after_an_outage_is_not_called_down(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(10)
    world.vrising = None

    async def _resolves(host):
        return host != "vr.example.com"
    monkeypatch.setattr(connection, "resolves", _resolves)
    await world.minutes(15)
    (embed,) = world.embeds
    assert embed.description.endswith("⚪ **V Rising**: couldn't be checked yet")
    assert world.gs_cog._monitors["vrising"].online is True


# ── Unknown polls and the guard ──────────────────────────────────────────────

async def test_dns_failure_is_unknown_but_not_an_outage(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    world.mc = None

    async def _no(host):
        return False
    monkeypatch.setattr(connection, "resolves", _no)
    await world.minutes(5)
    assert world.titles == []
    assert world.saved == [True]
    assert connection.watch.outage is None


async def test_unknown_poll_restarts_the_failure_count():
    unknown = mc_mod.unknown_poll(MonitorState(online=True, count=2, fail_streak=1, version="1.21"))
    assert unknown == MonitorState(online=True, count=2, version="1.21", resync=True)
    state, events = mc_mod._mc_events(unknown, None)
    assert events == [] and state.fail_streak == 1
    state, events = mc_mod._mc_events(state, _mc_status(players=5))
    assert events == [] and state.count == 5 and state.resync is False


async def test_offline_needs_more_failures_just_after_reconnecting(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    await world.outage(10)
    await world.minutes(5)
    world.vrising = None
    await world.minutes(connection.GUARD_FAILURES - 1)
    assert world.titles == ["🌐 Internet Connection Restored"]
    await world.minutes(1)
    assert world.titles[1:] == ["🔴 V Rising Server Offline"]

    world.now += connection.GUARD_SECS
    assert connection.watch.offline_after(2) == 2


async def test_notices_say_when_and_for_how_long(monkeypatch):
    world = _World(monkeypatch)
    await world.minutes(1)
    world.vrising = None
    await world.minutes(12)
    world.vrising = ServerStatus(0, 20, "1.1")
    await world.minutes(1)
    offline, back = world.embeds
    assert offline.description.endswith(f"Last seen online <t:{int(T0)}:f> (<t:{int(T0)}:R>).")
    assert back.description == "The V Rising server is back up after about **13m**."


# ── Connection checks ────────────────────────────────────────────────────────

# The real ones, read at import before conftest stubs them.
_real_internet_up = connection.internet_up
_real_resolves = connection.resolves


@pytest.mark.parametrize("reachable, up", [
    (set(), False), ({"8.8.8.8"}, True), ({"discord.com"}, True)])
async def test_any_target_connecting_means_online(monkeypatch, reachable, up):
    async def _connects(host, port):
        await asyncio.sleep(0)
        return host in reachable
    monkeypatch.setattr(connection, "_connects", _connects)
    assert await _real_internet_up() is up


async def test_connects_reads_a_real_socket():
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    assert await connection._connects("127.0.0.1", port) is True
    server.close()
    await server.wait_closed()
    assert await connection._connects("127.0.0.1", port) is False


async def test_resolves_false_when_the_lookup_fails(monkeypatch):
    assert await _real_resolves("127.0.0.1") is True

    async def _fail(*a, **k):
        raise connection.asyncio.TimeoutError
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _fail)
    assert await _real_resolves("mc.example.com") is False


# ── Shared or remote ─────────────────────────────────────────────────────────

def _target(key, host, network="auto"):
    return connection.Target(key, key, host, network, None, None)


async def test_network_detection_and_overrides(monkeypatch):
    monkeypatch.setattr(_state, "bot_settings", {})
    ips = {"lan": ["192.168.1.5"], "ddns": ["9.9.9.9"], "far": ["8.8.4.4"]}

    async def _resolve(host):
        if host not in ips:
            raise OSError("no such host")
        return ips[host]

    async def _own():
        return "9.9.9.9"
    monkeypatch.setattr(connection, "resolve_ipv4", _resolve)
    monkeypatch.setattr(connection, "bot_public_ip", _own)
    targets = [_target(h, h) for h in ("lan", "ddns", "far", "missing")]
    await connection._refresh_networks(targets)
    assert [connection.shares_connection(t) for t in targets] == [True, True, False, False]
    assert connection.shares_connection(_target("far", "far", "same"))
    assert not connection.shares_connection(_target("lan", "lan", "remote"))

    # A failed lookup keeps the last answer.
    del ips["ddns"]
    connection.watch.network_checked_at = 0
    await connection._refresh_networks(targets)
    assert connection.shares_connection(targets[1])


async def test_networks_are_not_refreshed_just_after_an_outage(monkeypatch):
    """A DDNS name may still hold the old IP, which would read as remote."""
    async def _never(host):
        raise AssertionError("looked up")
    monkeypatch.setattr(connection, "resolve_ipv4", _never)
    connection.watch._guard_until = connection.time.time() + 60
    await connection._refresh_networks([_target("ddns", "ddns")])
    assert connection.watch.network_checked_at == 0


# ── Retry queue ──────────────────────────────────────────────────────────────

def _http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


def _two_guilds():
    good, bad = FakeTextChannel(ch_id=1), FakeTextChannel(ch_id=2)
    _state.guild_settings["10"] = {"game_servers_channel": 1}
    _state.guild_settings["20"] = {"game_servers_channel": 2}
    channels = {1: good, 2: bad}
    bot = SimpleNamespace(guilds=[FakeGuild(gid=10), FakeGuild(gid=20)], get_channel=channels.get)
    return bot, good, bad


def _payload(title):
    return {"embed": discord.Embed(title=title)}


def _sent(channel):
    return [c.kwargs["embed"].title for c in channel.send.call_args_list]


@pytest.mark.parametrize("error", [OSError("no route"), _http_error(discord.DiscordServerError, 503)])
async def test_failed_notice_is_retried_only_where_it_is_missing(error):
    bot, good, bad = _two_guilds()
    bad.send.side_effect = error
    await notices.announce(bot, [("went_offline", _payload("down"))], game="Minecraft")
    assert _sent(good) == ["down"]

    bad.send.reset_mock(side_effect=True)
    await notices.flush(bot)
    await notices.flush(bot)
    assert _sent(good) == ["down"] and _sent(bad) == ["down"]
    assert bad.send.call_args.kwargs["embed"].timestamp is not None
    assert notices._queues == {}


async def test_permanent_failures_are_dropped():
    bot, _good, bad = _two_guilds()
    bad.send.side_effect = _http_error(discord.Forbidden, 403)
    await notices.announce(bot, [("went_offline", _payload("down"))], game="Minecraft")
    assert notices._queues == {}


async def test_backlog_keeps_only_current_notices():
    bot, _good, bad = _two_guilds()
    bad.send.side_effect = OSError("no route")
    for event, title in (("went_offline", "mc down"), ("count_up", "joined"), ("came_online", "mc up")):
        await notices.announce(bot, [(event, _payload(title))], game="Minecraft")
    await notices.announce(bot, [("went_offline", _payload("vr down"))], game="V Rising")
    await notices.announce(bot, [("version_changed", _payload("vr updated"))], game="V Rising")
    await notices.announce(bot, [("went_offline", _payload("vr down again"))], game="V Rising")

    bad.send.reset_mock(side_effect=True)
    await notices.flush(bot)
    assert _sent(bad) == ["mc up", "vr updated", "vr down again"]


async def test_summary_replaces_unsent_status_notices_for_its_servers():
    bot, _good, bad = _two_guilds()
    bad.send.side_effect = OSError("no route")
    for game in ("Minecraft", "V Rising"):
        await notices.announce(bot, [("went_offline", _payload(f"{game} down"))], game=game)
    await notices.announce_outage(bot, T0, T0 + 600, ["🟢 **Minecraft**: online"], ["Minecraft"])

    bad.send.reset_mock(side_effect=True)
    await notices.flush(bot)
    assert _sent(bad) == ["V Rising down", "🌐 Internet Connection Restored"]


async def test_overlapping_flushes_post_once():
    bot, good, _bad = _two_guilds()

    async def _slow(**kwargs):
        await asyncio.sleep(0)
    good.send.side_effect = _slow
    await asyncio.gather(
        notices.announce(bot, [("went_offline", _payload("down"))], game="Minecraft"),
        notices.flush(bot), notices.flush(bot))
    assert _sent(good) == ["down"]
