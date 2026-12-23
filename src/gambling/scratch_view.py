"""The scratchoff messages and their buttons.

A day's cards show as one message, each group (src/gambling/scratch_day.py)
under its own heading. It is a Components V2 layout because only a Section
can put a Scratch button beside the line that becomes its result; an embed's
buttons all sit underneath. A V2 message can't carry an embed or go back to
one.

Under the cards are the buttons that act on the whole day: Scratch all while
cards are left, then the bets and the lottery ticket (which `!daily
autoticket` buys without the press).

Every button is a DynamicItem, registered in ScratchoffCog.cog_load, whose
custom_id names the player and the day. Messages are always rebuilt from the
saved record, so any copy of one still works after a restart, and a fresh
view per edit keeps discord.py from unregistering the buttons (it drops the
patterns that disappear between two edits of the same view).
"""
from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary

import discord
from discord import ui

from src import state
from src.config import SCRATCHOFF_MAX_DAILY, SLOT_MIN_BET
from src.dailies import (
    DAILIES_KEEP_MIN, keep_in_dailies_channel, keep_message_in_dailies_channel, release_dailies_message,
)
from src.economy import _ct_today
from src.forwarding import button_context, refusal_for
from src.gambling.flip import play_flip
from src.gambling.scratch_day import (
    BONUS, GROUPS, bet_stake, day_groups, get_day, group_of, open_cards, revealed, take_stake, winnings,
)
from src.gambling.slots import play_slots
from src.games.race import play_bot_race
from src.guild_config import get_guild_cfg
from src.helpers import C_GOLD, C_GREEN, C_RED
from src.permissions import gate_channel_ids, is_silenced
from src.persistence import save_economy
from src.spending import offer_savings, spendable

BASE_TITLE = "🎫 Daily Scratchoffs"
BONUS_TITLE = "🎁 Bonus Scratchoffs"

_MATCH_LABELS = {
    0: "❌ No matches",
    1: "⭐ 1 Match!",
    2: "🎉 2 Matches!",
    3: "🏆 3 Matches!",
    4: "💎 4 Matches!",
}

# kind → (emoji, label, the command whose gates it shares)
BETS = {
    "flip": ("🪙", "Flip", "flip"),
    "slots": ("🎰", "Slots", "slots"),
    "race": ("🏇", "Race", "race"),
}

# V2 text is message content, so unlike an embed's it would ping a mention
# hidden in a display name.
_NO_PINGS = discord.AllowedMentions.none()

# Serializes one player's edits, so a slow one can't land last with older cards.
_locks: "WeakValueDictionary[int, asyncio.Lock]" = WeakValueDictionary()


def _lock(uid: int) -> asyncio.Lock:
    lock = _locks.get(uid)
    if lock is None:
        lock = _locks[uid] = asyncio.Lock()
    return lock


# ── rendering ────────────────────────────────────────────────────────────────

def _result_text(number: int, result: dict) -> str:
    outcome = _MATCH_LABELS[result["matches"]]
    if result["payout"] > 0:
        outcome += f" +{result['payout']:,} 🪙"
    return f"**Card {number}:** {' '.join(result['card'])} ({outcome})"


def _can_buy_ticket(uid: int, guild_id: "int | None", channel_id: int, today: str) -> bool:
    # Gambling threads run only their own games, and the lottery isn't one.
    if guild_id is None or channel_id in state.gambling_threads:
        return False
    if not get_guild_cfg(guild_id).get("lottery_channel"):
        return False
    return (state.lottery_ticket_grants.get((guild_id, uid)) or {}).get("daily_day") != today


def _day_buttons(uid: int, day: dict, todo: list[int]) -> tuple[str, list]:
    """The button row under the cards and the line that introduces it."""
    today = day["day"]
    if todo:
        return "", [ScratchButton(uid, today, "all")] if len(todo) > 1 else []
    stake, _exclude = bet_stake(uid, day)
    if stake <= 0:
        return "", []
    return f"Bet today's **{stake:,} 🪙**?", [ScratchBetButton(uid, today, kind, stake) for kind in BETS
                                             if kind != "slots" or stake >= SLOT_MIN_BET]


