from bots.notifier_bot.bot import get_bot

import logging

log = logging.getLogger(__name__)


async def send_notify(id: int, msg: str, **kwargs):
    """Send a Telegram notification message to user `id`."""
    bot = get_bot()
    if bot is None:
        raise RuntimeError("Bot is not initialized")
    await bot.send_message(id, msg, **kwargs)
