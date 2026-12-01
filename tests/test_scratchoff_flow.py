"""Tier E: scratchoff daily-limit logic.

The eligibility check play_scratchoffs starts from was extracted into
scratchoff_attempts_remaining(user, today) so the rollover + cap can be
tested in isolation. The full command (RNG card draw, payout tiers,
streak/role logic) is integration territory; the daily-limit invariant
is what matters here.
"""

import asyncio

import pytest

import src.state as _state
import src.economy as _economy
from src.gambling.scratchoff import (
    ScratchoffCog, play_scratchoffs,
)
from src.gambling.scratch_day import scratchoff_attempts_remaining
from src.gambling.scratch_view import BASE_TITLE, BONUS_TITLE

from tests.fakes.discord import FakeCtx, FakeMember, FakeGuild, FakeChannel
from tests.fakes.layout import card_lines, layout_text, layout_title


class TestScratchoffAttemptsRemaining:
    def test_fresh_user_gets_three(self):
        user = {}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 3
        # Side effect: scratch_date set to today, scratch_used initialized.
        assert user["scratch_date"] == "2026-05-02"
        assert user["scratch_used"] == 0

    def test_partial_today(self):
        user = {"scratch_date": "2026-05-02", "scratch_used": 1}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 2
        # Same-day call doesn't reset.
        assert user["scratch_used"] == 1

    def test_exhausted_today(self):
        user = {"scratch_date": "2026-05-02", "scratch_used": 3}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 0

    def test_stale_date_resets_to_full(self):
        """User had used all 3 yesterday — today they're back to 3."""
        user = {"scratch_date": "2026-05-01", "scratch_used": 3}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 3
        assert user["scratch_date"] == "2026-05-02"
        assert user["scratch_used"] == 0

    def test_stale_partial_also_resets(self):
        user = {"scratch_date": "2026-05-01", "scratch_used": 1}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 3
        assert user["scratch_used"] == 0

    def test_missing_scratch_used_treated_as_zero(self):
        """A user record that has scratch_date but lacks scratch_used (stored
        from an older schema) shouldn't crash."""
        user = {"scratch_date": "2026-05-02"}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 3
        # Side effect normalizes the field.
        assert user["scratch_used"] == 0

    def test_overflow_scratch_used_clamped_at_zero(self):
        """Defensive: a corrupted scratch_used > 3 must not produce a
        negative remaining count."""
        user = {"scratch_date": "2026-05-02", "scratch_used": 99}
        assert scratchoff_attempts_remaining(user, "2026-05-02") == 0

    def test_does_not_mutate_when_date_matches(self):
        """When scratch_date already == today, no reset is performed."""
        user = {"scratch_date": "2026-05-02", "scratch_used": 2}
        scratchoff_attempts_remaining(user, "2026-05-02")
        assert user == {"scratch_date": "2026-05-02", "scratch_used": 2}


def _cards(views) -> list:
    return [line for v in views for line in card_lines(v)]


def _labels(view) -> list:
    return [line.split(":")[0].strip("*") for line in card_lines(view)]


class _StubBot:
    def __init__(self):
        self.user = type("U", (), {"id": 999_999_999})()
        self.cogs = {}


@pytest.mark.asyncio
async def test_scratches_role_grant_announced_after_third_card(db, monkeypatch):
    """!scratches plays 3 scratchoffs in one invocation. When the user crosses
    the 3-day full-scratch streak on the third card, the Gamblers role-grant
    announcement must arrive after the embed holding the third card."""
    today = "2026-05-02"
    yesterday = "2026-05-01"

    # Pin "today" so the test is deterministic regardless of clock/DST.
    monkeypatch.setattr("src.gambling.scratchoff._ct_today", lambda: today)

    guild_id = 42
    _state.guild_settings[str(guild_id)] = {"gambler_role_enabled": True}

    # Seed a 2-day streak ending yesterday — the third card today bumps it
    # to 3 and trips the role grant.
    _state.gambler_streak[str(1)] = {"date": yesterday, "count": 2}

    # Reset the user so all 3 attempts are available.
    await _economy._ensure_user(1)
    _state.economy["users"]["1"]["scratch_date"] = today
    _state.economy["users"]["1"]["scratch_used"] = 0

    # Cards and the role announcement both post via ctx.channel.send;
    # classify by payload shape — cards are layouts, the announcement is plain
    # content. One ordered list is what proves ordering.
    author = FakeMember(uid=1, display_name="player")
    guild = FakeGuild(gid=guild_id)
    channel = FakeChannel(ch_id=100)
    ctx = FakeCtx(author=author, guild=guild, channel=channel)
    ctx.bot = _StubBot()

    events: list[tuple[str, str]] = []

    async def record_channel_send(content=None, *, embed=None, view=None, **kwargs):
        if view is not None:
            events.append(("card", layout_title(view)))
        elif embed is not None:
            events.append(("record", embed.title))
        else:
            events.append(("role_announce", content or ""))
        return None

    ctx.channel.send = record_channel_send

    # Stub out the role-acquisition machinery: real toggle_member_role would
    # call discord.Member.add_roles, which our FakeMember doesn't implement.
    class _StubRole:
        pass

    async def _fake_get_role(g):
        return _StubRole()

    async def _fake_toggle(member, role, add, reason=""):
        return True

    monkeypatch.setattr(
        "src.gambling.scratchoff.get_or_create_gamblers_role", _fake_get_role
    )
    monkeypatch.setattr(
        "src.gambling.scratchoff.toggle_member_role", _fake_toggle
    )

    cog = ScratchoffCog(bot=_StubBot())
    await cog.cmd_scratches.callback(cog, ctx)

    card_indices = [i for i, (kind, _) in enumerate(events) if kind == "card"]
    role_indices = [i for i, (kind, _) in enumerate(events) if kind == "role_announce"]

    assert len(card_indices) == 1, f"expected 1 results embed, got events={events}"
    assert len(role_indices) == 1, f"expected 1 role announcement, got events={events}"

    assert role_indices[0] > card_indices[0], (
        f"role announcement landed before the results: events={events}"
    )


