"""Bot-startup smoke test against a real discord.py commands.Bot.

The closest we get to "does the bot boot?" without a gateway connection:
build a real `commands.Bot` via `create_bot()`, run every cog's `setup()`
through `_load_extensions(bot)`, then assert the expected commands are
registered.

What this catches that direct cog-instantiation tests miss:
- CommandRegistrationError: two cogs — or two declarative aliases inside one
  cog — claiming the same command name. ShopCog's _SHOP_TOP_ALIASES alone
  has 25 names.
- A cog file that fails to import (NameError, missing module).
- decorator-order regressions on @requires_perm: discord.py's command
  introspection reads `__wrapped__` to resolve converters, so a broken
  order fails register-time validation.
"""
import pytest

from src.core import create_bot, EXTENSIONS, _load_extensions


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def loaded_bot():
    """Build a real commands.Bot and load every cog. Yields the bot.

    `Bot()` opens no network connection — only `.run()` / `.start()` does —
    so constructing one and loading extensions is safe in a test.

    `load_extension('src.X')` rebinds `sys.modules['src.X']` to a freshly
    imported module object: anything that imported src.X at collection time
    (e.g. `import src.events as _events` in test_schedulers.py) keeps the old
    reference, and module-private state such as
    src.events._SOUNDBOARD_TIMESTAMPS ends up bifurcated. Hence the
    snapshot-and-restore below.
    """
    import sys
    snapshot = {k: sys.modules[k] for k in list(sys.modules) if k.startswith("src.")}

    bot = create_bot()
    await _load_extensions(bot)
    # Stop the leveling voice-tick loop before it tries to wait_until_ready.
    leveling = bot.get_cog("LevelingCog")
    if leveling is not None:
        leveling._voice_task.cancel()
    yield bot
    # Restore sys.modules to its pre-load state so other tests' module-level
    # imports remain pointed at the right module objects.
    for k, original in snapshot.items():
        sys.modules[k] = original


# ── Smoke ─────────────────────────────────────────────────────────────────────

async def test_bot_loads_every_extension_without_error(loaded_bot):
    """If any setup() function raised, the fixture would have errored out
    before reaching this assertion. Reaching here is the test."""
    assert loaded_bot.cogs, "no cogs registered after _load_extensions"


async def test_bot_loads_every_named_extension(loaded_bot):
    """`bot.extensions` must be exactly the dotted names in EXTENSIONS, which
    pins additions to the list. A module that can't import or has no setup()
    already raised inside the fixture."""
    assert set(loaded_bot.extensions.keys()) == set(EXTENSIONS), (
        f"extensions list out of sync: loaded={set(loaded_bot.extensions)}, "
        f"expected={set(EXTENSIONS)}"
    )


# ── Command registration: catch CommandRegistrationError surface ──────────────

async def test_no_duplicate_top_level_command_names(loaded_bot):
    """If two cogs (or one cog's declarative alias loop) try to register the
    same top-level command name, discord.py raises CommandRegistrationError
    during the second add_command and the fixture fails. This makes that
    implicit guarantee explicit."""
    names = [cmd.name for cmd in loaded_bot.commands]
    duplicates = {n for n in names if names.count(n) > 1}
    assert duplicates == set(), f"duplicate top-level commands: {duplicates}"


async def test_every_visible_command_has_help(loaded_bot):
    """The AI's command reference (src/command_reference.py) is each visible
    command's own `help`, so a command without one is a command the AI can't
    explain. That, not a hand-kept list, is what keeps the reference current."""
    missing = sorted(
        cmd.qualified_name for cmd in loaded_bot.walk_commands()
        if not cmd.hidden and not (cmd.help or "").strip()
    )
    assert missing == [], f"commands without help=: {missing}"


async def test_uninformative_signatures_carry_a_usage(loaded_bot):
    """A `*, args` parameter prints as `[args...]`, which tells the AI nothing
    about what to type after the command."""
    vague = sorted(
        cmd.qualified_name for cmd in loaded_bot.walk_commands()
        if not cmd.hidden and cmd.usage is None
        and any(tok in cmd.signature for tok in ("[args...]", "[tokens...]", "[rest]", "[sub]", "[query]"))
    )
    assert vague == [], f"commands whose signature needs a usage=: {vague}"


