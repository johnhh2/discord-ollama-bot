"""The ⚙️ panel on the dailies embed: a player's own `!daily` settings.

A pick runs the typed command (`!daily property on`, ...) with its reply
captured, so the panel never writes a setting. A new one is a `Setting`.
"""
from __future__ import annotations

from dataclasses import dataclass

import discord
from discord import ui

from src import state
from src.forwarding import CapturingContext, button_context, forward, refusal_for
from src.helpers import emb, C_GOLD
from src.permissions import is_silenced

SETTINGS_TIMEOUT = 240.0  # under the dailies channel's 5-minute cleanup


@dataclass(frozen=True)
class Setting:
    command: str   # the typed command, which takes on|off
    key: str       # the user's field
    default: bool
    emoji: str
    label: str
    on: str        # what each state does, ≤100 chars for the dropdown
    off: str

    def enabled(self, uid: int) -> bool:
        return bool(state.economy["users"].get(str(uid), {}).get(self.key, self.default))


SETTINGS = (
    Setting("daily instant", "daily_instant", True, "🎫", "Instant scratchoffs",
            "Your scratchoffs are all revealed at once.",
            "You reveal each scratchoff with its Scratch button."),
    Setting("daily property", "daily_gamble_property", False, "🏠", "Bet property revenue",
            "Property revenue joins the bet after your scratchoffs.",
            "Property revenue stays out of the bet after your scratchoffs."),
    Setting("daily tickets", "daily_ticket_everywhere", True, "🎟️", "Tickets in every server",
            "A ticket bought under your scratchoffs is bought in every server you're in, full price each.",
            "A ticket bought under your scratchoffs is bought only in that server."),
    Setting("daily autoticket", "daily_ticket_auto", False, "🛒", "Buy the lottery ticket for me",
            "Today's lottery ticket is bought for you once your scratchoffs are revealed.",
            "You buy today's lottery ticket with the 🎟️ button under your scratchoffs."),
)


class DailySettingsView(ui.View):
    def __init__(self, bot, owner):
        super().__init__(timeout=SETTINGS_TIMEOUT)
        self.bot = bot
        self.owner = owner
        self.message = None
        self.notice: "discord.Embed | None" = None
        self.build()

    def build(self) -> None:
        self.clear_items()
        self.add_item(_SettingSelect(self.owner.id))

    def embed(self) -> discord.Embed:
        uid = self.owner.id
        lines = [
            f"{s.emoji} **{s.label}:** {'On' if s.enabled(uid) else 'Off'}\n{s.on if s.enabled(uid) else s.off}"
            for s in SETTINGS
        ]
        e = emb(f"⚙️ {self.owner.display_name}'s Dailies Settings", "\n\n".join(lines), C_GOLD)
        if self.notice is not None:
            e.add_field(name=self.notice.title or "Result", value=(self.notice.description or "—")[:1024],
                        inline=False)
        return e

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_silenced(interaction.user.id, interaction.guild.id if interaction.guild else None):
            await interaction.response.defer()
            return False
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message("Not your settings. React with ⚙️ for your own.", ephemeral=True)
            return False
        return True

    async def pick(self, interaction: discord.Interaction, name: str, word: str) -> None:
        command = self.bot.get_command(name)
        ctx = button_context(self.bot, interaction, command, content=f"!{name} {word}")
        refused = refusal_for(ctx, command)
        if refused:
            await interaction.response.send_message(refused, ephemeral=True)
            return
        await interaction.response.defer()
        cap = CapturingContext(ctx)
        await forward(cap, command, word)
        self.notice = cap.last if isinstance(cap.last, discord.Embed) else None
        self.build()
        await interaction.edit_original_response(embed=self.embed(), view=self)

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass  # already cleaned up


class _SettingSelect(ui.Select):
    def __init__(self, uid: int):
        options = []
        for s in SETTINGS:
            enabled = s.enabled(uid)
            # The value names the new state, so a stale menu can't flip a
            # setting the other way.
            options.append(discord.SelectOption(
                label=f"Turn {'off' if enabled else 'on'}: {s.label}", emoji=s.emoji,
                description=s.off if enabled else s.on,
                value=f"{s.command}|{'off' if enabled else 'on'}",
            ))
        super().__init__(placeholder="Change a setting…", options=options)

    async def callback(self, interaction: discord.Interaction):
        name, _sep, word = self.values[0].partition("|")
        await self.view.pick(interaction, name, word)


async def open_daily_settings(bot, member, channel) -> None:
    view = DailySettingsView(bot, member)
    view.message = await channel.send(embed=view.embed(), view=view, silent=True)
