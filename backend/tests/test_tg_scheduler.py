import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from untils import tg_scheduler


KYIV = tg_scheduler.KYIV_TZ


@pytest.fixture(autouse=True)
def reset_scheduler_state(monkeypatch):
    tg_scheduler.clear_dedupe_cache()
    monkeypatch.setattr(tg_scheduler.redis_db, "get_redis_client", lambda: None)
    yield
    tg_scheduler.clear_dedupe_cache()


class FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.store[key] = str(value)
        if ex is not None:
            self.ttls[key] = ex
        return True


def _make_48(outage_slots: list[int]) -> list[int]:
    arr = [0] * 48
    for idx in outage_slots:
        arr[idx] = 1
    return arr


def _make_24(outage_hours: list[int]) -> list[int]:
    arr = [0] * 24
    for h in outage_hours:
        arr[h] = 1
    return arr


# ---------------------------------------------------------------------------
# Pure-function tests: event extraction (48-slot, 24-slot, midnight crossing)
# ---------------------------------------------------------------------------


def test_extract_events_48_slots_single_day():
    # Outage from 14:30 (slot 29) to 18:00 (slot 36)
    status = _make_48(list(range(29, 36)))
    events = tg_scheduler.extract_events([(date(2026, 11, 30), status)], tz=KYIV)

    assert events == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 11, 30, 14, 30, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 11, 30, 18, 0, tzinfo=KYIV)),
    ]


def test_extract_events_24_slots_single_day():
    # Outage hours 13 and 14 -> off at 13:00, on at 15:00
    status = _make_24([13, 14])
    events = tg_scheduler.extract_events([(date(2026, 11, 30), status)], tz=KYIV)

    assert events == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 11, 30, 13, 0, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 11, 30, 15, 0, tzinfo=KYIV)),
    ]


def test_extract_events_midnight_crossing_off_and_on():
    d1 = date(2026, 11, 30)
    d2 = date(2026, 12, 1)

    # Case 1: today ends ON (0), tomorrow starts OFF (1) -> "off" at 00:00 tomorrow
    today_status = [0] * 48
    tomorrow_status = _make_48([0, 1, 2])  # off 00:00..01:30
    events_off = tg_scheduler.extract_events([(d1, today_status), (d2, tomorrow_status)], tz=KYIV)
    assert events_off == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 12, 1, 0, 0, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 12, 1, 1, 30, tzinfo=KYIV)),
    ]

    # Case 2: today ends OFF (1 at 23:30), tomorrow starts ON (0 at 00:00) -> "on" at 00:00 tomorrow
    today_off_end = _make_48([46, 47])  # off at 23:00..24:00
    tomorrow_on = [0] * 48
    events_on = tg_scheduler.extract_events([(d1, today_off_end), (d2, tomorrow_on)], tz=KYIV)
    assert events_on == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 11, 30, 23, 0, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 12, 1, 0, 0, tzinfo=KYIV)),
    ]

    # Case 3: outage continues across midnight (today[47]=1, tomorrow[0]=1) -> NO midnight event
    events_cont = tg_scheduler.extract_events([(d1, today_off_end), (d2, tomorrow_status)], tz=KYIV)
    assert events_cont == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 11, 30, 23, 0, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 12, 1, 1, 30, tzinfo=KYIV)),
    ]


def test_extract_events_midnight_crossing_24_slots():
    d1 = date(2026, 11, 30)
    d2 = date(2026, 12, 1)
    today = _make_24([23])  # off 23:00..24:00
    tomorrow = [0] * 24  # on from 00:00
    events = tg_scheduler.extract_events([(d1, today), (d2, tomorrow)], tz=KYIV)
    assert events == [
        tg_scheduler.ScheduleEvent("off", datetime(2026, 11, 30, 23, 0, tzinfo=KYIV)),
        tg_scheduler.ScheduleEvent("on", datetime(2026, 12, 1, 0, 0, tzinfo=KYIV)),
    ]


