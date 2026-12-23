import math
import time
import datetime
import logging
from zoneinfo import ZoneInfo

import discord

from src import state
from src.config import (
    OLLAMA_MODEL, DAILY_RESET_HOUR, LOTTERY_SEED_POOL,
    SAVINGS_DAILY_MULT, ARTIFACT_SAVINGS_DAILY_MULT,
)
from src.artifacts import savings_boost_since
from src.rate_curves import MODE_KEY, STARTED_KEY, active_curve, curve_growth, savings_pct_text
from src.persistence import (
    save_economy, save_insurance, try_set_record,
    load_balance_history, save_balance_history,
    load_bot_stats_history, save_bot_stats_history,
    load_command_usage_history, save_command_usage_history,
    upsert_crime_delta, upsert_gambling_delta,
    prune_balance_history, prune_bot_stats_history, prune_command_usage_history,
    prune_crime_history, prune_gambling_history, prune_levelup_history,
    prune_notable_events, prune_daily_counters,
)
from src.guild_config import get_guild_cfg


async def _ensure_user(uid: int):
    # Block until init_db_state has loaded state from the DB. A caller that
    # lands here earlier (the leveling voice tick, the lottery draw, …) would
    # materialize a zero-valued entry and UPSERT it over the user's real row.
    import src.persistence as _pkg
    await _pkg.init_done.wait()
    key = str(uid)
    if key not in state.economy["users"]:
        state.economy["users"][key] = {"balance": 0, "last_daily": 0.0}
        await save_economy(uid=uid)


# Threshold above which a player becomes a valid crime target regardless
# of level. Combined wallet + (current value of) savings.
CRIME_ELIGIBLE_NET_WORTH = 100_000


async def _maybe_latch_crime_eligible(uid: int) -> bool:
    """Sticky: if the user qualifies (display level >= 10 in any guild, OR
    wallet + savings > 100k now), set the flag and persist. Returns True iff
    this call latched the flag. The level-up branch of grant_xp also latches
    on the transition into display level 10."""
    user = state.economy["users"].get(str(uid))
    if user is None or user.get("crime_eligible"):
        return False
    wallet = user.get("balance", 0)
    # Compound value, not raw principal — the user-facing copy says "current
    # value of savings", and get_savings_value is the economy-wide formula.
    savings_total = await get_savings_value(uid)
    if wallet + savings_total > CRIME_ELIGIBLE_NET_WORTH:
        user["crime_eligible"] = True
        await save_economy(uid=uid)
        return True
    # Catch users who reached display level 10 (internal 9) before this latch
    # existed, or in any guild — grant_xp only fires on the level-up edge.
    ukey = str(uid)
    for guild_data in state.leveling.values():
        rec = guild_data.get(ukey)
        if rec and rec.get("level", 0) >= 9:
            user["crime_eligible"] = True
            await save_economy(uid=uid)
            return True
    return False


async def get_balance(uid: int) -> int:
    await _ensure_user(uid)
    return state.economy["users"][str(uid)]["balance"]


async def get_total_balance(uid: int) -> int:
    """Wallet + current savings value — the number the highest_balance record
    tracks. Announce sites must display this, not the bare wallet, so the
    announced value matches the record."""
    await _ensure_user(uid)
    wallet = state.economy["users"][str(uid)]["balance"]
    return wallet + int(await get_savings_value(uid))


async def add_balance(uid: int, n: int, guild_id: int = None, holder_name: str = None) -> bool:
    """Adds `n` to uid's balance. Returns True if this caused a new
    highest_balance record (wallet + savings)."""
    await _ensure_user(uid)
    state.economy["users"][str(uid)]["balance"] += n
    await save_economy(uid=uid)
    await _maybe_latch_crime_eligible(uid)
    if guild_id is not None and holder_name is not None:
        total = await get_total_balance(uid)
        return await try_set_record(guild_id, "highest_balance", total, uid, holder_name)
    return False


async def deduct_balance(uid: int, n: int) -> bool:
    await _ensure_user(uid)
    key = str(uid)
    if state.economy["users"][key]["balance"] < n:
        return False
    state.economy["users"][key]["balance"] -= n
    await save_economy(uid=uid)
    return True


def get_guild_house_balance(guild_id: int) -> int:
    return state.economy.get("guild_house", {}).get(str(guild_id), 0)


async def add_guild_house(guild_id: int, amount: int):
    from src.persistence import save_guild_house
    state.economy.setdefault("guild_house", {})
    key = str(guild_id)
    state.economy["guild_house"][key] = state.economy["guild_house"].get(key, 0) + amount
    await save_guild_house(guild_id)


async def drain_bot_balance_into_lottery(lottery: dict, guild_id: int) -> int:
    """Transfer this guild's house balance into the lottery prize pool. Returns the amount transferred."""
    from src.persistence import save_guild_house
    # Block until init_db_state has loaded guild_house: before that the pot
    # reads 0 and the drain silently transfers nothing while the DB row keeps
    # its coins (migration 0059 backfilled the 9/1/2026 draws that hit this).
    import src.persistence as _pkg
    await _pkg.init_done.wait()
    state.economy.setdefault("guild_house", {})
    key = str(guild_id)
    house_balance = state.economy["guild_house"].get(key, 0)
    if house_balance > 0:
        state.economy["guild_house"][key] = 0
        await save_guild_house(guild_id)
        lottery["prize_pool"] = lottery.get("prize_pool", 0) + house_balance
    return house_balance


