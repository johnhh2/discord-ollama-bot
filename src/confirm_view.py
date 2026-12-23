"""Reusable Confirm/Cancel purchase prompt for variable-cost commands.

The caller is responsible for charging *after* a True return — confirm_purchase
deliberately does not touch balances. This lets the caller re-validate state
(balance, jail status, etc.) right before debiting, since state can drift
during the timeout window. When the wallet is short, Confirm also approves
the rest from savings, which the charge then takes (src/spending.py).
"""
from __future__ import annotations

import logging

import discord
from discord import ui

from src.helpers import emb, C_GREEN, C_GREY, C_GOLD, C_RED


NOT_YOURS = "Not your purchase."

log = logging.getLogger(__name__)


async def acknowledge(interaction: discord.Interaction) -> None:
    """Ack a press whose result is already recorded and whose view is
    stopped. Discord answers 404 (code 10062) to an ack that reaches it past
    its three-second window; the press was real, so the result stands. A
    view left waiting instead would act on it only at its timeout."""
    try:
        await interaction.response.defer()
    except discord.NotFound:
        log.warning("interaction %s expired before its ack; the press still counts",
                    getattr(interaction, "id", "?"))


def price_changed(what: str, price: int) -> discord.Embed:
    """The refusal when a price moved during its prompt: a global event's
    sale can start or end at 5am while the prompt is open."""
    return emb("🏷️ Price Changed", f"{what} now costs **{price:,} 🪙**. You were not charged; "
                                    "buy again at the new price.", C_RED)


class _ConfirmView(ui.View):
    def __init__(self, payer_id: int, timeout: float, not_yours: str = NOT_YOURS):
        super().__init__(timeout=timeout)
        self.payer_id = payer_id
        self.not_yours = not_yours
        self.value: bool | None = None

    @ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.payer_id:
            await interaction.response.send_message(self.not_yours, ephemeral=True)
            return
        self.value = True
        self.stop()
        await acknowledge(interaction)

    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.payer_id:
            await interaction.response.send_message(self.not_yours, ephemeral=True)
            return
        self.value = False
        self.stop()
        await acknowledge(interaction)


async def confirm_prompt(
    ctx,
    *,
    title: str,
    description: str,
    payer: discord.Member,
    timeout: float = 30.0,
    not_yours: str = NOT_YOURS,
    color: int = C_GOLD,
    confirm_style: discord.ButtonStyle = discord.ButtonStyle.success,
    silent: bool = False,
) -> bool:
    """Show a Confirm/Cancel embed with a free-form body. Returns True only
    if `payer` clicks Confirm (False on Cancel or timeout). The generic core
    behind confirm_purchase — use directly when the "Cost:" framing doesn't
    fit (e.g. an offer paying the user). `silent` is for a bare channel,
    whose send is loud by default."""
    body = (
        f"{description}\n\n"
        f"Click **Confirm** within {int(timeout)}s to proceed."
    )
    view = _ConfirmView(payer_id=payer.id, timeout=timeout, not_yours=not_yours)
    view.confirm.style = confirm_style
    msg = await ctx.send(embed=emb(title, body, color), view=view, **({"silent": True} if silent else {}))

    timed_out = await view.wait()

    if timed_out and view.value is None:
        closing, result = emb(f"⌛ {title} — Timed Out", description, C_GREY), False
    elif view.value is True:
        closing, result = emb(f"✅ {title} — Confirmed", description, C_GREEN), True
    else:
        closing, result = emb(f"🚫 {title} — Cancelled", description, C_GREY), False

    try:
        await msg.edit(embed=closing, view=None)
    except discord.HTTPException:
        pass  # closing edit is cosmetic — the result stands either way
    return result


class _ChoiceView(ui.View):
    """One button per choice plus Cancel. `value` is the picked choice's
    value, False on Cancel, None while waiting / after a timeout."""

    def __init__(self, payer_id: int, choices: list[dict], timeout: float, not_yours: str = NOT_YOURS):
        super().__init__(timeout=timeout)
        self.payer_id = payer_id
        self.not_yours = not_yours
        self.value = None
        for choice in choices:
            self.add_item(_ChoiceButton(choice))
        self.add_item(_ChoiceCancel())


class _ChoiceButton(ui.Button):
    def __init__(self, choice: dict):
        super().__init__(
            label=choice["label"],
            style=choice.get("style") or (
                discord.ButtonStyle.primary if choice.get("default") else discord.ButtonStyle.secondary
            ),
        )
        self.choice_value = choice["value"]

    async def callback(self, interaction: discord.Interaction):
        view: _ChoiceView = self.view  # type: ignore[assignment]
        if interaction.user.id != view.payer_id:
            await interaction.response.send_message(view.not_yours, ephemeral=True)
            return
        view.value = self.choice_value
        view.stop()
        await acknowledge(interaction)


class _ChoiceCancel(ui.Button):
    def __init__(self):
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        view: _ChoiceView = self.view  # type: ignore[assignment]
        if interaction.user.id != view.payer_id:
            await interaction.response.send_message(view.not_yours, ephemeral=True)
            return
        view.value = False
        view.stop()
        await acknowledge(interaction)


async def confirm_choice(
    ctx,
    *,
    title: str,
    description: str,
    choices: list[dict],
    payer: discord.Member,
    timeout: float = 60.0,
    not_yours: str = NOT_YOURS,
):
    """Show an embed with one button per choice (plus Cancel) and return the
    picked choice's `value`, or None on Cancel / timeout. Each choice is
    `{"label": str, "value": Any, "default": bool?, "style": ButtonStyle?}`
    — the default choice renders as the highlighted (primary) button. Like
    confirm_prompt, this never charges: the caller re-validates and debits
    after it returns, since state can drift while the buttons are up."""
    body = (
        f"{description}\n\n"
        f"Pick one within {int(timeout)}s to proceed."
    )
    view = _ChoiceView(payer_id=payer.id, choices=choices, timeout=timeout, not_yours=not_yours)
    msg = await ctx.send(embed=emb(title, body, C_GOLD), view=view)

    timed_out = await view.wait()

    if timed_out and view.value is None:
        closing, result = emb(f"⌛ {title} — Timed Out", description, C_GREY), None
    elif view.value is False or view.value is None:
        closing, result = emb(f"🚫 {title} — Cancelled", description, C_GREY), None
    else:
        picked = next((c["label"] for c in choices if c["value"] == view.value), str(view.value))
        closing, result = emb(f"✅ {title} — {picked}", description, C_GREEN), view.value

    try:
        await msg.edit(embed=closing, view=None)
    except discord.HTTPException:
        pass  # cosmetic, as in confirm_prompt
    return result


async def confirm_purchase(
    ctx,
    *,
    title: str,
    description: str,
    cost: int,
    payer: discord.Member,
    timeout: float = 30.0,
    color: int = C_GOLD,
    confirm_style: discord.ButtonStyle = discord.ButtonStyle.success,
) -> bool:
    """Show a Confirm/Cancel embed with a Cost line, saying what comes out of
    savings when the wallet is short. Returns True only if `payer` clicks
    Confirm."""
    from src.spending import approve_savings, savings_needed, savings_note  # it imports this module
    short = savings_needed(payer.id, cost, getattr(ctx, "guild", None))
    note = f"\n{savings_note(payer.id, short)}" if short else ""
    confirmed = await confirm_prompt(
        ctx,
        title=title,
        description=f"{description}\n\n**Cost:** {cost:,} 🪙{note}",
        payer=payer,
        timeout=timeout,
        color=color,
        confirm_style=confirm_style,
    )
    if confirmed and short:
        approve_savings(payer.id, short)
    return confirmed