def test_extract_events_no_midnight_event_across_date_gap():
    d1 = date(2026, 11, 28)
    d3 = date(2026, 11, 30)
    events = tg_scheduler.extract_events([(d1, [0] * 48), (d3, [1] * 48)], tz=KYIV)
    assert events == []


# ---------------------------------------------------------------------------
# Pure-function tests: firing window, lead 0, lead 1440, past events, disabled
# ---------------------------------------------------------------------------


def test_should_fire_lead_zero():
    event_dt = datetime(2026, 11, 30, 14, 30, tzinfo=KYIV)
    assert tg_scheduler.should_fire(event_dt, 0, datetime(2026, 11, 30, 14, 29, 59, tzinfo=KYIV)) is False
    assert tg_scheduler.should_fire(event_dt, 0, datetime(2026, 11, 30, 14, 30, 0, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 0, datetime(2026, 11, 30, 14, 31, 0, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 0, datetime(2026, 11, 30, 14, 32, 59, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 0, datetime(2026, 11, 30, 14, 33, 0, tzinfo=KYIV)) is False


def test_should_fire_lead_1440_across_days():
    event_dt = datetime(2026, 12, 1, 14, 30, tzinfo=KYIV)
    assert tg_scheduler.should_fire(event_dt, 1440, datetime(2026, 11, 30, 14, 29, tzinfo=KYIV)) is False
    assert tg_scheduler.should_fire(event_dt, 1440, datetime(2026, 11, 30, 14, 30, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 1440, datetime(2026, 11, 30, 14, 32, 59, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 1440, datetime(2026, 11, 30, 14, 33, tzinfo=KYIV)) is False


def test_should_fire_skips_past_events_for_positive_lead():
    # Event at 14:30 with lead=1 -> fire_at=14:29, window [14:29, 14:32)
    # Must fire at 14:29, must NOT fire at 14:30 or 14:31 (already in the past).
    event_dt = datetime(2026, 11, 30, 14, 30, tzinfo=KYIV)
    assert tg_scheduler.should_fire(event_dt, 1, datetime(2026, 11, 30, 14, 29, tzinfo=KYIV)) is True
    assert tg_scheduler.should_fire(event_dt, 1, datetime(2026, 11, 30, 14, 30, tzinfo=KYIV)) is False
    assert tg_scheduler.should_fire(event_dt, 1, datetime(2026, 11, 30, 14, 31, tzinfo=KYIV)) is False


def test_find_due_notifications_midnight_and_disabled_rules():
    d1 = date(2026, 11, 30)
    d2 = date(2026, 12, 1)
    events = tg_scheduler.extract_events(
        [(d1, [0] * 48), (d2, _make_48([0, 1]))],  # off at 00:00 tomorrow
        tz=KYIV,
    )
    rules = [
        {"id": 1, "tg_id": 100, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
        {"id": 2, "tg_id": 101, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": False},
        {"id": 3, "tg_id": 102, "queue": 31, "event": "on", "lead_minutes": 30, "enabled": True},
    ]
    now = datetime(2026, 11, 30, 23, 30, tzinfo=KYIV)
    due = tg_scheduler.find_due_notifications(rules, events, now)

    assert len(due) == 1
    assert due[0].rule_id == 1
    assert due[0].tg_id == 100
    assert due[0].event == "off"
    assert due[0].event_dt == datetime(2026, 12, 1, 0, 0, tzinfo=KYIV)
    assert "завтра о 00:00" in due[0].text


def test_format_ukrainian_texts():
    now = datetime(2026, 11, 30, 13, 0, tzinfo=KYIV)

    assert (
        tg_scheduler.format_notification_text(
            31, "off", datetime(2026, 11, 30, 14, 30, tzinfo=KYIV), 45, now=now
        )
        == "⚡ Через 45 хв (о 14:30) відключать світло — черга 3.1"
    )
    assert (
        tg_scheduler.format_notification_text(
            31, "on", datetime(2026, 11, 30, 18, 0, tzinfo=KYIV), 30, now=now
        )
        == "💡 Через 30 хв (о 18:00) увімкнуть світло — черга 3.1"
    )
    assert (
        tg_scheduler.format_notification_text(
            31, "off", datetime(2026, 11, 30, 14, 30, tzinfo=KYIV), 75, now=now
        )
        == "⚡ Через 1 год 15 хв (о 14:30) відключать світло — черга 3.1"
    )
    assert (
        tg_scheduler.format_notification_text(
            12, "on", datetime(2026, 11, 30, 18, 0, tzinfo=KYIV), 60, now=now
        )
        == "💡 Через 1 год (о 18:00) увімкнуть світло — черга 1.2"
    )
    assert (
        tg_scheduler.format_notification_text(
            31, "off", datetime(2026, 11, 30, 14, 30, tzinfo=KYIV), 0, now=now
        )
        == "⚡ Зараз відключають світло (о 14:30) — черга 3.1"
    )
    assert (
        tg_scheduler.format_notification_text(
            31, "on", datetime(2026, 11, 30, 18, 0, tzinfo=KYIV), 0, now=now
        )
        == "💡 Зараз вмикають світло (о 18:00) — черга 3.1"
    )
    assert (
        tg_scheduler.format_notification_text(
            31, "off", datetime(2026, 12, 1, 14, 30, tzinfo=KYIV), 1440, now=now
        )
        == "⚡ Через 24 год (завтра о 14:30) відключать світло — черга 3.1"
    )


# ---------------------------------------------------------------------------
# Async integration tests: dedupe, edited lead, grouping, errors, stats
# ---------------------------------------------------------------------------


def test_dedupe_memory_and_edited_lead_refires(monkeypatch):
    # Outage at 14:30 (slot 29)
    status = _make_48([29, 30])
    rules_state = {
        31: [
            {"id": 7, "tg_id": 555, "queue": 31, "event": "off", "lead_minutes": 60, "enabled": True}
        ]
    }

    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: rules_state,
        delete_all_for_user=AsyncMock(return_value=1),
    )
    sent_calls: list[tuple[int, str]] = []

    async def fake_send(tg_id: int, text: str):
        sent_calls.append((tg_id, text))

    async def fake_fetch(queue_code: int, today: date):
        return [(today, status)]

    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)
    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fake_fetch)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    # 13:30 -> fires for lead=60
    res1 = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 13, 30, tzinfo=KYIV)))
    assert res1["sent"] == 1
    assert len(sent_calls) == 1
    assert "Через 1 год (о 14:30)" in sent_calls[0][1]

    # 13:31 -> same rule, still in 3-min window -> deduped!
    res2 = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 13, 31, tzinfo=KYIV)))
    assert res2["sent"] == 0
    assert len(sent_calls) == 1

    # User edits rule #7 to lead_minutes=30 -> MUST re-fire at 14:00
    rules_state[31][0]["lead_minutes"] = 30
    res3 = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 14, 0, tzinfo=KYIV)))
    assert res3["sent"] == 1
    assert len(sent_calls) == 2
    assert "Через 30 хв (о 14:30)" in sent_calls[1][1]


