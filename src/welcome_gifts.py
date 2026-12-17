"""Welcome gifts: coins offered with an Accept Gift button on a player's 🗓️
dailies click, before the dailies run. A new player gets NEW on their first
daily ever; a player whose last claim was RETURNING_GIFT_DAYS+ gameplay days
ago gets RETURNING. See CLAUDE.md: Welcome gifts.

Each gift is owed per user, not per server (balances are global), and each
kind has one bot-wide switch (`!settings new-player-gift`,
`!settings returning-gift`).
"""
import time
from dataclasses import dataclass

import discord
from discord import ui

from src import state
from src.config import NEW_PLAYER_GIFT, RETURNING_GIFT, RETURNING_GIFT_DAYS
from src.helpers import emb, C_GOLD, C_GREEN

# When any gift was last paid. The column predates the new player gift.
PAID_AT = "returning_gift_paid_at"


@dataclass(frozen=True)
class Gift:
    kind: str       # in the button's custom_id
    flag: str       # economy_users column: True while owed
    setting: str    # state.bot_settings key: "on" / "off", missing means on
    amount: int
    title: str
    offer: str      # formatted with name and amount
    done_title: str
    done: str


NEW = Gift(
    "new", "new_player_gift", "new_player_gift", NEW_PLAYER_GIFT,
    "🎁 Collect your new player bonus",
    "Welcome, **{name}**! Here's **{amount} 🪙** to get you started.",
    "🎁 New player bonus",
    "**{amount} 🪙** added. Welcome, **{name}**!",
)
RETURNING = Gift(
    "returning", "returning_gift", "returning_gift", RETURNING_GIFT,
    "🎁 Collect your returning player bonus",
    "Welcome back, **{name}**! Here's **{amount} 🪙** to get you going again.",
    "🎁 Returning player bonus",
    "**{amount} 🪙** added. Welcome back, **{name}**!",
)
GIFTS = {g.kind: g for g in (NEW, RETURNING)}


def enabled(gift: Gift) -> bool:
    # bot_settings round-trips through text, so a stored False would load as
    # the truthy "False"; "off" is the only off value.
    return state.bot_settings.get(gift.setting, "on") != "off"


def note_gifts(uid: int) -> None:
    """Mark a gift owed if `uid` has never claimed a daily, or is back from a
    long absence.

    Claim paths call it synchronously before they stamp the claim, so the
    gift survives being claimed by the auto-daily or `!daily` before the
    player ever clicks 🗓️.
    """
    from src.economy import gameplay_day
    user = state.economy["users"].get(str(uid))
    if user is None or any(user.get(g.flag) for g in GIFTS.values()):
        return
    # claim_daily stamps last_daily only on the first claim; property_paid_at
    # is stamped on every claim. The gift's own time covers the claim that
    # follows it, which would otherwise see the same state and owe it again.
    last = max(float(user.get(key) or 0.0) for key in ("property_paid_at", "last_daily", PAID_AT))
    if last <= 0:
        gift = NEW
    elif gameplay_day(time.time()) - gameplay_day(last) >= RETURNING_GIFT_DAYS:
        gift = RETURNING
    else:
        return
    if enabled(gift):
        user[gift.flag] = True


def owed_gift(uid: int) -> "Gift | None":
    user = state.economy["users"].get(str(uid)) or {}
    return next((g for g in GIFTS.values() if user.get(g.flag) and enabled(g)), None)


def gift_embed(gift: Gift, member) -> discord.Embed:
    return emb(gift.title, gift.offer.format(name=member.display_name, amount=f"{gift.amount:,}"), C_GOLD)


class AcceptGiftButton(ui.DynamicItem[ui.Button], template=r"gift:(?P<kind>new|returning):(?P<uid>\d+)"):
    """Pays the gift, then runs the player's dailies as the 🗓️ click would have."""

    def __init__(self, gift: Gift, uid: int):
        super().__init__(ui.Button(label="Accept Gift", emoji="🎁", style=discord.ButtonStyle.success,
                                   custom_id=f"gift:{gift.kind}:{uid}"))
        self.gift, self.uid = gift, uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(GIFTS[match["kind"]], int(match["uid"]))

    async def callback(self, interaction: discord.Interaction):
        from src.economy import add_balance
        from src.features import feature_enabled
        from src.permissions import is_silenced
        guild, gift = interaction.guild, self.gift
        if is_silenced(interaction.user.id, guild.id if guild else None):
            await interaction.response.defer()
            return
        refused = None
        if interaction.user.id != self.uid:
            refused = "This gift isn't yours."
        elif guild is None or not feature_enabled(guild.id, "economy"):
            refused = "The economy is off here."
        elif owed_gift(self.uid) is not gift:
            refused = "There's no gift waiting for you."
        if refused:
            await interaction.response.send_message(refused, ephemeral=True)
            return
        user = state.economy["users"][str(self.uid)]
        prior_paid_at = user.get(PAID_AT, 0.0)
        # Claimed before the await, so a double press pays once.
        user[gift.flag], user[PAID_AT] = False, time.time()
        try:
            await add_balance(self.uid, gift.amount)   # persists both with the row
        except Exception:
            user[gift.flag], user[PAID_AT] = True, prior_paid_at
            raise
        await interaction.response.defer()
        try:
            await interaction.message.edit(embed=emb(
                gift.done_title,
                gift.done.format(name=interaction.user.display_name, amount=f"{gift.amount:,}"), C_GREEN,
            ), view=None)
        except discord.HTTPException:
            pass
        dailies = interaction.client.get_cog("DailiesCog")
        if dailies is not None:
            await dailies._run_dailies(interaction.user, interaction.channel, guild)


def gift_view(gift: Gift, uid: int) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(AcceptGiftButton(gift, uid))
    return view