def _add_cards(box: ui.Container, uid: int, day: dict, shown: list[int], unopened: list[int], offset: int) -> None:
    """One group's cards. Neighbouring results share one text block; a card
    still to scratch is a Section, so its button sits beside it."""
    lines: list[str] = []
    for idx in sorted([*shown, *unopened]):
        if idx in shown:
            lines.append(_result_text(idx + 1 - offset, day["cards"][str(idx)]))
            continue
        if lines:
            box.add_item(ui.TextDisplay("\n".join(lines)))
            lines = []
        box.add_item(ui.Section(
            ui.TextDisplay(f"**Card {idx + 1 - offset}:**"), accessory=ScratchButton(uid, day["day"], str(idx)),
        ))
    if lines:
        box.add_item(ui.TextDisplay("\n".join(lines)))


def build_message(name: str, uid: int, guild_id: "int | None", channel_id: int, day: dict) -> ui.LayoutView:
    todo = open_cards(uid, day["day"])
    won = sum(winnings(day, g) for g in GROUPS)

    box = ui.Container(accent_colour=C_GREEN if won > 0 else C_GOLD if todo else C_RED)
    reward = day.get("reward")
    if reward:
        box.add_item(ui.TextDisplay(f"### 🪙 Daily Reward\n{reward['text']}"))
        box.add_item(ui.Separator())
    for n, group in enumerate(day_groups(day, todo)):
        if n:
            box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(f"### {BONUS_TITLE if group == BONUS else BASE_TITLE}"))
        if n == 0:
            # One goal for every group's cards, under the first heading.
            box.add_item(ui.TextDisplay(f"🎯 **Daily Goal**\n{' '.join(day['goal'])}"))
            box.add_item(ui.Separator())
        _add_cards(box, uid, day, revealed(day, group), [i for i in todo if group_of(i) == group],
                   SCRATCHOFF_MAX_DAILY if group == BONUS else 0)

    box.add_item(ui.Separator())
    if won > 0:
        summary = f"**{name}** won **{won:,}** 🪙!"
    elif todo:
        summary = f"**{name}**, scratch each card to see what you won."
    else:
        summary = f"**{name}** didn't win anything."
    if todo:
        summary += f"\nLeft to scratch: {len(todo)}"
    if day.get("hint"):
        summary += "\n📊 Use `!scratchoffrewards` to see all payouts!"
    box.add_item(ui.TextDisplay(summary))

    text, buttons = _day_buttons(uid, day, todo)
    if text:
        box.add_item(ui.TextDisplay(text))
    if buttons:
        row = ui.ActionRow()
        for button in buttons:
            row.add_item(button)
        box.add_item(row)
    # JSON turns the guild id into a string, so it's stored as one.
    ticket = day.get("tickets", {}).get(str(guild_id))
    if ticket:
        box.add_item(ui.TextDisplay(ticket))

    view = ui.LayoutView(timeout=None)
    view.add_item(box)
    # Outside the container so it stands apart from the bets.
    if not todo and _can_buy_ticket(uid, guild_id, channel_id, day["day"]):
        view.add_item(ui.ActionRow(ScratchTicketButton(uid, day["day"])))
    return view


# ── posting and redrawing ────────────────────────────────────────────────────

def _partial(bot, posted: dict):
    channel = bot.get_partial_messageable(posted["channel"], guild_id=posted["guild"])
    return channel.get_partial_message(posted["message"])


def _release_finished(bot, day: dict) -> None:
    """Let the dailies channel clean up a finished day's message, unless it's
    a big win."""
    posted = day.get("message")
    if posted is not None and sum(winnings(day, g) for g in GROUPS) < DAILIES_KEEP_MIN:
        release_dailies_message(bot, posted["guild"], posted["channel"], posted["message"])