def test_dedupe_persists_in_redis_across_restart(monkeypatch):
    fake_redis = FakeRedis()
    status = _make_48([29, 30])
    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: {
            31: [
                {"id": 9, "tg_id": 777, "queue": 31, "event": "off", "lead_minutes": 45, "enabled": True}
            ]
        },
        delete_all_for_user=AsyncMock(return_value=1),
    )
    send_mock = AsyncMock()

    async def fake_fetch(queue_code: int, today: date):
        return [(today, status)]

    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", send_mock)
    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fake_fetch)
    monkeypatch.setattr(tg_scheduler.redis_db, "get_redis_client", lambda: fake_redis)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    now = datetime(2026, 11, 30, 13, 45, tzinfo=KYIV)
    res1 = asyncio.run(tg_scheduler.check_and_notify_tg(now))
    assert res1["sent"] == 1
    assert send_mock.await_count == 1

    expected_event_iso = datetime(2026, 11, 30, 14, 30, tzinfo=KYIV).isoformat()
    expected_redis_key = f"{tg_scheduler.REDIS_DEDUPE_PREFIX}9:{expected_event_iso}:45"
    assert expected_redis_key in fake_redis.store
    assert fake_redis.ttls[expected_redis_key] == 48 * 3600

    # Simulate process restart: clear in-memory cache; Redis still prevents duplicate
    tg_scheduler.clear_dedupe_cache()
    res2 = asyncio.run(tg_scheduler.check_and_notify_tg(now + timedelta(minutes=1)))
    assert res2["sent"] == 0
    assert send_mock.await_count == 1


