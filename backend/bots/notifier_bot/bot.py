import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

import bots.notifier_bot.handlers.queue as queue
import bots.notifier_bot.handlers.start as start
from bots.notifier_bot.keyboards.webapp import get_webapp_url

log = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("NOTIFY_BOT_TOKEN")
BOT_ONLINE = os.getenv("NOTIFY_BOT_ONLINE") == "true"

BOT_COMMANDS = [
    BotCommand(command="start", description="Почати роботу з ботом"),
    BotCommand(command="help", description="Список доступних команд"),
    BotCommand(command="settings", description="Налаштувати сповіщення"),
    BotCommand(command="queue", description="Графік відключень на сайті"),
]

dp = Dispatcher()
bot: Bot | None = None

if BOT_ONLINE and BOT_TOKEN:
    try:
        bot = Bot(BOT_TOKEN)
    except Exception:
        bot = None


async def configure_bot_ui(target_bot: Bot) -> None:
    try:
        await target_bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Сповіщення",
                web_app=WebAppInfo(url=get_webapp_url()),
            )
        )
    except Exception as exc:
        log.warning("Failed to set chat menu button: %s", exc)

    try:
        await target_bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        log.warning("Failed to set bot commands: %s", exc)


async def start_bot():
    if not BOT_ONLINE or not BOT_TOKEN:
        return

    global bot
    if bot is None:
        try:
            bot = Bot(BOT_TOKEN)
        except Exception:
            return

    if queue.router.parent_router is None:
        dp.include_router(queue.router)
    if start.router.parent_router is None:
        dp.include_router(start.router)

    await configure_bot_ui(bot)
    await dp.start_polling(bot)


def get_bot() -> Bot | None:
    return bot
