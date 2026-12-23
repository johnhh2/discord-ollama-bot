import random
from typing import Optional

import discord
from discord.ext import commands

from src.helpers import (
    emb, C_GREEN, C_RED, C_GOLD, C_PURPLE, parse_amount, send_ephemeral, fetch_member, shop_charge, shop_payout, GlobalUser,
    announce_record,
)
from src.economy import (
    get_balance, get_total_balance, _ensure_user, record_gambling_event,
    try_set_loss_record, format_loss_record_detail, GAMBLING_LOSS_RECORD, next_daily_reset_ts,
)
from src.permissions import (
    is_admin, check_game_channel,
)
from src.persistence import (
    save_economy, save_rigged_slots, save_rigged_flips, save_rigged_scratch, save_rigged_steal,
    save_jackpot, try_set_record
)
from src.guild_config import get_guild_cfg
from src.artifacts import get_slot_reel
from src.dailies import keep_in_dailies_channel
from src.gambling.play_again import PlayAgainView
from src.config import (
    SLOT_REEL, SLOT_JACKPOT_SEED, SLOT_JACKPOT_CONTRIB_DIVISOR, SLOT_JACKPOT_CAP, SLOT_HOUSE_CHANCE,
    SLOT_MIN_BET, SLOT_MULT_JACKPOT, SLOT_MULT_3BAR, SLOT_MULT_3BELL,
    SLOT_MULT_3LEMON, SLOT_MULT_3CHERRY, SLOT_MULT_2CHERRY, SLOT_MULT_1CHERRY,
    SLOT_JACKPOT_BONUS_MIN_BET, SLOT_JACKPOT_BONUS_MAX_BET, SLOT_JACKPOT_BONUS_MAX_MULT,
)
from src.spending import offer_savings
from src import global_events, state, visitors
from src.confirm_view import confirm_choice
from src.forwarding import forward
from src.settings_views import Field, FormChoice, open_forms, pick_from_list

# `!rig` subcommands, one button each on the bare `!rig` card.
RIG_KINDS = (("🎰 Slots", "slots"), ("🪙 Flip", "flip"), ("🎫 Scratch", "scratch"), ("🦹 Steal", "steal"),
             ("🌐 Global event", "event"), ("👤 Player event", "visitor"))
# Kinds that rig everyone: their button asks for no player and no amount.
RIG_EVERYONE = frozenset({"event"})
# What each game's amount means, under its form's Amount field.
RIG_AMOUNTS = {
    "slots": "The win: 75 is the jackpot, then 15, 7, 4 or 3 times the bet. Empty = 75. cancel clears it.",
    "flip": "How many flips in a row win. Empty = 1. cancel clears it.",
    "scratch": "How many symbols match on one upcoming card, 1 to 4. Empty = 4. cancel clears it.",
    "steal": "How many steal attempts succeed. Empty = 1. cancel clears it.",
}

# User ids already shown the sub-1,000 jackpot-bonus note. Deliberately
# in-memory: the note repeats once per bot restart, not once ever.
_jackpot_bonus_noted: set[int] = set()


def apply_jackpot_bonus(jackpot: int, bet: int) -> int:
    """Compute the progressive-jackpot prize for a winning spin.

    The bonus multiplier scales linearly from 1× at SLOT_JACKPOT_BONUS_MIN_BET
    up to SLOT_JACKPOT_BONUS_MAX_MULT at (and beyond) SLOT_JACKPOT_BONUS_MAX_BET.
    Bets below the min still get 1×.
    """
    bet_bonus = min(
        SLOT_JACKPOT_BONUS_MAX_MULT,
        1.0 + max(0, bet - SLOT_JACKPOT_BONUS_MIN_BET)
             / (SLOT_JACKPOT_BONUS_MAX_BET - SLOT_JACKPOT_BONUS_MIN_BET)
             * (SLOT_JACKPOT_BONUS_MAX_MULT - 1.0)
    )
    return int(jackpot * bet_bonus)


def eval_slots(reels: list[str], bet: int) -> tuple[str, int]:
    """Returns (result_label, multiplier). Caller applies multiplier to bet."""
    a, b, c = reels
    cherry = "🍒"

    if a == b == c:
        sym = a
        if sym == "7️⃣":
            if bet < SLOT_MIN_BET:
                return ("nothing", 0)
            return ("jackpot", SLOT_MULT_JACKPOT)
        if sym == "🎰":
            return ("3bar", SLOT_MULT_3BAR)
        if sym == "🔔":
            return ("3bell", SLOT_MULT_3BELL)
        if sym == "🍋":
            return ("3lemon", SLOT_MULT_3LEMON)
        if sym == cherry:
            return ("3cherry", SLOT_MULT_3CHERRY)

    # Cherry retention (only checked when no 3-of-a-kind)
    cherry_count = reels.count(cherry)
    if cherry_count >= 2:
        return ("2cherry", SLOT_MULT_2CHERRY)
    if cherry_count == 1:
        return ("1cherry", SLOT_MULT_1CHERRY)

    return ("nothing", 0)




