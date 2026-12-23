import json

from src import state
from src.db import with_cursor, with_transaction


def _economy_user_row(uid_str: str, u: dict) -> tuple:
    return (
        int(uid_str),
        u.get("balance", 0),
        u.get("last_daily", 0.0),
        u.get("daily_date"),
        u.get("scratch_used", 0),
        u.get("scratch_date"),
        bool(u.get("jailbreak_used", False)),
        u.get("jail_until", 0.0),
        json.dumps(u.get("savings", [])),
        u.get("jail_reason"),
        bool(u.get("crime_eligible", False)),
        int(u.get("bail_amount", 0) or 0),
        int(u.get("bot_chess_elo_max_today", 0) or 0),
        u.get("bot_chess_elo_max_date"),
        int(u.get("scratch_won_today", 0) or 0),
        float(u.get("property_paid_at", 0.0) or 0.0),
        int(u.get("property_revenue_total", 0) or 0),
        bool(u.get("daily_gamble_property", False)),
        int(u.get("ins_paid_since_claim", 0) or 0),
        int(u.get("ins_lapsed_since_claim", 0) or 0),
        u.get("heist_success_day"),
        u.get("property_theft_day"),
        int(u["bail_price"]) if u.get("bail_price") is not None else None,
        bool(u.get("auto_repair", False)),
        int(u.get("robbed_since_claim", 0) or 0),
        int(u.get("investigations_since_claim", 0) or 0),
        int(u.get("arrests_since_claim", 0) or 0),
        int(u.get("auto_repaired_since_claim", 0) or 0),
        json.dumps(u["targeted_buy_days"]) if u.get("targeted_buy_days") else None,
        json.dumps(u["insurance_claims"]) if any((u.get("insurance_claims") or {}).values()) else None,
        u.get("flip_side"),
        json.dumps(u["scratch_day"]) if u.get("scratch_day") else None,
        bool(u.get("daily_instant", True)),
        bool(u.get("daily_ticket_everywhere", True)),
        bool(u.get("returning_gift", False)),
        float(u.get("returning_gift_paid_at", 0.0) or 0.0),
        bool(u.get("new_player_gift", False)),
        json.dumps(u["visitor"]) if u.get("visitor") else None,
        bool(u.get("daily_ticket_auto", False)),
    )


_ECONOMY_UPSERT_SQL = """INSERT INTO economy_users
    (user_id, balance, last_daily, daily_date, scratch_used,
     scratch_date, jailbreak_used, jail_until, savings, jail_reason,
     crime_eligible, bail_amount, bot_chess_elo_max_today, bot_chess_elo_max_date,
     scratch_won_today,
     property_paid_at, property_revenue_total, daily_gamble_property,
     ins_paid_since_claim, ins_lapsed_since_claim, heist_success_day,
     property_theft_day, bail_price, auto_repair, robbed_since_claim,
     investigations_since_claim, arrests_since_claim, auto_repaired_since_claim,
     targeted_buy_days, insurance_claims, flip_side, scratch_day, daily_instant,
     daily_ticket_everywhere, returning_gift, returning_gift_paid_at,
     new_player_gift, visitor, daily_ticket_auto)
   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
   ON DUPLICATE KEY UPDATE
     balance=VALUES(balance),
     last_daily=VALUES(last_daily),
     daily_date=VALUES(daily_date),
     scratch_used=VALUES(scratch_used),
     scratch_date=VALUES(scratch_date),
     jailbreak_used=VALUES(jailbreak_used),
     jail_until=VALUES(jail_until),
     savings=VALUES(savings),
     jail_reason=VALUES(jail_reason),
     crime_eligible=VALUES(crime_eligible),
     bail_amount=VALUES(bail_amount),
     bot_chess_elo_max_today=VALUES(bot_chess_elo_max_today),
     bot_chess_elo_max_date=VALUES(bot_chess_elo_max_date),
     scratch_won_today=VALUES(scratch_won_today),
     property_paid_at=VALUES(property_paid_at),
     property_revenue_total=VALUES(property_revenue_total),
     daily_gamble_property=VALUES(daily_gamble_property),
     ins_paid_since_claim=VALUES(ins_paid_since_claim),
     ins_lapsed_since_claim=VALUES(ins_lapsed_since_claim),
     heist_success_day=VALUES(heist_success_day),
     property_theft_day=VALUES(property_theft_day),
     bail_price=VALUES(bail_price),
     auto_repair=VALUES(auto_repair),
     robbed_since_claim=VALUES(robbed_since_claim),
     investigations_since_claim=VALUES(investigations_since_claim),
     arrests_since_claim=VALUES(arrests_since_claim),
     auto_repaired_since_claim=VALUES(auto_repaired_since_claim),
     targeted_buy_days=VALUES(targeted_buy_days),
     insurance_claims=VALUES(insurance_claims),
     flip_side=VALUES(flip_side),
     scratch_day=VALUES(scratch_day),
     daily_instant=VALUES(daily_instant),
     daily_ticket_everywhere=VALUES(daily_ticket_everywhere),
     returning_gift=VALUES(returning_gift),
     returning_gift_paid_at=VALUES(returning_gift_paid_at),
     new_player_gift=VALUES(new_player_gift),
     visitor=VALUES(visitor),
     daily_ticket_auto=VALUES(daily_ticket_auto)"""