def test_only_parses_queues_with_enabled_rules_and_groups_per_user(monkeypatch):
    parsed_queues: list[int] = []

    async def fake_fetch(queue_code: int, today: date):
        parsed_queues.append(queue_code)
        if queue_code == 31:
            return [(today, _make_48([29, 30]))]  # off at 14:30
        if queue_code == 41:
            return [(today, _make_48([28, 29]))]  # on at 15:00
        return [(today, [0] * 48)]

    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: {
            31: [
                {"id": 1, "tg_id": 900, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
            ],
            41: [
                {"id": 2, "tg_id": 900, "queue": 41, "event": "on", "lead_minutes": 60, "enabled": True},
            ],
            51: [
                {"id": 3, "tg_id": 901, "queue": 51, "event": "off", "lead_minutes": 30, "enabled": False},
            ],
            61: [],
        },
        delete_all_for_user=AsyncMock(return_value=0),
    )

    sent_calls: list[tuple[int, str]] = []

    async def fake_send(tg_id: int, text: str):
        sent_calls.append((tg_id, text))

    stats_mock = MagicMock()
    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)
    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fake_fetch)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", stats_mock)

    res = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 14, 0, tzinfo=KYIV)))
    assert res["sent"] == 1
    assert sorted(parsed_queues) == [31, 41]  # 51 (disabled) and 61 (empty) skipped

    # Grouped into ONE message for user 900 with both lines
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == 900
    lines = sent_calls[0][1].splitlines()
    assert len(lines) == 2
    assert "черга 3.1" in lines[0]
    assert "черга 4.1" in lines[1]

    # Stats recorded per queue with web_sent=0
    assert stats_mock.call_count == 2
    recorded_queues = {call.kwargs["queue"]: call.kwargs for call in stats_mock.call_args_list}
    assert recorded_queues[31]["web_sent"] == 0
    assert recorded_queues[31]["tg_sent"] == 1
    assert recorded_queues[41]["web_sent"] == 0
    assert recorded_queues[41]["tg_sent"] == 1