@pytest.mark.asyncio
async def test_concurrent_scratchoff_invocations_cap_at_three(monkeypatch):
    """Spamming !scratches in rapid succession must not exceed the daily cap.

    The race: `scratch_used` was checked at the top but incremented inside
    the per-card loop, after Discord I/O — three concurrent invocations each
    passed the gate and drew 9 cards instead of 3. The command now reserves
    the attempt count synchronously before any await.

    Forces real event-loop yielding inside the loop body via patched
    add_balance — without that, the conftest noop stubs return synchronously
    and never expose the interleaving the bug needs.
    """
    today = "2026-05-02"
    monkeypatch.setattr("src.gambling.scratchoff._ct_today", lambda: today)

    await _economy._ensure_user(1)
    _state.economy["users"]["1"]["scratch_date"] = today
    _state.economy["users"]["1"]["scratch_used"] = 0
    _state.economy["users"]["1"]["balance"] = 0

    # add_balance is the first await inside the per-card loop — exactly where
    # the unfixed code let concurrent gather() callers interleave.
    async def _yielding_add_balance(*args, **kwargs):
        await asyncio.sleep(0)

    async def _noop_async(*args, **kwargs):
        return None

    async def _noop_grant_xp(*args, **kwargs):
        return (None, False)

    # cmd_scratches claims the daily before the cards are looked at.
    async def _yielding_claim(*args, **kwargs):
        await asyncio.sleep(0)
    monkeypatch.setattr("src.events.claim_daily", _yielding_claim)
    monkeypatch.setattr("src.gambling.scratchoff.add_balance", _yielding_add_balance)
    # The scratchoff module imports save_economy / grant_xp by name, so the
    # global conftest stubs don't reach these bindings. Patch them too so
    # the test doesn't drift into real DB I/O via save_leveling.
    monkeypatch.setattr("src.gambling.scratchoff.save_economy", _noop_async)
    monkeypatch.setattr("src.gambling.scratch_view.save_economy", _noop_async)
    monkeypatch.setattr("src.gambling.scratchoff.grant_xp", _noop_grant_xp)

    author = FakeMember(uid=1, display_name="player")
    ctx = FakeCtx(author=author, channel=FakeChannel(ch_id=100))
    # FakeCtx defaults to a real FakeGuild when guild=None is passed, which
    # routes through the streak/role path; null it explicitly to keep the
    # test focused on the cap.
    ctx.guild = None
    ctx.bot = _StubBot()

    embeds: list = []

    async def record_send(content=None, *, view=None, **kwargs):
        if view is not None:
            embeds.append(view)
        return None

    ctx.channel.send = record_send

    cog = ScratchoffCog(bot=_StubBot())

    await asyncio.gather(
        cog.cmd_scratches.callback(cog, ctx),
        cog.cmd_scratches.callback(cog, ctx),
        cog.cmd_scratches.callback(cog, ctx),
    )

    cards_drawn = _cards(embeds)
    # The cap is 3 cards per day total — not 3 per invocation.
    assert len(cards_drawn) == 3, (
        f"daily cap breached: drew {len(cards_drawn)} cards across 3 concurrent "
        f"invocations (expected 3)"
    )
    assert _state.economy["users"]["1"]["scratch_used"] == 3


# ── Scratch rig: random upcoming card, not fixed-third ────────────────────────

async def _run_rigged_batch(monkeypatch, uid: int, roll: float) -> list[bool]:
    """Play a full 3-card batch with a 4-match rig active and the rig-fire
    roll pinned to `roll`. Returns, per card in order, whether it was the
    rigged one (a 4-match on an otherwise zero-match day)."""
    today = "2026-05-02"
    monkeypatch.setattr("src.gambling.scratchoff._ct_today", lambda: today)

    # Zero natural matches: the first random.choices call draws the daily
    # goal (all symbol #0), later calls draw cards (all symbol #1). The
    # rigged card is built from the goal directly, so it stays a 4-match.
    calls = {"n": 0}

    def _fake_choices(pop, k):
        calls["n"] += 1
        return [pop[0] if calls["n"] == 1 else pop[1]] * k

    monkeypatch.setattr("src.gambling.scratchoff.random.choices", _fake_choices)
    monkeypatch.setattr("src.gambling.scratchoff.random.random", lambda: roll)

    await _economy._ensure_user(uid)
    user = _state.economy["users"][str(uid)]
    user["scratch_date"] = today
    user["scratch_used"] = 0
    _state.rigged_scratch[uid] = 4

    author = FakeMember(uid=uid, display_name="player")
    channel = FakeChannel(ch_id=100)
    embeds: list = []

    async def record_send(content=None, *, view=None, **kwargs):
        if view is not None:
            embeds.append(view)
        return None

    channel.send = record_send
    await play_scratchoffs(_StubBot(), author, channel, guild=None)

    cards = _cards(embeds)
    assert len(cards) == 3
    return ["💎 4 Matches" in line for line in cards]