async def save_economy(uid: int = None):
    """Write economy state to DB.

    If `uid` is provided, only that user's row is written (plus economy_meta's
    last_daily_reset; guild_house is left to save_guild_house) — safe even if
    state.economy was never fully loaded. If `uid` is None, writes ALL rows in
    state (legacy bulk save, used by do_daily_reset).
    """
    async with with_cursor() as cur:
        if uid is not None:
            u = state.economy["users"].get(str(uid))
            if u is not None:
                await cur.execute(_ECONOMY_UPSERT_SQL, _economy_user_row(str(uid), u))
        else:
            for uid_str, u in state.economy["users"].items():
                await cur.execute(_ECONOMY_UPSERT_SQL, _economy_user_row(uid_str, u))

        # last_daily_reset (cheap, always write)
        await cur.execute(
            "INSERT INTO economy_meta (key_name, value_text) VALUES ('last_daily_reset', %s)"
            " ON DUPLICATE KEY UPDATE value_text=VALUES(value_text)",
            (state.economy.get("last_daily_reset"),),
        )
        # guild_house: in bulk mode, write all; in targeted mode, leave alone
        if uid is None:
            for gid_str, bal in state.economy.get("guild_house", {}).items():
                await cur.execute(
                    "INSERT INTO guild_house_balance (guild_id, balance) VALUES (%s,%s)"
                    " ON DUPLICATE KEY UPDATE balance=VALUES(balance)",
                    (int(gid_str), bal),
                )


async def save_guild_house(guild_id: int):
    """Write a single guild's house balance."""
    bal = state.economy.get("guild_house", {}).get(str(guild_id), 0)
    async with with_cursor() as cur:
        await cur.execute(
            "INSERT INTO guild_house_balance (guild_id, balance) VALUES (%s,%s)"
            " ON DUPLICATE KEY UPDATE balance=VALUES(balance)",
            (int(guild_id), bal),
        )


async def save_insurance_sweep_day():
    """Persist the last_insurance_sweep gameplay-day marker (economy_meta) —
    the once-per-day gate for the 5am insurance-subscription sweep."""
    async with with_cursor() as cur:
        await cur.execute(
            "INSERT INTO economy_meta (key_name, value_text) VALUES ('last_insurance_sweep', %s)"
            " ON DUPLICATE KEY UPDATE value_text=VALUES(value_text)",
            (state.economy.get("last_insurance_sweep"),),
        )


# shop_effects.effect_type of each insurance type's policy rows; its
# subscription rows add "_sub". Personal keeps the pre-split name.
INSURANCE_EFFECT_TYPES = {
    "personal": "insurance",
    "social": "social_insurance",
    "property": "property_insurance",
}


async def save_insurance(kind: str = "personal"):
    """Persist one insurance type's policies into shop_effects. Insurance is
    bot-wide since migration 0055 — one policy per user per type, stored
    under the sentinel guild_id=0. protected_from is stored as history_json
    and the expiry as expires_at."""
    from src.config import INSURANCE_TYPES
    from src.economy import insurance_policies
    effect = INSURANCE_EFFECT_TYPES[kind]
    default = INSURANCE_TYPES[kind]["default"]
    async with with_transaction() as cur:
        await cur.execute("DELETE FROM shop_effects WHERE effect_type=%s", (effect,))
        for uid, entry in insurance_policies(kind)[0].items():
            await cur.execute(
                "INSERT INTO shop_effects (guild_id, user_id, effect_type, expires_at, history_json, insurance_tier)"
                " VALUES (0,%s,%s,%s,%s,%s)",
                (int(uid), effect, entry["expires_at"],
                 json.dumps(entry.get("protected_from", [])),
                 entry.get("tier") or default),
            )


async def save_insurance_subs(kind: str = "personal"):
    """Persist one insurance type's subscriptions (shop_effects, effect_type
    '<type>_sub', bot-wide under the sentinel guild_id=0). A subscription row
    has no expiry — it lives until the user unsubscribes — and carries the
    tier the 5am sweep renews at (insurance_tier)."""
    from src.config import INSURANCE_TYPES
    from src.economy import insurance_policies
    effect = INSURANCE_EFFECT_TYPES[kind] + "_sub"
    default = INSURANCE_TYPES[kind]["default"]
    async with with_transaction() as cur:
        await cur.execute("DELETE FROM shop_effects WHERE effect_type=%s", (effect,))
        for uid, tier in insurance_policies(kind)[1].items():
            await cur.execute(
                "INSERT INTO shop_effects (guild_id, user_id, effect_type, insurance_tier)"
                " VALUES (0,%s,%s,%s)",
                (int(uid), effect, tier or default),
            )


async def save_jackpot(value: int):
    state.slot_jackpot = value
    async with with_cursor() as cur:
        await cur.execute(
            "INSERT INTO slots_jackpot (id, jackpot) VALUES (1,%s)"
            " ON DUPLICATE KEY UPDATE jackpot=VALUES(jackpot)",
            (value,),
        )