async def announce_new_lottery(
    channel: discord.TextChannel, prize_pool: int = LOTTERY_SEED_POOL,
    now: datetime.datetime = None, sales_open_ts: "int | None" = None,
):
    """Announce a new monthly lottery to the specified channel.

    `sales_open_ts`: Unix time ticket sales open, passed by the scheduler's
    7pm draw-day post — the draw-day lock (src/cogs/lottery_cog.py) holds
    the fresh lottery's tickets until the next 5am CT dailies reset, so the
    embed points at that instead of inviting an immediate buy. The settings
    command's mid-month first post leaves it None: sales are already open.
    """
    from src.helpers import C_PURPLE
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    ct = ZoneInfo("America/Chicago")
    now_cst = now.astimezone(ct)
    timestamp = int(next_lottery_draw_dt(now_cst).timestamp())

    embed = discord.Embed(title="🎰 New Monthly Lottery", color=C_PURPLE)
    if sales_open_ts is None:
        intro = (
            "A new lottery has started! Grab your daily 🎟️ with `!lottery` "
            "or the 🎟️ button under your finished scratchoffs"
        )
        sales_line = ""
    else:
        intro = (
            "A new lottery has started! Its 🎟️ go on sale with the dailies "
            "reset — grab yours daily with `!lottery` or the 🎟️ button under "
            "your finished scratchoffs"
        )
        # Kept after **Ends** so the draw stays the embed's first timestamp.
        sales_line = f"\n**Tickets on sale:** <t:{sales_open_ts}:R>"
    embed.description = (
        f"{intro}\n\n"
        f"**Prize Pool:** {prize_pool:,} 🪙 (+1,000 🪙 per player)\n"
        "**Tickets:** 1,000 🪙 for 1 🎟️, one per day per server — plus up to "
        "3 free 🎟️ a week from chess wins (any win 1, a 600+ Elo bot 2, 1100+ 3)\n"
        f"**Ends:** <t:{timestamp}:R>{sales_line}"
    )
    await channel.send(embed=embed)


# What social insurance blocks outright: the shop effects one user aims at
# another. Crime (steal/mug/bankheist) is deliberately NOT here: personal
# insurance doesn't stop a robbery, it refunds part of the loss — see
# insurance_refund. A social policy row stores a snapshot of this list at
# purchase; init_db_state unions the stored list with this one on load, so a
# name added here covers existing policies from the next boot (curse was
# added that way).
INSURANCE_PROTECTS = ["ragebait", "mock", "nickname", "role", "tax", "curse"]


def insurance_policies(kind: str = "personal") -> tuple[dict, dict]:
    """The (policies, subscriptions) pair for an insurance type: uid ->
    {expires_at, protected_from, tier} and uid -> tier."""
    return {
        "personal": (state.insurance, state.insurance_subs),
        "social": (state.social_insurance, state.social_insurance_subs),
        "property": (state.property_insurance, state.property_insurance_subs),
    }[kind]


def insurance_tier_info(tier: str | None, kind: str = "personal") -> dict:
    """The tier block for `tier` ({cost}, plus refund_pct/refund_cap where the
    type refunds), falling back to the type's default tier for None / unknown
    names (a stored tier that a later catalog edit removed must still price
    and refund as *something*)."""
    from src.config import INSURANCE_TYPES
    spec = INSURANCE_TYPES[kind]
    return spec["tiers"].get(tier or "", spec["tiers"][spec["default"]])


def insurance_tier_cost(tier: str | None, kind: str = "personal") -> int:
    """The tier's minimum daily premium; insurance_premium is what a user pays."""
    return int(insurance_tier_info(tier, kind)["cost"])


def insurance_exposure(uid: int, kind: str = "personal") -> int:
    """What crime can reach that this type covers: wallet + savings (with
    interest to date) for personal, the owned deeds' book value for property,
    0 for social."""
    user = state.economy["users"].get(str(uid), {})
    if kind == "personal":
        now = time.time()
        savings = sum(e["amount"] * savings_growth(e["deposited_at"], now, int(uid)) for e in user.get("savings", []))
        return int(user.get("balance", 0) or 0) + int(savings)
    if kind == "property":
        from src.properties import PROPERTIES_BY_ID, property_value
        return sum(property_value(pid, row) for pid, row in state.property_owners.items()
                   if row["owner_id"] == int(uid) and pid in PROPERTIES_BY_ID)
    return 0


def _recent_claims(user: dict, kind: str) -> dict:
    """The type's {CT day: refunded} within INSURANCE_CLAIMS_DAYS, today
    included. Prunes older days in place."""
    from src.config import INSURANCE_CLAIMS_DAYS
    days = user.setdefault("insurance_claims", {}).get(kind)
    if not days:
        return {}
    cutoff = (_ct_today_date() - datetime.timedelta(days=INSURANCE_CLAIMS_DAYS - 1)).isoformat()
    for day in [d for d in days if d < cutoff]:
        del days[day]
    return days


def record_insurance_claim(uid: int, kind: str, amount: int) -> None:
    """Log a refund the insurer owes or paid, for the claims surcharge.
    Synchronous; the caller saves the economy row."""
    if amount <= 0:
        return
    user = state.economy["users"].setdefault(str(uid), {})
    _recent_claims(user, kind)
    days = user["insurance_claims"].setdefault(kind, {})
    today = _ct_today()
    days[today] = int(days.get(today, 0)) + int(amount)


def insurance_surcharge(uid: int, kind: str = "personal") -> int:
    """INSURANCE_SURCHARGE_PCT of the type's recent refunds, per day."""
    from src.config import INSURANCE_CLAIMS_DAYS, INSURANCE_SURCHARGE_PCT
    user = state.economy["users"].get(str(uid))
    if not user:
        return 0
    total = sum(_recent_claims(user, kind).values())
    return math.ceil(total * INSURANCE_SURCHARGE_PCT / 100 / INSURANCE_CLAIMS_DAYS)


def insurance_base_premium(uid: int, tier: str | None, kind: str = "personal") -> int:
    """The tier's rate on the user's exposure (up to exposure_cap), never
    below its `cost`. Flat `cost` for a tier with no rate (social)."""
    info = insurance_tier_info(tier, kind)
    floor = int(info["cost"])
    rate = info.get("rate_bp")
    if not rate:
        return floor
    exposure = insurance_exposure(uid, kind)
    if info.get("exposure_cap"):
        exposure = min(exposure, int(info["exposure_cap"]))
    return max(floor, math.ceil(exposure * rate / 10_000))


def insurance_premium(uid: int, tier: str | None, kind: str = "personal") -> int:
    """What `uid` pays today for a day of `tier`: the base premium plus the
    claims surcharge. Recomputed at every charge, so it follows the user's
    wealth from day to day."""
    return insurance_base_premium(uid, tier, kind) + insurance_surcharge(uid, kind)