async def test_command_reference_covers_the_whole_visible_tree(loaded_bot):
    from src.command_reference import build_command_reference
    from src.permissions import get_command_perm
    text = build_command_reference(loaded_bot)
    for cmd in loaded_bot.walk_commands():
        listed = f"!{cmd.qualified_name}" in text
        visible = not cmd.hidden and not get_command_perm(cmd.qualified_name).get("hidden", False)
        assert listed == visible, f"{cmd.qualified_name}: listed={listed} visible={visible}"
    # `!map` shares `!idle map`'s callback: one line, not two.
    assert "\n!map " not in text and "\n!map\n" not in text
    assert "(also !map" in text


async def test_slash_ask_is_registered_in_the_command_tree(loaded_bot):
    """Discord keeps an app's global commands until the app says otherwise, so
    a `/name` in the picker with nothing behind it answers "The application did
    not respond" forever. setup_hook syncs the tree on every boot; this pins
    the one command it has to publish."""
    tree = {cmd.name: cmd for cmd in loaded_bot.tree.get_commands()}
    expected = {
        "ask", "settings", "shop", "admin",
        "help", "balance", "savings", "profile", "streak", "bugreport", "featurerequest", "subscribe", "unsubscribe",
    }
    assert expected <= set(tree), f"app commands: {sorted(tree)}"
    # The group's own body is published under `fallback`; without it only
    # `ignore` would reach the picker.
    assert {sub.name for sub in tree["subscribe"].commands} == {"channel", "ignore"}
    # Discord rejects a description outside 1–100 characters at sync time,
    # and a failed sync leaves the picker stale.
    for cmd in tree.values():
        assert 1 <= len(cmd.description) <= 100, f"/{cmd.name}: {cmd.description!r}"
        for sub in getattr(cmd, "commands", ()):
            assert 1 <= len(sub.description) <= 100, f"/{cmd.name} {sub.name}: {sub.description!r}"


async def test_slash_alternatives_keep_their_prefix_form(loaded_bot):
    """Hybrid conversion must not cost the typed form its aliases."""
    assert loaded_bot.get_command("bal") is loaded_bot.get_command("balance")
    assert loaded_bot.get_command("h") is loaded_bot.get_command("help")
    assert loaded_bot.get_command("ping ignore") is loaded_bot.get_command("subscribe ignore")


async def test_global_gate_silences_banned_users(loaded_bot):
    """A slash invocation never passes through on_message, where the
    blocklist is otherwise enforced, so the global gate must refuse a banned
    user itself — silently, like on_message does."""
    from src import state
    from src.permissions import PermissionDenied
    from tests.fakes.discord import FakeCtx, FakeMember
    banned = 990001
    ctx = FakeCtx(author=FakeMember(uid=banned), command_name="balance")
    ctx.command = loaded_bot.get_command("balance")
    ctx.bot = loaded_bot
    state.global_blocklist[banned] = {"reason": "t", "banned_by": 1, "banned_at": None}
    try:
        with pytest.raises(PermissionDenied):
            await loaded_bot.can_run(ctx)
        assert ctx.sent_embeds == [] and ctx.sent_messages == []
    finally:
        state.global_blocklist.pop(banned, None)


async def test_known_top_level_commands_are_registered(loaded_bot):
    """Spot-check that the surface every test relies on actually exists.
    A typo in @commands.command(name=...) would silently rename the command
    and break user invocations without breaking tests."""
    expected_subset = {
        # AI / ai_cog
        "ask", "story", "continue", "tldr", "roleplay", "rpg", "stop", "reverse", "invite",
        # Economy / economy_cog
        "daily", "balance", "leaderboard", "steal", "mug", "jailbreak",
        "admingive", "admingivexp", "event",
        # Shop top-level aliases (registered via the _SHOP_TOP_ALIASES table).
        # Canonical names after the role*/channel* rename; legacy verb-first
        # names (createrole, …) survive as aliases.
        "nickname", "rolecreate", "rolecolor", "ragebait", "mock",
        "insurance", "tax", "curse", "roleup", "roledown", "buyxp",
        # Settings / settings_cog
        "settings", "model", "roleplaymodel", "codingmodel", "vramtext",
        "setprompt", "clearprompt",
        # Admin / admin_cog
        "godmode", "say", "restart", "setperm",
        # Moderation / moderation_cog
        "audit", "clear",
        # Utility / utility_cog
        "ai", "saved", "puzzle", "gambler-role",
        # Games
        "hangman", "ttt", "c4", "chess", "race", "blackjack",
        # Gambling — canonical name; see test_scratch_names_all_use_every_card.
        "slots", "flip", "scratches",
        # Lottery / leveling
        "lottery", "lvl", "levels",
        # Idle RPG: the subcommands registered bare (idle_cog._TOP_ALIASES).
        "idle", "status", "map", "travel", "hunt", "gamble", "quest", "prestige", "rules",
    }
    actual = {cmd.name for cmd in loaded_bot.commands}
    missing = expected_subset - actual
    assert missing == set(), f"expected commands missing: {missing}"


