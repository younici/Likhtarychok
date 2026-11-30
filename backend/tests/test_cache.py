import asyncio
import time

from untils import cache, tools


def test_request_does_not_hang_when_source_hangs(monkeypatch):
    async def slow_schedule():
        await asyncio.sleep(60)

    monkeypatch.setattr(cache.tools, "get_schedule", slow_schedule)
    monkeypatch.setattr(cache, "REQUEST_WAIT_TIMEOUT", 0.3)
    monkeypatch.setattr(cache, "_cache", None)
    monkeypatch.setattr(cache, "_refresh_task", None)
    monkeypatch.setattr(cache, "_last_on_demand", 0.0)
    monkeypatch.setattr(cache, "_first_boot", False)
    monkeypatch.setattr(cache, "_lock", asyncio.Lock())

    async def run():
        t = time.monotonic()
        results = await asyncio.gather(*(cache.get_cache(11) for _ in range(5)))
        elapsed = time.monotonic() - t
        cache._refresh_task.cancel()
        return results, elapsed

    results, elapsed = asyncio.run(run())
    assert results == [None] * 5
    assert elapsed < 2


def test_warmup_populates_cache(monkeypatch):
    today = tools.today_str()
    sample_slots = [1 if i % 4 == 0 else 0 for i in range(48)]

    async def fake_schedule():
        return {"date": today, "queues": {11: sample_slots, 12: [0] * 48}}

    monkeypatch.setattr(cache.tools, "get_schedule", fake_schedule)
    monkeypatch.setattr(cache, "_cache", None)
    monkeypatch.setattr(cache, "_refresh_task", None)
    monkeypatch.setattr(cache, "_last_on_demand", 0.0)
    monkeypatch.setattr(cache, "_first_boot", False)
    monkeypatch.setattr(cache, "_lock", asyncio.Lock())

    asyncio.run(cache.warmup())
    assert cache._cache is not None
    assert cache._cache["date"] == today
    assert asyncio.run(cache.get_cache(11)) == sample_slots


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str):
        self.store[key] = str(value)
        return True


def _full_day(pattern_shift: int) -> dict[int, list[int]]:
    return {
        code: [1 if (i + code + pattern_shift) % 6 == 0 else 0 for i in range(48)]
        for code in tools.EXPECTED_QUEUES
    }


def _reset_cache(monkeypatch, fake_redis=None, first_boot=False):
    monkeypatch.setattr(cache, "_cache", None)
    monkeypatch.setattr(cache, "_refresh_task", None)
    monkeypatch.setattr(cache, "_last_on_demand", 0.0)
    monkeypatch.setattr(cache, "_first_boot", first_boot)
    monkeypatch.setattr(cache, "_lock", asyncio.Lock())
    monkeypatch.setattr(cache, "get_redis_client", lambda: fake_redis)


def test_cache_stores_two_days_and_loads_legacy_redis_format(monkeypatch):
    import json

    fake_redis = _FakeRedis()
    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=True)

    # 1. Backward compatibility: old single-day Redis format loads cleanly
    legacy_slots = [1 if i % 3 == 0 else 0 for i in range(48)]
    fake_redis.store[cache.REDIS_KEY] = json.dumps(
        {"date": "30.11.2026", "queues": {"31": legacy_slots}}
    )
    assert asyncio.run(cache.get_cache(31)) == legacy_slots
    assert asyncio.run(cache.get_tomorrow_cache(31)) is None

    # 2. Stale legacy Redis format (yesterday) is rejected
    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=True)
    fake_redis.store[cache.REDIS_KEY] = json.dumps(
        {"date": "29.11.2026", "queues": {"31": legacy_slots}}
    )

    async def fake_none():
        return None

    monkeypatch.setattr(cache.tools, "get_schedule", fake_none)
    assert asyncio.run(cache.get_cache(31)) is None

    # 3. Two-day fetch stores both days in memory + Redis and reloads cleanly
    today_q = _full_day(0)
    tomorrow_q = _full_day(2)

    async def fake_two_days():
        return {
            "date": "30.11.2026",
            "queues": today_q,
            "days": {"30.11.2026": today_q, "01.12.2026": tomorrow_q},
        }

    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=False)
    monkeypatch.setattr(cache.tools, "get_schedule", fake_two_days)
    asyncio.run(cache.cache_loop())

    days = asyncio.run(cache.get_schedule_days(31))
    assert days == [
        {"date": "30.11.2026", "is_today": True, "slots": today_q[31]},
        {"date": "01.12.2026", "is_today": False, "slots": tomorrow_q[31]},
    ]

    # Simulate restart: clear memory, reload from Redis
    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=True)
    monkeypatch.setattr(cache.tools, "get_schedule", fake_none)
    reloaded = asyncio.run(cache.get_schedule_days(31))
    assert reloaded == [
        {"date": "30.11.2026", "is_today": True, "slots": today_q[31]},
        {"date": "01.12.2026", "is_today": False, "slots": tomorrow_q[31]},
    ]


