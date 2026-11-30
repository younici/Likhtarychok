from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bots.notifier_bot.keyboards.webapp import webapp_settings_kb

router = Router()

QUEUE_MESSAGE = (
    "Посилання на сайт з графіками відключення світла: https://likhtarychok.org/graph"
)

SETTINGS_MESSAGE = (
    "Натисніть кнопку нижче, щоб налаштувати сповіщення (до 10 правил):"
)

MOVED_TO_WEBAPP_MESSAGE = (
    "Керування сповіщеннями перенесено у веб-додаток — тепер там можна налаштувати до 10 правил "
    "(черга, вимкнення або увімкнення світла, за скільки хвилин попереджати).\n\n"
    "Натисніть кнопку нижче, щоб відкрити налаштування:"
)


@router.message(Command("queue"))
async def bot_queue_cmd(msg: Message):
    await msg.answer(QUEUE_MESSAGE)


@router.message(Command("settings"))
async def bot_settings_cmd(msg: Message):
    await msg.answer(SETTINGS_MESSAGE, reply_markup=webapp_settings_kb())


@router.message(Command("set_queue"))
async def bot_set_queue(msg: Message):
    await msg.answer(MOVED_TO_WEBAPP_MESSAGE, reply_markup=webapp_settings_kb())


@router.message(Command("delete_queue"))
async def bot_delete_queue(msg: Message):
    await msg.answer(MOVED_TO_WEBAPP_MESSAGE, reply_markup=webapp_settings_kb())