def insurance_pricing_text(uid: int, kind: str = "personal") -> str:
    """How the type's premiums are worked out for this user, for the
    purchase prompt; "" for a flat-priced type."""
    from src.config import INSURANCE_CLAIMS_DAYS, INSURANCE_TYPES
    tiers = INSURANCE_TYPES[kind]["tiers"]
    if not any(t.get("rate_bp") for t in tiers.values()):
        return ""
    what = "wallet + savings" if kind == "personal" else "deeds' value"
    parts = []
    for name, info in tiers.items():
        cap = f", counted up to {int(info['exposure_cap']):,}" if info.get("exposure_cap") else ""
        parts.append(f"{name.title()} {info['rate_bp'] / 100:g}% (min {int(info['cost']):,}{cap})")
    text = (f"Premiums are a daily share of your {what}, now **{insurance_exposure(uid, kind):,} 🪙**, "
            "recalculated at each 5am charge: " + " · ".join(parts) + ".")
    surcharge = insurance_surcharge(uid, kind)
    if surcharge:
        text += (f" Refunds paid to you in the last {INSURANCE_CLAIMS_DAYS} days add "
                 f"**{surcharge:,} 🪙**/day.")
    return text


def get_insurance_tier(uid: int, kind: str = "personal") -> str | None:
    """The user's current tier: the active policy's, else the subscription's
    (a lapsed subscriber still has a tier to renew at), else None."""
    policies, subs = insurance_policies(kind)
    key = int(uid)
    entry = policies.get(key)
    if entry and entry.get("expires_at", 0) > time.time():
        return entry.get("tier")
    return subs.get(key)


def set_insurance_tier(uid: int, tier: str, kind: str = "personal") -> None:
    """Move the user's policy AND subscription to `tier`. A user has one tier
    per type at a time — the two records must never disagree, or the sweep
    would renew a premium policy as basic (or vice versa). Synchronous; the
    caller saves (save_insurance / save_insurance_subs) whichever exist."""
    policies, subs = insurance_policies(kind)
    key = int(uid)
    if key in policies:
        policies[key]["tier"] = tier
    if key in subs:
        subs[key] = tier


def insurance_switch_cost(uid: int, new_tier: str, kind: str = "personal") -> int:
    """Coins owed *now* to move the user's active coverage to `new_tier`: the
    remaining coverage re-priced at the daily difference, rounded up to the
    coin. 0 when uncovered, already on that tier, or downgrading (a downgrade
    is free but refunds nothing — that's the user's call, not an exploit: the
    way back up costs the full difference again)."""
    from src.config import SHOP_INSURANCE_DURATION_SECS
    expiry = get_insurance_expiry(uid, kind)
    if expiry is None:
        return 0
    cur = get_insurance_tier(uid, kind)
    # The surcharge is the same on both tiers, so the base premiums suffice.
    diff = insurance_base_premium(uid, new_tier, kind) - insurance_base_premium(uid, cur, kind)
    if cur is None or cur == new_tier or diff <= 0:
        return 0
    remaining_days = max(0.0, expiry - time.time()) / SHOP_INSURANCE_DURATION_SECS
    return int(math.ceil(remaining_days * diff))


def extend_insurance(uid: int, days: int, tier: str | None = None, kind: str = "personal") -> int:
    """Extend the user's bot-wide insurance of type `kind` by `days` × 24h,
    from the current expiry when coverage is still active (so renewals keep
    coverage continuous), else from now. Synchronous on purpose — callers
    stamp before their first await (see AGENTS.md on per-user command races).
    Returns the new expiry ts. Caller is responsible for save_insurance().

    `tier` sets the policy's tier (the whole remaining coverage moves to it —
    price the switch with insurance_switch_cost first); None keeps the
    current tier, falling back to the subscription's, then the default."""
    from src.config import SHOP_INSURANCE_DURATION_SECS, INSURANCE_TYPES
    policies, subs = insurance_policies(kind)
    key = int(uid)
    now = time.time()
    existing = policies.get(key)
    active = existing is not None and existing.get("expires_at", 0) > now
    base = existing["expires_at"] if active else now
    if tier is None:
        tier = (existing.get("tier") if active else None) or subs.get(key) or INSURANCE_TYPES[kind]["default"]
    expires_at = int(base + days * SHOP_INSURANCE_DURATION_SECS)
    policies[key] = {
        "expires_at": expires_at,
        "protected_from": list(INSURANCE_PROTECTS) if kind == "social" else [],
        "tier": tier,
    }
    return expires_at


def insurance_billable(uid: int) -> bool:
    """Whether the 5am sweep may charge `uid`'s subscriptions today.

    Insurance is bot-wide but is bought in a shop, and a server can switch
    its shop off (src/features.py). A subscriber active only in servers
    with the shop off can neither see nor cancel the subscription, so it
    pauses: no premium, no lapse, coverage not extended. Any one server
    with the shop on makes it billable again. Membership is the leveling
    proxy (see _mirror_guilds in src/persistence/records.py); a user with
    no guild activity at all has nowhere that says the shop is off.
    """
    from src.features import feature_enabled
    ukey = str(uid)
    guilds = [int(gid) for gid, users in state.leveling.items() if ukey in users]
    return not guilds or any(feature_enabled(gid, "shop") for gid in guilds)


async def renew_insurance_subs(uid: int) -> tuple[int, int]:
    """Charge and renew every insurance subscription `uid` holds.

    Called only from sweep_insurance_subs, inside the synchronously-claimed
    last_insurance_sweep window — that's what makes it once-per-gameplay-day.
    Each type deducts one day's premium at its subscription's tier and
    extends that type's coverage by 24h. A renewal the user can't afford is
    skipped (that coverage lapses until they can pay again); the
    subscription itself stays.

    Returns (total_charged, lapsed_count) across the types.
    """
    from src.config import INSURANCE_TYPES
    charged = lapsed = 0
    free = uid in state.godmode_users
    for kind in INSURANCE_TYPES:
        tier = insurance_policies(kind)[1].get(int(uid))
        if tier is None:
            continue
        cost = insurance_premium(uid, tier, kind)
        if free or await deduct_balance(uid, cost):
            extend_insurance(uid, 1, tier=tier, kind=kind)
            await save_insurance(kind)
            charged += 0 if free else cost
        else:
            lapsed += 1
    return charged, lapsed


def lower_insurance_tier(a: str | None, b: str | None, kind: str = "personal") -> str | None:
    """Whichever of two tiers of one type covers less; None (no cover) is the least."""
    from src.config import INSURANCE_TYPES
    if a is None or b is None:
        return None
    names = list(INSURANCE_TYPES[kind]["tiers"])  # cheapest to dearest
    default = INSURANCE_TYPES[kind]["default"]
    return min(a, b, key=lambda tier: names.index(tier if tier in names else default))