@pytest.mark.asyncio
async def test_scratch_rig_can_fire_on_first_card(db, monkeypatch):
    """The rig is no longer pinned to the day's 3rd card — a low roll fires
    it on the very first card, and the entry is consumed (single-use)."""
    rigged = await _run_rigged_batch(monkeypatch, uid=21, roll=0.0)
    assert rigged == [True, False, False]
    assert 21 not in _state.rigged_scratch


@pytest.mark.asyncio
async def test_scratch_rig_guaranteed_by_last_card(db, monkeypatch):
    """A high roll defers the rig past every earlier card, but the last card
    of the day fires it unconditionally — the rig never rolls over silently
    once the day's cards are all played."""
    rigged = await _run_rigged_batch(monkeypatch, uid=22, roll=0.99)
    assert rigged == [False, False, True]
    assert 22 not in _state.rigged_scratch


# ── Result messages: base cards in one, artifact extras in another ──────────────

async def _result_embeds(monkeypatch, uid: int, *, used: int = 0, cap: int = 5) -> list:
    """Play with no matches except a 1-match rig on the day's last card."""
    today = "2026-05-02"
    monkeypatch.setattr("src.gambling.scratchoff._ct_today", lambda: today)
    monkeypatch.setattr("src.gambling.scratch_day.scratchoff_daily_cap", lambda uid: cap)
    draws = {"n": 0}

    def _fake_choices(pop, k):
        draws["n"] += 1
        return [pop[0] if draws["n"] == 1 else pop[1]] * k

    monkeypatch.setattr("src.gambling.scratchoff.random.choices", _fake_choices)
    monkeypatch.setattr("src.gambling.scratchoff.random.random", lambda: 0.99)

    await _economy._ensure_user(uid)
    user = _state.economy["users"][str(uid)]
    user["scratch_date"] = today
    user["scratch_used"] = used
    user["scratchoff_seen_rewards"] = True
    _state.rigged_scratch[uid] = 1

    channel = FakeChannel(ch_id=100)
    embeds: list = []

    async def record_send(content=None, *, view=None, **kwargs):
        embeds.append(view)

    channel.send = record_send
    await play_scratchoffs(
        _StubBot(), FakeMember(uid=uid, display_name="player"), channel, guild=None)
    assert user["balance"] == 100
    return embeds


@pytest.mark.asyncio
async def test_bonus_cards_get_their_own_embed(db, monkeypatch):
    base, bonus = await _result_embeds(monkeypatch, 31)

    assert (layout_title(base), layout_title(bonus)) == (BASE_TITLE, BONUS_TITLE)
    assert _labels(base) == ["Card 1", "Card 2", "Card 3"]
    assert _labels(bonus) == ["Card 1", "Card 2"]
    # Dividers set the goal, the one-line results and the summary apart.
    goal, cards, _summary = layout_text(base).split("\n---\n")
    assert "Daily Goal" in goal
    assert cards.splitlines() == _cards([base])
    # The base message right above already shows the goal.
    cards, _summary = layout_text(bonus).split("\n---\n")
    assert cards.splitlines()[1:] == _cards([bonus])
    assert _cards([base])[0] == "**Card 1:** 🍋 🍋 🍋 🍋 (❌ No matches)"
    assert _cards([bonus])[-1].endswith("(⭐ 1 Match! +100 🪙)")
    # Each message totals only its own cards.
    assert layout_text(base).endswith("**player** didn't win anything.")
    assert "**player** won **100** 🪙!" in layout_text(bonus)


@pytest.mark.asyncio
@pytest.mark.parametrize("used, cap, expected", [
    (0, 3, [(BASE_TITLE, ["Card 1", "Card 2", "Card 3"])]),
    (2, 5, [(BASE_TITLE, ["Card 3"]), (BONUS_TITLE, ["Card 1", "Card 2"])]),
    # A bonus artifact bought after the base cards were used.
    (3, 4, [(BONUS_TITLE, ["Card 1"])]),
])
async def test_goal_is_shown_once_on_the_first_embed(db, monkeypatch, used, cap, expected):
    embeds = await _result_embeds(monkeypatch, 32, used=used, cap=cap)
    assert [(layout_title(e), _labels(e)) for e in embeds] == expected
    assert ["Daily Goal" in layout_text(e) for e in embeds] == [True, False][:len(embeds)]