def test_telegram_errors_retry_after_forbidden_chat_not_found_and_transient(monkeypatch):
    status = _make_48([29, 30])  # off at 14:30
    delete_mock = AsyncMock(return_value=1)
    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: {
            31: [
                {"id": 1, "tg_id": 1001, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
                {"id": 2, "tg_id": 1002, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
                {"id": 3, "tg_id": 1003, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
                {"id": 4, "tg_id": 1004, "queue": 31, "event": "off", "lead_minutes": 30, "enabled": True},
            ]
        },
        delete_all_for_user=delete_mock,
    )

    attempts: dict[int, int] = {}

    async def fake_send(tg_id: int, text: str):
        attempts[tg_id] = attempts.get(tg_id, 0) + 1
        method = SendMessage(chat_id=tg_id, text=text)
        if tg_id == 1001:
            if attempts[tg_id] == 1:
                raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=2)
            return  # succeeds on retry
        if tg_id == 1002:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        if tg_id == 1003:
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        if tg_id == 1004:
            raise RuntimeError("temporary network glitch")

    sleep_mock = AsyncMock()
    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)
    monkeypatch.setattr(tg_scheduler.asyncio, "sleep", sleep_mock)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    async def fake_fetch(queue_code: int, today: date):
        return [(today, status)]

    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fake_fetch)

    now = datetime(2026, 11, 30, 14, 0, tzinfo=KYIV)
    res = asyncio.run(tg_scheduler.check_and_notify_tg(now))

    assert res["sent"] == 1  # only user 1001 succeeded after retry
    assert attempts[1001] == 2
    sleep_mock.assert_awaited_once_with(3)  # retry_after (2) + 1

    # Dead users (1002 forbidden, 1003 chat not found) removed via delete_all_for_user
    deleted_ids = [call.args[0] for call in delete_mock.await_args_list]
    assert sorted(deleted_ids) == [1002, 1003]

    # Transient failure user 1004 was NOT deleted and NOT marked as notified
    event_iso = datetime(2026, 11, 30, 14, 30, tzinfo=KYIV).isoformat()
    assert asyncio.run(tg_scheduler.is_already_notified(f"1:{event_iso}:30")) is True
    assert asyncio.run(tg_scheduler.is_already_notified(f"4:{event_iso}:30")) is False


def test_bot_offline_skips_scheduling(monkeypatch):
    fetch_mock = AsyncMock()
    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", False)
    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fetch_mock)

    res = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 14, 0, tzinfo=KYIV)))
    assert res["sent"] == 0
    assert res.get("skipped") is True
    fetch_mock.assert_not_awaited()


def test_end_to_end_with_real_tg_rules_edit_and_forbidden_cleanup(monkeypatch):
    from untils import tg_rules

    tg_rules.clear_cache()
    monkeypatch.setattr(tg_rules.db_session, "db_available", lambda: False)
    monkeypatch.setattr(tg_rules.redis_un, "get_redis_client", lambda: None)
    monkeypatch.setattr(tg_scheduler, "tg_rules", tg_rules)
    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    status = _make_48([29, 30])  # off at 14:30

    async def fake_fetch(queue_code: int, today: date):
        return [(today, status)]

    monkeypatch.setattr(tg_scheduler, "fetch_queue_schedules", fake_fetch)

    r1 = asyncio.run(tg_rules.create_rule(501, 31, "off", 60))
    asyncio.run(tg_rules.create_rule(502, 31, "off", 60))

    sent: list[tuple[int, str]] = []

    async def fake_send(tg_id: int, text: str):
        if tg_id == 502:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=tg_id, text=text),
                message="Forbidden: bot was blocked by the user",
            )
        sent.append((tg_id, text))

    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)

    try:
        res1 = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 13, 30, tzinfo=KYIV)))
        assert res1["sent"] == 1
        assert len(sent) == 1 and sent[0][0] == 501
        # User 502 was blocked -> all their rules were deleted from real tg_rules
        assert asyncio.run(tg_rules.list_rules(502)) == []
        assert 502 not in tg_rules.all_tg_ids()

        # User 501 edits lead_minutes from 60 to 15 -> fires again at 14:15
        asyncio.run(tg_rules.update_rule(501, r1["id"], lead_minutes=15))
        res2 = asyncio.run(tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 14, 15, tzinfo=KYIV)))
        assert res2["sent"] == 1
        assert len(sent) == 2
        assert "Через 15 хв (о 14:30)" in sent[1][1]
    finally:
        tg_rules.clear_cache()