async def insurance_refund(uid: int, loss: int, *, guild_id: int | None = None, holder_name: str | None = None,
                           tier_cap: str | None = None) -> int:
    """Pay the personal-insured share of a crime loss back into `uid`'s wallet.

    The refund is the tier's refund_pct of `loss`, capped at the tier's
    refund_cap **per incident** — every robbery is covered on its own; there
    is no daily or lifetime cap. The coins are minted by the "insurance
    company": the thief keeps the full take. Each refund is logged for the
    claims surcharge on later premiums. Returns the amount refunded (0 when
    uninsured or expired). `tier_cap` refunds at no better than that tier:
    a visitor's loss is covered as the player was when the offer rolled."""
    if loss <= 0:
        return 0
    entry = state.insurance.get(int(uid))
    if not entry or entry.get("expires_at", 0) <= time.time():
        return 0
    tier = entry.get("tier")
    if tier_cap is not None:
        from src.config import INSURANCE_TYPES
        tier = lower_insurance_tier(tier or INSURANCE_TYPES["personal"]["default"], tier_cap)
    info = insurance_tier_info(tier)
    refund = min(int(loss) * int(info["refund_pct"]) // 100, int(info["refund_cap"]))
    if refund <= 0:
        return 0
    record_insurance_claim(uid, "personal", refund)
    await add_balance(uid, refund, guild_id=guild_id, holder_name=holder_name)
    return refund


async def sweep_insurance_subs() -> None:
    """Charge every insurance subscriber one day's premium per subscription
    for the new gameplay-day — independent of whether they log on.

    Called from EconomyCog's minute loop. The last_insurance_sweep marker
    (persisted in economy_meta) makes it fire once per gameplay-day: at the
    first tick after the 5am CT rollover, or right after boot if the bot was
    down at 5am. A subscriber who can't afford a premium lapses for the day
    (that coverage stops extending; the subscription stays). Charges and
    lapses are tallied into ins_paid_since_claim / ins_lapsed_since_claim,
    which the user's next daily claim reports and resets — the sweep itself
    sends nothing.

    On the very first run (no marker yet — the boot that ships this feature)
    the day is stamped without charging: subscribers were already charged by
    the old claim-time flow that day.

    The only premium charged outside this sweep is a new subscriber's first
    day, bought at `!shop insurance … sub` time — see
    ShopCog._sub_needs_first_day.
    """
    from src.config import INSURANCE_TYPES
    today = _ct_today()
    prior = state.economy.get("last_insurance_sweep")
    if prior == today:
        return
    # Claim the day synchronously before any await — a boot sweep and the
    # minute loop must not both charge (see AGENTS.md on command races).
    state.economy["last_insurance_sweep"] = today
    from src.persistence import save_insurance_sweep_day
    await save_insurance_sweep_day()
    if prior is None:
        return
    subscribers = dict.fromkeys(uid for kind in INSURANCE_TYPES for uid in insurance_policies(kind)[1])
    for uid in subscribers:
        if not insurance_billable(uid):
            continue
        await _ensure_user(uid)
        charged, lapsed = await renew_insurance_subs(uid)
        user_data = state.economy["users"][str(uid)]
        if charged:
            user_data["ins_paid_since_claim"] = int(user_data.get("ins_paid_since_claim", 0) or 0) + charged
        if lapsed:
            user_data["ins_lapsed_since_claim"] = int(user_data.get("ins_lapsed_since_claim", 0) or 0) + lapsed
        if charged or lapsed:
            await save_economy(uid=uid)


async def is_insured(uid: int, against: str) -> bool:
    """True if user `uid` holds active social insurance against `against`.

    Bot-wide (one policy per user, valid in every server). Expired entries
    are pruned on read.
    """
    key = int(uid)
    policies = state.social_insurance
    if key not in policies:
        return False
    entry = policies[key]
    if entry.get("expires_at", 0) <= time.time():
        del policies[key]
        await save_insurance("social")
        return False
    return against in entry.get("protected_from", [])


def get_insurance_expiry(uid: int, kind: str = "personal") -> int | None:
    """Expiry ts of the user's active policy of type `kind`; None when
    uninsured or expired."""
    entry = insurance_policies(kind)[0].get(int(uid))
    if entry and entry.get("expires_at", 0) > time.time():
        return int(entry["expires_at"])
    return None


def get_guild_ask_model(guild_id: int) -> str:
    cfg = get_guild_cfg(guild_id)
    return cfg.get("ask_model", OLLAMA_MODEL)


def get_guild_roleplay_model(guild_id: int) -> str:
    cfg = get_guild_cfg(guild_id)
    return cfg.get("roleplay_model", OLLAMA_MODEL)


def get_guild_coding_model(guild_id: int) -> str:
    cfg = get_guild_cfg(guild_id)
    return cfg.get("coding_model", OLLAMA_MODEL)


def _ct_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).astimezone(ZoneInfo("America/Chicago"))


def _ct_today() -> str:
    """Return the current 'day' in CT, where a new day starts at 5am CT."""
    now_ct = _ct_now()
    if now_ct.hour < DAILY_RESET_HOUR:
        return (now_ct.date() - datetime.timedelta(days=1)).isoformat()
    return now_ct.date().isoformat()


def _ct_today_date() -> datetime.date:
    """_ct_today() as a datetime.date, for graph code that compares/appends
    dates directly."""
    now_ct = _ct_now()
    if now_ct.hour < DAILY_RESET_HOUR:
        return now_ct.date() - datetime.timedelta(days=1)
    return now_ct.date()


def gameplay_day(ts: float) -> int:
    """Ordinal of the gameplay day (5am CT rollover) that Unix time `ts`
    falls in. Consecutive days differ by exactly 1, so the difference of two
    values counts the 5am resets between them — the unit property revenue
    is paid in. Same boundary as _ct_today(): that one keys stored rows,
    this one is for day arithmetic.
    """
    ts_ct = datetime.datetime.fromtimestamp(ts, ZoneInfo("America/Chicago"))
    day = ts_ct.date()
    if ts_ct.hour < DAILY_RESET_HOUR:
        day -= datetime.timedelta(days=1)
    return day.toordinal()


def _calendar_today_date() -> datetime.date:
    """Calendar date in CT (rolls at midnight, NOT at the 5am gameplay
    boundary). Used by graph series whose disk rows are keyed by calendar
    date — crime, gambling, and level-ups all write `_ct_now().date()` on
    every event, so their graph build functions must read by calendar date
    too, otherwise the live-today bar would lag for 5 hours every morning.
    """
    return _ct_now().date()