async def post_cards(bot, author, channel, guild, day: dict) -> None:
    """Post the day's message, replacing the one it already had."""
    uid = author.id
    gid = guild.id if guild else None
    async with _lock(uid):
        view = build_message(author.display_name, uid, gid, channel.id, day)
        msg = await channel.send(view=view, silent=True, allowed_mentions=_NO_PINGS)
        # A day saved before the groups shared a message has one per group.
        replaced = [day.pop("message", None), *day.pop("messages", {}).values()]
        if msg is not None:
            day["message"] = {"guild": gid, "channel": channel.id, "message": msg.id}
        if open_cards(uid, day["day"]):
            # Unscratched cards outlive the dailies channel's cleanup.
            await keep_message_in_dailies_channel(guild, channel, msg)
        else:
            await keep_in_dailies_channel(guild, channel, msg, sum(winnings(day, g) for g in GROUPS))
        for posted in filter(None, replaced):
            try:
                await _partial(bot, posted).delete()
            except discord.HTTPException:
                pass  # already gone
    await save_economy(uid=uid)


async def redraw(interaction: discord.Interaction, day: dict) -> None:
    """Redraw the pressed message, and the day's own if this was another copy."""
    author, guild, bot = interaction.user, interaction.guild, interaction.client
    pressed = interaction.message.id
    async with _lock(author.id):
        view = build_message(author.display_name, author.id, guild.id if guild else None,
                             interaction.channel.id, day)
        try:
            await interaction.edit_original_response(view=view, allowed_mentions=_NO_PINGS)
        except discord.HTTPException:
            logging.warning("[scratchoff] couldn't redraw message %s", pressed, exc_info=True)
        posted = day.get("message")
        if posted is not None and posted["message"] != pressed:
            view = build_message(author.display_name, author.id, posted["guild"], posted["channel"], day)
            try:
                await _partial(bot, posted).edit(view=view, allowed_mentions=_NO_PINGS)
            except discord.HTTPException:
                pass  # deleted, or in an archived thread; the saved cards stand
        if not open_cards(author.id, day["day"]):
            _release_finished(bot, day)


# ── the lottery ticket ───────────────────────────────────────────────────────

async def buy_day_tickets(lottery, member, guild, day: dict, *, keep: int = 0) -> "str | None":
    """Buy today's lottery ticket in `guild` and, with `!daily tickets` on, in
    the player's other servers, and put the line saying so on the day's
    record. Returns why none was bought in `guild`, or None. `keep` goes to
    every purchase. The caller redraws."""
    uid = member.id
    line, embed = await lottery.purchase_daily_ticket(member, guild, keep=keep)
    refused = None if line else f"**{embed.title}**\n{embed.description}"
    everywhere = state.economy["users"].get(str(uid), {}).get("daily_ticket_everywhere", True)
    elsewhere = await lottery.purchase_daily_tickets_elsewhere(member, guild, keep=keep) if everywhere else []
    if elsewhere:
        names = ", ".join(f"**{n}**" for n in elsewhere)
        prior = line or day.get("tickets", {}).get(str(guild.id))
        line = "\n".join(filter(None, [prior, f"🎟️ Also bought today's ticket in {names}"]))
    if line:
        day.setdefault("tickets", {})[str(guild.id)] = line
        await save_economy(uid=uid)
    return refused


