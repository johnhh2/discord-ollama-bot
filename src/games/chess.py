from __future__ import annotations

import asyncio
import datetime
import io
import logging
import time
import urllib.parse

import chess
import chess.pgn
import discord
from discord.ext import commands

from src.helpers import (
    C_ORANGE,
    emb, C_RED, C_GOLD, C_BLUE, C_GREEN, C_GREY, C_PURPLE,
    _delete_after, send_ephemeral, announce_record, parse_amount,
)
from src.confirm_view import confirm_prompt
from src.command_menu import Action, Call, send_with_menu
from src.settings_views import Field, pick_from_list
from src.persistence.chess import load_recent_chess_reports
from src.config import EPHEMERAL_DELETE_AFTER
from src.economy import (
    add_balance, record_gambling_event, _ct_now, _ct_today, next_daily_reset_ts,
    next_lottery_draw_dt,
)
from src.permissions import check_chess_channel, requires_perm, is_admin, is_silenced
from src.artifacts import has_chessthreats_unlock
from src.guild_config import get_guild_cfg
from src.persistence import (
    save_chess_game, delete_chess_game, save_chess_report, load_chess_report,
    load_head_to_head, load_bot_head_to_head, count_pvp_wins_in_guild, try_set_record,
    save_chess_equipped, save_chess_unlock, save_chess_user_stats,
)
from src.chess_shop import (
    BOARD_ITEMS, CHESS_SHOP_ITEMS, PIECE_SET_ITEMS,
    elo_requirement_met, equipped_cosmetics, find_chess_item, has_chess_unlock,
)
from src.games.ttt_c4 import _setup_pvp_game
from src.games.game_threads import (
    _refuse_in_thread, _try_create_game_thread, _close_game_thread,
)
from src.games import chess_engine, chess_render, chess_bot, chess_analysis
from src.games.chess_lobby import (
    QuickPlayView, challenge_action, clean_channel_ids, notation_embed, notation_links_view,
    play_bot_action, refresh_chess_channels, sweep_later,
)
from src.games.bot_chess_rewards import (
    award_bot_defeat, rank_badges, RECORD_CATEGORY as _BOT_CHESS_RECORD,
    RANK_MAX_EMOJI, RANK_TOTAL_EMOJI, chess_elo_balance, chess_ranks,
    spend_chess_elo, refund_chess_elo,
    FIRST_DEFEAT_BONUS_MIN_ELO, first_defeat_bonus,
    bonus_bin_ladder, claimed_bonus_bins, suggested_bot_elo,
)
from src.cogs.lottery_cog import (
    CHESS_TICKET_BOT_TIERS, CHESS_TICKET_MONTHLY_CAP, chess_tickets_granted_this_lottery,
)
from src import state


BOARD_IMG_FILENAME = "board.png"

# Chess invites stay open for an hour (vs the 60s default for TTT/C4): games
# are slower-paced commitments and invitees often aren't watching the channel.
# The accept window holds the channel's game slot, so a pending invite blocks
# new games there until it's accepted or expires. Wagers are charged only
# after acceptance.
PVP_INVITE_TIMEOUT_SECS = 3600.0


def _last_move_info_from_pgn(pgn_str: str) -> tuple[chess.Move | None, bool]:
    """(last_move, was_capture) from a PGN. last_move is None if the game
    has no moves; was_capture includes en passant."""
    try:
        g = chess.pgn.read_game(io.StringIO(pgn_str))
    except Exception:
        return None, False
    if g is None:
        return None, False
    moves = list(g.mainline_moves())
    if not moves:
        return None, False
    # Replay all but the last move, then check capture status on the
    # pre-move board.
    board = g.board()
    for move in moves[:-1]:
        board.push(move)
    last_move = moves[-1]
    was_capture = board.is_capture(last_move)
    return last_move, was_capture


def _render_file_for_game(
    game: dict, *,
    orientation_for_uid: int | None = None,
    cosmetics_uid: int | None = None,
) -> discord.File | None:
    try:
        board = chess_engine.board_from_fen(game["fen"])
    except Exception:
        return None
    orientation = chess.WHITE
    if orientation_for_uid is not None and orientation_for_uid == game.get("black_id"):
        orientation = chess.BLACK
    # Whose equipped piece set / board colors this render uses. Defaults to
    # the POV player, else white. The bot's uid resolves to defaults
    # (equipped_cosmetics has no row for it), so callers rendering for the
    # bot's turn pass the human side explicitly to avoid the board
    # flip-flopping between styles as turns alternate.
    if cosmetics_uid is None:
        cosmetics_uid = orientation_for_uid if orientation_for_uid is not None else game.get("white_id")
    piece_set, theme = equipped_cosmetics(cosmetics_uid) if cosmetics_uid is not None \
        else (chess_render.DEFAULT_PIECE_SET, chess_render.DEFAULT_BOARD_THEME)
    # FEN-derived boards have an empty move_stack, so board.peek() won't
    # work. Recover the last move + capture flag from the PGN.
    last_move, was_capture = _last_move_info_from_pgn(game.get("pgn", ""))
    try:
        png = chess_render.render_board_png(
            board, orientation=orientation, last_move=last_move,
            last_move_was_capture=was_capture,
            piece_set=piece_set, theme=theme,
        )
    except RuntimeError as e:
        logging.warning(f"chess render unavailable: {e}")
        return None
    return discord.File(io.BytesIO(png), filename=BOARD_IMG_FILENAME)


def _badge_suffix(uid: int) -> str:
    """' · 🏅1,900 🏆45.3k' — the compact chess-rank badges for a player line
    in the match embed, or '' for a user with no bot defeats yet."""
    badges = rank_badges(uid)
    return f" · {badges}" if badges else ""


def _board_embed(title: str, description: str, color: int) -> discord.Embed:
    # Deliberately no set_image: the board PNG goes out as its own message
    # after this embed (see _bump_board), so it renders outside the embed
    # frame — a larger inline display in Discord.
    return emb(title, description, color)


async def _bump_board(
    channel: discord.abc.Messageable, game: dict, embed: discord.Embed,
    *, file: discord.File | None = None, turn_content: str | None = None,
    ping: bool = False,
):
    """Send a fresh embed+board pair as two messages (embed first, then board
    image) so the board renders below the embed — a same-message attachment
    always renders above its embed.

    In a game thread the pair just appends: the thread holds this one game,
    so there's nothing to clean up, and skipping the fetch+delete round-trips
    posts the new board faster. In a regular channel (a legacy pre-thread
    game, or thread creation failed) the prior pair is deleted *after*
    posting — no stale boards pile up, and there's never a window with no
    board visible.

    Message ids tracked on the game dict:
      - embed_msg_id: the embed message (sent first)
      - board_msg_id: the board-image message (sent second; its content is
        the turn line)
      - turn_msg_id: a standalone turn-line message, only when the render
        failed and there's no image message to carry it. In-memory only —
        after a restart a legacy in-channel game leaves one stale turn line
        undeleted.

    `turn_content` is the "@X's turn!" line. It rides on the last message of
    the set, so the channel-list preview reads whose turn it is. `ping=True`
    (PvP only — the next player isn't the one who just moved, so the
    notification is the point) sends it loud: content mentions notify, embed
    mentions never do. Bot games send it silent — the lone human just moved
    (or the engine is about to) — as does every other chess message.
    """
    # Snapshot the prior IDs before we overwrite them with the new send.
    prior_ids = (
        [] if isinstance(channel, discord.Thread)
        else [game.get("board_msg_id"), game.get("embed_msg_id"), game.get("turn_msg_id")]
    )

    # Send the new set first so the channel always has a current board.
    embed_msg = await channel.send(embed=embed, silent=True)
    game["embed_msg_id"] = embed_msg.id
    loud_turn = turn_content is not None and ping
    if file is not None:
        image_msg = await channel.send(turn_content, file=file, silent=not loud_turn)
        game["board_msg_id"] = image_msg.id
        game["turn_msg_id"] = None
    else:
        # Render failed — no image; clear any stale board_msg_id so a future
        # bump doesn't try to delete a nonexistent message. The turn line
        # still needs a message of its own to ride in.
        game["board_msg_id"] = None
        if turn_content is not None:
            turn_msg = await channel.send(turn_content, silent=not loud_turn)
            game["turn_msg_id"] = turn_msg.id
        else:
            game["turn_msg_id"] = None

    # Now delete the prior pair (image first, then embed) so the most recent
    # message in the channel remains the new board.
    for prior_id in prior_ids:
        if prior_id is None:
            continue
        try:
            old = await channel.fetch_message(prior_id)
            await old.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass  # best-effort cleanup: already deleted, or we can't delete here


async def _start_blocked(ctx: commands.Context) -> bool:
    """Refuse (with an error embed) to start a game from inside a game thread
    — Discord forbids nesting — or in a channel that already hosts one.
    Returns True when the caller must bail. The success path never awaits,
    so a caller's synchronous slot claim right after it stays atomic."""
    if await _refuse_in_thread(ctx):
        return True
    cid = ctx.channel.id
    if (
        cid in state.active_ttt_games
        or cid in state.active_c4_games
        or cid in state.active_chess_games
    ):
        await ctx.send(embed=emb("❌ Game Active", "A game is already active in this channel.", C_RED))
        return True
    return False


def _game_result_name(game: dict, uid: int | None, guild, bot_user) -> str:
    """Best display name for a player at game end — the engine label for the
    bot, PGN header otherwise, guild.get_member as a last resort."""
    if uid is None:
        return "opponent"
    if bot_user is not None and uid == bot_user.id:
        return chess_bot.engine_name_with_elo(game.get("elo", chess_bot.ELO_DEFAULT))
    pgn_white, pgn_black = _names_from_pgn(game.get("pgn", ""))
    if uid == game.get("white_id") and pgn_white:
        return pgn_white
    if uid == game.get("black_id") and pgn_black:
        return pgn_black
    return _player_display_name(guild, uid, str(uid))


def _outcome_thread_name(
    game: dict, *, winner_id: int | None, mover_name: str,
    reason: str | None, guild, bot_user,
) -> str:
    """'👑 X won against Y' / '⚖️ X stalemated Y' (X = last mover for draws;
    non-stalemate draws read 'X drew with Y')."""
    if winner_id is not None:
        loser_id = (
            game["black_id"] if winner_id == game["white_id"] else game["white_id"]
        )
        winner = _game_result_name(game, winner_id, guild, bot_user)
        loser = _game_result_name(game, loser_id, guild, bot_user)
        return f"👑 {winner} won against {loser}"
    # current_id already flipped to the player who did NOT make the final move.
    other = _game_result_name(game, game.get("current_id"), guild, bot_user)
    verb = "stalemated" if reason == "stalemate" else "drew with"
    return f"⚖️ {mover_name} {verb} {other}"


def _initial_pgn(white_name: str, black_name: str, guild_name: str | None,
                 *, starting_fen: str | None = None) -> str:
    game = chess.pgn.Game()
    if starting_fen is not None and starting_fen != chess_engine.STARTING_FEN:
        # SetUp + FEN headers let chess.pgn.read_game restore the position when
        # appending subsequent moves (otherwise _append_san_to_pgn parses moves
        # against the default starting board and silently rejects anything
        # illegal from that position).
        game.setup(chess.Board(fen=starting_fen))
    game.headers["Event"] = f"Discord chess ({guild_name})" if guild_name else "Discord chess"
    game.headers["Site"] = "Discord"
    game.headers["Date"] = datetime.date.today().strftime("%Y.%m.%d")
    game.headers["White"] = white_name
    game.headers["Black"] = black_name
    game.headers["Result"] = "*"
    return str(game)