# ── 6-hour bucket scheme ─────────────────────────────────────────────────────
# Each calendar day is split into 4 fixed CT buckets:
#   0 = 00:00–05:59 CT  (overnight)
#   1 = 06:00–11:59 CT  (morning)
#   2 = 12:00–17:59 CT  (afternoon)
#   3 = 18:00–23:59 CT  (evening)
# History tables key rows by (snapshot_date, bucket, ...), giving the graphs
# 4 data points per day. The 30-minute snapshot loop UPSERTs into the current
# bucket; once the bucket rolls over (every 6h CT), the next write creates a
# new row, freezing the previous bucket's value.

def _current_bucket_ct() -> int:
    """Return 0..3 based on the current CT hour."""
    return _ct_now().hour // 6


# How many days of graph history we retain on disk. The graph cog only
# reads the last 14 days for rendering today; the longer retention is
# headroom for future "show me 90 days" / "show me a year" features.
GRAPH_HISTORY_RETENTION_DAYS = 3650  # ~10 years


def _bucket_start_dt(date_iso: str, bucket: int) -> datetime.datetime:
    """Given a calendar-date string and a 0..3 bucket, return the UTC
    timestamp of the bucket's start (CT 00:00, 06:00, 12:00, or 18:00).
    Used by the graph cog as the x-axis position for each data point.
    """
    d = datetime.date.fromisoformat(date_iso)
    return datetime.datetime.combine(
        d, datetime.time(bucket * 6, 0), tzinfo=ZoneInfo("America/Chicago")
    ).astimezone(datetime.timezone.utc)


def lottery_month_key(now_ct: datetime.datetime) -> int:
    """Year-qualified month key: year * 100 + month (YYYYMM, e.g. 202608).

    The year qualifier keeps a stale last_drawn key from colliding with
    the same month a year later, mirroring the old YYYYWW week scheme.

    Transition from the weekly lottery (deployed 2026-07-31): the DB's
    last_drawn_week/last_posted_week columns may still hold YYYYWW keys from
    July 2026 (weeks 27-31). Those can never equal a YYYYMM key (last two
    digits 01-12), so the first 1st-of-month draw fires normally and
    overwrites them via the normal save path.
    """
    return now_ct.year * 100 + now_ct.month


def next_lottery_draw_dt(now_ct: datetime.datetime) -> datetime.datetime:
    """Next lottery draw: the upcoming 1st of the month at 6pm CT.

    Returns today 6pm if called on the 1st before the draw, otherwise
    the 1st of the following month.
    """
    ct = ZoneInfo("America/Chicago")
    this_month_draw = datetime.datetime(now_ct.year, now_ct.month, 1, 18, 0, tzinfo=ct)
    if now_ct < this_month_draw:
        return this_month_draw
    if now_ct.month == 12:
        return datetime.datetime(now_ct.year + 1, 1, 1, 18, 0, tzinfo=ct)
    return datetime.datetime(now_ct.year, now_ct.month + 1, 1, 18, 0, tzinfo=ct)


def lottery_period_key(now_ct: datetime.datetime) -> str:
    """Key ("2026-09") of the lottery currently taking tickets: the year and
    month it opened in.

    Each lottery opens with the 1st-of-month 6pm CT draw and runs until the
    next one, so the key flips at the draw rather than at midnight or the 5am
    daily reset — a chess win on the 1st before 6pm still counts against
    (and pays into) the outgoing pot. Gates the free monthly chess-win
    lottery tickets. Distinct from lottery_month_key, whose calendar-month
    int drives the scheduler's once-per-month draw/post markers.
    """
    draw = next_lottery_draw_dt(now_ct)
    if draw.month == 1:
        return f"{draw.year - 1}-12"
    return f"{draw.year}-{draw.month - 1:02d}"


def next_daily_reset_ts(now_ct: "datetime.datetime | None" = None) -> int:
    """Unix timestamp of the next 5am CT daily reset (after `now_ct`, a CT
    datetime; defaults to now)."""
    if now_ct is None:
        now_ct = _ct_now()
    if now_ct.hour < DAILY_RESET_HOUR:
        reset_date = now_ct.date()
    else:
        reset_date = now_ct.date() + datetime.timedelta(days=1)
    reset_dt = datetime.datetime.combine(
        reset_date,
        datetime.time(DAILY_RESET_HOUR, 0),
        tzinfo=ZoneInfo("America/Chicago"),
    )
    return int(reset_dt.timestamp())


# ── Savings interest ─────────────────────────────────────────────────────────
# 0.6% compound per day (SAVINGS_DAILY_MULT, src/config.py) — a bit over
# half the property revenue rate (1.1% of cost per day, see
# PROPERTY_DAILY_REVENUE_PERMILLE). The savings artifact lifts a user to
# ARTIFACT_SAVINGS_DAILY_MULT (0.8%) from the instant it's bought.
# User-facing rate strings — keep help copy in lockstep with the math.
SAVINGS_DAILY_PCT = f"{(SAVINGS_DAILY_MULT - 1.0) * 100:.2f}%"
ARTIFACT_SAVINGS_DAILY_PCT = f"{(ARTIFACT_SAVINGS_DAILY_MULT - 1.0) * 100:.2f}%"
# Deposits accrued 1%/day before the 2026-08-26 rate cut. Interest earned
# before the changeover is kept: the growth factor switches rate at the
# boundary instead of recomputing history at the new rate.
_LEGACY_SAVINGS_DAILY_MULT = 1.01
SAVINGS_RATE_CHANGE_TS = 1787702400.0  # 2026-08-26 00:00:00 UTC


