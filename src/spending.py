"""Paying from the wallet, topped up from savings when the player says so.

A price the wallet can't cover but wallet + savings can is offered as a
Confirm/Cancel prompt: `offer_savings` on its own, or a line on the purchase
prompt (`confirm_purchase`). Neither moves a coin. They record how much of
the player's savings may be used, and `spend` takes it in the same
synchronous step as the charge, so a purchase refused after the prompt
leaves savings alone.

The approval lives in a ContextVar because Discord events each run in their
own task: it reaches the charge at the end of this command and no other.

Ask before claiming anything (see AGENTS.md: Spending from savings).
"""
from __future__ import annotations

from contextvars import ContextVar
from types import SimpleNamespace

from src import economy, state
from src.confirm_view import confirm_prompt
from src.features import feature_enabled

NOT_YOURS = "Those aren't your savings."

# Replaced, never mutated: a copied context would share a mutated dict.
_approved: ContextVar[dict[int, int]] = ContextVar("savings_approved", default={})
_wallet_only: ContextVar[frozenset[int]] = ContextVar("wallet_only", default=frozenset())


def keep_to_wallet(uid: int) -> None:
    """Offer no savings for the rest of this command: its amount was a share
    of the wallet (`50%`, `all`)."""
    _wallet_only.set(_wallet_only.get() | {uid})


def approve_savings(uid: int, amount: int) -> None:
    """Let this command's next `spend` take up to `amount` from savings."""
    _approved.set({**_approved.get(), uid: amount})


def _wallet(uid: int) -> int:
    return int(state.economy["users"].get(str(uid), {}).get("balance", 0) or 0)


def spendable(uid: int) -> int:
    """The wallet plus whatever savings this command was allowed to use."""
    return _wallet(uid) + min(_approved.get().get(uid, 0), int(economy.savings_value(uid)))


def savings_needed(uid: int, cost: int, guild) -> int:
    """What savings would have to add to pay `cost`; 0 when the wallet covers
    it or savings can't be offered. The gates are `!withdraw`'s, since the
    offer is a withdrawal."""
    from src.level_unlocks import is_locked_for
    short = cost - _wallet(uid)
    if short <= 0 or uid in state.godmode_users or uid in _wallet_only.get():
        return 0
    gid = guild.id if guild else None
    if not feature_enabled(gid, "savings") or (gid and is_locked_for("savings", uid, gid) is not None):
        return 0
    return short if int(economy.savings_value(uid)) >= short else 0


def can_cover(uid: int, cost: int, guild) -> bool:
    """Whether `uid` could pay `cost`, saying yes to savings if asked."""
    return spendable(uid) >= cost or savings_needed(uid, cost, guild) > 0


def savings_note(uid: int, short: int) -> str:
    return (f"🐷 Your wallet has **{_wallet(uid):,} 🪙**. Confirming takes the other "
            f"**{short:,} 🪙** from your savings.")


async def offer_savings(ctx, uid: int, cost: int, *, name: str | None = None) -> bool:
    """Ask `uid` to cover the rest of `cost` from savings, if that's what it
    takes. False only when they said no or didn't answer; the caller stops
    there, the prompt having shown it. True otherwise, including when savings
    can't help: the charge then refuses as usual.

    A long await, so re-check state after it. `ctx` may be a bare channel.
    `name` is for a prompt to someone other than whoever ran the command.
    """
    from src.forwarding import CapturingContext
    short = savings_needed(uid, cost, getattr(ctx, "guild", None))
    if short <= _approved.get().get(uid, 0):
        return True
    if isinstance(ctx, CapturingContext):
        ctx = ctx.uncaptured  # a swallowed prompt can't be pressed
    who = f"**{name}**, this" if name else "This"
    if not await confirm_prompt(
        ctx, title="🐷 Use Your Savings?",
        description=f"{who} costs **{cost:,} 🪙**.\n{savings_note(uid, short)}",
        payer=SimpleNamespace(id=uid), not_yours=NOT_YOURS, silent=True,
    ):
        return False
    approve_savings(uid, short)
    return True


async def spend(uid: int, cost: int) -> bool:
    """Take `cost` from the wallet, and from savings what the player approved.
    False, with nothing taken, when that isn't enough."""
    await economy._ensure_user(uid)
    # No await from here to the last mutation.
    approved = _approved.get().get(uid, 0)
    approve_savings(uid, 0)
    user = state.economy["users"][str(uid)]
    short = max(0, cost - user["balance"])
    if short > approved or (short and not economy.draw_savings(uid, short)):
        return False
    user["balance"] += short - cost
    await economy.save_economy(uid=uid)
    return True
