"""`!visitor`: answer the day's visitor (src/visitors.py). The prompt's two
buttons forward here."""
from discord.ext import commands

from src import visitors
from src.economy import _ensure_user


class VisitorsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        # Registered by custom_id, so a prompt posted before a restart still answers.
        self.bot.add_dynamic_items(visitors.VisitorButton)

    @commands.command(name="visitor", aliases=["visitors", "stranger"],
                      help="Show the visitor your dailies click brought, or answer them",
                      usage="[answer]")
    async def cmd_visitor(self, ctx: commands.Context, choice: str = None):
        await _ensure_user(ctx.author.id)
        await visitors.answer(ctx, choice)


async def setup(bot):
    await bot.add_cog(VisitorsCog(bot))