async def auto_buy_tickets(bot, member, channel, guild, day: dict) -> None:
    """`!daily autoticket`: buy the ticket once no card is left to reveal,
    wherever the 🎟️ button would be offered. The bet about to be offered stays
    affordable, and whatever stops the purchase leaves the button to press."""
    uid = member.id
    if guild is None or not state.economy["users"][str(uid)].get("daily_ticket_auto", False):
        return
    today = day["day"]
    if today != _ct_today() or open_cards(uid, today) or not _can_buy_ticket(uid, guild.id, channel.id, today):
        return
    lottery = bot.get_cog("LotteryCog")
    if lottery is None or not lottery.daily_ticket_allowed(uid, guild.id):
        return
    try:
        await buy_day_tickets(lottery, member, guild, day, keep=bet_stake(uid, day)[0])
    except Exception:
        # The cards are drawn and paid by now, and still have to be shown.
        logging.exception("[scratchoff] automatic ticket failed for %s", uid)


# ── buttons ──────────────────────────────────────────────────────────────────

def _refusal(interaction: discord.Interaction, day: str, *names: str) -> "str | None":
    """Why the presser can't use a button that shares `names`' gates, or None."""
    if day != _ct_today():
        return "⌛ These scratchoffs expired at the 5am reset. Run `!scratches` for today's."
    for name in ("scratches", *names):
        command = interaction.client.get_command(name)
        refused = refusal_for(button_context(interaction.client, interaction, command), command)
        if refused:
            return refused
    if interaction.guild is not None:
        cfg = get_guild_cfg(interaction.guild.id)
        allowed = set(cfg.get("game_channels") or [])
        if (allowed and interaction.channel.id != cfg.get("dailies_channel")
                and allowed.isdisjoint(gate_channel_ids(interaction.channel))):
            return "❌ Gambling isn't allowed in this channel."
    return None


async def _admit(interaction: discord.Interaction, uid: int, day: str, *names: str) -> bool:
    """Check every gate, then acknowledge the press. Acknowledging is an
    await, so the caller still has to check the cards or stake after it."""
    if is_silenced(interaction.user.id, interaction.guild.id if interaction.guild else None):
        await interaction.response.defer()
        return False
    refused = ("Not your scratchoffs. Run `!scratches` for your own." if interaction.user.id != uid
               else _refusal(interaction, day, *names))
    if refused:
        await interaction.response.send_message(refused, ephemeral=True)
        return False
    await interaction.response.defer()
    return day == _ct_today()


class ScratchButton(ui.DynamicItem[ui.Button],
                    template=r"scratch:(?P<uid>\d+):(?P<day>[\d-]+):(?P<card>\d+|all)"):
    """Reveals and pays one card, or every card left."""

    def __init__(self, uid: int, day: str, card: str):
        super().__init__(ui.Button(
            label="Scratch all" if card == "all" else "Scratch", emoji="🎫",
            style=discord.ButtonStyle.secondary if card == "all" else discord.ButtonStyle.primary,
            custom_id=f"scratch:{uid}:{day}:{card}",
        ))
        self.uid, self.day, self.card = uid, day, card

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]), match["day"], match["card"])

    async def callback(self, interaction: discord.Interaction):
        # Imported here: scratchoff.py posts these buttons.
        from src.gambling.scratchoff import announce_finish, reveal_cards
        if not await _admit(interaction, self.uid, self.day):
            return
        day = get_day(self.uid, self.day)
        # Checked and drawn with no await between (reveal_cards draws before
        # its first), so a double press or a second copy can't pay twice.
        todo = open_cards(self.uid, self.day)
        picked = todo if self.card == "all" else [i for i in todo if i == int(self.card)]
        if picked:
            await reveal_cards(interaction.client, interaction.user, interaction.channel, interaction.guild,
                               day, picked)
        # Redrawn even when the card was already revealed: this copy is stale.
        await redraw(interaction, day)
        if picked:
            await announce_finish(interaction.user, interaction.channel, interaction.guild, day)


