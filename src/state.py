import time
import csv
from collections import defaultdict, deque

from src.config import HISTORY_LIMIT, RIDDLES_FILE, SLOT_JACKPOT_SEED

# ── Persistent state (populated from DB in on_ready via init_db_state) ────────

channel_prompts: dict = {}
economy: dict = {"users": {}, "last_daily_reset": None, "last_insurance_sweep": None,
                 "last_property_release": None, "property_cap": None, "guild_house": {}}
slot_jackpot: int = SLOT_JACKPOT_SEED
bot_roles: set = set()
# Per-guild rank for each bot-created role: {(guild_id, role_id): rank}.
# 1 = highest, gaps are fine. Source of truth is the bot_roles table
# (rank_pos column). The leaderboard and !shop roleup / !shop roledown
# read/write through this dict; Discord's role.position is updated
# best-effort and is not authoritative.
bot_role_ranks: dict = {}
bot_admins: set = set()
godmode_users: set = set()
bot_settings: dict = {"vram_text": "16GB"}
guild_settings: dict = {}
# Insurance is bot-wide (migration 0055): one policy per user per type, valid
# in every server. Stored in shop_effects under the sentinel guild_id=0. The
# bare names are personal insurance; economy.insurance_policies(kind) maps a
# type to its pair.
insurance: dict = {}            # uid -> {expires_at, protected_from, tier}
insurance_subs: dict = {}       # uid -> tier — insurance auto-renews via the daily 5am sweep (sweep_insurance_subs)
social_insurance: dict = {}
social_insurance_subs: dict = {}
property_insurance: dict = {}
property_insurance_subs: dict = {}
# Shop effects are scoped per server: every key below is a (guild_id, user_id)
# int tuple. A user can hold one of each effect per guild, and an effect only
# fires in the guild it was bought in. Source of truth is the shop_effects
# table (effect_type column); loaded at boot.
locked_channels: dict = {}
locked_roles: dict = {}
active_ragebaits: dict = {}     # (guild_id, uid) -> {remaining, started_by, history, topic, channel_id}
active_mocks: dict = {}         # (guild_id, uid) -> {remaining, started_by, channel_id}
active_taxes: dict = {}         # (guild_id, uid) -> {master, type, emoji, channel_id, activated_at}
active_curses: dict = {}        # (guild_id, uid) -> {cursed_by, remaining, channel_id}
# Open bounties (!shop bounty / !bounty), keyed by the bounty embed's
# message_id. Value is the bounty row dict from src.persistence.bounties
# (status, author_id, amount, condition, optional expires_at, claim_log) with a
# "claims" list of in-flight claim dicts attached — a bounty stays open through
# many concurrent claims, each carrying its own dm/contest/poll message ids and
# expiries. Terminal bounties (accepted/cancelled/expired) are dropped from this
# dict but kept in the DB as history. Source of truth is the bounties +
# bounty_claims tables; loaded at boot.
active_bounties: dict = {}
active_chess_games: dict = {}
# Permanent artifacts bought via !artifacts: {uid: {artifact_id: quantity}}.
# Global (not guild-scoped), like the economy. Source of truth is the
# user_artifacts table; loaded at boot. Catalog lives in src/artifacts.py.
user_artifacts: dict = {}
# When each artifact was first bought: {uid: {artifact_id: unix ts}}. Rows
# from before migration 0067 have no timestamp and are simply absent here.
# Read by effects that must not act retroactively (the savings-rate boost
# switches rate at this instant — src/economy.py savings_growth).
user_artifact_acquired_at: dict = {}
# Real-estate ownership (!assets): {property_id: {owner_id, acquired_at,
# list_price, listed_at}}. Bot-wide and guild-free — every property is a
# unique deed with at most one owner across all servers; list_price is None
# unless the owner has a live marketplace listing. Source of truth is the
# property_owners table; loaded at boot. Catalog lives in src/properties.py.
property_owners: dict = {}
# Pool deeds the 5am release pass has admitted to the market (property_releases
# table). Shipped deeds aren't listed; they are released unless retired
# (properties.is_released).
released_properties: set = set()
# Per-user all-time bot-chess stats — the chess-only ranks + first-defeat
# bonuses: {uid_str: {"max_elo_defeated": int, "total_elo_defeated": int,
# "bonus_bins": set[int], "elo_spent": int}}. Global (not guild-scoped),
# like the economy. Source of truth is the chess_user_stats table; loaded at
# boot. Written by src/games/bot_chess_rewards.py:award_bot_defeat; elo_spent
# rises when the chess shop consumes spendable Elo.
chess_user_stats: dict = {}
# Chess-shop unlocks (!chess shop): {uid: {"pieces:rhosgfx", "board:blue", ...}}.
# Global (not guild-scoped), like the economy. Source of truth is the
# chess_unlocks table; loaded at boot. Catalog lives in src/chess_shop.py;
# cost-0 defaults are owned by everyone and never stored here.
chess_unlocks: dict = {}
# Equipped chess cosmetics (!chess <name>): {uid: {"pieces": key, "board":
# key}} with renderer keys. Global, like the unlocks. Source of truth is the
# chess_equipped table; loaded at boot. Absent uid = defaults (cburnett /
# default board).
chess_equipped: dict = {}
rigged_slots: dict = {}
rigged_flips: dict = {}
rigged_scratch: dict = {}
rigged_steal: dict = {}
gambler_streak: dict = {}
# Lottery ticket-grant gates, keyed (guild_id, user_id):
# {"daily_day": str|None, "chess_period": str|None, "chess_tickets": int}.
# daily_day is the gameplay-day the user last bought their once-a-day 1,000 🪙
# ticket in that guild; chess_period/chess_tickets count the free chess-win
# tickets granted there in the current lottery (lottery_period_key — the
# window rolls with the 1st-of-month 6pm CT draw). The chess ceiling is
# global: the gate sums a user's rows across all guilds for the period
# (cumulative monthly ceiling — see chess_ticket_ceiling in
# src/cogs/lottery_cog.py). Gate checks claim these synchronously (see
# AGENTS.md concurrency rules). Source of truth is the
# lottery_ticket_grants table; loaded at boot.
lottery_ticket_grants: dict = {}
# {uid_str: {"date": "YYYY-MM-DD", "count": int}} — sequential-day streak of
# using any command (bumped in on_command_completion). Source of truth is the
# command_streak table; loaded at boot. Update logic lives in src/streaks.py.
command_streak: dict = {}
recap_usage: dict = {}   # {(guild_id, user_id): last_recap_date_str} — !recap daily cap

