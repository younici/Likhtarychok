import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

DEFAULT_WEBAPP_URL = "https://likhtarychok.org/tg"
DEFAULT_WEBAPP_VERSION = "3"


def get_webapp_url() -> str:
    url = (os.getenv("TG_WEBAPP_URL") or "").strip() or DEFAULT_WEBAPP_URL
    raw_ver = os.environ.get("TG_WEBAPP_VERSION")
    ver = DEFAULT_WEBAPP_VERSION if raw_ver is None else raw_ver.strip()
    if not ver:
        return url

    parts = urlsplit(url)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    if any(k == "v" for k, _ in query_pairs):
        return url

    ver_param = urlencode([("v", ver)])
    new_query = f"{parts.query}&{ver_param}" if parts.query else ver_param
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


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