class ScratchBetButton(ui.DynamicItem[ui.Button],
                       template=r"scratchbet:(?P<uid>\d+):(?P<day>[\d-]+):(?P<kind>\w+):(?P<stake>\d+)"):
    """Bets the day's stake, once. The custom_id carries the amount shown, so
    a press can't bet a different one."""

    def __init__(self, uid: int, day: str, kind: str, stake: int):
        emoji, label, _command = BETS[kind]
        super().__init__(ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.success,
                                   custom_id=f"scratchbet:{uid}:{day}:{kind}:{stake}"))
        self.uid, self.day, self.kind, self.stake = uid, day, kind, stake

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]), match["day"], match["kind"], int(match["stake"]))

    def _refused(self, day: dict) -> "str | None":
        if self.day != _ct_today():  # the savings prompt can outlast the day
            return "⌛ These scratchoffs expired at the 5am reset."
        if open_cards(self.uid, self.day):
            return "Scratch the rest of your cards first."
        stake = bet_stake(self.uid, day)[0]
        if stake != self.stake or stake <= 0:
            return "That bet changed or was already made, so I updated the buttons."
        return None

    async def callback(self, interaction: discord.Interaction):
        if not await _admit(interaction, self.uid, self.day, BETS[self.kind][2]):
            return
        member, channel, guild = interaction.user, interaction.channel, interaction.guild
        day = get_day(self.uid, self.day)
        refused = self._refused(day)
        if refused is None:
            if not await offer_savings(channel, self.uid, self.stake):
                return
            refused = self._refused(day)
        stake, exclude = bet_stake(self.uid, day)
        if refused is None and spendable(self.uid) < stake and self.uid not in state.godmode_users:
            balance = state.economy["users"][str(self.uid)]["balance"]
            refused = f"That bet is **{stake:,} 🪙** and you have **{balance:,} 🪙**."
        if refused:
            await redraw(interaction, day)
            await interaction.followup.send(refused, ephemeral=True)
            return
        take_stake(day)  # claimed before any await: one bet per stake
        await save_economy(uid=self.uid)
        await redraw(interaction, day)
        if self.kind == "flip":
            await play_flip(member, channel, guild, stake, record_exclude=exclude)
        elif self.kind == "slots":
            await play_slots(member, channel, guild, stake, record_exclude=exclude)
        else:
            # The bot's lane is its guild member (nickname) when cached, else
            # the client user; play_bot_race reads only .id / .display_name.
            bot_lane = getattr(guild, "me", None) or interaction.client.user
            await play_bot_race(member, channel, guild, stake, bot_lane, record_exclude=exclude)


class ScratchTicketButton(ui.DynamicItem[ui.Button],
                          template=r"scratchticket:(?P<uid>\d+):(?P<day>[\d-]+)"):
    """Buys the day's lottery ticket and adds a line saying so to the message.
    LotteryCog holds the once-a-day gate."""

    def __init__(self, uid: int, day: str):
        super().__init__(ui.Button(label="Lottery ticket", emoji="🎟️", style=discord.ButtonStyle.primary,
                                   custom_id=f"scratchticket:{uid}:{day}"))
        self.uid, self.day = uid, day

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]), match["day"])

    async def callback(self, interaction: discord.Interaction):
        if not await _admit(interaction, self.uid, self.day, "lottery"):
            return
        lottery = interaction.client.get_cog("LotteryCog")
        if lottery is None or interaction.guild is None:
            return
        day = get_day(self.uid, self.day)  # before the purchase, which may outlast the day
        if open_cards(self.uid, self.day):
            refused = "Scratch the rest of your cards first."
        elif (_can_buy_ticket(self.uid, interaction.guild.id, interaction.channel.id, self.day)
              and lottery.ticket_sales_open()
              and not await offer_savings(interaction.channel, self.uid, lottery.TICKET_PRICE)):
            return
        else:
            refused = await buy_day_tickets(lottery, interaction.user, interaction.guild, day)
        await redraw(interaction, day)
        if refused:
            await interaction.followup.send(refused, ephemeral=True)


SCRATCH_ITEMS = (ScratchButton, ScratchBetButton, ScratchTicketButton)