# !ping voice-channel subscriptions:
# {(channel_id, user_id): {"guild_id": int, "last_pinged_at": int|None}}
# DM sent on 0→1 human transitions; per-(channel,user) 30-min cooldown via
# last_pinged_at (unix seconds). Source of truth is voice_pings table.
voice_pings: dict = {}
# Per-subscriber voice-ping ignore lists, guild-scoped:
# {(guild_id, user_id): set[ignored_user_id]}
# If the member who triggers a 0→1 transition is in the subscriber's set, that
# subscriber is skipped WITHOUT consuming their cooldown. Source of truth is the
# voice_ping_ignores table.
voice_ping_ignores: dict = {}
quote_log: list = []
leveling: dict = {}
command_perms: dict = {}

# Mute keys for auto-filed command-error bug reports — see _log_command_error.
# A key is "<command>:<ExceptionType>:<message>"; entries here cause the error
# path to drop the report without posting. Source of truth is the error_mutes
# table; loaded at boot.
error_mutes: set = set()

# Per-(guild_id, user_id) -> "user" | "server_admin" | "bot_admin" tier override
# set by !setperm. Affects is_admin() and is_server_admin() checks within that
# guild only. Source of truth is the user_perm_overrides table; loaded at boot.
user_perm_overrides: dict = {}

# Per-guild bot-side blocklist set by !ban. Users present here have their
# messages silently ignored (no AI, no commands, no XP/economy side effects)
# inside that guild — Discord membership is untouched. Source of truth is the
# blocklist table; loaded at boot.
# {(guild_id, user_id): {"reason": str|None, "banned_by": int, "banned_at": datetime}}
blocklist: dict = {}

# Bot-wide blocklist set by !globalban. Same silence behavior as blocklist but
# applies in every guild. Source of truth is the global_blocklist table.
# {user_id: {"reason": str|None, "banned_by": int, "banned_at": datetime}}
global_blocklist: dict = {}

# ── In-memory game state ──────────────────────────────────────────────────────

active_blackjack_games: dict = {}
active_hangman_games: dict = {}
active_events: dict = {}        # message_id → {amount, rewarded: set}
active_ttt_games: dict = {}
active_c4_games: dict = {}
active_race_games: dict = {}
active_puzzles: dict = {}       # channel_id → {question, answer, reward, user_id}


