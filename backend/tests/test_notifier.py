import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from untils import notifier


@pytest.fixture(autouse=True)
def clear_notified_slots():
    notifier.notified_slots.clear()
    yield
    notifier.notified_slots.clear()


def test_power_on_notification_48_slots():
    """
    Test 1: When in a 48-slot schedule at 13:30 (slot 27) status is 1 (off)
    and at 14:00 (slot 28) status is 0 (on), _process_queue_schedule sends
    a power-on warning for queue 31 (label 3.1) at 14:00.
    """
    status = [0] * 48
    status[27] = 1
    status[28] = 0

    now = datetime(2026, 11, 8, 13, 30)

    with patch("untils.notifier.send_push_all", new_callable=AsyncMock) as mock_send:
        asyncio.run(notifier._process_queue_schedule(31, status, now))

        mock_send.assert_awaited_once_with(
            title="Скоро увімкнуть світло",
            body="Світло увімкнуть через пів години у 14:00 по черзі 3.1.",
            queue=31,
        )


def test_power_on_deduplication():
    """
    Test 2: Repeated call for the same slot on the same day does not send a duplicate.
    """
    status = [0] * 48
    status[27] = 1
    status[28] = 0

    now = datetime(2026, 11, 8, 13, 30)

    with patch("untils.notifier.send_push_all", new_callable=AsyncMock) as mock_send:
        asyncio.run(notifier._process_queue_schedule(31, status, now))
        assert mock_send.await_count == 1

        # Second call with the same slot and date should be ignored
        asyncio.run(notifier._process_queue_schedule(31, status, now))
        assert mock_send.await_count == 1


def test_power_off_notification_still_works():
    """
    Test 3: Power-off notification (0 -> 1) continues to work as before.
    """
    status = [0] * 48
    status[26] = 0
    status[27] = 1

    now = datetime(2026, 11, 8, 13, 0)

    with patch("untils.notifier.send_push_all", new_callable=AsyncMock) as mock_send:
        asyncio.run(notifier._process_queue_schedule(31, status, now))

        mock_send.assert_awaited_once_with(
            title="Скоро відключать світло",
            body="По графіку (черга 3.1) світло відключать в 13:30.",
            queue=31,
        )


def test_power_on_notification_24_slots():
    """
    Test 4: 24-slot schedule power-on warning at half-past hour (13:30).
    """
    status = [0] * 24
    status[13] = 1
    status[14] = 0

    now = datetime(2026, 11, 8, 13, 30)

    with patch("untils.notifier.send_push_all", new_callable=AsyncMock) as mock_send:
        asyncio.run(notifier._process_queue_schedule(31, status, now))

        mock_send.assert_awaited_once_with(
            title="Скоро увімкнуть світло",
            body="Світло увімкнуть через пів години у 14:00 по черзі 3.1.",
            queue=31,
        )


def test_power_on_24_slots_not_triggered_before_half_hour():
    """
    Test 5: 24-slot schedule does not trigger power-on notification if minute < 30.
    """
    status = [0] * 24
    status[13] = 1
    status[14] = 0

    now = datetime(2026, 11, 8, 13, 15)

    with patch("untils.notifier.send_push_all", new_callable=AsyncMock) as mock_send:
        asyncio.run(notifier._process_queue_schedule(31, status, now))

        mock_send.assert_not_called()


def test_send_push_all_does_not_send_telegram(monkeypatch):
    """Web push send_push_all must only send web push and never touch Telegram."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(notifier.subcription, "get_push_subs", lambda q=None: [])
    stats_mock = MagicMock()
    monkeypatch.setattr(notifier.stats_tracker, "record_push_event", stats_mock)
    tg_mock = AsyncMock()
    monkeypatch.setattr(notifier, "_send_telegram_notifications", tg_mock)

    asyncio.run(notifier.send_push_all("Title", "Body", 31))

    tg_mock.assert_not_awaited()
    stats_mock.assert_called_once_with(web_sent=0, tg_sent=0, title="Title", queue=31)


def test_notify_all_broadcasts_to_distinct_tg_rule_users(monkeypatch):
    """Admin broadcast notify_all sends to distinct tg_ids from tg_rules."""
    from unittest.mock import MagicMock
    from untils import tg_rules, tg_scheduler

    tg_rules.clear_cache()
    monkeypatch.setattr(tg_rules.db_session, "db_available", lambda: False)
    monkeypatch.setattr(tg_rules.redis_un, "get_redis_client", lambda: None)

    asyncio.run(tg_rules.create_rule(202, 31, "off", 60))
    asyncio.run(tg_rules.create_rule(202, 31, "on", 30))
    asyncio.run(tg_rules.create_rule(101, 11, "off", 15, enabled=False))

    monkeypatch.setattr(notifier, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(notifier.subcription, "get_push_subs", lambda q=None: [])
    stats_mock = MagicMock()
    monkeypatch.setattr(notifier.stats_tracker, "record_push_event", stats_mock)

    sent_to: list[tuple[int, str]] = []

    async def fake_send(tg_id: int, text: str):
        sent_to.append((tg_id, text))

    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)

    try:
        res = asyncio.run(notifier.notify_all("Увага", "Тестове оголошення"))
        assert res["sent"] == 0
        assert res["tg_sent"] == 2
        assert res["tg_errors"] == []
        assert sent_to == [
            (101, "Увага\nТестове оголошення"),
            (202, "Увага\nТестове оголошення"),
        ]
        stats_mock.assert_called_once_with(web_sent=0, tg_sent=2, title="Увага")
    finally:
        tg_rules.clear_cache()


def test_check_and_notify_only_parses_queues_with_web_push(monkeypatch):
    """Web push check_and_notify does not parse queues that have no web push subs."""
    parsed: list[int] = []

    async def fake_parse(queue_code: int):
        parsed.append(queue_code)
        return [0] * 48

    monkeypatch.setattr(notifier.subcription, "push_subscriptions", {31: [{"endpoint": "https://x"}]})
    monkeypatch.setattr(notifier, "parse_status_for_queue", fake_parse)

    asyncio.run(notifier.check_and_notify())
    assert parsed == [31]