async def test_scratch_names_all_use_every_card(loaded_bot):
    """There is no single-card command: every spelling is `!scratches`, and an
    old `!scratch 1` still parses, its number ignored."""
    from src.gambling.scratch_day import SCRATCH_COMMANDS
    cmd = loaded_bot.get_command("scratches")
    # on_message recognises the command by these names.
    assert {cmd.name, *cmd.aliases} == set(SCRATCH_COMMANDS)
    for name in ("scratch", "scratchoff", "scratchoffs"):
        assert loaded_bot.get_command(name) is cmd
    assert cmd.signature == ""
    assert cmd.ignore_extra


async def test_shop_top_aliases_all_registered_at_top_level(loaded_bot):
    """The _SHOP_TOP_ALIASES declarative table runs at ShopCog __init__
    time. If add_command failed silently for any of them, they wouldn't
    appear here."""
    from src.cogs.shop_cog import _SHOP_TOP_ALIASES
    actual = {cmd.name for cmd in loaded_bot.commands}
    for top_name, _sub_attr, _legacy in _SHOP_TOP_ALIASES:
        assert top_name in actual, (
            f"!{top_name} (from _SHOP_TOP_ALIASES) not registered on the bot"
        )


# ── @requires_perm + discord.py introspection regression ────────────────────────

async def test_requires_perm_does_not_break_discord_py_introspection(loaded_bot):
    """discord.py reads function signatures at command-registration time
    to resolve converters (e.g. MemberConverter). If @requires_perm
    weren't using functools.wraps correctly, every decorated command
    would have an empty signature, and Member-typed args would silently
    fail to resolve.

    Spot-check a command that takes a MemberConverter argument: cmd_give
    in EconomyCog (signature: target: MemberConverter = None, amount: str = None)."""
    cmd_give = loaded_bot.get_command("admingive")
    assert cmd_give is not None
    # discord.py exposes the resolved Parameter list via .clean_params.
    params = list(cmd_give.clean_params.keys())
    assert "target" in params and "amount" in params, (
        f"@requires_perm appears to have broken discord.py's signature "
        f"introspection for !admingive. Actual params: {params}"
    )


async def test_command_perms_subset_match_registered_commands(loaded_bot):
    """Every command_perms.json key should map to a real command — a key
    pointing at a renamed-or-deleted command silently does nothing,
    which is hard to debug."""
    import json
    from pathlib import Path
    perms = json.loads(Path("src/command_perms.json").read_text(encoding="utf-8"))

    # walk_commands recurses into nested groups (`settings channel admin-log`).
    valid = {cmd.qualified_name for cmd in loaded_bot.walk_commands()}
    stale = set(perms.keys()) - valid
    assert stale == set(), (
        f"command_perms.json has entries for commands that don't exist: {stale}. "
        f"They silently do nothing — either rename in the JSON or remove."
    )


async def test_bot_blocks_everyone_and_role_mentions_by_default(loaded_bot):
    """Hardening: shop effects (mock/curse/ragebait/tax) echo user input back
    via channel.send. Without a global allowed_mentions default, a user could
    type @everyone and the bot would ping. Verify the bot is constructed with
    everyone+role pings disabled."""
    am = loaded_bot.allowed_mentions
    assert am is not None, "bot must define an allowed_mentions default"
    assert am.everyone is False
    assert am.roles is False
