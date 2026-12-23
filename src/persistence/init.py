"""init_db_state: apply pending migrations and load all persistent state from DB.

The `_init_db_state_done` guard lives on the `src.persistence` package (not
this submodule) so test fixtures can flip it via `_persistence._init_db_state_done = False`.
"""
import json
import logging
import time as _time

from src.config import COMMAND_PERMS_FILE, INITIAL_BOT_ADMIN_IDS, SLOT_JACKPOT_SEED
from src.db import with_cursor
from src.persistence._helpers import _load_json
from src.persistence.history import (
    load_today_crime_row, load_today_gambling_row, load_today_levelups_row,
)
from src.persistence.gambling_threads import parse_tally
from src.persistence.idlerpg import parse_items, parse_list, parse_members


async def init_db_state():
    """Apply pending migrations, then load all persistent state from DB into src.state.

    on_ready fires on every gateway reconnect, so the second+ call is guarded
    out — otherwise a reconnect would clobber any in-memory mutations made
    since the last save (e.g. an in-progress chess game, an active ragebait).

    The guard is only set after a successful load: if migrations or the DB
    connection raise, the next reconnect retries the full load instead of
    skipping it and unblocking on_message against partially-loaded state.
    """
    import src.persistence as _pkg
    import src.state as state
    from src.migrations import run_migrations

    if _pkg._init_db_state_done:
        logging.info("[init_db_state] skipping; already initialized")
        _pkg.init_done.set()
        return

    # A failed load leaves the guard False (see docstring) and init_done
    # unset: _ensure_user and grant_xp blocking forever beats writing
    # zero-baselined rows over real DB data from partially-loaded state.
    await _init_db_state_inner(state, run_migrations)
    _pkg._init_db_state_done = True
    _pkg.init_done.set()