def test_scheduler_fires_at_2300_for_tomorrow_0100_off_event_with_120_min_lead(monkeypatch):
    """End-to-end via real fetch_queue_schedules + parser.parse_days + cache."""
    from untils import cache, parser, tools

    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    monkeypatch.setattr(parser, "CAN_CACHE", True)

    today_slots = [0] * 48
    # Tomorrow outage 01:00..02:00 -> slots 2 and 3 are 1, slots 0 and 1 (00:00..01:00) are 0
    tomorrow_slots = _make_48([2, 3])
    today_q = {code: list(today_slots) for code in tools.EXPECTED_QUEUES}
    tomorrow_q = {code: list(tomorrow_slots) for code in tools.EXPECTED_QUEUES}

    async def fake_schedule():
        return {
            "date": "30.11.2026",
            "queues": today_q,
            "days": {"30.11.2026": today_q, "01.12.2026": tomorrow_q},
        }

    monkeypatch.setattr(cache.tools, "get_schedule", fake_schedule)
    monkeypatch.setattr(cache, "_cache", None)
    monkeypatch.setattr(cache, "_refresh_task", None)
    monkeypatch.setattr(cache, "_last_on_demand", 0.0)
    monkeypatch.setattr(cache, "_first_boot", False)
    monkeypatch.setattr(cache, "_lock", asyncio.Lock())
    monkeypatch.setattr(cache, "get_redis_client", lambda: None)

    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: {
            31: [
                {
                    "id": 42,
                    "tg_id": 888,
                    "queue": 31,
                    "event": "off",
                    "lead_minutes": 120,
                    "enabled": True,
                }
            ]
        },
        delete_all_for_user=AsyncMock(return_value=0),
    )

    sent_calls: list[tuple[int, str]] = []

    async def fake_send(tg_id: int, text: str):
        sent_calls.append((tg_id, text))

    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", fake_send)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    # 22:59 -> too early
    res_early = asyncio.run(
        tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 22, 59, tzinfo=KYIV))
    )
    assert res_early["sent"] == 0
    assert sent_calls == []

    # 23:00 -> fires for tomorrow 01:00 off-event (120-min lead crossing midnight!)
    res_due = asyncio.run(
        tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 23, 0, tzinfo=KYIV))
    )
    assert res_due["sent"] == 1
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == 888
    assert sent_calls[0][1] == "⚡ Через 2 год (завтра о 01:00) відключать світло — черга 3.1"


def test_scheduler_does_not_fire_tomorrow_event_when_tomorrow_missing(monkeypatch):
    from untils import cache, parser, tools

    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    monkeypatch.setattr(parser, "CAN_CACHE", True)
    today_q = {code: [0] * 48 for code in tools.EXPECTED_QUEUES}

    async def fake_today_only():
        return {"date": "30.11.2026", "queues": today_q, "days": {"30.11.2026": today_q}}

    monkeypatch.setattr(cache.tools, "get_schedule", fake_today_only)
    monkeypatch.setattr(cache, "_cache", None)
    monkeypatch.setattr(cache, "_refresh_task", None)
    monkeypatch.setattr(cache, "_last_on_demand", 0.0)
    monkeypatch.setattr(cache, "_first_boot", False)
    monkeypatch.setattr(cache, "_lock", asyncio.Lock())
    monkeypatch.setattr(cache, "get_redis_client", lambda: None)

    fake_tg_rules = SimpleNamespace(
        get_rules_by_queue=lambda: {
            31: [
                {
                    "id": 43,
                    "tg_id": 889,
                    "queue": 31,
                    "event": "off",
                    "lead_minutes": 120,
                    "enabled": True,
                }
            ]
        },
        delete_all_for_user=AsyncMock(return_value=0),
    )
    send_mock = AsyncMock()
    monkeypatch.setattr(tg_scheduler, "NOTIFY_BOT_ONLINE", True)
    monkeypatch.setattr(tg_scheduler, "tg_rules", fake_tg_rules)
    monkeypatch.setattr(tg_scheduler, "_send_raw", send_mock)
    monkeypatch.setattr(tg_scheduler.stats_tracker, "record_push_event", MagicMock())

    res = asyncio.run(
        tg_scheduler.check_and_notify_tg(datetime(2026, 11, 30, 23, 0, tzinfo=KYIV))
    )
    assert res["sent"] == 0
    send_mock.assert_not_awaited()

