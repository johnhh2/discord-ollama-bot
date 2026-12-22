"""Every subcommand of a command with a menu is offered by that menu (see
AGENTS.md: Buttons that run commands). A new subcommand fails here until its
menu reaches it or NOT_IN_MENU says why it can't."""
import inspect
import re
import time

import pytest

import src.state as _state
from tests.test_bot_startup import loaded_bot  # noqa: F401  (the fixture)

NOT_IN_MENU = {
    "settings channel": "the group; its subcommands are the Channels page",
    "settings channel minecraft": "hidden old spelling of `settings channel game-servers`",
    "settings bounty-channel": "old spelling, forwarded and never advertised",
    "settings dailies-channel": "old spelling, forwarded and never advertised",
    "settings minecraft-channel": "old spelling, forwarded and never advertised",
    "shop roles": "opens this panel on its Roles page",
    "shop channels": "opens this panel on its Channels page",
    "shop assets": "the Assets page opens `!assets` itself",
    "idle admin": "the group; its subcommands are the Admin page",
    "idle map": "the panel shows the map",
    "idle status": "the panel is the status sheet",
    "assets browse": "the `!assets` panel itself",
    "chess help": "the bare `!chess` card is the help",
}
# Gaps that predate the rule, to be added to their menus.
NOT_YET: set[str] = set()


def _by_callback(bot, group: str, names: set[str]) -> set[str]:
    return {c.qualified_name for c in bot.get_command(group).walk_commands() if c.callback.__name__ in names}


def _settings(bot) -> set[str]:
    from src.settings_hub import CATEGORIES, items_for
    from tests.test_settings_hub import _ctx
    ctx = _ctx(bot_admin=True)
    methods = {item.method for key, _ in CATEGORIES for item in items_for(key, ctx, models=["m1"])}
    return _by_callback(bot, "settings", methods) | {m[4:] for m in methods if m.startswith("bot:")}


def _shop(bot) -> set[str]:
    from src.shop_hub import _MENU_PAGES, PAGES, items_for
    from tests.test_shop_hub import _ctx, _stock
    ctx = _ctx()
    _stock(ctx)
    methods = {item.method for key, _ in PAGES for item in items_for(key, ctx)} | set(_MENU_PAGES.values())
    return _by_callback(bot, "shop", methods) | {m[4:] for m in methods if m.startswith("bot:")}


def _idle(bot) -> set[str]:
    # The panel lists only what's possible now, so follow each page builder
    # to every factory it calls and read the subcommand each one forwards.
    import src.idle_hub as hub
    seen, todo, methods = set(), [f.__name__ for f in hub._BUILDERS.values()], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        source = inspect.getsource(getattr(hub, name))
        methods |= set(re.findall(r'command="(cmd_\w+)"', source))
        todo += re.findall(r"\b(_\w+)\(hub\)", source)
    return _by_callback(bot, "idle", methods)


async def _assets(bot) -> set[str]:
    # Every mode, with a deed that is listed, damaged and upgradable, so
    # each button that can appear does; then what each attached one forwards.
    from src.assets_view import AssetsView, _ActionButton
    from src.cogs.assets_cog import AssetsCog
    from tests.fakes.discord import FakeMember
    from tests.test_properties import _give_property
    await _give_property(1, "lemonade_stand")
    _state.property_owners["lemonade_stand"].update(list_price=1, damaged_at=time.time(), repair_cost=500)
    cog, owner = AssetsCog(bot=None), FakeMember(uid=1)
    views = [AssetsView(cog, owner, mode=mode) for mode in ("home", "browse", "manage")]
    views[2].choice = "lemonade_stand"
    views[2].build()
    handlers = {b.handler for v in views for b in v.children if isinstance(b, _ActionButton)}
    subs = {s for h in handlers for s in re.findall(r'\.run\(\w+, "(\w+)"', inspect.getsource(h))}
    return {f"assets {s}" for s in subs}


def _graph(bot) -> set[str]:
    from src.graph_hub import BREAKOUTS, GRAPHS
    return {f"graph {name}" for name, _, _ in GRAPHS} | {command for _, command, *_ in BREAKOUTS}


def _counter(bot) -> set[str]:
    from src.admin_hub import PAGES, items_for
    from tests.test_settings_hub import _ctx
    ctx = _ctx(bot_admin=True)
    cog = bot.get_cog("CounterCog")
    return ({a.command for a in cog._menu(ctx, {"wins": {}})}
            | {item.command for key, _ in PAGES for item in items_for(key, ctx)})


def _daily(bot) -> set[str]:
    from src.dailies_settings import SETTINGS
    return {s.command for s in SETTINGS}


def _rig(bot) -> set[str]:
    from src.gambling.slots import RIG_KINDS
    return {f"rig {kind}" for _, kind in RIG_KINDS}


def _flip(bot) -> set[str]:
    from src.gambling.flip import flip_menu
    return {a.command for a in flip_menu(1)}


def _chess(bot) -> set[str]:
    from src.command_menu import Call
    from src.games.chess import _chess_menu
    # A form's build refuses empty values; the fixed presses are the subcommands.
    calls = [a.build({}, None) for a in _chess_menu() if a.command == "chess" and not a.fields]
    return {f"chess {c.args[0]}" for c in calls if isinstance(c, Call) and c.args}


def _chess_words(bot) -> set[str]:
    # `!chess` takes its subcommands as words, not registered subcommands.
    source = inspect.getsource(bot.get_command("chess").callback)
    words = re.findall(r'args\[0\]\.lower\(\) == "(\w+)"', source)
    words += re.findall(r'args\[0\]\.lower\(\) in \("(\w+)"', source)
    return {f"chess {w}" for w in words}


MENUS = {
    "settings": _settings, "shop": _shop, "idle": _idle, "assets": _assets, "graph": _graph,
    "counter": _counter, "daily": _daily, "rig": _rig, "flip": _flip, "chess": _chess,
}
_SUBCOMMANDS = {"chess": _chess_words}


@pytest.mark.asyncio
@pytest.mark.parametrize("group", sorted(MENUS))
async def test_every_subcommand_is_in_its_menu(loaded_bot, db, monkeypatch, group):  # noqa: F811
    monkeypatch.setattr("src.shop_hub.WYOMING_TTS_HOST", "tts")   # announce is listed only with TTS
    if group in _SUBCOMMANDS:
        subs = _SUBCOMMANDS[group](loaded_bot)
    else:
        subs = {c.qualified_name for c in loaded_bot.get_command(group).walk_commands()}
    assert subs, group
    reached = MENUS[group](loaded_bot)
    if inspect.isawaitable(reached):
        reached = await reached
    missing = subs - reached - NOT_IN_MENU.keys() - NOT_YET
    assert not missing, f"add {sorted(missing)} to the {group} menu, or to NOT_IN_MENU with the reason"
    exempt = {name for name in (*NOT_IN_MENU, *NOT_YET) if name.split()[0] == group}
    assert exempt <= subs, f"stale exemptions: {sorted(exempt - subs)}"
    assert not (exempt & reached), f"in the menu now, drop the exemption: {sorted(exempt & reached)}"


def test_every_exemption_belongs_to_a_checked_menu():
    assert NOT_IN_MENU.keys().isdisjoint(NOT_YET)
    assert all(name.split()[0] in MENUS for name in (*NOT_IN_MENU, *NOT_YET))