def _load_riddles_list() -> list:
    try:
        with open(RIDDLES_FILE, newline="", encoding="utf-8") as f:
            return [
                {"riddle": r["QUESTIONS"].strip(), "answer": r["ANSWERS"].strip().lower()}
                for r in csv.DictReader(f)
                if r["QUESTIONS"].strip() and r["ANSWERS"].strip()
            ]
    except Exception:
        # Runs at import: a missing or malformed file must not take state down.
        return []


RIDDLES_LIST: list = _load_riddles_list()

# ── Misc state ────────────────────────────────────────────────────────────────

channel_histories: dict = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))
# AI thread sessions (ask, story, roleplay, rpg) — keyed by thread_id.
# Value: {kind, owner_id, invited_ids: set, system_prompt: str|None,
#         character_prompt: str|None, history: list, guild_id: int|None}
ai_threads: dict = {}
# !session gambling threads — keyed by thread_id.
# Value: {owner_id: int, guild_id: int, parent_id: int, created_at: int}
# Source of truth is the gambling_threads table; loaded at boot. Logic lives
# in src/gambling/session.py.
gambling_threads: dict = {}
# !count counters — {guild_id: {name: {description, user_required: bool,
# kind: "number"|"time", created_by, created_at, values: {uid: int}}}}.
# uid 0 is the unattributed bucket; a time counter's values are seconds.
counters: dict = {}
# {guild_id: {uid}} — users trusted to write to that guild's counters.
counter_perms: dict = {}
# !idle characters — {guild_id: {uid: character}}; the character dict is
# built by src.idlerpg.new_character. Per guild: nothing is shared between
# servers. Source of truth is the idle_characters table; loaded at boot.
idle_characters: dict = {}
# {guild_id: {members: [uid], description, ends_at: int|None, not_before}} —
# ends_at is None while no quest is running.
idle_quests: dict = {}
# {guild_id: {uid}} — members who retired a character; the enrollment sweep
# (!settings idle-enroll) leaves them alone until they !idle join again.
idle_optouts: dict = {}
# {guild_id: [row]} — what is true of a whole server for a while: at most one
# world event (blood moon, invasion, storm, power hour) plus any number of
# blessings. Row shape and rules in src.idlerpg; mirrored whole to the
# idle_guild_events table.
idle_guild_events: dict = {}
# ── Stats ─────────────────────────────────────────────────────────────────────

bot_start_time = time.monotonic()
stats_commands_ran: int = 0
stats_messages_seen: int = 0

stats_messages_today: int = 0
stats_commands_today: int = 0
stats_ai_responses_today: int = 0
stats_commands_today_by_cog: dict = {}

# Lottery tickets bought this gameplay-day across all guilds, keyed by the
# 5am-CT day string so it rolls over without a reset task. In-memory only —
# feeds the presence status line; a reboot restarts the count at 0.
lottery_tickets_today: dict = {"date": None, "count": 0}

# Latest Minecraft monitor sample, published by MinecraftCog's poll loop and
# snapshotted into bot_stats_history by the graph scheduler. online is
# tri-state: None = no sample yet (feature disabled or monitor hasn't run).
mc_last_online: bool | None = None
mc_last_ping_ms: float | None = None
# !mc shop — {uid: {"gamertag": str | None, "blocks": int (tenths of a
# block), "linked_at": int | None}}. Bot-wide like the coin economy: one
# Minecraft server, one purse. Mirrors mc_players (migration 0081).
mc_players: dict = {}

# Per-user totals for the CURRENT 6h CT bucket. The graph cog reads these
# for the live-now point; the values get rolled to a fresh row in the disk
# table whenever a record_* call detects the bucket has advanced.
# Each dict carries an "_bucket" key alongside the user entries to detect
# rollovers ({"_bucket": int, uid_str_or_tuple: data}).

crime_today_by_user: dict = {}      # {(guild_id, uid_str): {"gained": int, "lost": int}}
gambling_today_by_user: dict = {}   # {(guild_id, uid_str): {"gained": int, "lost": int}}
levelups_today: dict = {}           # {(guild_id, uid_str): count}

# Tracks which 6h bucket each of the above dicts currently reflects. None
# means "fresh process; dict is empty." Updated by the record_* helpers.
_crime_bucket: int | None = None
_gambling_bucket: int | None = None
_levelups_bucket: int | None = None

# ── Audit log ─────────────────────────────────────────────────────────────────

audit_log: deque = deque(maxlen=20)