async def play_slots(author, channel, guild, amount: int, record_exclude: int = 0,
                     roll_again: bool = False):
    """Spin the slots for `author` betting `amount`, announcing in `channel`.

    Takes no commands.Context so the bet buttons under scratchoffs can bet a
    player's claim (daily reward + scratchoff winnings). `amount` is assumed
    validated (>= SLOT_MIN_BET).

    `roll_again` attaches a "Roll Again" button to the result that re-spins
    the same bet (`PlayAgainView`). `!slots` passes True; the dailies claim
    keeps the default so the daily stake stays a one-shot.

    `record_exclude` shrinks the bet considered for the slots records
    (payouts are untouched): non-jackpot offers use (amount - record_exclude)
    × mult, and the jackpot offer recomputes the prize with the reduced bet's
    bonus multiplier. The dailies claim passes its property-revenue portion
    so auto-staked income can't trivialize the records; a hand-typed !slots
    wagers real coins knowingly and keeps the default 0.
    """
    uid = author.id
    await _ensure_user(uid)

    # Track first-time usage (payout-table hint on the first real spin).
    user = state.economy["users"][str(uid)]
    first_time_slots = not user.get("slots_seen_rewards", False)
    if first_time_slots:
        user["slots_seen_rewards"] = True
        await save_economy(uid=uid)

    if not await offer_savings(channel, uid, amount):
        return
    # shop_charge only uses ctx.send, so the channel satisfies it.
    if not await shop_charge(channel, uid, amount):
        return

    # One-off footnotes under the result: the payout-table pointer on a
    # player's first spin, and — once per boot — a nudge that a bet under
    # SLOT_JACKPOT_BONUS_MAX_BET forfeits part of the progressive bonus.
    hints = []
    if first_time_slots:
        hints.append("📊 Use `!slotsrewards` to see all payouts!")
    bonus_note = amount < SLOT_JACKPOT_BONUS_MAX_BET and uid not in _jackpot_bonus_noted
    if bonus_note:
        _jackpot_bonus_noted.add(uid)
        hints.append(
            f"💡 Bets under **{SLOT_JACKPOT_BONUS_MAX_BET:,} 🪙** don't get the full "
            f"**{SLOT_JACKPOT_BONUS_MAX_MULT:.0f}x** progressive jackpot bonus — it scales "
            f"from 1x at {SLOT_JACKPOT_BONUS_MIN_BET:,} 🪙 up to {SLOT_JACKPOT_BONUS_MAX_MULT:.0f}x "
            f"at {SLOT_JACKPOT_BONUS_MAX_BET:,} 🪙."
        )

    # Built only after the charge lands so a declined bet never leaves an
    # orphan view (and its timeout task) behind.
    view = None
    if roll_again:
        async def _replay(stake: int):
            await play_slots(author, channel, guild, stake, roll_again=True)
        options = [(f"Roll Again · {amount:,} 🪙", amount)]
        if bonus_note:
            # The note's call to action: one click to the full-bonus bet.
            options.append((
                f"Standard · {SLOT_JACKPOT_BONUS_MAX_BET:,} 🪙",
                SLOT_JACKPOT_BONUS_MAX_BET,
            ))
        view = PlayAgainView(
            author, guild, replay=_replay, options=options,
            not_yours="Not your spin — run `!slots` for your own.",
        )

    async def _send_result(title: str, desc: str, color):
        if hints:
            desc += "\n\n" + "\n".join(hints)
        if view is None:
            return await channel.send(embed=emb(title, desc, color), silent=True)
        msg = await channel.send(embed=emb(title, desc, color), view=view, silent=True)
        view.message = msg
        return msg

    # Jackpot contribution: one coin per SLOT_JACKPOT_CONTRIB_DIVISOR bet,
    # rounded down, so a bet under the divisor feeds nothing. Deliberately no
    # minimum — max(1, …) made a 25-coin bet feed 4%, double the intended
    # rate. The pool stops growing at SLOT_JACKPOT_CAP; a pool already past
    # it (from before the cap) is left alone until it's won, never clamped.
    contrib = amount // SLOT_JACKPOT_CONTRIB_DIVISOR
    if contrib and state.slot_jackpot < SLOT_JACKPOT_CAP:
        state.slot_jackpot = min(SLOT_JACKPOT_CAP, state.slot_jackpot + contrib)
        await save_jackpot(state.slot_jackpot)

    # Spin (or use rigged result)
    if uid in state.rigged_slots:
        sym = state.rigged_slots.pop(uid)
        await save_rigged_slots()
        reels = [sym, sym, sym]
    else:
        if random.random() < SLOT_HOUSE_CHANCE: # house spin: three distinct symbols, never a triple
            symbol_types = [s for s in dict.fromkeys(SLOT_REEL) if s != "⬛"]  # unique non-blank symbols
            reels = random.sample(symbol_types, 3)
        else: # normal (reel adjusted by owned artifacts)
            reel = get_slot_reel(uid)
            reels = [random.choice(reel) for _ in range(3)]
    display = " | ".join(reels)
    label, mult = eval_slots(reels, amount)

    # Progressive jackpot: hit 3 sevens
    if label == "jackpot":
        pool = state.slot_jackpot
        prize = apply_jackpot_bonus(pool, amount)
        bet_bonus = prize / pool if pool else 1.0
        state.slot_jackpot = SLOT_JACKPOT_SEED
        await save_jackpot(state.slot_jackpot)
        gid = guild.id if guild else None
        new_bal_record = await shop_payout(uid, prize, guild_id=gid, holder_name=author.display_name)
        if uid not in state.godmode_users:
            await record_gambling_event(gid, uid, gained=max(0, prize - amount), channel_id=channel.id)
        # Record offer uses the record-eligible bet's bonus multiplier — the
        # player is still PAID `prize`, but an auto-staked property-revenue
        # bet can't buy the 4x bonus its way into the record books.
        record_bet = max(0, amount - record_exclude)
        record_prize = apply_jackpot_bonus(pool, record_bet)
        new_jackpot_record = await try_set_record(gid, "slots_jackpot", record_prize, uid, author.display_name,
                       bet=record_bet, symbols=display)
        new_bal = await get_balance(uid)
        desc = (f"{display}\n\n🏆 **{author.display_name} hit the Progressive Jackpot!**\n"
                f"**Won: {prize:,} 🪙** (Bet: {amount:,} 🪙 • Multiplier: {bet_bonus:.2f}x) | Balance: {new_bal:,} 🪙\n"
                f"*(Jackpot reset to {SLOT_JACKPOT_SEED:,} 🪙)*")
        msg = await _send_result("🎰 PROGRESSIVE JACKPOT!", desc, C_GOLD)
        try:
            await msg.pin()
        except Exception:
            pass  # best-effort: no pin permission or a full pin list mustn't break the win
        await keep_in_dailies_channel(guild, channel, msg, prize - amount)
        if guild:
            cfg = get_guild_cfg(guild.id)
            if cfg.get("gambler_role_enabled", False):
                role = discord.utils.get(guild.roles, name="Gamblers")
                if role:
                    await channel.send(
                        f"{role.mention} 🎰 A progressive jackpot was just won!",
                        allowed_mentions=discord.AllowedMentions(roles=[role]),
                    )
        if new_jackpot_record:
            await announce_record(channel, "slots_jackpot", author.display_name, record_prize, holder_id=uid)
        if new_bal_record:
            await announce_record(channel, "highest_balance", author.display_name, await get_total_balance(uid), holder_id=uid)
        return

    # Money Back (cherry retention)
    if label == "1cherry":
        await shop_payout(uid, amount)
        desc = (f"{display}\n\n🍒 **One Cherry — Money Back!**\n"
                f"**{author.display_name}** got **{amount:,} 🪙** back | Balance: {await get_balance(uid):,} 🪙\n"
                f"Progressive Jackpot: **{state.slot_jackpot:,} 🪙**")
        await _send_result("🎰 Money Back!", desc, C_GOLD)
        return

    if mult == 0:
        gid = guild.id if guild else None
        if uid not in state.godmode_users:
            await record_gambling_event(gid, uid, lost=amount, channel_id=channel.id)
        # Biggest gambling loss, on the record-eligible bet (see record_exclude).
        record_loss = max(0, amount - record_exclude)
        loss_meta = {"game": "slots", "bet": record_loss, "symbols": display}
        new_loss_record = await try_set_loss_record(gid, uid, author.display_name, record_loss, **loss_meta)
        desc = (f"{display}\n\n**{author.display_name}** lost **{amount:,} 🪙**. Balance: {await get_balance(uid):,} 🪙\n"
                f"Progressive Jackpot: **{state.slot_jackpot:,} 🪙**")
        msg = await _send_result("🎰 No Win", desc, C_RED)
        await keep_in_dailies_channel(guild, channel, msg, -amount)
        if new_loss_record:
            await announce_record(channel, GAMBLING_LOSS_RECORD, author.display_name, record_loss,
                                  detail=format_loss_record_detail(loss_meta), holder_id=uid)
        return

    winnings = amount * mult
    gid = guild.id if guild else None
    new_bal_record = await shop_payout(uid, winnings, guild_id=gid, holder_name=author.display_name)
    if uid not in state.godmode_users:
        await record_gambling_event(gid, uid, gained=max(0, winnings - amount), channel_id=channel.id)
    # Record offer excludes any auto-staked property revenue from the bet
    # (payout above is untouched — see the record_exclude docstring note).
    record_winnings = max(0, amount - record_exclude) * mult
    new_slots_record = False
    if record_winnings > 0:
        new_slots_record = await try_set_record(gid, "slots_non_jackpot", record_winnings, uid, author.display_name,
                       bet=max(0, amount - record_exclude), symbols=display, label=label)

    result_labels = {
        "jackpot": f"7️⃣7️⃣7️⃣ — **{mult}x** (min bet 25, bonus scales to 4x at bet 1000+)",
        "3bar":    f"🎰🎰🎰 — **{mult}x**",
        "3bell":   f"🔔🔔🔔 — **{mult}x**",
        "3lemon":  f"🍋🍋🍋 — **{mult}x**",
        "3cherry": f"🍒🍒🍒 — **{mult}x**",
        "2cherry": f"Two Cherries — **{mult}x**",
    }
    desc_line = result_labels.get(label, f"**{mult}x**")

    new_bal = await get_balance(uid)
    desc = (f"{display}\n\n{desc_line}\n"
            f"**{author.display_name}** won **{winnings:,} 🪙** | Balance: {new_bal:,} 🪙\n"
            f"Progressive Jackpot: **{state.slot_jackpot:,} 🪙**")
    msg = await _send_result("🎰 Winner!", desc, C_GREEN)
    await keep_in_dailies_channel(guild, channel, msg, winnings - amount)
    if new_slots_record:
        await announce_record(channel, "slots_non_jackpot", author.display_name, record_winnings, holder_id=uid)
    if new_bal_record:
        await announce_record(channel, "highest_balance", author.display_name, await get_total_balance(uid), holder_id=uid)


class SlotsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="slots", aliases=["slot"],
                      help=f"Spin a 3-reel slot machine with a progressive jackpot; minimum bet {SLOT_MIN_BET:,} coins")
    async def cmd_slots(self, ctx: commands.Context, amount: str = None):
        if await check_game_channel(ctx, "Gambling"):
            return

        if amount is None:
            embed = discord.Embed(title="🎰 Slots", color=C_GOLD)
            embed.description = f"**Usage:** `!slots <amount>` — Minimum bet: **{SLOT_MIN_BET:,} 🪙**"
            embed.add_field(name="Jackpot", value=(
                f"**7️⃣7️⃣7️⃣** (Jackpot) — {SLOT_MULT_JACKPOT}x + Progressive Jackpot\n"
                f"The Progressive Jackpot bonus scales to {SLOT_JACKPOT_BONUS_MAX_MULT:.0f}x at bet {SLOT_JACKPOT_BONUS_MAX_BET:,} 🪙 or above)*"
            ), inline=False)
            embed.add_field(name="Three of a Kind", value=(
                f"**🎰🎰🎰** (3 Slots) — {SLOT_MULT_3BAR}x\n"
                f"**🔔🔔🔔** (3 Bells) — {SLOT_MULT_3BELL}x\n"
                f"**🍋🍋🍋** (3 Lemons) — {SLOT_MULT_3LEMON}x\n"
                f"**🍒🍒🍒** (3 Cherries) — {SLOT_MULT_3CHERRY}x"
            ), inline=False)
            embed.add_field(name="Cherry Bonuses", value=(
                f"🍒 **Two Cherries** — {SLOT_MULT_2CHERRY}x\n"
                f"🍒 **One Cherry** — {SLOT_MULT_1CHERRY}x (Money Back)"
            ), inline=False)
            embed.add_field(name="Other", value=(
                "❌ **No Match** — 0x (Lose bet)\n\n"
                f"**Progressive Jackpot:** Grows by 1 🪙 for every {SLOT_JACKPOT_CONTRIB_DIVISOR} 🪙 bet, up to {SLOT_JACKPOT_CAP:,} 🪙!\n"
                f"**Current Jackpot: {state.slot_jackpot:,} 🪙**"
            ), inline=False)
            await send_ephemeral(ctx, embed=embed)
            return

        amount = await parse_amount(ctx, amount, error_msg="")  # slots sends its own embed below
        if amount is None:
            await ctx.send(embed=emb("❌ Invalid Bet", "Please provide a positive amount.", C_RED))
            return

        if amount < SLOT_MIN_BET:
            await ctx.send(embed=emb("❌ Minimum Bet", f"Minimum bet is **{SLOT_MIN_BET:,} 🪙**.", C_RED))
            return

        await play_slots(ctx.author, ctx.channel, ctx.guild, amount, roll_again=True)


    @commands.command(name="slotsrewards", aliases=["slotrewards", "slotreward"],
                      help="Show the slots payout table and the current progressive jackpot")
    async def cmd_slots_rewards(self, ctx: commands.Context):
        embed = discord.Embed(title="🎰 Slots Payouts", color=C_PURPLE)
        embed.description = "**Spin 3 reels and match symbols for payouts!**\n\n"

        embed.add_field(name="Three of a Kind", value=
            "🌟 **7️⃣7️⃣7️⃣** (Jackpot) — 75x\n"
            "   *(Min bet 25 🪙, bonus scales to 4x at bet 1000+)*\n"
            "🌟 **🎰🎰🎰** (3 Slots) — 15x\n"
            "🌟 **🔔🔔🔔** (3 Bells) — 7x\n"
            "🌟 **🍋🍋🍋** (3 Lemons) — 4x\n"
            "🌟 **🍒🍒🍒** (3 Cherries) — 3x",
            inline=False)

        embed.add_field(name="Cherry Bonuses", value=
            "🍒 **Two Cherries** — 2x\n"
            "🍒 **One Cherry** — 1x (Money Back)",
            inline=False)

        jackpot = state.slot_jackpot
        embed.add_field(name="Other", value=
            "❌ **No Match** — 0x (Lose bet)\n\n"
            f"**Progressive Jackpot:** Grows by 1 🪙 for every {SLOT_JACKPOT_CONTRIB_DIVISOR} 🪙 bet, up to {SLOT_JACKPOT_CAP:,} 🪙!\n"
            f"**Current Jackpot: {jackpot:,} 🪙**",
            inline=False)

        await send_ephemeral(ctx, embed=embed)


    @commands.group(name="rig", hidden=True, invoke_without_command=True)
    @commands.check(is_admin)
    async def cmd_rig(self, ctx: commands.Context, target: Optional[GlobalUser] = None):
        """Hidden admin-only command group for rigging games. Bare (or with
        only a player), the rig form; see `_rig_form`."""
        await self._rig_form(ctx, kind=None, target=target, qty=None)

    async def _active_rig_lines(self, ctx: commands.Context) -> "list[str]":
        async def name(uid: int) -> str:
            if ctx.guild:
                m = await fetch_member(ctx.guild, uid)
                if m:
                    return m.display_name
            try:
                u = await self.bot.fetch_user(uid)
                return u.display_name
            except Exception:
                return str(uid)

        lines = []
        for uid, sym in dict(state.rigged_slots).items():
            sym_label = next((lbl for s, lbl in self.SLOT_RIG_SYMBOLS.values() if s == sym), f"{sym}{sym}{sym}")
            lines.append(f"🎰 {await name(uid)} — {sym_label}")
        for uid, n in dict(state.rigged_flips).items():
            lines.append(f"🪙 {await name(uid)} — {n} flip {'win' if n == 1 else 'wins'}")
        for uid, n in dict(state.rigged_scratch).items():
            lines.append(f"🎫 {await name(uid)} — {n} symbol match on a random upcoming scratch")
        for uid, n in dict(state.rigged_steal).items():
            lines.append(f"🦹 {await name(uid)} — {n} steal {'success' if n == 1 else 'successes'}")
        for uid_str in list(state.economy["users"]):
            key = visitors.rigged(int(uid_str))
            if key:
                lines.append(f"👤 {await name(int(uid_str))} — {visitors.SCENARIOS[key].name} on their next dailies click")
        return lines

    async def _rig_form(self, ctx: commands.Context, *, kind: "str | None", target, qty: "str | None") -> None:
        """Ask for whatever `!rig [type] [player] [qty]` left out, then run the
        typed subcommand. One button per kind, each with its own form; a
        given game is highlighted and given values arrive filled in."""
        active = await self._active_rig_lines(ctx)
        desc = [
            "Pick what to rig.",
            "**A game** (🎰 🪙 🎫 🦹) asks for the player and an amount. `cancel` as the amount clears that "
            "game's rig, and `!unrig @user` clears all of a player's.",
            "🌐 **Global event** is for everyone, so it asks for no player: today or tomorrow, then the event.",
            "👤 **Player event** sends one player a daily visitor, on their next dailies click or right now.",
        ]
        if active:
            desc += ["", "**Active riggings:**", *active]
        events = []
        if (event := global_events.current()) is not None:
            events.append(f"**Today's global event:** {global_events.label(event.key)}")
        if (queued := global_events.queued()) is not None:
            events.append(f"**Tomorrow's global event (rigged):** "
                          f"{'none' if queued == global_events.NONE else global_events.label(queued)}")
        if events:
            desc += ["", *events]
        player = Field("user", "Player", kind="users", defaults=(target.id,) if target is not None else ())
        choices = []
        for label, key in RIG_KINDS:
            style = discord.ButtonStyle.primary if key == kind else discord.ButtonStyle.secondary
            if key in RIG_EVERYONE:
                choices.append(FormChoice(key, label, row=1))
            elif key == "visitor":
                choices.append(FormChoice(key, label, title="Rig a player event", row=1, style=style, fields=(
                    player,
                    Field("visitor", "Visitor", kind="choices", options=(
                        *((f"{s.emoji} {s.name}", s.key) for s in visitors.SCENARIOS.values()),
                        ("Clear this player's rig", "cancel"))),
                    Field("when", "When", kind="choices", defaults=("next",), options=(
                        ("On their next dailies click", "next"), ("Right now, in this channel", "now"))),
                )))
            else:
                choices.append(FormChoice(key, label, title=f"Rig {label}", style=style,
                                          fields=(player, self._rig_amount_field(key, qty if key == kind else None))))
        picked = await open_forms(ctx, title="🎰 Rig", description="\n".join(desc), choices=choices)
        if picked is None:
            return
        kind, values = picked
        if kind in RIG_EVERYONE:
            await forward(ctx, self.cmd_rig.get_command(kind), cog=self)
            return
        await self._rig_player(ctx, kind, values)

    @staticmethod
    def _rig_amount_field(kind: str, qty: "str | None") -> Field:
        return Field("qty", "Amount (optional)", required=False, max_length=6, default=qty,
                     placeholder="Empty = default, or cancel", description=RIG_AMOUNTS[kind])

    async def _rig_player(self, ctx: commands.Context, kind: str, values: dict) -> None:
        """Run `!rig <kind> <player> [args]` from a submitted player form."""
        uid = int(values["user"][0])
        user = (await fetch_member(ctx.guild, uid) if ctx.guild else None) or self.bot.get_user(uid)
        if user is None:
            try:
                user = await self.bot.fetch_user(uid)
            except discord.HTTPException:
                await ctx.send(embed=emb("❌ Rig", "Couldn't find that player.", C_RED))
                return
        if kind == "visitor":
            args = (values["visitor"][0], values["when"][0])
        else:
            args = (values["qty"],) if values.get("qty") else ()
        await forward(ctx, self.cmd_rig.get_command(kind), user, *args, cog=self)

    # Maps multiplier number → (symbol, label)
    SLOT_RIG_SYMBOLS = {
        75: ("7️⃣", "7️⃣7️⃣7️⃣ jackpot"),
        15: ("🎰", "🎰🎰🎰 (15x)"),
        7:  ("🔔", "🔔🔔🔔 (7x)"),
        4:  ("🍋", "🍋🍋🍋 (4x)"),
        3:  ("🍒", "🍒🍒🍒 (3x)"),
    }

    @cmd_rig.command(name="slots", hidden=True)
    async def cmd_rig_slots(self, ctx: commands.Context, target: Optional[GlobalUser] = None, mult: str = "75"):
        """Hidden admin-only command: rig the next slots spin. mult: 75/15/7/4/3/cancel."""
        if target is None:
            await self._rig_form(ctx, kind="slots", target=None, qty=mult if mult != "75" else None)
            return
        uid = target.id
        target_name = target.display_name

        if mult.lower() == "cancel":
            if uid in state.rigged_slots:
                del state.rigged_slots[uid]
                await save_rigged_slots()
                await ctx.send(embed=emb("🎰 Rig Cancelled", f"Cleared slots rig for **{target_name}**.", C_GOLD))
            else:
                await ctx.send(embed=emb("🎰 Not Rigged", f"**{target_name}** has no slots rig active.", C_RED))
            return

        try:
            mult_int = int(mult)
        except ValueError:
            valid = ", ".join(str(k) for k in self.SLOT_RIG_SYMBOLS)
            await ctx.send(embed=emb("❌ Invalid Multiplier", f"Valid multipliers: {valid} (or `cancel`)", C_RED))
            return

        if mult_int not in self.SLOT_RIG_SYMBOLS:
            valid = ", ".join(str(k) for k in self.SLOT_RIG_SYMBOLS)
            await ctx.send(embed=emb("❌ Invalid Multiplier", f"Valid multipliers: {valid} (or `cancel`)", C_RED))
            return

        symbol, label = self.SLOT_RIG_SYMBOLS[mult_int]
        state.rigged_slots[uid] = symbol
        await save_rigged_slots()
        await ctx.send(embed=emb(
            "🎰 Slots Rigged",
            f"**{target_name}**'s next `!slots` spin will hit **{label}**!",
            C_GOLD,
        ))

    @cmd_rig.command(name="flip", hidden=True)
    async def cmd_rig_flip(self, ctx: commands.Context, target: Optional[GlobalUser] = None, n: str = "1"):
        """Hidden admin-only command: rig the next n coin flips to win. n can be 'cancel'."""
        if target is None:
            await self._rig_form(ctx, kind="flip", target=None, qty=n if n != "1" else None)
            return
        uid = target.id
        target_name = target.display_name

        if n.lower() == "cancel":
            if uid in state.rigged_flips:
                del state.rigged_flips[uid]
                await save_rigged_flips()
                await ctx.send(embed=emb("🪙 Rig Cancelled", f"Cleared flip rig for **{target_name}**.", C_GOLD))
            else:
                await ctx.send(embed=emb("🪙 Not Rigged", f"**{target_name}** has no flip rig active.", C_RED))
            return

        try:
            n_int = int(n)
        except ValueError:
            await ctx.send(embed=emb("❌ Invalid", "n must be a positive number or `cancel`.", C_RED))
            return

        if not 1 <= n_int <= 1000:
            await ctx.send(embed=emb("❌ Invalid", "n must be between 1 and 1000.", C_RED))
            return

        state.rigged_flips[uid] = state.rigged_flips.get(uid, 0) + n_int
        await save_rigged_flips()
        await ctx.send(embed=emb(
            "🪙 Flip Rigged",
            f"**{target_name}**'s next **{n_int}** `!flip` {'flip' if n_int == 1 else 'flips'} will win!",
            C_GOLD,
        ))

    @cmd_rig.command(name="scratch", hidden=True)
    async def cmd_rig_scratch(self, ctx: commands.Context, target: Optional[GlobalUser] = None, n: str = "4"):
        """Hidden admin-only command: rig a random upcoming scratchoff to match N symbols (1-4)."""
        if target is None:
            await self._rig_form(ctx, kind="scratch", target=None, qty=n if n != "4" else None)
            return
        uid = target.id
        target_name = target.display_name

        if n.lower() == "cancel":
            if uid in state.rigged_scratch:
                del state.rigged_scratch[uid]
                await save_rigged_scratch()
                await ctx.send(embed=emb("🎫 Rig Cancelled", f"Cleared scratch rig for **{target_name}**.", C_GOLD))
            else:
                await ctx.send(embed=emb("🎫 Not Rigged", f"**{target_name}** has no scratch rig active.", C_RED))
            return

        try:
            n_int = int(n)
        except ValueError:
            await ctx.send(embed=emb("❌ Invalid", "n must be 1–4 or `cancel`.", C_RED))
            return

        if not 1 <= n_int <= 4:
            await ctx.send(embed=emb("❌ Invalid", "n must be between 1 and 4.", C_RED))
            return

        state.rigged_scratch[uid] = n_int
        await save_rigged_scratch()
        payout_map = {1: "100 🪙", 2: "1,000 🪙", 3: "10,000 🪙", 4: "100,000 🪙"}
        await ctx.send(embed=emb(
            "🎫 Scratch Rigged",
            f"One of **{target_name}**'s upcoming scratchoffs (random) will match **{n_int}** symbol(s) — payout: **{payout_map[n_int]}**!",
            C_GOLD,
        ))

    @cmd_rig.command(name="steal", hidden=True)
    async def cmd_rig_steal(self, ctx: commands.Context, target: Optional[GlobalUser] = None, n: str = "1"):
        """Hidden admin-only command: rig the next n steal attempts to succeed. n can be 'cancel'."""
        if target is None:
            await self._rig_form(ctx, kind="steal", target=None, qty=n if n != "1" else None)
            return
        uid = target.id
        target_name = target.display_name

        if n.lower() == "cancel":
            if uid in state.rigged_steal:
                del state.rigged_steal[uid]
                await save_rigged_steal()
                await ctx.send(embed=emb("🦹 Rig Cancelled", f"Cleared steal rig for **{target_name}**.", C_GOLD))
            else:
                await ctx.send(embed=emb("🦹 Not Rigged", f"**{target_name}** has no steal rig active.", C_RED))
            return

        try:
            n_int = int(n)
        except ValueError:
            await ctx.send(embed=emb("❌ Invalid", "n must be a positive number or `cancel`.", C_RED))
            return

        if not 1 <= n_int <= 1000:
            await ctx.send(embed=emb("❌ Invalid", "n must be between 1 and 1000.", C_RED))
            return

        state.rigged_steal[uid] = state.rigged_steal.get(uid, 0) + n_int
        await save_rigged_steal()
        await ctx.send(embed=emb(
            "🦹 Steal Rigged",
            f"**{target_name}**'s next **{n_int}** `!steal` {'attempt' if n_int == 1 else 'attempts'} will succeed!",
            C_GOLD,
        ))

    @cmd_rig.command(name="event", hidden=True,
                     help="Set today's or tomorrow's global event for everyone, or none for a quiet day",
                     usage="[event name|none|roll] [today|tomorrow]")
    async def cmd_rig_event(self, ctx: commands.Context, *, name: str = None):
        """Hidden admin-only command: set the global event bot-wide. Without
        `today` or `tomorrow` it asks which; bare, it also picks the event.
        Today's starts at once and the dailies channels show it on
        DailiesCog's next tick; tomorrow's replaces the 5am roll."""
        words = (name or "").split()
        when = words.pop().lower() if words and words[-1].lower() in ("today", "tomorrow") else None
        name = " ".join(words) or None
        reset = next_daily_reset_ts()
        started = global_events._day(None)
        if when is None:
            when = await confirm_choice(
                ctx, title="🌐 Rig Global Event", payer=ctx.author,
                description=f"**Today** starts now and ends <t:{reset}:R>.\n"
                            f"**Tomorrow** starts at the next reset, <t:{reset}:f>, instead of its roll.",
                choices=[{"label": "Today", "value": "today"},
                         {"label": "Tomorrow", "value": "tomorrow", "default": True}],
            )
            if when is None:
                return
        today = when == "today"
        if name is None:
            options = [(global_events.label(e.key), e.key) for e in global_events.EVENTS.values()
                       if global_events.can_run(e)]
            options.append(("No event (a quiet day)", "none"))
            if not today:
                options.append(("Roll as usual", "roll"))
            picked = await pick_from_list(
                ctx, title="🌐 Rig Global Event", multi=False, options=options,
                description="Pick today's event for everyone, replacing whatever was rolled." if today
                else "Pick tomorrow's event for everyone, instead of its roll.",
            )
            if not picked:
                return
            name = picked[0]
        if global_events._day(None) != started:
            # 5am passed during the prompts: "today" and "tomorrow" moved.
            await ctx.send(embed=emb("❌ Day Rolled Over", "The dailies reset while you picked. "
                                     "Run `!rig event` again.", C_RED))
            return
        word = name.lower()
        if word in ("roll", "random", "cancel", "clear"):
            if today:
                await ctx.send(embed=emb("❌ Already Rolled", "Today's event has rolled. Pick an event, "
                                         "or `none` for a quiet day.", C_RED))
                return
            await global_events.clear_tomorrow()
            await ctx.send(embed=emb("🌐 Global Event Unrigged",
                                     f"Tomorrow's event rolls as usual at <t:{reset}:f>.", C_GOLD))
            return
        if word in ("none", "off", "quiet"):
            if today:
                await global_events.set_today(None)
                await ctx.send(embed=emb("🌐 Global Event Cleared", "No global event today.", C_GOLD))
            else:
                await global_events.set_tomorrow(None)
                await ctx.send(embed=emb("🌐 Global Event Cleared",
                                         f"No global event tomorrow, from <t:{reset}:f>.", C_GOLD))
            return
        event = global_events.find(name)
        if event is None:
            names = ", ".join(f"`{e.key}`" for e in global_events.EVENTS.values() if global_events.can_run(e))
            await ctx.send(embed=emb("❌ Unknown Event", f"Events: {names}, `none` or `roll`.", C_RED))
            return
        why_not = global_events.why_not(event)
        if why_not:
            await ctx.send(embed=emb("❌ Not Available", f"{global_events.label(event.key)} {why_not}, "
                                     "so it can't run.", C_RED))
            return
        if today:
            await global_events.set_today(event.key)
            body = (f"Today's event is now **{global_events.label(event.key)}** for everyone until "
                    f"<t:{reset}:R>: {event.body}\nThe dailies channels show it within a minute.")
        else:
            await global_events.set_tomorrow(event.key)
            body = (f"Tomorrow's event will be **{global_events.label(event.key)}** for everyone, from "
                    f"<t:{reset}:f>: {event.body}\nThe dailies channels post it at that reset.")
        await ctx.send(embed=emb("🌐 Global Event Rigged", body, C_GOLD))

    @cmd_rig.command(name="visitor", hidden=True,
                     help="Send one player a daily visitor, on their next dailies click or right now",
                     usage="[player] [stranger|auditor|briefcase|cancel] [next|now]")
    async def cmd_rig_visitor(self, ctx: commands.Context, target: Optional[GlobalUser] = None,
                              visitor: str = None, when: str = None):
        """Hidden admin-only command: the player event. `next` waits for the
        player's next 🗓️ click in a dailies channel (set even while visitors
        are switched off, and honoured after the day's own roll); `now` posts
        it here, replacing any visitor they have."""
        if target is None:
            await self._rig_form(ctx, kind="visitor", target=None, qty=None)
            return
        uid, name = target.id, target.display_name
        await _ensure_user(uid)
        if visitor is None:
            picked = await pick_from_list(
                ctx, title="👤 Rig Player Event", multi=False,
                description=f"Pick the visitor **{name}** gets.",
                options=[*((f"{s.emoji} {s.name}", s.key) for s in visitors.SCENARIOS.values()),
                         ("Clear this player's rig", "cancel")])
            if not picked:
                return
            visitor = picked[0]
        word = visitor.lower()
        if word in ("cancel", "clear", "none", "off"):
            had = visitors.rigged(uid) is not None
            visitors.set_rig(uid, None)
            await save_economy(uid=uid)
            await ctx.send(embed=emb("👤 Rig Cancelled" if had else "👤 Not Rigged",
                                     f"**{name}** has no visitor rigged.", C_GOLD if had else C_RED))
            return
        scenario = next((s for s in visitors.SCENARIOS.values() if word in (s.key, s.name.lower())), None)
        if scenario is None:
            await ctx.send(embed=emb("❌ Unknown Visitor",
                                     "Visitors: " + ", ".join(f"`{k}`" for k in visitors.SCENARIOS) + ", or `cancel`.",
                                     C_RED))
            return
        if when is None:
            when = await confirm_choice(
                ctx, title="👤 Rig Player Event", payer=ctx.author,
                description=f"**Next dailies click** brings {scenario.name} to **{name}** with their next 🗓️ click "
                            "in a dailies channel, once no other visitor is waiting for them.\n"
                            "**Right now** posts it in this channel, replacing any visitor they have.",
                choices=[{"label": "Next dailies click", "value": "next", "default": True},
                         {"label": "Right now", "value": "now"}],
            )
            if when is None:
                return
        if when.lower() in ("now", "today"):
            if not await visitors.send_now(target, ctx.channel, ctx.guild, scenario.key):
                await ctx.send(embed=emb("❌ No Offer", f"**{name}** holds too little for {scenario.name} "
                                         "to make an offer.", C_RED))
            return
        if when.lower() not in ("next", "daily", "tomorrow"):
            await ctx.send(embed=emb("❌ Rig", "When is `next` (their next dailies click) or `now`.", C_RED))
            return
        visitors.set_rig(uid, scenario.key)
        await save_economy(uid=uid)
        await ctx.send(embed=emb("👤 Player Event Rigged",
                                 f"**{name}**'s next dailies click brings **{scenario.emoji} {scenario.name}**.", C_GOLD))

    @commands.command(name="unrig", hidden=True)
    async def cmd_unrig(self, ctx: commands.Context, target: Optional[GlobalUser] = None):
        """Hidden admin-only command: clear all active rigs for a player."""
        if target is None:
            target = ctx.author
        uid = target.id
        target_name = target.display_name

        cleared = []
        if state.rigged_slots.pop(uid, None) is not None:
            await save_rigged_slots()
            cleared.append("🎰 slots")
        if state.rigged_flips.pop(uid, None) is not None:
            await save_rigged_flips()
            cleared.append("🪙 flip")
        if state.rigged_scratch.pop(uid, None) is not None:
            await save_rigged_scratch()
            cleared.append("🎫 scratch")
        if state.rigged_steal.pop(uid, None) is not None:
            await save_rigged_steal()
            cleared.append("🦹 steal")
        if visitors.rigged(uid) is not None:
            visitors.set_rig(uid, None)
            await save_economy(uid=uid)
            cleared.append("👤 visitor")

        if cleared:
            await ctx.send(embed=emb(
                "🧹 Rigs Cleared",
                f"Cleared for **{target_name}**: {', '.join(cleared)}.",
                C_GOLD,
            ))
        else:
            await ctx.send(embed=emb("🧹 Not Rigged", f"**{target_name}** has no active rigs.", C_RED))


async def setup(bot):
    await bot.add_cog(SlotsCog(bot))
