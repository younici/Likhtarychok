import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Keep the app offline: no DB, Redis, bots or scheduled jobs are needed.
os.environ["DB_ONLINE"] = "false"
os.environ["REDIS_ONLINE"] = "false"
os.environ["ONLINE"] = "false"
os.environ["VAPID_PUBLIC_KEY"] = "test-public-key"
os.environ["NOTIFY_PASS"] = "my_notify_secret"
os.environ["ADMIN_STATS_PASSWORD"] = "secret_pass_123"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pywebpush import WebPushException  # noqa: E402

import main  # noqa: E402
from untils import notifier, subcription  # noqa: E402

# Not used as a context manager, so the lifespan (bots, scheduler) is not started.
client = TestClient(main.app)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8000/x",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/push",
        "https://127.0.0.1/push",
        "https://fcm.googleapis.com@evil.com/x",
        "ftp://fcm.googleapis.com/x",
    ],
)
def test_is_valid_push_endpoint_rejects_untrusted_urls(endpoint):
    assert subcription.is_valid_push_endpoint(endpoint) is False


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/abc123",
        "https://updates.push.services.mozilla.com/wpush/v2/xyz",
        "https://web.push.apple.com/QAbc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ],
)
def test_is_valid_push_endpoint_accepts_known_push_services(endpoint):
    assert subcription.is_valid_push_endpoint(endpoint) is True


def test_subscribe_rejects_ssrf_url():
    resp = client.post(
        "/api/subscribe",
        json={
            "queue": 11,
            "subscription": {
                "endpoint": "http://127.0.0.1/test",
                "keys": {"p256dh": "test-p256dh", "auth": "test-auth"},
            },
        },
    )
    assert resp.status_code == 400


def test_notify_returns_503_when_password_unconfigured(monkeypatch):
    monkeypatch.setattr(main, "NOTIFY_PASS", None)
    resp = client.post(
        "/api/notify",
        json={"title": "Test", "message": "Body", "pass": "anything"},
    )
    assert resp.status_code == 503


def test_notify_returns_401_on_wrong_password(monkeypatch):
    monkeypatch.setattr(main, "NOTIFY_PASS", "real-notify-secret")
    resp = client.post(
        "/api/notify",
        json={"title": "Test", "message": "Body", "pass": "wrong-secret"},
    )
    assert resp.status_code == 401


def test_admin_stats_returns_503_when_passwords_unconfigured(monkeypatch):
    monkeypatch.setattr(main, "NOTIFY_PASS", None)
    monkeypatch.setattr(main, "ADMIN_STATS_PASSWORD", None)
    resp = client.post("/api/admin/stats", json={"password": "admstats123"})
    assert resp.status_code == 503


def test_admin_stats_rejects_default_password_when_configured(monkeypatch):
    monkeypatch.setattr(main, "NOTIFY_PASS", "real-notify-secret")
    monkeypatch.setattr(main, "ADMIN_STATS_PASSWORD", "real-admin-secret")
    resp = client.post("/api/admin/stats", json={"password": "admstats123"})
    assert resp.status_code == 401


def test_admin_stats_sets_security_headers(monkeypatch):
    monkeypatch.setattr(main, "NOTIFY_PASS", "real-notify-secret")
    monkeypatch.setattr(main, "ADMIN_STATS_PASSWORD", "real-admin-secret")
    resp = client.post("/api/admin/stats", json={"password": "real-admin-secret"})
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "").lower()
    assert resp.headers.get("X-Content-Type-Options", "").lower() == "nosniff"


def test_cmd_del_admin_accepts_extra_kwargs(monkeypatch):
    from bots.help_bot.handlers import admin as help_admin

    monkeypatch.setattr(help_admin.db, "is_support_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(help_admin.db, "remove_support_admin", AsyncMock(return_value=True))

    message = MagicMock()
    message.from_user.id = 123456
    message.text = "/del_admin 654321"
    message.answer = AsyncMock()

    asyncio.run(help_admin.cmd_del_admin(message, bot=None))

    help_admin.db.is_support_admin.assert_awaited_once_with(123456)
    help_admin.db.remove_support_admin.assert_awaited_once_with(654321)
    message.answer.assert_awaited_once()


def test_send_push_all_uses_timeout_and_deletes_410_subscription(monkeypatch):
    endpoint = "https://fcm.googleapis.com/fcm/send/gone-sub-123"
    sub_entry = {
        "endpoint": endpoint,
        "keys": {"p256dh": "test-p256dh", "auth": "test-auth"},
        "queue": 31,
    }
    monkeypatch.setattr(subcription, "push_subscriptions", {31: [sub_entry]})
    monkeypatch.setattr(notifier.stats_tracker, "record_push_event", MagicMock())

    delete_sub_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(notifier.dbM.db, "delete_sub", delete_sub_mock)
    monkeypatch.setattr(subcription.db, "delete_sub", delete_sub_mock)

    webpush_mock = MagicMock(
        side_effect=WebPushException("Gone", response=SimpleNamespace(status_code=410))
    )
    monkeypatch.setattr(notifier, "webpush", webpush_mock)

    asyncio.run(notifier.send_push_all("Title", "Body", 31))

    webpush_mock.assert_called_once()
    assert webpush_mock.call_args.kwargs.get("timeout") == 10
    assert subcription.get_push_subs(31) == []
    delete_sub_mock.assert_awaited_once_with(endpoint)