def savings_growth(deposited_at: float, now: float | None = None,
                   uid: int | None = None) -> float:
    """Compound growth factor for one savings deposit from deposited_at to now.
    The single formula for savings value — every read path must use it, and
    pass the depositor's `uid` so their savings artifact counts.

    The rate is piecewise in time: the legacy 1%/day up to the 2026-08-26
    cut, the base rate after it, and the artifact's boosted rate from the
    moment the artifact was bought (savings_boost_since). Each boundary
    switches the rate going forward; interest already earned is never
    recomputed — so buying the artifact can't re-price a deposit's past.
    The interest curve (src/rate_curves.py), when one is set, follows in
    place of the flat base and boosted rates.
    """
    if now is None:
        now = time.time()
    if now <= deposited_at:
        return 1.0
    legacy_days = max(0.0, (min(now, SAVINGS_RATE_CHANGE_TS) - deposited_at) / 86400.0)
    boost_since = savings_boost_since(uid) if uid is not None else None
    base_start = max(deposited_at, SAVINGS_RATE_CHANGE_TS)
    boost_start = now if boost_since is None else max(base_start, boost_since)
    base_days = max(0.0, (min(now, boost_start) - base_start) / 86400.0)
    boost_days = max(0.0, (now - boost_start) / 86400.0)
    curve = active_curve()
    if curve is not None:
        return (
            (_LEGACY_SAVINGS_DAILY_MULT ** legacy_days)
            * curve_growth(curve, base_start, min(now, boost_start))
            * curve_growth(curve, boost_start, now, boosted=True)
        )
    return (
        (_LEGACY_SAVINGS_DAILY_MULT ** legacy_days)
        * (SAVINGS_DAILY_MULT ** base_days)
        * (ARTIFACT_SAVINGS_DAILY_MULT ** boost_days)
    )


def user_savings_daily_pct(uid: int) -> str:
    """The daily rate this user's savings accrue at right now, for display."""
    return savings_pct_text(boosted=savings_boost_since(uid) is not None)


def rebase_savings_deposits(uid: int, now: float | None = None) -> None:
    """Bank every deposit's growth so far: each becomes a fresh deposit of
    its current value, dated `now`. Synchronous and in-memory only — the
    caller saves. Run before an action that would otherwise re-price the
    past, such as selling the savings artifact: savings_growth reads the
    boost from current ownership, so without this the boosted days already
    earned would silently recompute at the base rate."""
    user = state.economy.get("users", {}).get(str(uid))
    if not user or not user.get("savings"):
        return
    if now is None:
        now = time.time()
    user["savings"] = [
        {"amount": e["amount"] * savings_growth(e["deposited_at"], now, uid), "deposited_at": now}
        for e in user["savings"]
    ]


async def set_rate_curve(mode: str | None, days_in: float | None = None) -> bool:
    """Set the bot-wide interest curve (a RATE_CURVES key, or None for flat),
    `days_in` days along it if given. Returns False when nothing changes.

    Without `days_in` the start time survives: switching off and on, or
    changing mode, must not go back to the top of a curve. Deposits are
    banked first, synchronously, so a change only reaches forward. Only a
    first pick at day 0 needs no banking, as rate_at is flat before the
    start; any other start is backdated, and would pay the curve on the past."""
    from src.persistence import save_bot_settings
    if state.bot_settings.get(MODE_KEY) == mode and days_in is None:
        return False
    now = time.time()
    rebase = bool(state.bot_settings.get(STARTED_KEY)) or bool(days_in)
    if rebase:
        for uid_str in state.economy["users"]:
            rebase_savings_deposits(int(uid_str), now)
    if mode is None:
        state.bot_settings.pop(MODE_KEY, None)
    else:
        state.bot_settings[MODE_KEY] = mode
        if days_in is not None:
            state.bot_settings[STARTED_KEY] = str(now - days_in * 86400.0)
        else:
            state.bot_settings.setdefault(STARTED_KEY, str(now))
    await save_bot_settings()
    if rebase:
        await save_economy()
    return True


async def get_savings_value(uid: int) -> float:
    """Return the current compound value of a user's savings (savings_growth per deposit)."""
    await _ensure_user(uid)
    deposits = state.economy["users"][str(uid)].get("savings", [])
    now = time.time()
    total = 0.0
    for entry in deposits:
        total += entry["amount"] * savings_growth(entry["deposited_at"], now, uid)
    return total


async def add_savings(uid: int, amount: int) -> bool:
    """Deduct amount from balance and add a new savings deposit. Returns False if insufficient funds."""
    if not await deduct_balance(uid, amount):
        return False
    await _ensure_user(uid)
    user = state.economy["users"][str(uid)]
    user.setdefault("savings", [])
    user["savings"].append({"amount": amount, "deposited_at": time.time()})
    await save_economy(uid=uid)
    await _maybe_latch_crime_eligible(uid)
    return True


async def remove_savings(uid: int, amount: int) -> bool:
    """Withdraw amount from savings back to balance. Returns False if savings value < amount."""
    await _ensure_user(uid)
    user = state.economy["users"][str(uid)]
    deposits = user.get("savings", [])
    now = time.time()
    current_value = int(sum(e["amount"] * savings_growth(e["deposited_at"], now, uid) for e in deposits))
    if current_value < amount:
        return False
    remaining = float(amount)
    new_deposits = []
    for entry in deposits:
        factor = savings_growth(entry["deposited_at"], now, uid)
        val = entry["amount"] * factor
        if remaining <= 0:
            new_deposits.append(entry)
        elif val <= remaining:
            remaining -= val
        else:
            # Keep the leftover principal as a float so kept_amount * factor
            # equals val - remaining exactly. Truncating to int lost up to
            # ~factor coins: withdraw + redeposit dropped displayed savings by 1.
            kept_amount = entry["amount"] - remaining / factor
            if kept_amount > 0:
                new_deposits.append({"amount": kept_amount, "deposited_at": entry["deposited_at"]})
            remaining = 0
    user["savings"] = new_deposits
    await add_balance(uid, amount)
    await save_economy(uid=uid)
    return True


async def seize_from_savings(uid: int, max_amount: int) -> int:
    """Drain up to max_amount from savings without crediting the wallet.
    Returns the actual amount seized (0 if savings empty or max_amount <= 0)."""
    if max_amount <= 0:
        return 0
    await _ensure_user(uid)
    user = state.economy["users"][str(uid)]
    deposits = user.get("savings", [])
    now = time.time()
    current_value = int(sum(e["amount"] * savings_growth(e["deposited_at"], now, uid) for e in deposits))
    if current_value <= 0:
        return 0
    seized = min(max_amount, current_value)
    remaining = float(seized)
    new_deposits = []
    for entry in deposits:
        factor = savings_growth(entry["deposited_at"], now, uid)
        val = entry["amount"] * factor
        if remaining <= 0:
            new_deposits.append(entry)
        elif val <= remaining:
            remaining -= val
        else:
            # Float principal on purpose — see remove_savings.
            kept_amount = entry["amount"] - remaining / factor
            if kept_amount > 0:
                new_deposits.append({"amount": kept_amount, "deposited_at": entry["deposited_at"]})
            remaining = 0
    user["savings"] = new_deposits
    await save_economy(uid=uid)
    return seized


