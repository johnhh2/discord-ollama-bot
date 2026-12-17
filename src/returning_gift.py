"""Returning player gift: RETURNING_GIFT coins for a player whose last daily
claim was RETURNING_GIFT_DAYS or more gameplay days ago, offered with an
Accept Gift button on their next 🗓️ dailies click. See CLAUDE.md: Returning
player gift.

The gift is owed per user, not per server (balances are global), and the
whole feature is one bot-wide switch, `!settings returning-gift`.
"""
import time

import discord
from discord import ui

from src import state
from src.config import RETURNING_GIFT, RETURNING_GIFT_DAYS
from src.helpers import emb, C_GOLD, C_GREEN

SETTING_KEY = "returning_gift"   # in state.bot_settings: "on" / "off", missing means on
GIFT_TITLE = "🎁 Collect your returning player bonus"


def enabled() -> bool:
    # bot_settings round-trips through text, so a stored False would load as
    # the truthy "False"; "off" is the only off value.
    return state.bot_settings.get(SETTING_KEY, "on") != "off"


def note_return(uid: int) -> None:
    """Mark the gift owed if `uid` is back from a long absence.

    Claim paths call it synchronously before they stamp the claim, so the
    gift survives being claimed by the auto-daily or `!daily` before the
    player ever clicks 🗓️. A player who never claimed gets the first-claim
    welcome instead.
    """
    from src.economy import gameplay_day
    user = state.economy["users"].get(str(uid))
    if not enabled() or user is None or user.get("returning_gift"):
        return
    # claim_daily stamps last_daily only on the first claim; property_paid_at
    # is stamped on every claim. The gift's own time covers the claim that
    # follows it, which would otherwise see the same absence and owe it again.
    last = max(float(user.get(key) or 0.0) for key in ("property_paid_at", "last_daily", "returning_gift_paid_at"))
    if last > 0 and gameplay_day(time.time()) - gameplay_day(last) >= RETURNING_GIFT_DAYS:
        user["returning_gift"] = True


def gift_owed(uid: int) -> bool:
    user = state.economy["users"].get(str(uid)) or {}
    return enabled() and bool(user.get("returning_gift"))


def gift_embed(member) -> discord.Embed:
    return emb(GIFT_TITLE, f"Welcome back, **{member.display_name}**! Here's **{RETURNING_GIFT:,} 🪙** "
                           "to get you going again.", C_GOLD)


class AcceptGiftButton(ui.DynamicItem[ui.Button], template=r"returninggift:(?P<uid>\d+)"):
    """Pays the gift, then runs the player's dailies as the 🗓️ click would have."""

    def __init__(self, uid: int):
        super().__init__(ui.Button(label="Accept Gift", emoji="🎁", style=discord.ButtonStyle.success,
                                   custom_id=f"returninggift:{uid}"))
        self.uid = uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]))

    async def callback(self, interaction: discord.Interaction):
        from src.economy import add_balance
        from src.features import feature_enabled
        from src.permissions import is_silenced
        guild = interaction.guild
        if is_silenced(interaction.user.id, guild.id if guild else None):
            await interaction.response.defer()
            return
        refused = None
        if interaction.user.id != self.uid:
            refused = "This gift isn't yours."
        elif guild is None or not feature_enabled(guild.id, "economy"):
            refused = "The economy is off here."
        elif not gift_owed(self.uid):
            refused = "There's no gift waiting for you."
        if refused:
            await interaction.response.send_message(refused, ephemeral=True)
            return
        user = state.economy["users"][str(self.uid)]
        prior_paid_at = user.get("returning_gift_paid_at", 0.0)
        # Claimed before the await, so a double press pays once.
        user["returning_gift"], user["returning_gift_paid_at"] = False, time.time()
        try:
            await add_balance(self.uid, RETURNING_GIFT)   # persists both with the row
        except Exception:
            user["returning_gift"], user["returning_gift_paid_at"] = True, prior_paid_at
            raise
        await interaction.response.defer()
        try:
            await interaction.message.edit(embed=emb(
                "🎁 Returning player bonus",
                f"**{RETURNING_GIFT:,} 🪙** added. Welcome back, **{interaction.user.display_name}**!", C_GREEN,
            ), view=None)
        except discord.HTTPException:
            pass
        dailies = interaction.client.get_cog("DailiesCog")
        if dailies is not None:
            await dailies._run_dailies(interaction.user, interaction.channel, guild)


def gift_view(uid: int) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(AcceptGiftButton(uid))
    return view
