"""Read the Components V2 scratchoff messages the way a player sees them."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from discord import ui


def layout_text(view) -> str:
    """Every text block in order, one per line, with separators as `---`."""
    parts = []
    for item in view.walk_children():
        if isinstance(item, ui.TextDisplay):
            parts.append(item.content)
        elif isinstance(item, ui.Separator):
            parts.append("---")
    return "\n".join(parts)


def layout_titles(view) -> list[str]:
    """The scratchoff headings, without the daily reward's above them."""
    return [line.removeprefix("### ") for line in layout_text(view).splitlines()
            if line.startswith("### ") and "Daily Reward" not in line]


def layout_title(view) -> str:
    return layout_titles(view)[0]


def card_lines(view) -> list[str]:
    return [line for line in layout_text(view).splitlines() if line.startswith("**Card ")]


def button_ids(view) -> list[str]:
    return [item.custom_id for item in view.walk_children() if getattr(item, "custom_id", None)]


class FakePress:
    """The interaction behind one button press. `view` is the pressed
    message's latest layout and `told` the last private reply."""

    def __init__(self, bot, message, user, guild, channel):
        self.id = 1
        self.client = bot
        self.message = message
        self.user = user
        self.guild = guild
        self.channel = channel
        self.view = None
        self.told = None
        self.response = SimpleNamespace(defer=AsyncMock(), send_message=self._tell)
        self.followup = SimpleNamespace(send=self._tell)

    async def _tell(self, content, *, ephemeral=False):
        assert ephemeral
        self.told = content

    async def edit_original_response(self, *, view, **kwargs):
        self.view = view


async def press(bot, message, user, guild, channel, prefix: str) -> FakePress:
    """Press the button on `message` whose custom_id starts with `prefix`."""
    button = next(item for item in message.view.walk_children()
                  if getattr(item, "custom_id", None) and item.custom_id.startswith(prefix))
    interaction = FakePress(bot, message, user, guild, channel)
    await button.callback(interaction)
    return interaction


def partial_messageable(channel):
    """`bot.get_partial_messageable` for a fake channel with `messages`."""
    return SimpleNamespace(get_partial_message=lambda mid: channel.messages[mid])