async def snapshot_balances():
    """Record each user's wallet and savings value into the CURRENT 6h bucket
    of today's date. Called by the 30min snapshot loop — multiple ticks
    within the same bucket overwrite the same row; the bucket boundary
    creates a fresh row.

    Pruning lives in `do_daily_reset` (DB-level DELETE), not here — the
    snapshot loop runs every 30min and shouldn't churn through old rows."""
    import time as _time
    from src.properties import portfolio_value
    today = _ct_now().date().isoformat()
    bucket = _current_bucket_ct()
    history = await load_balance_history()
    snapshot = {}
    now = _time.time()
    for uid_str, user in state.economy["users"].items():
        wallet = user.get("balance", 0)
        deps = user.get("savings", [])
        savings = int(sum(e["amount"] * savings_growth(e["deposited_at"], now, int(uid_str)) for e in deps))
        snapshot[uid_str] = {
            "wallet": wallet, "savings": savings,
            # Property book value + lifetime revenue banked — feeds
            # !graph assets and the economy graph's Property segment.
            "assets": portfolio_value(int(uid_str)),
            "asset_revenue": int(user.get("property_revenue_total", 0) or 0),
        }
    history.setdefault(today, {})[bucket] = snapshot
    await save_balance_history(history)
    logging.info(f"[snapshot] balances for {today} bucket {bucket}: {len(snapshot)} users")


async def snapshot_bot_stats(ai_up: bool, ping_ms: float | None = None):
    """Write current message/command/AI counts, memory, and gateway ping
    into today's CURRENT 6h bucket. Pruning lives in do_daily_reset.

    `ping_ms` is None when the caller has no gateway latency to report
    (daily reset path, or pre-first-heartbeat) — the row keeps NULL and the
    next 30-minute tick refreshes it.
    """
    from src.helpers import get_memory_mb
    today = _ct_now().date().isoformat()
    bucket = _current_bucket_ct()
    history = await load_bot_stats_history()
    if ping_ms is None:
        # Keep a ping an earlier tick already recorded for this bucket.
        ping_ms = history.get(today, {}).get(bucket, {}).get("ping_ms")
    mc_up = state.mc_last_online
    mc_ping_ms = state.mc_last_ping_ms
    if mc_up is None:
        # No monitor sample yet (boot snapshot, or feature disabled) — keep
        # whatever an earlier tick recorded for this bucket.
        prev = history.get(today, {}).get(bucket, {})
        mc_up = prev.get("mc_up")
        mc_ping_ms = prev.get("mc_ping_ms")
    history.setdefault(today, {})[bucket] = {
        "messages": state.stats_messages_today,
        "commands": state.stats_commands_today,
        "ai_responses": state.stats_ai_responses_today,
        "ai_up": ai_up,
        "memory_mb": get_memory_mb(),
        "ping_ms": ping_ms,
        "mc_up": mc_up,
        "mc_ping_ms": mc_ping_ms,
    }
    await save_bot_stats_history(history)
    logging.info(f"[snapshot] bot stats for {today} bucket {bucket}: {history[today][bucket]}")


async def snapshot_command_usage():
    """Write current per-cog command counts into today's CURRENT 6h bucket.
    Pruning lives in do_daily_reset."""
    today = _ct_now().date().isoformat()
    bucket = _current_bucket_ct()
    history = await load_command_usage_history()
    history.setdefault(today, {})[bucket] = dict(state.stats_commands_today_by_cog)
    await save_command_usage_history(history)
    logging.info(f"[snapshot] per-cog command usage for {today} bucket {bucket}: {history[today][bucket]}")


async def record_crime_event(guild_id: int, uid: int, *, gained: int = 0, lost: int = 0):
    """Atomically write the current bucket's crime delta for `uid` in
    `guild_id` to crime_history AND bump the in-memory cache for the same
    bucket.

    Called by !steal / !mug on every outcome (win/lose, attacker/victim) and
    by a successful !bankheist. Persists synchronously — no data loss on bot
    restart. If the 6h CT bucket has rolled over since the last recorded
    event, the in-memory cache is cleared first so it only reflects the
    current bucket. A falsy `guild_id` (DM context — shouldn't happen for
    crime) is a no-op.
    """
    if gained == 0 and lost == 0 or not guild_id:
        return
    today = _ct_now().date().isoformat()
    bucket = _current_bucket_ct()
    if state._crime_bucket != bucket:
        state.crime_today_by_user.clear()
        state._crime_bucket = bucket
    await upsert_crime_delta(today, bucket, guild_id, uid, gained=gained, lost=lost)
    rec = state.crime_today_by_user.setdefault((int(guild_id), str(uid)), {"gained": 0, "lost": 0})
    rec["gained"] += int(gained)
    rec["lost"] += int(lost)


# Called after a gambling result is recorded with a `channel_id`, as
# `await hook(channel_id, guild_id, uid, net)` with net signed (gained −
# lost). src/gambling/session.py registers one so a gambling thread can
# rename itself after its biggest winner/loser on the result itself —
# nothing polls gambling_history. A hook that raises is logged and skipped:
# it must never eat a payout message.
GAMBLING_RESULT_HOOKS: list = []


async def record_gambling_event(
    guild_id: int, uid: int, *, gained: int = 0, lost: int = 0,
    channel_id: int | None = None,
):
    """Atomically write the current bucket's gambling delta for `uid` in
    `guild_id` to gambling_history AND bump the in-memory cache.

    Called by games/gambling commands at outcome resolution (net P/L
    semantics: refunds and pushes record nothing). Persists synchronously.
    Bucket rollover is detected and the cache is reset accordingly. A
    falsy `guild_id` (DM context) is a no-op — gambling P/L is per-server.

    `channel_id` is where the result landed; when given, every
    GAMBLING_RESULT_HOOKS entry is told about it (the gambling-thread
    tally). Games that can run inside a gambling thread pass it.
    """
    if gained == 0 and lost == 0 or not guild_id:
        return
    await _record_gambling_delta(guild_id, uid, gained=gained, lost=lost)
    if channel_id is None:
        return
    for hook in list(GAMBLING_RESULT_HOOKS):
        try:
            await hook(int(channel_id), int(guild_id), int(uid), int(gained) - int(lost))
        except Exception:
            logging.exception("[gambling] result hook %r failed", getattr(hook, "__qualname__", hook))