def _movetext_only(pgn_str: str) -> str:
    """Strip PGN headers, return just the movetext (e.g. '1. e4 e5 2. Nf3 1-0').
    Falls back to the raw input if parsing fails."""
    try:
        g = chess.pgn.read_game(io.StringIO(pgn_str))
        if g is None:
            return pgn_str
        exporter = chess.pgn.StringExporter(headers=False, variations=False, comments=False)
        return g.accept(exporter)
    except Exception:
        return pgn_str


def _position_key(board: chess.Board) -> str:
    """Repetition key: piece placement, side to move, castling rights, en
    passant — the FEN fields that define "same position" for threefold."""
    return " ".join(board.fen().split(" ")[:4])


def _bump_position_count(game: dict, board: chess.Board) -> bool:
    """Count this position's occurrences in the in-memory game; True when it
    just occurred for the 3rd time (threefold repetition).

    Boards are rebuilt from FEN each move (empty move stack), so python-chess
    can never see repetition itself — track it here. The counts dict lives
    only in memory (not persisted), so a reboot resets it; a repetition then
    simply needs three more occurrences, which is an acceptable degradation.
    """
    counts = game.setdefault("position_counts", {})
    key = _position_key(board)
    counts[key] = counts.get(key, 0) + 1
    return counts[key] >= 3


def _append_san_to_pgn(pgn_str: str, san: str) -> str:
    g = chess.pgn.read_game(io.StringIO(pgn_str))
    if g is None:
        return pgn_str
    board = g.end().board()
    try:
        move = board.parse_san(san)
    except Exception:
        return pgn_str
    g.end().add_variation(move)
    return str(g)


# Per-side starting counts in standard chess. Used to compute captured
# pieces as (initial - current) for the opponent's side.
_STARTING_PIECE_COUNTS = {
    chess.QUEEN: 1, chess.ROOK: 2, chess.BISHOP: 2,
    chess.KNIGHT: 2, chess.PAWN: 8,
}

# Render captured pieces using the OPPONENT'S color (i.e. their original
# color) since the line reads "pieces I took from you." Pawn glyphs included.
_PIECE_GLYPHS = {
    chess.WHITE: {
        chess.QUEEN: "♕", chess.ROOK: "♖", chess.BISHOP: "♗",
        chess.KNIGHT: "♘", chess.PAWN: "♙",
    },
    chess.BLACK: {
        chess.QUEEN: "♛", chess.ROOK: "♜", chess.BISHOP: "♝",
        chess.KNIGHT: "♞", chess.PAWN: "♟",
    },
}

# Display order for ties: queen > rook > bishop ≈ knight > pawn. Bishop
# and knight are both worth 3 but bishop sorts first by convention.
_PIECE_DISPLAY_ORDER = (chess.QUEEN, chess.ROOK, chess.BISHOP,
                        chess.KNIGHT, chess.PAWN)


def _captures_block(game: dict) -> str:
    """Two-line summary of each side's captures, formatted for the chess
    embed description. Empty string if neither side has captured anything.
    Leading newline included so callers can append directly."""
    try:
        board = chess_engine.board_from_fen(game["fen"])
    except Exception:
        return ""
    white_caps = _captures_summary(board, chess.WHITE)
    black_caps = _captures_summary(board, chess.BLACK)
    if not white_caps and not black_caps:
        return ""
    return f"\nWhite captured: {white_caps or '—'}\nBlack captured: {black_caps or '—'}"


def _format_seconds(secs: int) -> str:
    """Auto-scale seconds to a readable string: '12s' under a minute,
    'm:ss' under an hour, 'h:mm:ss' beyond. Used in the game-over embed
    for per-player thinking time."""
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}:{secs % 60:02d}"
    h = secs // 3600
    m = (secs % 3600) // 60
    s = secs % 60
    return f"{h}:{m:02d}:{s:02d}"


def _record_turn_time(game: dict, mover_id: int) -> None:
    """Stop the clock for the player who just moved and start the opponent's:
    add the seconds since turn_started_at to the mover's column, then reset
    turn_started_at to now."""
    if game.get("turn_started_at") is None:
        # No recorded start (first move ever, or post-restart): credit
        # nothing and start the clock from now so later moves have a baseline.
        game["turn_started_at"] = int(time.time())
        return
    now = int(time.time())
    elapsed = max(0, now - int(game["turn_started_at"]))
    if mover_id == game["white_id"]:
        game["white_seconds"] = int(game.get("white_seconds", 0)) + elapsed
    elif mover_id == game["black_id"]:
        game["black_seconds"] = int(game.get("black_seconds", 0)) + elapsed
    game["turn_started_at"] = now


def _start_clock(game: dict) -> None:
    """Start (or restart) the clock for the current player's turn. Called
    at game creation."""
    game["turn_started_at"] = int(time.time())
    game.setdefault("white_seconds", 0)
    game.setdefault("black_seconds", 0)


def _time_summary_block(game: dict) -> str:
    """Two-line summary of each side's total thinking time for the game-
    over embed. Empty string if neither side has any recorded time (e.g.
    a game that ended in a single move before the clock could tick)."""
    w = int(game.get("white_seconds", 0))
    b = int(game.get("black_seconds", 0))
    if w == 0 and b == 0:
        return ""
    return f"\nTime: White {_format_seconds(w)} / Black {_format_seconds(b)}"


def _captures_summary(board: chess.Board, captor_color: chess.Color) -> str:
    """Compact summary of the pieces `captor_color` has taken:
    '<glyph1>,<glyph2>+N' — the two highest-value captures by piece type,
    then the count of the rest. Empty string if no captures yet.

    The captor's own promotions inflate only its own piece counts, not the
    opponent's, so they don't distort this."""
    opp = not captor_color
    captured: list[chess.PieceType] = []
    for piece_type in _PIECE_DISPLAY_ORDER:
        remaining = len(board.pieces(piece_type, opp))
        taken = _STARTING_PIECE_COUNTS[piece_type] - remaining
        if taken > 0:
            captured.extend([piece_type] * taken)
    if not captured:
        return ""
    glyphs = _PIECE_GLYPHS[opp]
    top_two = captured[:2]
    head = ",".join(glyphs[pt] for pt in top_two)
    extra = len(captured) - len(top_two)
    return f"{head}+{extra}" if extra > 0 else head


def _player_display_name(guild: discord.Guild | None, uid: int, fallback: str) -> str:
    if guild is not None:
        m = guild.get_member(uid)
        if m is not None:
            return m.display_name
    return fallback


_ANALYSIS_LINK_MAX_URL_LEN = 1800


def _analysis_links(pgn_str: str) -> str:
    """Build clickable chess.com + lichess analysis links for a PGN.

    chess.com loads the full PGN (tags + moves) via ?pgn=. lichess's
    /analysis/pgn/<moves> path is moves-only — headers are stripped.
    Either link is dropped if its encoded URL would blow the embed
    description budget (long-game PGNs encode to many KB).
    """
    parts = []
    chesscom = "https://www.chess.com/analysis?pgn=" + urllib.parse.quote(pgn_str, safe="")
    if len(chesscom) <= _ANALYSIS_LINK_MAX_URL_LEN:
        parts.append(f"[Analyze on chess.com]({chesscom})")
    lichess = "https://lichess.org/analysis/pgn/" + urllib.parse.quote(_movetext_only(pgn_str), safe="")
    if len(lichess) <= _ANALYSIS_LINK_MAX_URL_LEN:
        parts.append(f"[Analyze on lichess]({lichess})")
    return " · ".join(parts)


def _names_from_pgn(pgn_str: str) -> tuple[str | None, str | None]:
    """Extract the [White "..."] and [Black "..."] header values from a PGN.

    Returns (white_name, black_name); either may be None if the header is
    missing or unparseable. Used as the primary source of truth for player
    names at game-end since guild.get_member can miss on the privileged
    members intent.
    """
    white = black = None
    for line in pgn_str.splitlines():
        if line.startswith('[White "') and line.endswith('"]'):
            white = line[len('[White "'):-len('"]')]
        elif line.startswith('[Black "') and line.endswith('"]'):
            black = line[len('[Black "'):-len('"]')]
        if white is not None and black is not None:
            break
    return white, black


# ── !chessbot with no Elo: the bot-ladder menu ──────────────────────────────


def _bonus_list_embed(uid: int) -> discord.Embed:
    """Checklist of every first-win bonus bin (✅ claimed / ⬜ open), grouped
    by the engine tier that plays at that Elo."""
    claimed = claimed_bonus_bins(uid)
    ladder = bonus_bin_ladder()
    tiers: dict[str, list[str]] = {}
    for elo in ladder:
        mark = "✅" if elo in claimed else "⬜"
        tiers.setdefault(chess_bot.engine_label_for_elo(elo), []).append(
            f"{mark} {elo} ({first_defeat_bonus(elo) // 1000}k)"
        )
    rows = "\n".join(f"**{tier}** — " + " · ".join(cells) for tier, cells in tiers.items())
    desc = (
        f"Your first-ever win against the bot at each Elo bin from "
        f"{FIRST_DEFEAT_BONUS_MIN_ELO} up pays a bonus — "
        f"**{first_defeat_bonus(ladder[0]):,} 🪙** at {ladder[0]}, "
        f"**+{first_defeat_bonus(ladder[1]) - first_defeat_bonus(ladder[0]):,} 🪙** per bin above it, "
        f"up to **{first_defeat_bonus(ladder[-1]):,} 🪙** at {ladder[-1]} — "
        f"once per bin, never resets.\n"
        f"Claimed: **{len(claimed & set(ladder))}/{len(ladder)}**\n\n{rows}"
    )
    return emb("🎉 First-Win Bonuses", desc, C_GOLD)


class _BotLadderView(discord.ui.View):
    """Buttons under the bot-ladder embed: Play the suggested Elo, or peek at
    the first-win bonus checklist. Only the invoker can click. Play drops the
    buttons and starts the game through the same gated path as
    `!chessbot <elo>`; the list button answers ephemerally and leaves the
    menu up. Lives as long as the (auto-deleting) menu message."""

    def __init__(
        self, cog, ctx, *, elo: int, bonus: bool,
        timeout: float = float(EPHEMERAL_DELETE_AFTER),
    ):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.ctx = ctx
        self.elo = elo
        self.message: discord.Message | None = None
        self._fired = False
        label = f"Play {chess_bot.engine_name_with_elo(elo)}"
        if bonus:
            label += f" · +{first_defeat_bonus(elo):,} 🪙 first win"
        self.add_item(_PlayBotButton(label=label))
        self.add_item(_BonusListButton())

    async def _owned_by(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            "Not your menu — run `!chessbot` for yours.", ephemeral=True,
        )
        return False

    async def on_timeout(self):
        if self._fired or self.message is None:
            return
        for c in self.children:
            c.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass  # the menu auto-deletes on the same timer, so it's usually gone


