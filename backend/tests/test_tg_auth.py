import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode

os.environ["DB_ONLINE"] = "false"
os.environ["REDIS_ONLINE"] = "false"
os.environ["ONLINE"] = "false"

import pytest
from fastapi.testclient import TestClient

import main
from untils import tg_auth, tg_rules

TEST_BOT_TOKEN = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"


def build_init_data(
    user: dict | str | None = None,
    *,
    bot_token: str = TEST_BOT_TOKEN,
    auth_date: int | None = None,
    extra: dict[str, str] | None = None,
    override_hash: str | None = None,
    include_hash: bool = True,
) -> str:
    params: dict[str, str] = {}
    if auth_date is not None:
        params["auth_date"] = str(auth_date)
    else:
        params["auth_date"] = str(int(time.time()))

    if user is not None:
        params["user"] = user if isinstance(user, str) else json.dumps(user, separators=(",", ":"))

    if extra:
        params.update(extra)

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if include_hash:
        params["hash"] = override_hash if override_hash is not None else computed_hash

    return urlencode(params)


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.setenv("NOTIFY_BOT_TOKEN", TEST_BOT_TOKEN)
    tg_rules.clear_cache()
    yield
    tg_rules.clear_cache()


def test_validate_init_data_success():
    now = 1_750_000_000
    init_data = build_init_data(
        {"id": 987654321, "first_name": "Oleh", "username": "oleh_dev"},
        auth_date=now - 120,
        extra={"query_id": "AAEAAAE"},
    )
    user = tg_auth.validate_init_data(init_data, now=now)
    assert user["id"] == 987654321
    assert user["first_name"] == "Oleh"
    assert user["username"] == "oleh_dev"


def test_validate_init_data_rejects_wrong_token():
    now = 1_750_000_000
    init_data = build_init_data({"id": 42}, bot_token="wrong:token", auth_date=now)
    with pytest.raises(tg_auth.TelegramAuthError, match="signature"):
        tg_auth.validate_init_data(init_data, now=now)


def test_validate_init_data_rejects_tampered_payload():
    now = 1_750_000_000
    valid = build_init_data({"id": 42}, auth_date=now)
    tampered = valid.replace("42", "99")
    with pytest.raises(tg_auth.TelegramAuthError, match="signature"):
        tg_auth.validate_init_data(tampered, now=now)


def test_validate_init_data_rejects_missing_hash():
    now = 1_750_000_000
    init_data = build_init_data({"id": 42}, auth_date=now, include_hash=False)
    with pytest.raises(tg_auth.TelegramAuthError, match="hash"):
        tg_auth.validate_init_data(init_data, now=now)


def test_validate_init_data_rejects_missing_bot_token(monkeypatch):
    monkeypatch.delenv("NOTIFY_BOT_TOKEN", raising=False)
    now = 1_750_000_000
    init_data = build_init_data({"id": 42}, auth_date=now)
    with pytest.raises(tg_auth.TelegramAuthError, match="token"):
        tg_auth.validate_init_data(init_data, now=now)


def test_validate_init_data_expiry_24h_boundary():
    now = 1_750_000_000
    # Exactly 24h old is still accepted
    borderline = build_init_data({"id": 42}, auth_date=now - 86400)
    assert tg_auth.validate_init_data(borderline, now=now)["id"] == 42

    # 24h + 1s old is rejected
    expired = build_init_data({"id": 42}, auth_date=now - 86401)
    with pytest.raises(tg_auth.TelegramAuthError, match="expired"):
        tg_auth.validate_init_data(expired, now=now)


def test_validate_init_data_rejects_far_future_auth_date():
    now = 1_750_000_000
    future = build_init_data({"id": 42}, auth_date=now + 600)
    with pytest.raises(tg_auth.TelegramAuthError, match="future"):
        tg_auth.validate_init_data(future, now=now)


def test_validate_init_data_rejects_invalid_user():
    now = 1_750_000_000
    no_user = build_init_data(None, auth_date=now)
    with pytest.raises(tg_auth.TelegramAuthError, match="user"):
        tg_auth.validate_init_data(no_user, now=now)

    bad_json = build_init_data("{not-json", auth_date=now)
    with pytest.raises(tg_auth.TelegramAuthError, match="user"):
        tg_auth.validate_init_data(bad_json, now=now)

    bool_id = build_init_data({"id": True}, auth_date=now)
    with pytest.raises(tg_auth.TelegramAuthError, match="user id"):
        tg_auth.validate_init_data(bool_id, now=now)


def test_validate_init_data_rejects_duplicate_keys():
    now = 1_750_000_000
    valid = build_init_data({"id": 42}, auth_date=now)
    dup = f"{valid}&auth_date={now}"
    with pytest.raises(tg_auth.TelegramAuthError, match="Duplicate"):
        tg_auth.validate_init_data(dup, now=now)


def test_api_auth_dependency_returns_401():
    client = TestClient(main.app)

    # Missing header -> 401 (not 422)
    resp = client.get("/api/tg/rules")
    assert resp.status_code == 401

    # Bad signature -> 401
    bad = build_init_data({"id": 100}, bot_token="wrong:token")
    resp = client.get("/api/tg/rules", headers={"X-Telegram-Init-Data": bad})
    assert resp.status_code == 401

    # Expired -> 401
    expired = build_init_data({"id": 100}, auth_date=int(time.time()) - 90000)
    resp = client.get("/api/tg/rules", headers={"X-Telegram-Init-Data": expired})
    assert resp.status_code == 401

    # Valid -> 200
    good = build_init_data({"id": 100})
    resp = client.get("/api/tg/rules", headers={"X-Telegram-Init-Data": good})
    assert resp.status_code == 200
