import hashlib
import hmac
import json
import os
import time
from typing import Any
from urllib.parse import parse_qsl

from fastapi import Header, HTTPException

MAX_AUTH_AGE_SECONDS = 24 * 60 * 60  # 24 hours
MAX_FUTURE_SKEW_SECONDS = 300  # 5 minutes clock skew tolerance


class TelegramAuthError(ValueError):
    """Raised when Telegram WebApp initData validation fails."""


def validate_init_data(
    init_data: str,
    bot_token: str | None = None,
    *,
    max_age_seconds: int = MAX_AUTH_AGE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Validate Telegram WebApp initData per Telegram's specification:
      secret_key = HMAC_SHA256(key=b"WebAppData", msg=bot_token)
      hash = HMAC_SHA256(key=secret_key, msg=data_check_string).hexdigest()
    Returns parsed user dict (guaranteed to contain integer 'id').
    Raises TelegramAuthError on any validation failure.
    """
    if not isinstance(init_data, str) or not init_data.strip():
        raise TelegramAuthError("Missing initData")

    token = bot_token if bot_token is not None else os.getenv("NOTIFY_BOT_TOKEN")
    if not token or not token.strip():
        raise TelegramAuthError("Telegram bot token is not configured")

    pairs = parse_qsl(init_data, keep_blank_values=True)
    if not pairs:
        raise TelegramAuthError("Malformed initData")

    params: dict[str, str] = {}
    for key, value in pairs:
        if key in params:
            raise TelegramAuthError("Duplicate parameter in initData")
        params[key] = value

    received_hash = params.pop("hash", None)
    if not received_hash:
        raise TelegramAuthError("Missing hash in initData")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise TelegramAuthError("Invalid initData signature")

    raw_auth_date = params.get("auth_date")
    if not raw_auth_date:
        raise TelegramAuthError("Missing auth_date in initData")
    try:
        auth_date = int(raw_auth_date)
    except ValueError as exc:
        raise TelegramAuthError("Invalid auth_date in initData") from exc

    now_ts = int(time.time() if now is None else now)
    if auth_date <= 0 or (now_ts - auth_date) > max_age_seconds:
        raise TelegramAuthError("initData has expired")
    if auth_date > now_ts + MAX_FUTURE_SKEW_SECONDS:
        raise TelegramAuthError("initData auth_date is in the future")

    raw_user = params.get("user")
    if not raw_user:
        raise TelegramAuthError("Missing user in initData")
    try:
        user = json.loads(raw_user)
    except json.JSONDecodeError as exc:
        raise TelegramAuthError("Invalid user JSON in initData") from exc

    if not isinstance(user, dict):
        raise TelegramAuthError("Invalid user payload in initData")

    user_id = user.get("id")
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise TelegramAuthError("Invalid user id in initData")

    return user


def get_current_tg_user(
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict[str, Any]:
    """FastAPI dependency that authenticates a Telegram WebApp user via X-Telegram-Init-Data."""
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Missing X-Telegram-Init-Data header")
    try:
        return validate_init_data(x_telegram_init_data)
    except TelegramAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
