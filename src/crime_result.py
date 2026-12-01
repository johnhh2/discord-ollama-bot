"""Buttons under a finished `!steal` or `!mug`: Jailbreak and Bail when the
player is in jail (a successful property theft can still end there), Try
again when they walked away with nothing, none otherwise.

Try again runs the same typed command on the same target. A steal reopens its
panel with the pick made, so Submit still comes first; a mug pays its fee again.
"""
from __future__ import annotations

from src.command_menu import Action, Call, CommandMenu

JAIL_ACTIONS = [
    Action(label="Jailbreak", emoji="🔓", command="jailbreak"),
    Action(label="Bail", emoji="💸", command="bail"),
]


class CrimeResultMenu(CommandMenu):
    def __init__(self, bot, owner_id: int, actions: list[Action]):
        super().__init__(bot, owner_id, actions)
        self.for_jail = actions is JAIL_ACTIONS

    async def run(self, interaction, action, values) -> None:
        from src.cogs.economy_cog import _is_jailed  # at call time: economy_cog imports this module
        await super().run(interaction, action, values)
        if self.for_jail and not self.is_finished() and not _is_jailed(self.owner_id):
            self.stop()
            await self.strip()


def _retry(command: str, build) -> Action:
    return Action(label="Try again", emoji="🔁", command=command, build=build, once=True)


def _retry_member(command: str, target, *args: str, pass_args: bool) -> Action:
    def build(values, guild):
        member = guild.get_member(target.id) if guild is not None else None
        if member is None:
            return f"**{target.display_name}** isn't in this server any more."
        return Call(args=(member, *args) if pass_args else (member,), mentions=(member,),
                    content=" ".join((f"!{command}", member.mention, *args)))
    return _retry(command, build)


def retry_steal(target, tier: int) -> Action:
    # cmd_steal reads the tier off the message text, not an argument.
    return _retry_member("steal", target, str(tier), pass_args=False)


def retry_mug(target, amount: int) -> Action:
    return _retry_member("mug", target, str(amount), pass_args=True)


def retry_property(prop: dict) -> Action:
    return _retry("steal", lambda values, guild: Call(args=(prop,), content=f"!steal {prop['name']}"))


async def show_crime_result(bot, ctx, msg, embed, *, retry: Action | None = None) -> None:
    """Edit `msg` into the result. `retry` is the failed crime's Try again;
    jail replaces it."""
    from src.cogs.economy_cog import _is_jailed
    actions = JAIL_ACTIONS if _is_jailed(ctx.author.id) else [retry] if retry else None
    if actions is None:
        await msg.edit(embed=embed)
        return
    view = CrimeResultMenu(bot, ctx.author.id, actions)
    view.message = msg
    await msg.edit(embed=embed, view=view)