class _PlayBotButton(discord.ui.Button):
    def __init__(self, *, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        view: _BotLadderView = self.view  # type: ignore[assignment]
        if not await view._owned_by(interaction):
            return
        # Blocklist gate (see AGENTS.md): a click starts a game without any
        # message passing on_message, and a ban may have landed since the
        # menu was posted. The double-click guard runs before any await so
        # two fast clicks can't both launch.
        guild = view.ctx.guild
        if view._fired or is_silenced(interaction.user.id, guild.id if guild else None):
            await interaction.response.defer()
            return
        view._fired = True
        await interaction.response.edit_message(view=None)
        view.stop()
        await view.cog._launch_bot_game(view.ctx, view.elo)


class _BonusListButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="First-win bonuses", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        view: _BotLadderView = self.view  # type: ignore[assignment]
        if not await view._owned_by(interaction):
            return
        await interaction.response.send_message(
            embed=_bonus_list_embed(interaction.user.id), ephemeral=True,
        )


def _chess_menu() -> list[Action]:
    """The bare `!chess` card's buttons: each runs the typed `!chess …` /
    `!chessbot …` for the presser."""
    return [
        play_bot_action(),
        challenge_action(),
        Action(label="Chess shop", emoji="🛒", command="chess", style=discord.ButtonStyle.success,
               build=lambda v, g: Call(args=("shop",), content="!chess shop")),
        Action(label="Inventory", emoji="🎒", command="chess", row=1,
               build=lambda v, g: Call(args=("inventory",), content="!chess inventory")),
        Action(label="Replay a game", emoji="📜", command="chess", row=1,
               build=lambda v, g: Call(args=("view",), content="!chess view")),
        Action(label="Game PGN", emoji="📄", command="chess", row=1,
               build=lambda v, g: Call(args=("pgn",), content="!chess pgn")),
        Action(label="Notation", emoji="📖", command="chess", row=1,
               build=lambda v, g: Call(args=("notation",), content="!chess notation")),
    ]


def _equip_menu(uid: int, eq_pieces: str, eq_board: str) -> list[Action]:
    """Change pieces / Change board on the inventory card: a dropdown of the
    owned, unequipped items in that slot, equipped by the typed `!chess <name>`
    (names are unique across the catalog). A slot with nothing to switch to
    gets no button."""
    actions = []
    for label, emoji, items, equipped in (("Change pieces", "♟️", PIECE_SET_ITEMS, eq_pieces),
                                         ("Change board", "🎨", BOARD_ITEMS, eq_board)):
        owned = [it for it in items if it["key"] != equipped and has_chess_unlock(uid, it["id"])]
        if not owned:
            continue
        actions.append(Action(
            label=label, emoji=emoji, command="chess", style=discord.ButtonStyle.primary, title=label,
            fields=(Field("item", "Equip", kind="choices", options=tuple((it["name"], it["name"]) for it in owned)),),
            build=lambda v, g: Call(args=(v["item"][0],), content=f"!chess {v['item'][0]}")))
    return actions


class ChessCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Gameplay day (_ct_today) of each *bot* user's last game against the
        # chess bot: bots get one per day, resetting at 5am CT. In-memory,
        # like HangmanCog's cooldown dict.
        self._bot_chess_day_by_uid: dict[int, str] = {}

    async def cog_load(self):
        # One persistent view serves every clean channel's menu, old ones too.
        self.bot.add_view(QuickPlayView(self.bot))

    async def resume_pending_bot_turns(self):
        """Schedule the bot's reply in every loaded game where it's the bot's
        turn. Called from on_ready after init_db_state so games that were
        mid-bot-turn at restart don't freeze waiting for a human move to
        nudge them.

        Each reply runs as a background task, so startup doesn't wait on N
        engine (Maia) spawns."""
        bot_user = self.bot.user if self.bot is not None else None
        if bot_user is None:
            return
        resumed = 0
        for cid, game in list(state.active_chess_games.items()):
            if game.get("current_id") != bot_user.id:
                continue
            try:
                channel = await self.bot.fetch_channel(cid)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                logging.warning(f"chess: can't resume bot turn in channel {cid}: {e}")
                continue
            asyncio.create_task(self._play_bot_reply(channel, cid))
            resumed += 1
        if resumed:
            logging.info(f"chess: resumed {resumed} pending bot turn(s) after restart")

    # ── !chess: dispatch on subcommand ──────────────────────────────────────
    @commands.command(name="chess",
                      help="Open the chess menu; challenge a user for a wager, play the bot, replay past games or equip cosmetics",
                      usage="[@opponent [wager] | @Bot <elo> | view [id] | pgn [id] | shop [buy <item>] | inventory | <set or color> | notation | help]")
    async def cmd_chess(self, ctx: commands.Context, *args):
        if args and args[0].lower() == "view":
            await self._cmd_view(ctx, args[1:])
            return
        if args and args[0].lower() == "pgn":
            await self._cmd_pgn(ctx, args[1:])
            return
        if args and args[0].lower() in ("help", "?"):
            await self._cmd_help(ctx)
            return
        if args and args[0].lower() == "notation":
            await ctx.send(embed=notation_embed(), view=notation_links_view())
            return
        if args and args[0].lower() in ("inventory", "inv"):
            await self._cmd_inventory(ctx)
            return
        if args and args[0].lower() == "shop":
            await self._cmd_shop(ctx, args[1:])
            return
        # Cosmetics: `!chess wood`, `!chess blue`, `!chess kiwen-suwi` equips
        # an owned piece set / board color. Name and key tokens only — bare
        # numbers stay Elo/wager arguments, and any mention means a
        # challenge, so neither can be shadowed by an item.
        if args and not ctx.message.mentions:
            token = " ".join(args)
            if not token.isdigit():
                item = find_chess_item(token)
                if item is not None:
                    await self._cmd_equip(ctx, item)
                    return

        opponent = ctx.message.mentions[0] if ctx.message.mentions else None
        # Bare `!chess` with no mention and no parseable args → show the help
        # menu instead of trying to start a malformed game.
        if opponent is None and not args:
            await self._cmd_help(ctx)
            return
        trailing_int: int | None = None
        if args:
            try:
                trailing_int = int(args[-1])
            except (ValueError, IndexError):
                pass

        if await check_chess_channel(ctx):
            return
        if await _start_blocked(ctx):
            return

        cid = ctx.channel.id

        # Claim the channel slot synchronously before any await: a second
        # !chess during the invite/confirmation window would otherwise pass
        # the gate above and clobber this game (eating its wagers). The move
        # handlers see current_id=None, so the placeholder is inert. (The
        # slot frees as soon as the game moves into its thread, so matches
        # can run concurrently — the claim only serializes the setup window.)
        placeholder = {"pending": True, "current_id": None, "fen": chess_engine.STARTING_FEN, "amount": 0}
        state.active_chess_games[cid] = placeholder
        try:
            bot_user = self.bot.user if self.bot is not None else None
            is_bot_game = (
                opponent is not None
                and bot_user is not None
                and opponent.id == bot_user.id
            )

            if is_bot_game:
                if trailing_int is None:
                    # `!chess @Bot` with no Elo: the ladder menu, not a game.
                    await self._send_bot_ladder(ctx)
                    return
                raw_elo = trailing_int
                if not (chess_bot.ELO_MIN <= raw_elo <= chess_bot.ELO_MAX):
                    await ctx.send(embed=emb(
                        "❌ Invalid Elo",
                        f"Elo must be between {chess_bot.ELO_MIN} and {chess_bot.ELO_MAX}.",
                        C_RED,
                    ))
                    return
                elo = chess_bot.round_elo_to_bin(raw_elo)
                if elo != raw_elo:
                    await ctx.send(f"✍️ Rounded Elo to **{elo}**.")
                await self._start_bot_chess(ctx, elo)
                return

            # PvP wager: re-parse the trailing token as a coin amount
            # (bot-game Elo above stays a plain int). Default to 0 when the only
            # arg is the opponent mention.
            wager_token = args[-1] if args and not args[-1].startswith("<@") else "0"
            amount = await parse_amount(
                ctx, wager_token, min_val=0,
                error_msg="Wager must be a positive whole number (e.g. `100`, `2.5k`), or a share of your wallet (`50%`, `all`).",
            )
            if amount is None:
                return
            await self._start_pvp_chess(ctx, opponent, amount)
        finally:
            # Early return or exception: release the slot. The success paths
            # replaced the placeholder with the real game (identity check).
            if state.active_chess_games.get(cid) is placeholder:
                del state.active_chess_games[cid]

    async def _start_pvp_chess(self, ctx: commands.Context, opponent, amount: int):
        uid = ctx.author.id

        if not await _setup_pvp_game(
            ctx, opponent, amount, "♟️ Chess Invite",
            timeout=PVP_INVITE_TIMEOUT_SECS,
        ):
            return

        white_id, black_id = uid, opponent.id
        white_name = ctx.author.display_name
        black_name = opponent.display_name
        guild_name = ctx.guild.name if ctx.guild else None

        # The accepted match gets its own thread; the game is keyed by the
        # thread's id, so the parent channel is immediately free for the next
        # match. Falls back to the invoking channel (old behavior) when a
        # thread can't be created.
        thread = await _try_create_game_thread(ctx, f"♟️ {white_name} vs {black_name}")
        dest = thread if thread is not None else ctx.channel
        cid = dest.id

        game = {
            "fen": chess_engine.STARTING_FEN,
            "pgn": _initial_pgn(white_name, black_name, guild_name),
            "white_id": white_id,
            "black_id": black_id,
            "current_id": white_id,
            "amount": amount,
            "last_move": f"{white_name}'s turn (White)",
            "board_msg_id": None,
        }
        _start_clock(game)
        state.active_chess_games[cid] = game

        if thread is not None:
            # Pull both players into the thread so it lands in their sidebar.
            for player in (ctx.author, opponent):
                try:
                    await thread.add_user(player)
                except discord.HTTPException:
                    pass

        wager_info = f"\nWager: {amount:,} 🪙 each" if amount > 0 else ""
        white_badges = _badge_suffix(white_id)
        black_badges = _badge_suffix(black_id)
        desc = (
            f"{ctx.author.mention} (White ♙{white_badges}) vs "
            f"{opponent.mention} (Black ♟{black_badges}){wager_info}\n"
            f"{ctx.author.mention}'s turn. Type your move (e.g. `e4`, `Nf3`, `O-O`, `e2e4`) or `!move <move>`\n\n"
            f"**Last move:** {game['last_move']}"
            f"{_captures_block(game)}"
        )
        file = _render_file_for_game(game, orientation_for_uid=white_id)
        # Embed, then image as its own message (see _bump_board).
        embed_msg = await dest.send(embed=_board_embed("♟️ Chess", desc, C_BLUE), silent=True)
        game["embed_msg_id"] = embed_msg.id
        if file is not None:
            image_msg = await dest.send(file=file, silent=True)
            game["board_msg_id"] = image_msg.id
        else:
            game["board_msg_id"] = None
        await save_chess_game(cid)

    async def _start_bot_chess(self, ctx: commands.Context, elo: int):
        """Bot-vs-human game: skip _setup_pvp_game entirely. No wagers, no
        confirmation, no opponent balance. Human always plays White (v1).

        Bot users (other bots driving this one) are held to the Maia tier
        and up (Elo >= MAIA_ELO_MIN) and one bot game per gameplay day,
        resetting at 5am CT. This is the single chokepoint for
        `!chessbot <elo>`, `!chess @Bot <elo>` and the ladder menu's Play
        button."""
        uid = ctx.author.id
        bot_user = self.bot.user

        if ctx.author.bot:
            if elo < chess_bot.MAIA_ELO_MIN:
                await ctx.send(embed=emb(
                    "❌ Bots Play Maia and Up",
                    f"Bots can't play sub-Maia bots: pick an Elo of "
                    f"**{chess_bot.MAIA_ELO_MIN}** or higher.",
                    C_RED,
                ))
                return
            # Gate-and-claim with no await in between (see the concurrency
            # notes in AGENTS.md): two concurrent starts can't both pass.
            today = _ct_today()
            if self._bot_chess_day_by_uid.get(uid) == today:
                await ctx.send(embed=emb(
                    "♟️ Cooldown",
                    f"Bots get one game against the chess bot per day. "
                    f"You can start another <t:{next_daily_reset_ts()}:R>.",
                    C_ORANGE,
                ))
                return
            self._bot_chess_day_by_uid[uid] = today

        white_id, black_id = uid, bot_user.id
        white_name = ctx.author.display_name
        black_name = chess_bot.engine_name_with_elo(elo)
        guild_name = ctx.guild.name if ctx.guild else None

        # Acceptance is implicit for bot games — thread up immediately. The
        # game is keyed by the thread's id (parent channel stays free); falls
        # back to the invoking channel when a thread can't be created.
        thread = await _try_create_game_thread(ctx, f"♟️ {white_name} vs {black_name}")
        dest = thread if thread is not None else ctx.channel
        cid = dest.id

        game = {
            "fen": chess_engine.STARTING_FEN,
            "pgn": _initial_pgn(white_name, black_name, guild_name),
            "white_id": white_id,
            "black_id": black_id,
            "current_id": white_id,
            "amount": 0,
            "elo": elo,
            "last_move": f"{white_name}'s turn (White)",
            "board_msg_id": None,
        }
        _start_clock(game)
        state.active_chess_games[cid] = game

        if thread is not None:
            try:
                await thread.add_user(ctx.author)
            except discord.HTTPException:
                pass

        desc = (
            f"{ctx.author.mention} (White ♙{_badge_suffix(uid)}) vs 🤖 **{black_name}** (Black ♟)\n"
            f"{ctx.author.mention}'s turn. Type your move (e.g. `e4`, `Nf3`, `O-O`, `e2e4`) or `!move <move>`\n\n"
            f"**Last move:** {game['last_move']}"
            f"{_captures_block(game)}"
        )
        file = _render_file_for_game(game, orientation_for_uid=white_id)
        # Two messages so the board image renders BELOW the embed in Discord
        # (same-message attachments always render above their embed).
        embed_msg = await dest.send(embed=_board_embed("♟️ Chess", desc, C_BLUE), silent=True)
        game["embed_msg_id"] = embed_msg.id
        if file is not None:
            image_msg = await dest.send(file=file, silent=True)
            game["board_msg_id"] = image_msg.id
        else:
            game["board_msg_id"] = None
        await save_chess_game(cid)

    # ── !chessbot [elo]: alias for !chess @TheBot [elo] ─────────────────────
    @commands.command(name="chessbot",
                      help="Play the chess bot at the given Elo in a thread; bare shows your bot ladder and free-ticket progress",
                      usage="[elo]")
    async def cmd_chessbot(self, ctx: commands.Context, *args):
        if await check_chess_channel(ctx):
            return

        # No Elo: the ladder menu (monthly ticket progress, suggested next
        # challenge, first-win bonuses) rather than a game at a default Elo.
        if not args:
            if await _start_blocked(ctx):
                return
            await self._send_bot_ladder(ctx)
            return

        try:
            raw_elo = int(args[0])
        except ValueError:
            await ctx.send(embed=emb(
                "❌ Invalid Elo",
                f"Usage: `!chessbot [elo]` where elo is {chess_bot.ELO_MIN}-{chess_bot.ELO_MAX}.",
                C_RED,
            ))
            return
        if not (chess_bot.ELO_MIN <= raw_elo <= chess_bot.ELO_MAX):
            await ctx.send(embed=emb(
                "❌ Invalid Elo",
                f"Elo must be between {chess_bot.ELO_MIN} and {chess_bot.ELO_MAX}.",
                C_RED,
            ))
            return
        elo = chess_bot.round_elo_to_bin(raw_elo)
        if elo != raw_elo:
            await ctx.send(f"✍️ Rounded Elo to **{elo}**.")
        await self._launch_bot_game(ctx, elo)

    async def _launch_bot_game(self, ctx: commands.Context, elo: int):
        """Gated start for a bot game at an already-validated Elo bin: refuses
        thread nesting and busy channels, claims the channel slot
        synchronously (see cmd_chess), then hands off to _start_bot_chess.
        Shared by `!chessbot <elo>` and the ladder menu's Play button."""
        if await _start_blocked(ctx):
            return
        cid = ctx.channel.id
        placeholder = {"pending": True, "current_id": None, "fen": chess_engine.STARTING_FEN, "amount": 0}
        state.active_chess_games[cid] = placeholder
        try:
            bot_user = self.bot.user if self.bot is not None else None
            if bot_user is None:
                await ctx.send(embed=emb("❌ Bot Not Ready", "Bot user not initialized; try again in a moment.", C_RED))
                return
            await self._start_bot_chess(ctx, elo)
        finally:
            if state.active_chess_games.get(cid) is placeholder:
                del state.active_chess_games[cid]

    async def _send_bot_ladder(self, ctx: commands.Context):
        """`!chessbot` / `!chess @Bot` with no Elo: where the invoker stands on
        the bot ladder — this lottery's free tickets, their best defeat,
        first-win bonus progress — plus a Play button for the suggested next
        Elo and a button listing the bonus bins."""
        uid = ctx.author.id
        got = chess_tickets_granted_this_lottery(uid)
        ticket_min_elo = CHESS_TICKET_BOT_TIERS[0][0]
        # The ticket window follows the lottery schedule: it resets at the
        # 1st-of-month 6pm CT draw.
        draw_ts = int(next_lottery_draw_dt(_ct_now()).timestamp())
        tickets = (
            f"🎟️ **Monthly lottery tickets:** {got}/{CHESS_TICKET_MONTHLY_CAP} claimed this lottery "
            f"· resets with the draw <t:{draw_ts}:R>\n"
        )
        if got < CHESS_TICKET_MONTHLY_CAP:
            tickets += (
                f"Beat a {ticket_min_elo}+ Elo bot to claim the rest "
                f"(counted across all servers).\n"
            )
        if ctx.guild is not None and not get_guild_cfg(ctx.guild.id).get("lottery_channel"):
            tickets += "This server has no lottery, so wins here can't grant tickets.\n"

        if ctx.author.bot:
            # Bots are shut out of the lottery (LotteryCog._is_bot_user).
            tickets = "🎟️ Bots don't earn lottery tickets.\n"

        max_elo, _ = chess_ranks(uid)
        best = chess_bot.engine_name_with_elo(max_elo) if max_elo > 0 else "none yet"
        ladder = bonus_bin_ladder()
        claimed = len(claimed_bonus_bins(uid) & set(ladder))
        # Bot users are floored at the Maia tier (see _start_bot_chess), so
        # never suggest, or offer a Play button for, a sub-Maia bin.
        floor = chess_bot.MAIA_ELO_MIN if ctx.author.bot else chess_bot.ELO_MIN
        elo, bonus = suggested_bot_elo(uid, min_elo=floor)
        if bonus:
            why = f"your first win there pays **+{first_defeat_bonus(elo):,} 🪙**"
        elif max_elo <= 0:
            why = "the bottom rung — work your way up"
        else:
            why = "one bin above your best"
        desc = (
            f"{tickets}\n"
            f"{RANK_MAX_EMOJI} **Highest bot defeated:** {best}\n"
            f"🎉 **First-win bonuses:** {claimed}/{len(ladder)} claimed · "
            f"{first_defeat_bonus(ladder[0]):,}–{first_defeat_bonus(ladder[-1]):,} 🪙 each, "
            f"once ever per Elo bin ({FIRST_DEFEAT_BONUS_MIN_ELO}+)\n\n"
            f"**Suggested next challenge:** {chess_bot.engine_name_with_elo(elo)} — {why}.\n"
            f"Or pick any Elo with `!chessbot <elo>` ({floor}–{chess_bot.ELO_MAX})."
        )
        if ctx.author.bot:
            desc += "\n🤖 Bots play Maia and up, one game per day (resets 5am CT)."
        view = _BotLadderView(self, ctx, elo=elo, bonus=bonus)
        view.message = await send_ephemeral(
            ctx, embed=emb("🤖 Chess vs the Bot", desc, C_BLUE), view=view,
        )

    # ── !chessthreats: view of all hanging pieces ────────────────────────────
    # Free for bot admins (debug tool); everyone else unlocks it permanently
    # by buying the chessthreats artifact (!artifacts).
    @commands.command(name="chessthreats",
                      help="Show the active chess game's board with every hanging piece highlighted; unlocked by an artifact")
    @requires_perm
    async def cmd_chessthreats(self, ctx: commands.Context):
        """Render the active game's board with a red glow on every square
        whose piece is SEE-hanging (either color)."""
        if not (is_admin(ctx) or has_chessthreats_unlock(ctx.author.id)):
            await ctx.send(embed=emb(
                "🏺 Locked",
                "`!chessthreats` is unlocked by an artifact — browse `!artifacts` to buy it.",
                C_GOLD,
            ))
            return
        cid = ctx.channel.id
        if cid not in state.active_chess_games:
            await ctx.send(embed=emb(
                "❌ No Game",
                "No active chess game in this channel.",
                C_RED,
            ))
            return
        game = state.active_chess_games[cid]
        try:
            board = chess_engine.board_from_fen(game["fen"])
        except Exception:
            await ctx.send(embed=emb("❌ Bad State", "Couldn't parse game FEN.", C_RED))
            return
        threats = (
            chess_bot.hanging_squares(board, chess.WHITE)
            | chess_bot.hanging_squares(board, chess.BLACK)
        )
        # Orient the board for the admin if they're a player in the game,
        # otherwise default to white's POV.
        orientation = chess.WHITE
        if ctx.author.id == game.get("black_id"):
            orientation = chess.BLACK
        try:
            ps, th = equipped_cosmetics(ctx.author.id)
            png = chess_render.render_board_png(
                board,
                orientation=orientation,
                threat_squares=threats,
                piece_set=ps, theme=th,
            )
        except RuntimeError as e:
            await ctx.send(embed=emb(
                "❌ Render Failed",
                f"Couldn't render board: {e}",
                C_RED,
            ))
            return
        file = discord.File(io.BytesIO(png), filename=BOARD_IMG_FILENAME)
        count = len(threats)
        desc = (
            f"**{count}** hanging piece{'s' if count != 1 else ''} on the board "
            f"(red glow = SEE-losing for the side whose piece it is)."
        )
        await ctx.send(embed=emb("♟️ Chess Threats", desc, C_GREY), file=file)

    # ── !chess view <report_id> ─────────────────────────────────────────────
    async def _pick_report(self, ctx: commands.Context, *, usage: str, placeholder: str) -> "str | None":
        """Bare `!chess view` / `pgn`: the usage line, then a dropdown of the
        invoker's recent games here. Returns the picked report id, or None."""
        await send_ephemeral(ctx, embed=emb("❌ Usage", usage, C_RED))
        if ctx.guild is None:
            return None
        reports = await load_recent_chess_reports(ctx.author.id, ctx.guild.id)
        if not reports:
            return None

        def _name(uid):
            member = ctx.guild.get_member(int(uid)) if uid is not None else None
            return member.display_name if member else (f"User {uid}" if uid is not None else "?")
        options = [(f"#{r['report_id']} · {_name(r['white_id'])} vs {_name(r['black_id'])} · {r['result'] or '?'}"[:100], str(r["report_id"]))
                   for r in reports]
        picked = await pick_from_list(ctx, title="♟️ Your recent games", description="Pick a game.", options=options,
                                      placeholder=placeholder, multi=False)
        return picked[0] if picked else None

    async def _cmd_view(self, ctx: commands.Context, args: tuple[str, ...]):
        if not args:
            picked = await self._pick_report(ctx, usage="Use `!chess view <report_id>` to replay a finished game — or pick one below.",
                                             placeholder="Replay…")
            if picked is None:
                return
            args = (picked,)
        try:
            report_id = int(args[0])
        except ValueError:
            await send_ephemeral(ctx, embed=emb("❌ Invalid", "Report id must be a number.", C_RED))
            return
        report = await load_chess_report(report_id)
        if report is None:
            await send_ephemeral(ctx, embed=emb("❌ Not Found", f"No chess game with report id `{report_id}`.", C_RED))
            return

        winner_id = report["winner_id"]
        bot_user = self.bot.user if self.bot is not None else None
        # Prefer PGN-header names (always accurate, including the engine
        # label "Sub-Maia/Maia/Stockfish (N Elo)" for bot wins) over
        # guild.get_member (often misses without the privileged members
        # intent).
        pgn_white, pgn_black = _names_from_pgn(report.get("pgn", ""))
        if winner_id is None:
            outcome_line = f"Draw ({report['result']})"
        else:
            if bot_user is not None and winner_id == bot_user.id:
                # Bot won — use whichever PGN header corresponds to the bot.
                winner_name = (
                    pgn_black if winner_id == report["black_id"] else pgn_white
                ) or "Bot"
            else:
                if winner_id == report["white_id"] and pgn_white:
                    winner_name = pgn_white
                elif winner_id == report["black_id"] and pgn_black:
                    winner_name = pgn_black
                else:
                    winner_name = _player_display_name(ctx.guild, winner_id, str(winner_id))
            color_label = "White" if winner_id == report["white_id"] else "Black"
            outcome_line = f"{color_label} ({winner_name}) wins ({report['result']})"

        try:
            board = chess.Board(fen=report["final_fen"])
        except Exception:
            board = chess_engine.new_board()
        file = None
        try:
            ps, th = equipped_cosmetics(ctx.author.id)
            png = chess_render.render_board_png(
                board, orientation=chess.WHITE, piece_set=ps, theme=th,
            )
            file = discord.File(io.BytesIO(png), filename=BOARD_IMG_FILENAME)
        except RuntimeError as e:
            logging.warning(f"chess render unavailable in view: {e}")

        movetext = _movetext_only(report["pgn"])
        pgn_block = f"```pgn\n{movetext}\n```"
        # Embeds cap description at 4096 chars; trim if needed. Budget leaves
        # headroom for the outcome line, analysis block, and links below.
        if len(pgn_block) > 3300:
            pgn_block = f"```pgn\n{movetext[:3100]}\n... (truncated)```"
        pgn_hint = f"\n*Full PGN: `!chess pgn {report_id}`*"
        links = _analysis_links(report["pgn"])
        links_line = f"\n{links}" if links else ""
        analysis_block = chess_analysis.format_analysis_lines(
            report.get("analysis"),
            pgn_white or str(report["white_id"]),
            pgn_black or str(report["black_id"]),
        )
        analysis_section = f"\n\n{analysis_block}" if analysis_block else ""
        desc = f"{outcome_line}{analysis_section}\n\n{pgn_block}{pgn_hint}{links_line}"
        e = emb(f"♟️ Chess Game #{report_id}", desc, C_GREY)
        if file is not None:
            # Attach as top-level file so the board renders outside the embed
            # frame (larger inline display).
            await send_ephemeral(ctx, embed=e, file=file)
        else:
            await send_ephemeral(ctx, embed=e)

    # ── !chess pgn <report_id>: full headered PGN for lichess import ─────────
    async def _cmd_pgn(self, ctx: commands.Context, args: tuple[str, ...]):
        if not args:
            picked = await self._pick_report(ctx, usage="Use `!chess pgn <report_id>` to get the full headered PGN — or pick one below.",
                                             placeholder="PGN of…")
            if picked is None:
                return
            args = (picked,)
        try:
            report_id = int(args[0])
        except ValueError:
            await send_ephemeral(ctx, embed=emb("❌ Invalid", "Report id must be a number.", C_RED))
            return
        report = await load_chess_report(report_id)
        if report is None:
            await send_ephemeral(ctx, embed=emb("❌ Not Found", f"No chess game with report id `{report_id}`.", C_RED))
            return

        links = _analysis_links(report["pgn"])
        links_line = f"\n{links}" if links else ""
        pgn_block = f"```pgn\n{report['pgn']}\n```"
        if len(pgn_block) + len(links_line) > 3900:
            # PGN too long for an embed code block; fall back to a file attachment.
            file = discord.File(io.BytesIO(report["pgn"].encode("utf-8")), filename=f"chess_{report_id}.pgn")
            await send_ephemeral(
                ctx,
                embed=emb(f"♟️ Chess Game #{report_id} — PGN", f"Full PGN attached (too long for embed).{links_line}", C_GREY),
                file=file,
            )
        else:
            await send_ephemeral(ctx, embed=emb(f"♟️ Chess Game #{report_id} — PGN", f"{pgn_block}{links_line}", C_GREY))

    # ── !chess shop: unlock piece sets / board colors with chess Elo ────────
    async def _cmd_shop(self, ctx: commands.Context, args: tuple[str, ...]):
        """Chess cosmetics, priced in spendable chess Elo (lifetime
        total_elo_defeated minus what's already been spent here). Unlocks
        are permanent and global."""
        uid = ctx.author.id

        if not args:
            balance = chess_elo_balance(uid)
            _, lifetime = chess_ranks(uid)
            lines = [
                "Unlock piece sets and board colors with the chess Elo you've "
                "beaten out of the bot (`!chessbot <elo>`). Spending never lowers "
                f"your {RANK_TOTAL_EMOJI} rank.",
                "",
                f"Your spendable Elo: **{balance:,} {RANK_TOTAL_EMOJI}**"
                + (f" (lifetime {lifetime:,})" if lifetime else ""),
                "",
                "**Piece sets**",
            ]
            i = 0
            for section_items in (PIECE_SET_ITEMS, BOARD_ITEMS):
                for it in section_items:
                    i += 1
                    if it["cost"] == 0:
                        lines.append(f"**{i}.** {it['name']} — ✅ default")
                    elif has_chess_unlock(uid, it["id"]):
                        lines.append(f"**{i}.** {it['name']} — ✅ **Owned**")
                    elif not elo_requirement_met(uid, it):
                        lines.append(
                            f"~~**{i}.** {it['name']} — **{it['cost']:,} {RANK_TOTAL_EMOJI}**~~ "
                            f"🔒 **Beat a {it['req_max_elo']:,}+ Elo bot**"
                        )
                    else:
                        lines.append(
                            f"**{i}.** {it['name']} — **{it['cost']:,} {RANK_TOTAL_EMOJI}**"
                        )
                if section_items is PIECE_SET_ITEMS:
                    lines.append("")
                    lines.append("**Board colors**")
            lines.append("")
            lines.append(
                "Buy with `!chess shop buy <number or name>` · "
                "preview with `!chess shop view <number or name>`."
            )
            await send_ephemeral(ctx, embed=emb("♟️ Chess Shop", "\n".join(lines), C_PURPLE))
            # The items in reach, as a dropdown — the pick runs the typed buy.
            buyable = [it for it in CHESS_SHOP_ITEMS
                       if it["cost"] > 0 and not has_chess_unlock(uid, it["id"]) and elo_requirement_met(uid, it)]
            if buyable and ctx.guild is not None:
                picked = await pick_from_list(
                    ctx, title="♟️ Unlock", description=f"Pick an item to unlock — you have **{chess_elo_balance(uid):,} {RANK_TOTAL_EMOJI}** to spend.",
                    options=[(f"{it['name']} — {it['cost']:,} Elo", it["name"]) for it in buyable], placeholder="Unlock…", multi=False,
                )
                if picked:
                    await self._cmd_shop(ctx, ("buy", picked[0]))
            return

        if args[0].lower() in ("view", "preview") and len(args) >= 2:
            item = find_chess_item(" ".join(args[1:]))
            if item is None:
                await ctx.send(embed=emb(
                    "❌ Unknown Item",
                    f"Pick a number between 1 and {len(CHESS_SHOP_ITEMS)}, or an item name (see `!chess shop`).",
                    C_RED,
                ))
                return
            await self._send_shop_preview(ctx, item)
            return

        if args[0].lower() != "buy" or len(args) < 2:
            await ctx.send(embed=emb(
                "♟️ Chess Shop",
                "Usage: `!chess shop` to browse, `!chess shop buy <number or name>` to unlock, "
                "`!chess shop view <number or name>` to preview.",
                C_PURPLE,
            ))
            return

        item = find_chess_item(" ".join(args[1:]))
        if item is None:
            await ctx.send(embed=emb(
                "❌ Unknown Item",
                f"Pick a number between 1 and {len(CHESS_SHOP_ITEMS)}, or an item name (see `!chess shop`).",
                C_RED,
            ))
            return
        if item["cost"] == 0 or has_chess_unlock(uid, item["id"]):
            await ctx.send(embed=emb("♟️ Already Yours", f"You already have **{item['name']}**.", C_PURPLE))
            return

        if not elo_requirement_met(uid, item):
            await ctx.send(embed=emb(
                "🔒 Elo Locked",
                f"**{item['name']}** unlocks after you've beaten a "
                f"**{item['req_max_elo']:,}+ Elo** bot at least once "
                f"(`!chessbot <elo>`). Spendable Elo alone isn't enough.",
                C_RED,
            ))
            return

        cost = 0 if uid in state.godmode_users else item["cost"]
        kind = "piece set" if item in PIECE_SET_ITEMS else "board color"
        if chess_elo_balance(uid) < cost:
            await ctx.send(embed=emb(
                "💸 Not Enough Elo",
                f"**{item['name']}** costs **{cost:,} {RANK_TOTAL_EMOJI}** — you have "
                f"**{chess_elo_balance(uid):,}**. Beat the chess bot (`!chessbot <elo>`) to earn more.",
                C_RED,
            ))
            return
        if not await confirm_prompt(
            ctx,
            title="♟️ Unlock Chess Item",
            description=(
                f"Unlock the **{item['name']}** {kind} permanently?\n"
                f"**Cost:** {cost:,} {RANK_TOTAL_EMOJI} spendable chess Elo"
            ),
            payer=ctx.author,
        ):
            return

        # Gate-and-claim runs synchronously after the confirm await: the
        # owned re-check covers drift during the wait, and spend_chess_elo's
        # balance check + deduction has no await between them, so a second
        # concurrent buy sees the spent Elo / the unlock and bails instead
        # of double-charging (see AGENTS.md on per-user command races).
        if has_chess_unlock(uid, item["id"]):
            await ctx.send(embed=emb("♟️ Already Yours", f"You already have **{item['name']}**.", C_PURPLE))
            return
        if not spend_chess_elo(uid, cost):
            await ctx.send(embed=emb(
                "💸 Not Enough Elo",
                f"You no longer have **{cost:,} {RANK_TOTAL_EMOJI}** spendable.",
                C_RED,
            ))
            return
        state.chess_unlocks.setdefault(uid, set()).add(item["id"])
        try:
            await save_chess_user_stats(uid)
            await save_chess_unlock(uid, item["id"])
        except Exception:
            state.chess_unlocks.get(uid, set()).discard(item["id"])
            refund_chess_elo(uid, cost)
            raise
        await ctx.send(embed=emb(
            "♟️ Unlocked",
            f"The **{item['name']}** {kind} is yours forever — "
            f"**{chess_elo_balance(uid):,} {RANK_TOTAL_EMOJI}** spendable Elo left. "
            f"Equip it with `!chess {item['name'].lower()}`.",
            C_GREEN,
        ))

    # A developed position that shows every piece type on both square
    # colors — what the gallery used to showcase the sets. The lastmove
    # squares (g1→f3) also show off the board theme's move tint.
    _PREVIEW_FEN = "r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/2N2N2/PPPP1PPP/R1BQK2R w KQkq - 6 5"

    async def _send_shop_preview(self, ctx: commands.Context, item: dict):
        """Render a sample board for a shop item, combined with the user's
        currently equipped item in the other slot — so the preview shows
        exactly what they'd get."""
        uid = ctx.author.id
        eq_pieces, eq_board = equipped_cosmetics(uid)
        if item in PIECE_SET_ITEMS:
            kind, piece_set, theme = "piece set", item["key"], eq_board
        else:
            kind, piece_set, theme = "board color", eq_pieces, item["key"]
        try:
            png = chess_render.render_board_png(
                chess.Board(self._PREVIEW_FEN),
                last_move=chess.Move.from_uci("g1f3"),
                piece_set=piece_set, theme=theme,
            )
        except RuntimeError as e:
            await ctx.send(embed=emb("❌ Render Failed", f"Couldn't render preview: {e}", C_RED))
            return

        if item["cost"] == 0:
            status = "Default — everyone has it."
        elif has_chess_unlock(uid, item["id"]):
            status = f"✅ Owned — equip with `!chess {item['name'].lower()}`."
        elif not elo_requirement_met(uid, item):
            status = (
                f"~~**{item['cost']:,} {RANK_TOTAL_EMOJI}**~~ "
                f"🔒 Beat a {item['req_max_elo']:,}+ Elo bot first."
            )
        else:
            status = (
                f"**{item['cost']:,} {RANK_TOTAL_EMOJI}** — "
                f"`!chess shop buy {item['name'].lower()}` to unlock."
            )
        other = (
            f"your equipped board ({eq_board})" if kind == "piece set"
            else f"your equipped pieces ({eq_pieces})"
        )
        preview_embed = emb(
            f"♟️ Preview — {item['name']} ({kind})",
            f"{status}\nShown with {other}.",
            C_PURPLE,
        )
        preview_embed.set_image(url=f"attachment://{BOARD_IMG_FILENAME}")
        await ctx.send(
            embed=preview_embed,
            file=discord.File(io.BytesIO(png), filename=BOARD_IMG_FILENAME),
        )

    # ── !chess inventory: owned + equipped cosmetics ────────────────────────
    async def _cmd_inventory(self, ctx: commands.Context):
        uid = ctx.author.id
        eq_pieces, eq_board = equipped_cosmetics(uid)
        lines = [
            f"Spendable chess Elo: **{chess_elo_balance(uid):,} {RANK_TOTAL_EMOJI}**",
            "",
            "**Piece sets**",
        ]
        for section_items, equipped_key in (
            (PIECE_SET_ITEMS, eq_pieces), (BOARD_ITEMS, eq_board),
        ):
            for it in section_items:
                if it["key"] == equipped_key:
                    lines.append(f"✦ **{it['name']}** — equipped")
                elif has_chess_unlock(uid, it["id"]):
                    lines.append(f"✅ {it['name']}")
                else:
                    gate = (
                        f" · beat a {it['req_max_elo']:,}+ Elo bot"
                        if not elo_requirement_met(uid, it) else ""
                    )
                    lines.append(f"🔒 {it['name']} — {it['cost']:,} {RANK_TOTAL_EMOJI}{gate}")
            if section_items is PIECE_SET_ITEMS:
                lines.append("")
                lines.append("**Board colors**")
        lines.append("")
        lines.append("Change what's equipped below, or type `!chess <name>` · unlock more in `!chess shop`.")

        async def _ephemeral(c, **kwargs):
            return await send_ephemeral(c, **kwargs)
        await send_with_menu(self.bot, ctx, _equip_menu(uid, eq_pieces, eq_board), send=_ephemeral,
                             embed=emb("♟️ Chess Inventory", "\n".join(lines), C_BLUE))

    # ── !chess <item name>: equip an owned piece set / board color ──────────
    async def _cmd_equip(self, ctx: commands.Context, item: dict):
        uid = ctx.author.id
        kind = "piece set" if item in PIECE_SET_ITEMS else "board color"
        if not has_chess_unlock(uid, item["id"]):
            await send_ephemeral(ctx, embed=emb(
                "🔒 Not Unlocked",
                f"The **{item['name']}** {kind} costs **{item['cost']:,} {RANK_TOTAL_EMOJI}** "
                f"chess Elo — unlock it with `!chess shop buy {item['name'].lower()}`.",
                C_RED,
            ))
            return
        slot = "pieces" if item in PIECE_SET_ITEMS else "board"
        row = state.chess_equipped.setdefault(uid, {})
        if row.get(slot, None) == item["key"] or (
            not row.get(slot) and item["cost"] == 0
        ):
            await send_ephemeral(ctx, embed=emb(
                "♟️ Already Equipped", f"**{item['name']}** is already your {kind}.", C_BLUE,
            ))
            return
        row.setdefault("pieces", chess_render.DEFAULT_PIECE_SET)
        row.setdefault("board", chess_render.DEFAULT_BOARD_THEME)
        row[slot] = item["key"]
        await save_chess_equipped(uid)
        await send_ephemeral(ctx, embed=emb(
            "♟️ Equipped",
            f"**{item['name']}** is now your {kind} — your boards render with it "
            "from the next move on.",
            C_GREEN,
        ))

    # ── !chess (no args) / !chess help: show the chess command menu ─────────
    async def _cmd_help(self, ctx: commands.Context):
        desc = (
            "**Game commands**\n"
            "`!chess @user [wager]` — Play another player. Optional wager in 🪙; winner takes the pot.\n"
            f"`!chessbot <elo>` — Play the bot at that strength ({chess_bot.ELO_MIN}–{chess_bot.ELO_MAX}: Sub-Maia, Maia, Stockfish).\n"
            "`!chessbot` — Your bot ladder: monthly free-ticket progress, suggested next Elo, first-win bonuses.\n"
            "`!stop` — Forfeit the game (run it inside the game's thread). Wager goes to the opponent.\n"
            "\n"
            "**Replay finished games**\n"
            "`!chess view <id>` — Show the game outcome, final position image, and movetext.\n"
            "`!chess pgn <id>` — Full headered PGN (paste into [lichess.org/paste](https://lichess.org/paste) for analysis).\n"
            "\n"
            "**Shop & cosmetics**\n"
            f"`!chess shop` — Unlock piece sets & board colors with the chess Elo you've earned ({RANK_TOTAL_EMOJI}).\n"
            "`!chess inventory` — See what you own and what's equipped.\n"
            "`!chess <name>` — Equip an owned piece set or board color (e.g. `!chess wood`, `!chess blue`).\n"
            "\n"
            "**Notation**\n"
            "SAN (`Nf3`, `O-O`, `Qxh4#`) or UCI (`g1f3`, `e1g1`, `d8h4`). Both work everywhere. "
            "`!chess notation` links guides to reading and writing it."
        )

        async def _ephemeral(c, **kwargs):
            return await send_ephemeral(c, **kwargs)
        await send_with_menu(self.bot, ctx, _chess_menu(), send=_ephemeral,
                             embed=emb("♟️ Chess — Commands", desc, C_BLUE))

    # ── !move ───────────────────────────────────────────────────────────────
    @commands.command(name="move",
                      help="Make a chess move in SAN or UCI (e4, Nf3, e2e4) in the active game; typing the move alone also works",
                      usage="<move>")
    async def cmd_move_chess(self, ctx: commands.Context, *args):
        cid = ctx.channel.id
        uid = ctx.author.id

        asyncio.create_task(_delete_after(ctx.message))

        if cid not in state.active_chess_games:
            err = await ctx.send("No active chess game here. Start one with `!chess @user [amount]` (PvP) or `!chessbot [elo]` (vs the bot) — each game plays out in its own thread.")
            asyncio.create_task(_delete_after(err))
            return

        game = state.active_chess_games[cid]
        if uid != game["current_id"]:
            opponent_id = game["current_id"]
            opp = ctx.guild.get_member(opponent_id) if ctx.guild else None
            err = await ctx.send(embed=emb("⏳ Not Your Turn", f"Waiting for {opp.mention if opp else 'opponent'}.", C_GOLD))
            asyncio.create_task(_delete_after(err))
            return

        if not args:
            err = await ctx.send("Usage: `!move <move>` (e.g. `!move e4`, `!move Nf3`, `!move e2e4`). Or just type the move directly in a chess channel.")
            asyncio.create_task(_delete_after(err))
            return

        move_str = " ".join(args).strip()
        applied, err_msg = await self._apply_human_move(
            ctx.channel, ctx.guild, ctx.author, move_str,
        )
        if not applied and err_msg is not None:
            err = await ctx.send(embed=emb("❌ Invalid Move", err_msg, C_RED))
            asyncio.create_task(_delete_after(err))

    async def _apply_human_move(
        self, channel: discord.abc.Messageable, guild: discord.Guild | None,
        author, move_str: str,
    ) -> tuple[bool, str | None]:
        """Validate + apply a human move. Returns (applied, error_message).

        applied=False, err=str: parse/illegal — caller decides whether to surface.
        applied=False, err=None: state-precondition failure (no game, wrong turn).
        applied=True, err=None: move applied; board re-rendered; bot reply
            scheduled if applicable.
        """
        cid = channel.id
        uid = author.id

        if cid not in state.active_chess_games:
            return False, None
        game = state.active_chess_games[cid]
        if uid != game["current_id"]:
            return False, None

        board = chess_engine.board_from_fen(game["fen"])
        move, err_msg = chess_engine.try_move(board, move_str)
        if move is None:
            return False, err_msg or "Invalid move."

        # Gate-and-claim: flip current_id synchronously BEFORE any await.
        prior_current = game["current_id"]
        prior_fen = game["fen"]
        prior_pgn = game["pgn"]
        prior_last_move = game["last_move"]

        capture_phrase = chess_engine.describe_capture(board, move)
        san = chess_engine.push_with_san(board, move)
        new_fen = board.fen()
        new_pgn = _append_san_to_pgn(game["pgn"], san)
        mover_name = author.display_name

        opponent_id = game["black_id"] if uid == game["white_id"] else game["white_id"]

        last_move_text = f"{mover_name} played {san}"
        if capture_phrase:
            last_move_text += f" — {capture_phrase}"
        game["fen"] = new_fen
        game["pgn"] = new_pgn
        game["current_id"] = opponent_id
        game["last_move"] = last_move_text
        # Snapshot timing fields so rollback on save failure restores them
        # alongside the position state.
        prior_turn_started = game.get("turn_started_at")
        prior_white_secs = game.get("white_seconds", 0)
        prior_black_secs = game.get("black_seconds", 0)
        _record_turn_time(game, uid)

        # Game-over detection before persistence — if the move ended the game we
        # delete the row and insert a report instead of upserting.
        repetition = _bump_position_count(game, board)
        result, reason = chess_engine.game_over_info(board)
        if result is None and repetition:
            # game_over_info can't see repetition (FEN-only board); the draw
            # path in _finalize_game handles a None winner correctly.
            result, reason = "1/2-1/2", "threefold repetition"
        if result is not None:
            await self._finalize_game(channel, cid, game, board, result, reason, mover_name=mover_name, san=san)
            return True, None

        try:
            await save_chess_game(cid)
        except Exception as e:
            # Rollback state on save failure so the user can retry.
            game["fen"] = prior_fen
            game["pgn"] = prior_pgn
            game["current_id"] = prior_current
            game["last_move"] = prior_last_move
            game["turn_started_at"] = prior_turn_started
            game["white_seconds"] = prior_white_secs
            game["black_seconds"] = prior_black_secs
            game["position_counts"][_position_key(board)] -= 1
            logging.error(f"chess save_chess_game failed: {e}", exc_info=True)
            err = await channel.send(embed=emb("❌ Save Failed", "Couldn't save the move. Try again.", C_RED), silent=True)
            asyncio.create_task(_delete_after(err))
            return False, None

        await self._render_and_bump_after_move(channel, cid, game, board, opponent_id)

        # If the next player is the bot, fire Stockfish's reply as a background
        # task so this !move handler returns promptly.
        bot_user = self.bot.user if self.bot is not None else None
        if bot_user is not None and opponent_id == bot_user.id:
            asyncio.create_task(self._play_bot_reply(channel, cid))
        return True, None

    # ── thread-delete cleanup: a deleted game thread must not strand its game ─
    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        """A mod deleting a game thread would otherwise leave the game row
        (and any escrowed wagers) stranded forever — there'd be no channel
        left to type `!stop` in. Refund the stakes and drop the game."""
        game = state.active_chess_games.pop(thread.id, None)
        if game is None:
            return
        amount = int(game.get("amount", 0) or 0)
        if amount > 0 and game.get("white_id") and game.get("black_id"):
            await add_balance(game["white_id"], amount)
            await add_balance(game["black_id"], amount)
        try:
            await delete_chess_game(thread.id)
        except Exception as e:
            logging.error(f"chess delete_chess_game (thread delete) failed: {e}", exc_info=True)
        logging.info(f"chess: cancelled game in deleted thread {thread.id}")

    # ── self-cleaning chess channels (src/games/chess_lobby.py) ─────────────
    @commands.Cog.listener()
    async def on_ready(self):
        # on_ready re-fires on reconnects; the refresh is idempotent.
        import src.persistence as _pkg
        await _pkg.init_done.wait()
        for gid_str, cfg in list(state.guild_settings.items()):
            if clean_channel_ids(cfg):
                try:
                    await refresh_chess_channels(self.bot, int(gid_str))
                except Exception:
                    logging.exception("[chess-clean] refresh failed for guild %s", gid_str)

    @commands.Cog.listener("on_message")
    async def sweep_clean_channel(self, message: discord.Message):
        if message.guild is None:
            return
        cfg = state.guild_settings.get(str(message.guild.id))
        if cfg and message.channel.id in clean_channel_ids(cfg):
            asyncio.create_task(sweep_later(message))

    # ── bare-move listener: accept `e4` as shorthand for `!move e4` ──────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Fast-path bail conditions — order is critical for perf since every
        # channel message hits this listener.
        if message.author.bot:
            return
        if not message.guild:
            return
        content = (message.content or "").strip()
        if not content or content.startswith("!") or len(content) > 10:
            return
        game = state.active_chess_games.get(message.channel.id)
        if game is None or message.author.id != game.get("current_id"):
            return
        # Restrict to configured chess channels only — without this, plain text
        # like "e4" in any channel with an active game would consume chat.
        # Game threads qualify via their parent: games live in threads under
        # a chess channel.
        cfg = get_guild_cfg(message.guild.id) or {}
        chess_channels = cfg.get("chess_channels", []) or cfg.get("game_channels", [])
        if (
            chess_channels
            and message.channel.id not in chess_channels
            and getattr(message.channel, "parent_id", None) not in chess_channels
        ):
            return

        board = chess_engine.board_from_fen(game["fen"])
        move, _err = chess_engine.try_move(board, content)
        if move is None:
            return  # silently ignore non-move text

        # Delete the trigger message before applying so the channel stays clean
        # even if the apply takes a moment (board render + DB save).
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden):
            pass

        await self._apply_human_move(
            message.channel, message.guild, message.author, content,
        )

    async def _render_and_bump_after_move(
        self, channel: discord.abc.Messageable, cid: int, game: dict,
        board: chess.Board, opponent_id: int,
    ):
        """Render the new board, bump it to the bottom, persist the new msg id."""
        bot_user = self.bot.user if self.bot is not None else None
        # POV follows the next player, but cosmetics stay the human's when
        # the next player is the bot — otherwise a bot game's board would
        # alternate styles every move.
        cosmetics_uid = opponent_id
        if bot_user is not None and opponent_id == bot_user.id:
            cosmetics_uid = (
                game.get("white_id") if game.get("black_id") == opponent_id
                else game.get("black_id")
            )
        file = _render_file_for_game(
            game, orientation_for_uid=opponent_id, cosmetics_uid=cosmetics_uid,
        )
        guild = channel.guild if hasattr(channel, "guild") else None
        next_player = guild.get_member(opponent_id) if guild is not None else None
        # turn_name feeds the trailing "@X's turn!" line — plain text for the
        # engine (no 🤖/bold: it reads as the thread preview); next_mention is
        # the embed's dressed-up version.
        if bot_user is not None and opponent_id == bot_user.id:
            elo = game.get("elo", chess_bot.ELO_DEFAULT)
            turn_name = chess_bot.engine_name_with_elo(elo)
            next_mention = f"🤖 **{turn_name}**"
        else:
            turn_name = next_player.mention if next_player else "Next player"
            next_mention = turn_name
            if next_player is not None:
                next_mention += _badge_suffix(opponent_id)
        check_note = " — **check!**" if board.is_check() else ""
        desc = (
            f"{next_mention}'s turn{check_note}. Type your move (e.g. `e4`, `Nf3`, `O-O`, `e2e4`) or `!move <move>`\n\n"
            f"**Last move:** {game['last_move']}"
            f"{_captures_block(game)}"
        )
        # Every move posts an "@X's turn!" line after the board so the thread
        # preview reads whose turn it is. In PvP it pings the next (human)
        # player, who isn't the one who just moved — that notification is the
        # point, and it must ride in message content (embed mentions never
        # notify). Bot games send the line silent: the lone human just moved
        # (or the engine is about to).
        ping_next = (
            bot_user is None or opponent_id != bot_user.id
        ) and "elo" not in game and next_player is not None
        turn_content = f"{turn_name}'s turn!"
        if file is not None:
            await _bump_board(channel, game, _board_embed("♟️ Chess", desc, C_BLUE), file=file, turn_content=turn_content, ping=ping_next)
        else:
            await _bump_board(channel, game, emb("♟️ Chess", desc, C_BLUE), turn_content=turn_content, ping=ping_next)
        # Bumping reassigned board_msg_id; persist so a restart hits the right message.
        try:
            await save_chess_game(cid)
        except Exception as e:
            logging.error(f"chess save_chess_game (bump persist) failed: {e}", exc_info=True)

    async def _play_bot_reply(self, channel: discord.abc.Messageable, cid: int):
        """Stockfish plays the next move. Runs as a background task so the
        user's !move handler returns immediately."""
        game = state.active_chess_games.get(cid)
        if game is None:
            # User resigned via !stop between their move and ours.
            return
        bot_user = self.bot.user if self.bot is not None else None
        if bot_user is None or game.get("current_id") != bot_user.id:
            return

        elo = game.get("elo", chess_bot.ELO_DEFAULT)
        bot_name = chess_bot.engine_name_with_elo(elo)

        try:
            move = await chess_bot.pick_move(game["fen"], elo)
        except Exception as e:
            logging.error(f"chess engine pick_move failed: {e}", exc_info=True)
            await channel.send(embed=emb(
                "❌ Chess Engine Error",
                "The chess engine failed to respond. Use `!stop` to end the game.",
                C_RED,
            ), silent=True)
            return

        # Re-fetch in case state changed during pick_move (~500ms+).
        game = state.active_chess_games.get(cid)
        if game is None or game.get("current_id") != bot_user.id:
            return

        board = chess_engine.board_from_fen(game["fen"])
        if move not in board.legal_moves:
            # Stockfish returned a move that doesn't apply to current FEN. State drifted.
            logging.error(f"stockfish move {move} illegal for fen {game['fen']}")
            return

        capture_phrase = chess_engine.describe_capture(board, move)
        san = chess_engine.push_with_san(board, move)
        game["fen"] = board.fen()
        game["pgn"] = _append_san_to_pgn(game["pgn"], san)
        game["current_id"] = game["white_id"]  # bot is always black in v1
        last_move_text = f"{bot_name} played {san}"
        if capture_phrase:
            last_move_text += f" — {capture_phrase}"
        game["last_move"] = last_move_text
        # The bot is black in v1; record the time it just spent thinking.
        _record_turn_time(game, bot_user.id)

        repetition = _bump_position_count(game, board)
        result, reason = chess_engine.game_over_info(board)
        if result is None and repetition:
            result, reason = "1/2-1/2", "threefold repetition"
        if result is not None:
            await self._finalize_game(channel, cid, game, board, result, reason, mover_name=bot_name, san=san)
            return

        try:
            await save_chess_game(cid)
        except Exception as e:
            logging.error(f"chess save_chess_game (bot reply) failed: {e}", exc_info=True)
            # Don't roll back — the move is legal and applied; we just lost the save.
            # Next user move will save the combined state.

        await self._render_and_bump_after_move(channel, cid, game, board, game["white_id"])

    async def _finalize_game(
        self, channel: discord.abc.Messageable, cid: int, game: dict,
        board: chess.Board, result: str, reason: str | None,
        *, mover_name: str, san: str,
    ):
        # Patch PGN's Result header to the final outcome before persisting the report.
        final_pgn = game["pgn"].replace('[Result "*"]', f'[Result "{result}"]')
        game["pgn"] = final_pgn

        winner_color = chess_engine.winner_color(board)
        if winner_color is None:
            winner_id = None
        else:
            winner_id = game["white_id"] if winner_color else game["black_id"]

        amount = int(game.get("amount", 0))
        guild = channel.guild if hasattr(channel, "guild") else None
        gid = guild.id if guild is not None else None
        bot_user = self.bot.user if self.bot is not None else None

        payout_line = ""
        if amount > 0:
            if winner_id is None:
                # Draw — refund both players.
                await add_balance(game["white_id"], amount)
                await add_balance(game["black_id"], amount)
                payout_line = f" Both players get {amount:,} 🪙 back."
            else:
                winnings = amount * 2
                await add_balance(winner_id, winnings)
                loser_id = game["black_id"] if winner_id == game["white_id"] else game["white_id"]
                await record_gambling_event(gid, winner_id, gained=amount)
                await record_gambling_event(gid, loser_id, lost=amount)
                payout_line = f" Winner takes {winnings:,} 🪙."

        try:
            report_id = await save_chess_report(
                guild_id=gid,
                channel_id=cid,
                white_id=game["white_id"],
                black_id=game["black_id"],
                winner_id=winner_id,
                result=result,
                pgn=final_pgn,
                final_fen=board.fen(),
                elo=game.get("elo"),
            )
        except Exception as e:
            logging.error(f"chess save_chess_report failed: {e}", exc_info=True)
            report_id = None

        try:
            await delete_chess_game(cid)
        except Exception as e:
            logging.error(f"chess delete_chess_game failed: {e}", exc_info=True)
        state.active_chess_games.pop(cid, None)

        if winner_id is None:
            headline = f"Draw by {reason}." if reason else "Draw."
            color = C_GOLD
            winner_name = None
        else:
            if bot_user is not None and winner_id == bot_user.id:
                # Bot winner — guild.get_member often returns None for the bot
                # itself, so use the engine-and-Elo label instead of the raw uid.
                elo = game.get("elo", chess_bot.ELO_DEFAULT)
                winner_name = chess_bot.engine_name_with_elo(elo)
            else:
                # Prefer the name embedded in the PGN headers at game-start
                # (always accurate) over guild.get_member (often misses without
                # the privileged members intent).
                pgn_white, pgn_black = _names_from_pgn(game.get("pgn", ""))
                if winner_id == game["white_id"] and pgn_white:
                    winner_name = pgn_white
                elif winner_id == game["black_id"] and pgn_black:
                    winner_name = pgn_black
                else:
                    winner_name = _player_display_name(guild, winner_id, str(winner_id))
            headline = f"{winner_name} wins by {reason}." if reason else f"{winner_name} wins."
            color = C_GREEN

            # Bot-defeat bounty: when a human beats Stockfish, pay out per new
            # Elo point gained today over the user's daily highwater (split rate
            # — see bot_chess_rewards._payout_for_range).
            # No-ops when winner is the bot, when it's PvP (no "elo" key), or
            # when this elo doesn't exceed today's highwater.
            if (
                bot_user is not None
                and winner_id != bot_user.id
                and "elo" in game
            ):
                bot_elo = int(game.get("elo", 0) or 0)
                try:
                    bounty, record_broken, first_bonus = await award_bot_defeat(
                        user_id=winner_id, guild_id=gid,
                        holder_name=winner_name, bot_elo=bot_elo,
                    )
                    if bounty > 0:
                        payout_line += f" **+{bounty:,} 🪙** for defeating a {bot_elo}-Elo bot today."
                    if first_bonus > 0:
                        payout_line += (
                            f" 🎉 First-ever win at **{bot_elo} Elo**: "
                            f"**+{first_bonus:,} 🪙** bonus!"
                        )
                    if record_broken:
                        asyncio.create_task(
                            announce_record(channel, _BOT_CHESS_RECORD, winner_name, bot_elo, holder_id=winner_id)
                        )
                except Exception as e:
                    logging.error(f"bot_chess_rewards.award_bot_defeat failed: {e}", exc_info=True)

            # Free monthly lottery ticket(s) for beating a 600+ Elo bot — the
            # cog tops the winner up to the per-lottery ceiling (2, shared
            # across all servers) and grants nothing for PvP or sub-600 wins. A bot
            # game with no bot_user reference can't confirm the winner is
            # human, so skip.
            is_human_win = (
                bot_user is not None and winner_id != bot_user.id
            ) or (bot_user is None and "elo" not in game)
            get_cog = getattr(self.bot, "get_cog", None)
            lottery_cog = get_cog("LotteryCog") if get_cog else None
            if lottery_cog is not None and guild is not None and is_human_win:
                ticket_elo = int(game["elo"]) if "elo" in game else None
                try:
                    free_tickets = await lottery_cog.award_chess_tickets(
                        guild, winner_id, ticket_elo,
                    )
                    if free_tickets == 1:
                        payout_line += " 🎟️ **+1** free lottery ticket (monthly chess bonus)."
                    elif free_tickets > 1:
                        payout_line += f" 🎟️ **+{free_tickets}** free lottery tickets (monthly chess bonus)."
                except Exception as e:
                    logging.error(f"lottery award_chess_tickets failed: {e}", exc_info=True)

        # Head-to-head line. PvP uses the all-time pairwise record; bot games
        # use the per-Elo record so a 0-3 vs Sub-Maia 400 doesn't pollute the
        # 5-1 vs Maia 1500 record.
        h2h_line = ""
        is_pvp = "elo" not in game and (
            bot_user is None
            or (game["white_id"] != bot_user.id and game["black_id"] != bot_user.id)
        )
        if is_pvp:
            try:
                white_id = game["white_id"]
                black_id = game["black_id"]
                h2h = await load_head_to_head(white_id, black_id)
                pgn_white, pgn_black = _names_from_pgn(game.get("pgn", ""))
                white_name = pgn_white or _player_display_name(guild, white_id, str(white_id))
                black_name = pgn_black or _player_display_name(guild, black_id, str(black_id))
                h2h_line = (
                    f"\n\n**Head-to-head:** {white_name} {h2h['wins_a']} – "
                    f"{h2h['wins_b']} {black_name}"
                    + (f" ({h2h['draws']} draws)" if h2h['draws'] else "")
                )
            except Exception as e:
                logging.error(f"chess head-to-head load failed: {e}", exc_info=True)

            # chess_pvp_wins record: count this user's all-time PvP wins in
            # this guild and try to set the record. Excludes bot games.
            if winner_id is not None and gid is not None and bot_user is not None:
                try:
                    wins = await count_pvp_wins_in_guild(winner_id, gid, bot_user.id)
                    set_new = await try_set_record(
                        gid, "chess_pvp_wins", wins, winner_id, winner_name,
                    )
                    if set_new:
                        asyncio.create_task(
                            announce_record(channel, "chess_pvp_wins", winner_name, wins, holder_id=winner_id)
                        )
                except Exception as e:
                    logging.error(f"chess_pvp_wins record update failed: {e}", exc_info=True)
        elif bot_user is not None and "elo" in game:
            # Bot game: show user's per-Elo record vs the bot.
            try:
                bot_elo = game["elo"]
                human_id = (
                    game["white_id"] if game["white_id"] != bot_user.id
                    else game["black_id"]
                )
                pgn_white, pgn_black = _names_from_pgn(game.get("pgn", ""))
                human_name = (
                    pgn_white if human_id == game["white_id"] else pgn_black
                ) or _player_display_name(guild, human_id, str(human_id))
                bot_label = chess_bot.engine_name_with_elo(bot_elo)
                bot_h2h = await load_bot_head_to_head(human_id, bot_user.id, bot_elo)
                h2h_line = (
                    f"\n\n**vs {bot_label}:** {human_name} "
                    f"{bot_h2h['wins']} – {bot_h2h['losses']}"
                    + (f" ({bot_h2h['draws']} draws)" if bot_h2h['draws'] else "")
                )
            except Exception as e:
                logging.error(f"chess bot head-to-head load failed: {e}", exc_info=True)

        view_line = f"\n\nView this game: `!chess view {report_id}`" if report_id is not None else ""
        desc = (
            f"{mover_name} played **{san}**.\n\n"
            f"**{headline}**{payout_line}"
            f"{h2h_line}"
            f"{_captures_block(game)}"
            f"{_time_summary_block(game)}"
            f"{view_line}"
        )

        # Final board renders white-POV; cosmetics follow white unless white
        # is the bot (bot games where the human took black).
        cosmetics_uid = game.get("white_id")
        if bot_user is not None and cosmetics_uid == bot_user.id:
            cosmetics_uid = game.get("black_id")
        file = _render_file_for_game(game, orientation_for_uid=None, cosmetics_uid=cosmetics_uid)
        if file is not None:
            await _bump_board(channel, game, _board_embed("♟️ Chess — Game Over", desc, color), file=file)
        else:
            await _bump_board(channel, game, emb("♟️ Chess — Game Over", desc, color))

        # Post-game engine analysis (est. Elo, ACPL, match rate — and the
        # cheat-flag check for bot games). Background task: it edits the
        # game-over embed above once the stats are in. The sync
        # engine_available() gate means no task is even created when
        # Stockfish is missing (and in tests).
        analysis_task = None
        if report_id is not None and chess_analysis.engine_available():
            try:
                pgn_white, pgn_black = _names_from_pgn(final_pgn)
                analysis_task = asyncio.create_task(chess_analysis.analyze_and_post(
                    bot=self.bot, channel=channel, guild=guild,
                    report_id=report_id, pgn=final_pgn,
                    white_id=game["white_id"], black_id=game["black_id"],
                    winner_id=winner_id, elo=game.get("elo"),
                    white_name=pgn_white or "White",
                    black_name=pgn_black or "Black",
                    white_seconds=int(game.get("white_seconds", 0) or 0),
                    black_seconds=int(game.get("black_seconds", 0) or 0),
                    embed_msg_id=game.get("embed_msg_id"),
                ))
            except Exception as e:
                logging.error(f"chess analysis scheduling failed: {e}", exc_info=True)

        # Stamp the outcome on the game's thread and close it. The rename
        # happens now; when an analysis task is pending, the archive waits
        # for it — the analysis edit can't reach an archived thread.
        if isinstance(channel, discord.Thread):
            thread_name = _outcome_thread_name(
                game, winner_id=winner_id, mover_name=mover_name,
                reason=reason, guild=guild, bot_user=bot_user,
            )
            if analysis_task is None:
                await _close_game_thread(channel, thread_name)
            else:
                await _close_game_thread(channel, thread_name, archive=False)

                async def _close_when_analyzed(task=analysis_task):
                    try:
                        await task
                    finally:
                        await _close_game_thread(channel)
                asyncio.create_task(_close_when_analyzed())


async def setup(bot):
    await bot.add_cog(ChessCog(bot))
