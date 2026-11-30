from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from bots.notifier_bot.keyboards.webapp import webapp_settings_kb

router = Router()

HELP_MESSAGE = (
    "/start — привітання та швидкий старт\n"
    "/settings — налаштувати сповіщення (до 10 правил)\n"
    "/queue — посилання на сайт із графіками відключень світла\n"
    "/help — показати цей список команд"
)

FUNDING_NOTICE = "\n⚠️ Через брак фінансування проєкту сповіщення можуть деякий час працювати нестабільно. Рекомендуємо також час від часу перевіряти графік на сайті.\n"

START_MESSAGE = (
    "Привіт! Цей бот створений для сайту https://likhtarychok.org\n\n"
    "Ви можете налаштувати до 10 власних сповіщень у веб-додатку: "
    "обрати чергу, подію (вимкнення або увімкнення світла) та за скільки хвилин попереджати.\n\n"
    "Натисніть кнопку нижче або скористайтесь командою /settings, щоб керувати сповіщеннями.\n"
    "Для перегляду доступних команд напишіть /help\n"
    + FUNDING_NOTICE
)


@router.message(CommandStart())
async def bot_start_cmd(msg: Message):
    await msg.answer(START_MESSAGE, reply_markup=webapp_settings_kb())


@router.message(Command("help"))
async def bot_help_cmd(msg: Message):
    await msg.answer(HELP_MESSAGE)