def test_cache_only_tomorrow_never_serves_tomorrow_as_today(monkeypatch):
    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    today_q = _full_day(0)
    tomorrow_q = _full_day(3)

    # Case A: empty cache + only-tomorrow page -> today is None, tomorrow is available with is_today=False
    async def fake_only_tomorrow():
        return {"date": None, "queues": {}, "days": {"01.12.2026": tomorrow_q}}

    _reset_cache(monkeypatch, fake_redis=None, first_boot=False)
    monkeypatch.setattr(cache.tools, "get_schedule", fake_only_tomorrow)
    asyncio.run(cache.cache_loop())

    assert asyncio.run(cache.get_cache(31)) is None
    assert asyncio.run(cache.get_tomorrow_cache(31)) == tomorrow_q[31]
    assert asyncio.run(cache.get_schedule_days(31)) == [
        {"date": "01.12.2026", "is_today": False, "slots": tomorrow_q[31]},
    ]

    # Case B: previous cache has today -> only-tomorrow fetch keeps today AND adds tomorrow
    async def fake_today_only():
        return {"date": "30.11.2026", "queues": today_q, "days": {"30.11.2026": today_q}}

    _reset_cache(monkeypatch, fake_redis=None, first_boot=False)
    monkeypatch.setattr(cache.tools, "get_schedule", fake_today_only)
    asyncio.run(cache.cache_loop())

    monkeypatch.setattr(cache.tools, "get_schedule", fake_only_tomorrow)
    asyncio.run(cache.cache_loop())

    assert asyncio.run(cache.get_cache(31)) == today_q[31]
    assert asyncio.run(cache.get_tomorrow_cache(31)) == tomorrow_q[31]


def test_cache_midnight_rollover_promotes_tomorrow_and_never_serves_yesterday(monkeypatch):
    fake_redis = _FakeRedis()
    current_day = {"today": "30.11.2026"}
    monkeypatch.setattr(tools, "today_str", lambda: current_day["today"])

    day1_q = _full_day(0)
    day2_q = _full_day(4)

    async def fake_two_days():
        return {
            "date": "30.11.2026",
            "queues": day1_q,
            "days": {"30.11.2026": day1_q, "01.12.2026": day2_q},
        }

    async def fake_fail():
        return None

    # Populate on 30.11.2026 with both 30.11 and 01.12
    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=False)
    monkeypatch.setattr(cache.tools, "get_schedule", fake_two_days)
    asyncio.run(cache.cache_loop())

    # Midnight strikes -> now 01.12.2026; ZTOE temporarily down
    current_day["today"] = "01.12.2026"
    monkeypatch.setattr(cache.tools, "get_schedule", fake_fail)

    # Yesterday's "tomorrow" (01.12) seamlessly becomes today; 30.11 is dropped; no tomorrow yet
    assert asyncio.run(cache.get_cache(31)) == day2_q[31]
    assert asyncio.run(cache.get_tomorrow_cache(31)) is None
    assert asyncio.run(cache.get_schedule_days(31)) == [
        {"date": "01.12.2026", "is_today": True, "slots": day2_q[31]},
    ]

    # Midnight strikes AGAIN -> now 02.12.2026 (no data for 02.12 in cache, ZTOE down)
    current_day["today"] = "02.12.2026"
    assert asyncio.run(cache.get_cache(31)) is None
    assert asyncio.run(cache.get_schedule_days(31)) == []

    # Restart on 01.12.2026 with Redis saved on 30.11.2026 -> restores 01.12 as today, drops 30.11
    current_day["today"] = "01.12.2026"
    _reset_cache(monkeypatch, fake_redis=fake_redis, first_boot=True)
    assert asyncio.run(cache.get_cache(31)) == day2_q[31]
    assert asyncio.run(cache.get_schedule_days(31)) == [
        {"date": "01.12.2026", "is_today": True, "slots": day2_q[31]},
    ]


def test_parser_without_cache_returns_valid_days(monkeypatch):
    from untils import parser

    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    monkeypatch.setattr(parser, "CAN_CACHE", False)
    day1_q = _full_day(0)
    day2_q = _full_day(5)

    async def fake_two_days():
        return {
            "date": "30.11.2026",
            "queues": day1_q,
            "days": {"30.11.2026": day1_q, "01.12.2026": day2_q},
        }

    monkeypatch.setattr(parser.tools, "get_schedule", fake_two_days)
    assert asyncio.run(parser.parse(31)) == day1_q[31]
    assert asyncio.run(parser.parse_tomorrow(31)) == day2_q[31]
    assert asyncio.run(parser.parse_days(31)) == [
        {"date": "30.11.2026", "is_today": True, "slots": day1_q[31]},
        {"date": "01.12.2026", "is_today": False, "slots": day2_q[31]},
    ]
