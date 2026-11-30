import os

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

DEFAULT_WEBAPP_URL = "https://likhtarychok.org/tg"


def get_webapp_url() -> str:
    url = (os.getenv("TG_WEBAPP_URL") or "").strip()
    return url or DEFAULT_WEBAPP_URL


def webapp_settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚙️ Налаштувати сповіщення",
                    web_app=WebAppInfo(url=get_webapp_url()),
                )
            ]
        ]
    )