async def _record_gambling_delta(guild_id: int, uid: int, *, gained: int, lost: int):
    today = _ct_now().date().isoformat()
    bucket = _current_bucket_ct()
    if state._gambling_bucket != bucket:
        state.gambling_today_by_user.clear()
        state._gambling_bucket = bucket
    await upsert_gambling_delta(today, bucket, guild_id, uid, gained=gained, lost=lost)
    rec = state.gambling_today_by_user.setdefault((int(guild_id), str(uid)), {"gained": 0, "lost": 0})
    rec["gained"] += int(gained)
    rec["lost"] += int(lost)


# ── Biggest gambling loss ────────────────────────────────────────────────────
#
# One per-guild record row every HOUSE game competes for: the net a single
# bet (or one !flip batch) cost the player. Flip, slots, blackjack and the
# bot race offer to it on a losing outcome. Deliberately left out: lottery
# tickets (booked as "lost" at purchase, before the draw) and PvP wagers —
# chess, the multiplayer race, tic-tac-toe / Connect 4 — where the coins went
# to another player, not the house. The payout records skip those too.
GAMBLING_LOSS_RECORD = "gambling_loss"

GAMBLING_LOSS_GAME_LABELS = {
    "flip": "Flip",
    "slots": "Slots",
    "blackjack": "Blackjack",
    "race": "Race",
}


def format_loss_record_detail(rec: dict) -> str:
    """Render the 'which game, what bet' line for a gambling-loss record.

    Shared by the !records entry and the announce_record detail line so the
    two can't drift. `rec` is a record dict (or the meta kwargs about to be
    stored); everything past `game` is optional, so a row written before a
    field existed still renders.
    """
    parts = [GAMBLING_LOSS_GAME_LABELS.get(rec.get("game"), "Gamble")]
    bet = rec.get("bet")
    if bet is not None:
        coins = int(rec.get("coins") or 1)
        parts.append(f"Bet: {coins} × {bet:,} 🪙" if coins > 1 else f"Bet: {bet:,} 🪙")
    if rec.get("symbols"):
        parts.append(f"Symbols: {rec['symbols']}")
    if rec.get("player_hand"):
        hand = f"Hand: {rec['player_hand']} ({rec.get('player_score', '?')})"
        dealer = rec.get("dealer_score")
        parts.append(hand + (f" • Dealer: {dealer}" if dealer is not None else ""))
    return " • ".join(parts)


async def try_set_loss_record(
    guild_id: int | None, uid: int, holder_name: str, loss: int, *, game: str, **meta,
) -> bool:
    """Offer `loss` — what one losing bet cost the player, net — to the
    biggest-gambling-loss record in `guild_id`. Returns whether it took the
    record; the caller announces after its result embed, with
    `format_loss_record_detail({"game": game, **meta})` as the detail line.

    Godmode users play for free, so nothing they "lose" competes — the same
    rule the gambling P/L graph applies. Callers that honour `record_exclude`
    pass the shrunken stake here, as they do for the payout records: an
    auto-staked property cheque mustn't set this one either.
    """
    if not guild_id or loss <= 0 or uid in state.godmode_users:
        return False
    return await try_set_record(
        guild_id, GAMBLING_LOSS_RECORD, loss, uid, holder_name, game=game, **meta,
    )


async def snapshot_all(ping_ms: float | None = None):
    """Run the periodic graph-data snapshots. Called by the GraphCog loop
    every 30 minutes (first tick at boot) and by do_daily_reset.

    `ping_ms` is the gateway heartbeat latency, passed in by the GraphCog
    loop (the only caller with a bot reference). The daily-reset path omits
    it; that bucket's ping refreshes on the next loop tick.

    Crime, gambling, and level-ups are NOT snapshotted here — they're
    written atomically at event time via the `record_*_event` helpers, so the
    *_history tables are always current. Only the aggregate counters
    (balances, bot stats, per-cog command usage) need periodic flushing.
    """
    from src.ai import check_ollama_connected
    await snapshot_balances()
    ai_up = await check_ollama_connected()
    await snapshot_bot_stats(ai_up, ping_ms=ping_ms)
    await snapshot_command_usage()


async def do_daily_reset():
    """Reset all users' daily reward and scratchoff counts at 5am CT.

    Captures a final snapshot of yesterday's aggregate counters BEFORE clearing
    them — the 30-minute GraphCog loop can't be relied on to fire exactly at
    5am, so without this the tail of the gameplay-day would be lost.

    The crime/gambling/levelup dicts are NOT cleared here — they're keyed
    by calendar date on the disk side and persisted atomically per-event,
    so they roll over naturally at calendar midnight (not gameplay 5am).
    """
    today = _ct_today()
    await snapshot_all()
    state.stats_messages_today = 0
    state.stats_commands_today = 0
    state.stats_ai_responses_today = 0
    state.stats_commands_today_by_cog.clear()
    for user in state.economy["users"].values():
        user["daily_date"] = None
        user["scratch_used"] = 0
        user["scratch_date"] = today
        user["scratch_won_today"] = 0
        if (user.get("scratch_day") or {}).get("day") != today:  # a claim can beat this tick
            user["scratch_day"] = None
        user["jailbreak_used"] = False
        user["bot_chess_elo_max_today"] = 0
        user["bot_chess_elo_max_date"] = today
    state.economy["last_daily_reset"] = today
    await save_economy()

    # Prune every graph-history table once per gameplay-day: one DB-level
    # DELETE each, uniform across the snapshot-style and atomic-write tables.
    cutoff = (_ct_now().date() - datetime.timedelta(days=GRAPH_HISTORY_RETENTION_DAYS)).isoformat()
    await prune_balance_history(before_date=cutoff)
    await prune_bot_stats_history(before_date=cutoff)
    await prune_command_usage_history(before_date=cutoff)
    await prune_crime_history(before_date=cutoff)
    await prune_gambling_history(before_date=cutoff)
    await prune_levelup_history(before_date=cutoff)
    await prune_notable_events(before_date=cutoff)
    await prune_daily_counters(before_date=cutoff)

    logging.info(f"[DAILY] Reset daily reward and scratchoff counts for {today}")