async def _init_db_state_inner(state, run_migrations):
    # Apply pending schema migrations BEFORE any SELECT — if the schema is
    # behind, we want to fail fast rather than blow up on a missing column.
    await run_migrations()

    async with with_cursor() as cur:

        # ── economy_users ─────────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT user_id, balance, last_daily, daily_date, scratch_used,"
                " scratch_date, jailbreak_used, jail_until, savings, jail_reason,"
                " crime_eligible, bail_amount, bot_chess_elo_max_today,"
                " bot_chess_elo_max_date,"
                " scratch_won_today, property_paid_at, property_revenue_total,"
                " daily_gamble_property, ins_paid_since_claim, ins_lapsed_since_claim,"
                " heist_success_day, property_theft_day, bail_price,"
                " auto_repair, robbed_since_claim, investigations_since_claim,"
                " arrests_since_claim, auto_repaired_since_claim, targeted_buy_days,"
                " insurance_claims, flip_side, scratch_day, daily_instant,"
                " daily_ticket_everywhere, returning_gift, returning_gift_paid_at,"
                " new_player_gift, visitor, daily_ticket_auto"
                " FROM economy_users"
            )
            for row in await cur.fetchall():
                (uid, bal, last_daily, daily_date, scratch_used, scratch_date,
                 jb_used, jail_until, savings_json, jail_reason,
                 crime_eligible, bail_amount,
                 bot_chess_elo_max_today, bot_chess_elo_max_date,
                 scratch_won_today,
                 property_paid_at, property_revenue_total,
                 daily_gamble_property,
                 ins_paid_since_claim, ins_lapsed_since_claim,
                 heist_success_day, property_theft_day, bail_price,
                 auto_repair, robbed_since_claim, investigations_since_claim,
                 arrests_since_claim, auto_repaired_since_claim,
                 targeted_buy_days, insurance_claims, flip_side,
                 scratch_day, daily_instant, daily_ticket_everywhere, returning_gift,
                 returning_gift_paid_at, new_player_gift, visitor, daily_ticket_auto) = row
                state.economy["users"][str(uid)] = {
                    "balance": bal,
                    "last_daily": last_daily,
                    "daily_date": daily_date,
                    "scratch_used": scratch_used,
                    "scratch_date": scratch_date,
                    "jailbreak_used": bool(jb_used),
                    "jail_until": jail_until,
                    "savings": json.loads(savings_json) if savings_json else [],
                    "jail_reason": jail_reason,
                    "crime_eligible": bool(crime_eligible),
                    "bail_amount": int(bail_amount or 0),
                    "bot_chess_elo_max_today": int(bot_chess_elo_max_today or 0),
                    "bot_chess_elo_max_date": bot_chess_elo_max_date,
                    "scratch_won_today": int(scratch_won_today or 0),
                    "property_paid_at": float(property_paid_at or 0.0),
                    "property_revenue_total": int(property_revenue_total or 0),
                    "daily_gamble_property": bool(daily_gamble_property),
                    "ins_paid_since_claim": int(ins_paid_since_claim or 0),
                    "ins_lapsed_since_claim": int(ins_lapsed_since_claim or 0),
                    "heist_success_day": heist_success_day,
                    "property_theft_day": property_theft_day,
                    "bail_price": int(bail_price) if bail_price is not None else None,
                    "auto_repair": bool(auto_repair),
                    "robbed_since_claim": int(robbed_since_claim or 0),
                    "investigations_since_claim": int(investigations_since_claim or 0),
                    "arrests_since_claim": int(arrests_since_claim or 0),
                    "auto_repaired_since_claim": int(auto_repaired_since_claim or 0),
                    "targeted_buy_days": json.loads(targeted_buy_days) if targeted_buy_days else {},
                    "insurance_claims": json.loads(insurance_claims) if insurance_claims else {},
                    "flip_side": flip_side,
                    "scratch_day": json.loads(scratch_day) if scratch_day else None,
                    "daily_instant": bool(daily_instant),
                    "daily_ticket_everywhere": bool(daily_ticket_everywhere),
                    "returning_gift": bool(returning_gift),
                    "returning_gift_paid_at": float(returning_gift_paid_at or 0.0),
                    "new_player_gift": bool(new_player_gift),
                    "visitor": json.loads(visitor) if visitor else None,
                    "daily_ticket_auto": bool(daily_ticket_auto),
                }
        except Exception as e:
            logging.error(f"[init_db_state] economy_users failed: {e}", exc_info=True)
            raise

        # ── economy_meta ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT value_text FROM economy_meta WHERE key_name='last_daily_reset'")
            row = await cur.fetchone()
            state.economy["last_daily_reset"] = row[0] if row and row[0] is not None else None
            await cur.execute("SELECT value_text FROM economy_meta WHERE key_name='last_insurance_sweep'")
            row = await cur.fetchone()
            state.economy["last_insurance_sweep"] = row[0] if row and row[0] is not None else None
            await cur.execute("SELECT value_text FROM economy_meta WHERE key_name='last_property_release'")
            row = await cur.fetchone()
            state.economy["last_property_release"] = row[0] if row and row[0] is not None else None
            await cur.execute("SELECT value_text FROM economy_meta WHERE key_name='property_cap'")
            row = await cur.fetchone()
            state.economy["property_cap"] = int(row[0]) if row and row[0] is not None else None
        except Exception as e:
            logging.error(f"[init_db_state] economy_meta failed: {e}", exc_info=True)
            raise

        # ── guild_house_balance ───────────────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, balance FROM guild_house_balance")
            for guild_id, bal in await cur.fetchall():
                state.economy["guild_house"][str(guild_id)] = bal
        except Exception as e:
            logging.error(f"[init_db_state] guild_house_balance failed: {e}", exc_info=True)
            raise

        # ── guild_settings ────────────────────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, settings_json FROM guild_settings")
            for guild_id, settings_json in await cur.fetchall():
                settings = json.loads(settings_json)
                state.guild_settings[str(guild_id)] = settings
                for k, v in settings.get("locked_channels", {}).items():
                    state.locked_channels[int(k)] = int(v)
                for k, v in settings.get("locked_roles", {}).items():
                    state.locked_roles[int(k)] = int(v)
        except Exception as e:
            logging.error(f"[init_db_state] guild_settings failed: {e}", exc_info=True)
            raise

        # ── slots_jackpot ─────────────────────────────────────────────────
        try:
            await cur.execute("SELECT jackpot FROM slots_jackpot WHERE id=1")
            row = await cur.fetchone()
            state.slot_jackpot = max(SLOT_JACKPOT_SEED, row[0] if row else SLOT_JACKPOT_SEED)
        except Exception as e:
            logging.error(f"[init_db_state] slots_jackpot failed: {e}", exc_info=True)
            raise

        # ── bot_roles ─────────────────────────────────────────────────────
        try:
            await cur.execute("SELECT role_id, guild_id, rank_pos FROM bot_roles")
            rows = await cur.fetchall()
            state.bot_roles = {r[0] for r in rows}
            state.bot_role_ranks = {(r[1], r[0]): r[2] for r in rows}
        except Exception as e:
            logging.error(f"[init_db_state] bot_roles failed: {e}", exc_info=True)
            raise

        # ── godmode_users ─────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id FROM godmode_users")
            state.godmode_users = {r[0] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] godmode_users failed: {e}", exc_info=True)
            raise

        # ── bot_settings ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT key_name, value_text FROM bot_settings")
            for k, v in await cur.fetchall():
                state.bot_settings[k] = v
        except Exception as e:
            logging.error(f"[init_db_state] bot_settings failed: {e}", exc_info=True)
            raise

        # ── shop_effects: insurance ───────────────────────────────────────
        # One policy row and one subscription row per user per type
        # (INSURANCE_EFFECT_TYPES; migration 0086 split the types). Policies
        # carry protected_from in history_json, expiry in expires_at and tier
        # in insurance_tier (NULL = the type's default). Subscription rows
        # have no expiry — the 5am sweep (src.economy.sweep_insurance_subs)
        # charges them at their tier. Bot-wide since 0055: rows sit at
        # guild_id=0, keyed by user alone.
        from src.config import INSURANCE_TYPES
        from src.economy import INSURANCE_PROTECTS, insurance_policies
        from src.persistence.economy import INSURANCE_EFFECT_TYPES
        now = _time.time()
        for kind, effect in INSURANCE_EFFECT_TYPES.items():
            policies, subs = insurance_policies(kind)
            default = INSURANCE_TYPES[kind]["default"]
            try:
                await cur.execute(
                    "SELECT user_id, expires_at, history_json, insurance_tier"
                    " FROM shop_effects WHERE effect_type=%s", (effect,),
                )
                for uid, expires_at, protected_json, tier in await cur.fetchall():
                    if expires_at and expires_at > now:
                        # history_json is the social list as of purchase.
                        # Union it with the current constant so a policy
                        # bought before a category existed (curse) covers it.
                        stored = json.loads(protected_json) if protected_json else []
                        protected = list(dict.fromkeys([*stored, *INSURANCE_PROTECTS])) if kind == "social" else []
                        policies[int(uid)] = {
                            "expires_at": expires_at, "protected_from": protected, "tier": tier or default,
                        }
                await cur.execute(
                    "SELECT user_id, insurance_tier FROM shop_effects WHERE effect_type=%s",
                    (effect + "_sub",),
                )
                for uid, tier in await cur.fetchall():
                    subs[int(uid)] = tier or default
            except Exception as e:
                logging.error(f"[init_db_state] shop_effects.{effect} failed: {e}", exc_info=True)
                raise

        # ── shop_effects: ragebait ────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, remaining, started_by, history_json, channel_id"
                " FROM shop_effects WHERE effect_type='ragebait'"
            )
            for guild_id, uid, remaining, started_by, history_json, channel_id in await cur.fetchall():
                blob = json.loads(history_json) if history_json else []
                if isinstance(blob, list):
                    blob = {"history": blob}
                state.active_ragebaits[(int(guild_id), int(uid))] = {
                    "remaining": remaining,
                    "started_by": started_by,
                    "history": blob.get("history", []),
                    "topic": blob.get("topic", ""),
                    "channel_id": channel_id,
                }
        except Exception as e:
            logging.error(f"[init_db_state] shop_effects.ragebait failed: {e}", exc_info=True)
            raise

        # ── shop_effects: mock ────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, remaining, started_by, channel_id"
                " FROM shop_effects WHERE effect_type='mock'"
            )
            for guild_id, uid, remaining, started_by, channel_id in await cur.fetchall():
                state.active_mocks[(int(guild_id), int(uid))] = {
                    "remaining": remaining,
                    "started_by": started_by,
                    "channel_id": channel_id,
                }
        except Exception as e:
            logging.error(f"[init_db_state] shop_effects.mock failed: {e}", exc_info=True)
            raise

        # ── shop_effects: curse ───────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, remaining, cursed_by, channel_id"
                " FROM shop_effects WHERE effect_type='curse'"
            )
            for guild_id, uid, remaining, cursed_by, channel_id in await cur.fetchall():
                state.active_curses[(int(guild_id), int(uid))] = {
                    "remaining": remaining,
                    "cursed_by": cursed_by,
                    "channel_id": channel_id,
                }
        except Exception as e:
            logging.error(f"[init_db_state] shop_effects.curse failed: {e}", exc_info=True)
            raise

        # ── shop_effects: tax ─────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, master_id, tax_type, tax_emoji, channel_id, activated_at, expires_at"
                " FROM shop_effects WHERE effect_type='tax'"
            )
            for guild_id, uid, master_id, tax_type, tax_emoji, channel_id, activated_at, expires_at in await cur.fetchall():
                state.active_taxes[(int(guild_id), int(uid))] = {
                    "master": master_id,
                    "type": tax_type,
                    "emoji": tax_emoji,
                    "channel_id": channel_id,
                    "activated_at": activated_at,
                    "expires_at": expires_at,
                }
        except Exception as e:
            logging.error(f"[init_db_state] shop_effects.tax failed: {e}", exc_info=True)
            raise

        # ── bounties (+ their in-flight claims) ───────────────────────────
        # Load every open bounty with its non-terminal claims attached so
        # reactions and the expiry loop keep working after a reboot. Keyed by
        # the bounty embed's message_id.
        try:
            from src.persistence.bounties import (
                _BOUNTY_COLS, _CLAIM_COLS, _row_to_bounty, _row_to_claim,
            )
            await cur.execute(
                f"SELECT {_BOUNTY_COLS} FROM bounties WHERE status='open'"  # nosec B608 - _BOUNTY_COLS is a literal
            )
            by_id = {}
            for row in await cur.fetchall():
                bounty = _row_to_bounty(row)
                state.active_bounties[bounty["message_id"]] = bounty
                by_id[bounty["id"]] = bounty
            if by_id:
                await cur.execute(
                    f"SELECT {_CLAIM_COLS} FROM bounty_claims"  # nosec B608 - _CLAIM_COLS is a literal
                    " WHERE status IN ('pending','contesting','polling')"
                )
                for crow in await cur.fetchall():
                    claim = _row_to_claim(crow)
                    parent = by_id.get(claim["bounty_id"])
                    if parent is not None:
                        parent["claims"].append(claim)
        except Exception as e:
            logging.error(f"[init_db_state] bounties failed: {e}", exc_info=True)
            raise

        # ── user_artifacts ────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, artifact_id, quantity, acquired_at FROM user_artifacts")
            state.user_artifacts = {}
            state.user_artifact_acquired_at = {}
            for r in await cur.fetchall():
                state.user_artifacts.setdefault(int(r[0]), {})[r[1]] = int(r[2])
                if r[3] is not None:
                    state.user_artifact_acquired_at.setdefault(int(r[0]), {})[r[1]] = float(r[3])
        except Exception as e:
            logging.error(f"[init_db_state] user_artifacts failed: {e}", exc_info=True)
            raise

        # ── property_owners ───────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT property_id, owner_id, acquired_at, list_price, listed_at,"
                " upgraded, secured, gamble_pct, custom_name,"
                " damaged_at, repair_cost, repair_cover_pct, repair_cover_cap"
                " FROM property_owners"
            )
            state.property_owners = {}
            for (pid, owner_id, acquired_at, list_price, listed_at,
                 upgraded, secured, gamble_pct, custom_name,
                 damaged_at, repair_cost, repair_cover_pct, repair_cover_cap) in await cur.fetchall():
                state.property_owners[pid] = {
                    "owner_id": int(owner_id),
                    "acquired_at": float(acquired_at),
                    "list_price": int(list_price) if list_price is not None else None,
                    "listed_at": float(listed_at) if listed_at is not None else None,
                    "upgraded": bool(upgraded),
                    "secured": bool(secured),
                    "gamble_pct": int(gamble_pct) if gamble_pct is not None else None,
                    "custom_name": custom_name if custom_name else None,
                    "damaged_at": float(damaged_at) if damaged_at is not None else None,
                    "repair_cost": int(repair_cost or 0),
                    "repair_cover_pct": int(repair_cover_pct or 0),
                    "repair_cover_cap": int(repair_cover_cap or 0),
                }
        except Exception as e:
            logging.error(f"[init_db_state] property_owners failed: {e}", exc_info=True)
            raise

        # ── property_releases ─────────────────────────────────────────────
        try:
            await cur.execute("SELECT property_id FROM property_releases")
            state.released_properties = {pid for (pid,) in await cur.fetchall()}
            # Numbered copies live only in these two tables (src/properties.py).
            from src.properties import register_copy
            for pid in state.released_properties | set(state.property_owners):
                register_copy(pid)
        except Exception as e:
            logging.error(f"[init_db_state] property_releases failed: {e}", exc_info=True)
            raise

        # ── rigged_slots ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, symbol FROM rigged_slots")
            # int keys — runtime lookups use ctx.author.id (int); str keys made
            # pre-reboot rigs silently never fire and impossible to cancel.
            state.rigged_slots = {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] rigged_slots failed: {e}", exc_info=True)
            raise

        # ── rigged_flips ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, remaining_wins FROM rigged_flips")
            state.rigged_flips = {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] rigged_flips failed: {e}", exc_info=True)
            raise

        # ── rigged_scratch ────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, symbols_count FROM rigged_scratch")
            state.rigged_scratch = {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] rigged_scratch failed: {e}", exc_info=True)
            raise

        # ── rigged_steal ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, remaining_successes FROM rigged_steal")
            state.rigged_steal = {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] rigged_steal failed: {e}", exc_info=True)
            raise

        # ── gambler_streak ────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, last_full_date, streak_count FROM gambler_streak")
            state.gambler_streak = {
                str(r[0]): {"date": r[1], "count": int(r[2])} for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] gambler_streak failed: {e}", exc_info=True)
            raise

        # ── command_streak ────────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, last_date, streak_count FROM command_streak")
            state.command_streak = {
                str(r[0]): {"date": r[1], "count": int(r[2])} for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] command_streak failed: {e}", exc_info=True)
            raise

        # ── daily_counters: lottery tickets presence line ─────────────────
        try:
            # Local import — src.economy imports src.persistence at module scope.
            from src.economy import _ct_today
            today = _ct_today()
            await cur.execute(
                "SELECT value FROM daily_counters WHERE day=%s AND counter=%s",
                (today, "lottery_tickets"),
            )
            row = await cur.fetchone()
            state.lottery_tickets_today["date"] = today
            state.lottery_tickets_today["count"] = int(row[0]) if row else 0
        except Exception as e:
            logging.error(f"[init_db_state] daily_counters failed: {e}", exc_info=True)
            raise

        # ── lottery_ticket_grants ─────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, daily_day, chess_period, chess_tickets"
                " FROM lottery_ticket_grants"
            )
            state.lottery_ticket_grants = {
                (int(r[0]), int(r[1])): {
                    "daily_day": r[2],
                    "chess_period": r[3],
                    "chess_tickets": int(r[4] or 0),
                }
                for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] lottery_ticket_grants failed: {e}", exc_info=True)
            raise

        # ── recap_usage ───────────────────────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, user_id, last_date FROM recap_usage")
            state.recap_usage = {
                (int(r[0]), int(r[1])): r[2] for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] recap_usage failed: {e}", exc_info=True)
            raise

        # ── voice_pings ───────────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, channel_id, user_id, last_pinged_at FROM voice_pings"
            )
            state.voice_pings = {
                (int(r[1]), int(r[2])): {
                    "guild_id": int(r[0]),
                    "last_pinged_at": int(r[3]) if r[3] is not None else None,
                }
                for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] voice_pings failed: {e}", exc_info=True)
            raise

        # ── voice_ping_ignores ────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, ignored_user_id FROM voice_ping_ignores"
            )
            ignores: dict = {}
            for r in await cur.fetchall():
                ignores.setdefault((int(r[0]), int(r[1])), set()).add(int(r[2]))
            state.voice_ping_ignores = ignores
        except Exception as e:
            logging.error(f"[init_db_state] voice_ping_ignores failed: {e}", exc_info=True)
            raise

        # ── chess_games ───────────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT channel_id, fen, pgn, white_id, black_id, current_id, "
                "amount, last_move, board_msg_id, elo, embed_msg_id, "
                "turn_started_at, white_seconds, black_seconds "
                "FROM chess_games"
            )
            rows = await cur.fetchall()
            state.active_chess_games = {}
            for r in rows:
                game = {
                    "fen": r[1],
                    "pgn": r[2],
                    "white_id": r[3],
                    "black_id": r[4],
                    "current_id": r[5],
                    "amount": r[6],
                    "last_move": r[7],
                    "board_msg_id": r[8],
                }
                if r[9] is not None:
                    game["elo"] = r[9]
                if r[10] is not None:
                    game["embed_msg_id"] = r[10]
                if r[11] is not None:
                    game["turn_started_at"] = r[11]
                game["white_seconds"] = int(r[12] or 0)
                game["black_seconds"] = int(r[13] or 0)
                state.active_chess_games[r[0]] = game
        except Exception as e:
            logging.error(f"[init_db_state] chess_games failed: {e}", exc_info=True)
            raise

        # ── chess_user_stats ──────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT user_id, max_elo_defeated, total_elo_defeated, bonus_bins, elo_spent "
                "FROM chess_user_stats"
            )
            state.chess_user_stats = {}
            for uid, max_elo, total_elo, bins_json, elo_spent in await cur.fetchall():
                state.chess_user_stats[str(uid)] = {
                    "max_elo_defeated": int(max_elo or 0),
                    "total_elo_defeated": int(total_elo or 0),
                    "bonus_bins": set(json.loads(bins_json) if bins_json else []),
                    "elo_spent": int(elo_spent or 0),
                }
        except Exception as e:
            logging.error(f"[init_db_state] chess_user_stats failed: {e}", exc_info=True)
            raise

        # ── chess_unlocks (chess-shop piece sets / board themes) ─────────
        try:
            await cur.execute("SELECT user_id, item_id FROM chess_unlocks")
            state.chess_unlocks = {}
            for uid, item_id in await cur.fetchall():
                state.chess_unlocks.setdefault(int(uid), set()).add(item_id)
        except Exception as e:
            logging.error(f"[init_db_state] chess_unlocks failed: {e}", exc_info=True)
            raise

        # ── chess_equipped (equipped chess cosmetics) ────────────────────
        try:
            await cur.execute("SELECT user_id, piece_set, board_theme FROM chess_equipped")
            state.chess_equipped = {}
            for uid, piece_set, board_theme in await cur.fetchall():
                state.chess_equipped[int(uid)] = {
                    "pieces": piece_set or "cburnett",
                    "board": board_theme or "default",
                }
        except Exception as e:
            logging.error(f"[init_db_state] chess_equipped failed: {e}", exc_info=True)
            raise

        # ── ai_threads (ask, story, roleplay, rpg) ───────────────────────
        try:
            await cur.execute(
                "SELECT thread_id, kind, owner_id, guild_id, invited_ids_json, "
                "system_prompt, character_prompt, history_json FROM ai_threads"
            )
            for (
                tid, kind, owner_id, guild_id,
                invited_json, system_prompt, character_prompt, history_json,
            ) in await cur.fetchall():
                state.ai_threads[tid] = {
                    "kind": kind,
                    "owner_id": owner_id,
                    "guild_id": guild_id,
                    "invited_ids": set(json.loads(invited_json) if invited_json else []),
                    "system_prompt": system_prompt,
                    "character_prompt": character_prompt,
                    "history": json.loads(history_json) if history_json else [],
                }
        except Exception as e:
            logging.error(f"[init_db_state] ai_threads failed: {e}", exc_info=True)
            raise

        # ── gambling_threads (!session) ──────────────────────────────────
        try:
            await cur.execute(
                "SELECT thread_id, owner_id, guild_id, parent_id, created_at, tally_json "
                "FROM gambling_threads"
            )
            for tid, owner_id, guild_id, parent_id, created_at, tally_json in await cur.fetchall():
                state.gambling_threads[int(tid)] = {
                    "owner_id": int(owner_id),
                    "guild_id": int(guild_id),
                    "parent_id": int(parent_id),
                    "created_at": int(created_at),
                    "tally": parse_tally(tally_json),
                }
        except Exception as e:
            logging.error(f"[init_db_state] gambling_threads failed: {e}", exc_info=True)
            raise

        # ── counters (!count) ────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, name, description, user_required, kind, created_by, created_at "
                "FROM counters"
            )
            for gid, name, description, user_required, kind, created_by, created_at in await cur.fetchall():
                state.counters.setdefault(int(gid), {})[name] = {
                    "description": description,
                    "user_required": bool(user_required),
                    "kind": kind,
                    "created_by": int(created_by),
                    "created_at": int(created_at),
                    "values": {},
                }
            await cur.execute("SELECT guild_id, name, user_id, value FROM counter_values")
            for gid, name, uid, value in await cur.fetchall():
                counter = state.counters.get(int(gid), {}).get(name)
                if counter is not None:
                    counter["values"][int(uid)] = int(value)
            await cur.execute("SELECT guild_id, user_id FROM counter_perms")
            for gid, uid in await cur.fetchall():
                state.counter_perms.setdefault(int(gid), set()).add(int(uid))
        except Exception as e:
            logging.error(f"[init_db_state] counters failed: {e}", exc_info=True)
            raise

        # ── mc_players (!mc shop) ────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, gamertag, blocks, linked_at FROM mc_players")
            for uid, gamertag, blocks, linked_at in await cur.fetchall():
                state.mc_players[int(uid)] = {
                    "gamertag": gamertag,
                    "blocks": int(blocks or 0),
                    "linked_at": int(linked_at) if linked_at is not None else None,
                }
        except Exception as e:
            logging.error(f"[init_db_state] mc_players failed: {e}", exc_info=True)
            raise

        # ── idle rpg (!idle) ─────────────────────────────────────────────
        try:
            await cur.execute(
                "SELECT guild_id, user_id, class_name, level, next_level_at, remaining, law, moral, "
                "prestige, penalty_total, last_seen, last_penalty_at, thread_id, created_at, "
                "align_changed_at, duel_day, items_json, x, y, gold, rush_day, extra_duel_day, "
                "auto_trade, traded_at, travel_to, mob_kills, mob_deaths, gamble_town, gamble_visit_at, "
                "gamble_budget, gambles, gamble_won, gamble_lost, claimed, hp, loot_json, titles_json, "
                "title, boost_pct, boost_until, hunt_mob, hunt_count, hunt_killed, hunt_x, hunt_y, "
                "hunt_at, hunts_done, potions FROM idle_characters"
            )
            for (gid, uid, class_name, level, next_level_at, remaining, law, moral, prestige,
                 penalty_total, last_seen, last_penalty_at, thread_id, created_at,
                 align_changed_at, duel_day, items_json, x, y, gold, rush_day,
                 extra_duel_day, auto_trade, traded_at, travel_to, mob_kills,
                 mob_deaths, gamble_town, gamble_visit_at, gamble_budget, gambles, gamble_won,
                 gamble_lost, claimed, hp, loot_json, titles_json, title, boost_pct, boost_until,
                 hunt_mob, hunt_count, hunt_killed, hunt_x, hunt_y, hunt_at,
                 hunts_done, potions) in await cur.fetchall():
                state.idle_characters.setdefault(int(gid), {})[int(uid)] = {
                    "claimed": bool(claimed),
                    "hp": int(hp),
                    "class": class_name,
                    "level": int(level),
                    "next_level_at": None if next_level_at is None else int(next_level_at),
                    "remaining": None if remaining is None else int(remaining),
                    "law": law,
                    "moral": moral,
                    "prestige": int(prestige),
                    "penalty_total": int(penalty_total),
                    "last_seen": int(last_seen),
                    "last_penalty_at": int(last_penalty_at),
                    "thread_id": None if thread_id is None else int(thread_id),
                    "created_at": int(created_at),
                    "align_changed_at": int(align_changed_at),
                    "duel_day": duel_day,
                    "items": parse_items(items_json),
                    "x": None if x is None else int(x),
                    "y": None if y is None else int(y),
                    "gold": int(gold),
                    "rush_day": rush_day,
                    "extra_duel_day": extra_duel_day,
                    "auto_trade": bool(auto_trade),
                    "traded_at": int(traded_at),
                    "travel_to": travel_to,
                    "mob_kills": int(mob_kills),
                    "mob_deaths": int(mob_deaths),
                    "gamble_town": gamble_town,
                    "gamble_visit_at": int(gamble_visit_at),
                    "gamble_budget": int(gamble_budget),
                    "gambles": int(gambles),
                    "gamble_won": int(gamble_won),
                    "gamble_lost": int(gamble_lost),
                    "loot": parse_list(loot_json),
                    "titles": parse_list(titles_json),
                    "title": title,
                    "boost_pct": int(boost_pct),
                    "boost_until": int(boost_until),
                    "hunt_mob": hunt_mob,
                    "hunt_count": int(hunt_count),
                    "hunt_killed": int(hunt_killed),
                    "hunt_x": None if hunt_x is None else int(hunt_x),
                    "hunt_y": None if hunt_y is None else int(hunt_y),
                    "hunt_at": int(hunt_at),
                    "hunts_done": int(hunts_done),
                    "potions": int(potions),
                }
            await cur.execute("SELECT guild_id, user_id FROM idle_optouts")
            for gid, uid in await cur.fetchall():
                state.idle_optouts.setdefault(int(gid), set()).add(int(uid))
            await cur.execute(
                "SELECT guild_id, kind, detail, cast_by, stage, starts_at, ends_at "
                "FROM idle_guild_events ORDER BY starts_at"
            )
            for gid, kind, detail, cast_by, stage, starts_at, ends_at in await cur.fetchall():
                state.idle_guild_events.setdefault(int(gid), []).append({
                    "kind": kind,
                    "detail": detail or "",
                    "cast_by": None if cast_by is None else int(cast_by),
                    "stage": int(stage),
                    "starts_at": int(starts_at),
                    "ends_at": int(ends_at),
                })
            await cur.execute(
                "SELECT guild_id, members_json, description, ends_at, not_before, kind, stage, "
                "p1x, p1y, p2x, p2y FROM idle_quests"
            )
            for gid, members_json, description, ends_at, not_before, kind, stage, p1x, p1y, p2x, p2y in await cur.fetchall():
                state.idle_quests[int(gid)] = {
                    "members": parse_members(members_json),
                    "description": description,
                    # A quest saved before migration 0071 has no kind; it was a vigil.
                    "kind": kind or ("vigil" if ends_at is not None else None),
                    "ends_at": None if ends_at is None else int(ends_at),
                    "stage": int(stage),
                    "p1": None if p1x is None else [int(p1x), int(p1y)],
                    "p2": None if p2x is None else [int(p2x), int(p2y)],
                    "not_before": int(not_before),
                }
        except Exception as e:
            logging.error(f"[init_db_state] idle rpg failed: {e}", exc_info=True)
            raise

        # ── quote_log ─────────────────────────────────────────────────────
        try:
            await cur.execute("SELECT content FROM quote_log ORDER BY id")
            state.quote_log = [r[0] for r in await cur.fetchall()]
        except Exception as e:
            logging.error(f"[init_db_state] quote_log failed: {e}", exc_info=True)
            raise

        # ── leveling — nested by guild_id ─────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, user_id, data FROM leveling")
            for guild_id, uid, data_json in await cur.fetchall():
                rec = json.loads(data_json) if data_json else {}
                state.leveling.setdefault(str(guild_id), {})[str(uid)] = rec
        except Exception as e:
            logging.error(f"[init_db_state] leveling failed: {e}", exc_info=True)
            raise

        # ── channel_prompts ───────────────────────────────────────────────
        try:
            await cur.execute("SELECT channel_id, prompt_text FROM channel_prompts")
            state.channel_prompts = {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] channel_prompts failed: {e}", exc_info=True)
            raise

        # ── command_perms ─────────────────────────────────────────────────
        # The JSON file is the source of truth: upsert every row from JSON,
        # then delete any DB rows whose command isn't in the JSON.
        try:
            json_perms = _load_json(COMMAND_PERMS_FILE, None)
            if not json_perms:
                # Fail closed: reconciling from a missing/corrupt/empty JSON
                # would wipe the command_perms table and drop every restricted
                # command (godmode, restart, …) to the everyone tier.
                raise RuntimeError(
                    f"command_perms file missing, corrupt, or empty: {COMMAND_PERMS_FILE}"
                )
            # Reject unknown tiers here rather than at check time. The gate
            # fails closed on one, so a typo would silently lock a command
            # instead of unlocking it — still wrong, and much harder to spot
            # than a refusal to boot.
            from src.permissions import VALID_TIERS
            bad_tiers = {
                cmd: data.get("tier")
                for cmd, data in json_perms.items()
                if data.get("tier", "everyone") not in VALID_TIERS
            }
            if bad_tiers:
                raise RuntimeError(
                    f"command_perms has unknown tier(s) {bad_tiers}; "
                    f"valid tiers are {VALID_TIERS}"
                )
            for cmd, data in json_perms.items():
                await cur.execute(
                    "INSERT INTO command_perms (command_name, tier, hidden) VALUES (%s,%s,%s)"
                    " ON DUPLICATE KEY UPDATE tier=VALUES(tier), hidden=VALUES(hidden)",
                    (cmd, data.get("tier", "everyone"), bool(data.get("hidden", False))),
                )
            placeholders = ",".join(["%s"] * len(json_perms))
            await cur.execute(
                f"DELETE FROM command_perms WHERE command_name NOT IN ({placeholders})",  # nosec B608 - placeholders is only "%s,%s,...", values are bound
                tuple(json_perms.keys()),
            )
            await cur.execute("SELECT command_name, tier, hidden FROM command_perms")
            state.command_perms = {
                r[0]: {"tier": r[1], "hidden": bool(r[2])}
                for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] command_perms failed: {e}", exc_info=True)
            raise

        # ── user_perm_overrides ──────────────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, user_id, tier FROM user_perm_overrides")
            state.user_perm_overrides = {
                (int(r[0]), int(r[1])): r[2] for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] user_perm_overrides failed: {e}", exc_info=True)
            raise

        # ── blocklist (per-guild) ────────────────────────────────────────
        try:
            await cur.execute("SELECT guild_id, user_id, reason, banned_by, banned_at FROM blocklist")
            state.blocklist = {
                (int(r[0]), int(r[1])): {
                    "reason": r[2],
                    "banned_by": int(r[3]),
                    "banned_at": r[4],
                }
                for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] blocklist failed: {e}", exc_info=True)
            raise

        # ── global_blocklist ─────────────────────────────────────────────
        try:
            await cur.execute("SELECT user_id, reason, banned_by, banned_at FROM global_blocklist")
            state.global_blocklist = {
                int(r[0]): {
                    "reason": r[1],
                    "banned_by": int(r[2]),
                    "banned_at": r[3],
                }
                for r in await cur.fetchall()
            }
        except Exception as e:
            logging.error(f"[init_db_state] global_blocklist failed: {e}", exc_info=True)
            raise

        # ── error_mutes ──────────────────────────────────────────────────
        try:
            await cur.execute("SELECT mute_key FROM error_mutes")
            state.error_mutes = {r[0] for r in await cur.fetchall()}
        except Exception as e:
            logging.error(f"[init_db_state] error_mutes failed: {e}", exc_info=True)
            raise

        # ── activity caches (crime / gambling / levelups) ─────────────────
        # Each *_history table is the source of truth (atomic UPSERT on every
        # event). The in-memory dicts are a fast-read cache for the graph cog's
        # live-today append; on boot they're empty, so re-hydrate today's row.
        try:
            from src.economy import _ct_now, _current_bucket_ct
            today = _ct_now().date().isoformat()
            bucket = _current_bucket_ct()
            state.crime_today_by_user = await load_today_crime_row(today, bucket)
            state.gambling_today_by_user = await load_today_gambling_row(today, bucket)
            state.levelups_today = await load_today_levelups_row(today, bucket)
            # Mark which bucket the freshly-hydrated dicts reflect, so the
            # first record_* call after boot doesn't see "old" bucket and
            # wipe the just-loaded data.
            state._crime_bucket = bucket
            state._gambling_bucket = bucket
            state._levelups_bucket = bucket
        except Exception as e:
            logging.error(f"[init_db_state] activity hydration failed: {e}", exc_info=True)
            raise

    # bot_admins: always from env, never DB
    state.bot_admins = set(INITIAL_BOT_ADMIN_IDS)
