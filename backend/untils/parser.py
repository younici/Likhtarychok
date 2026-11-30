import logging
import os

import untils.cache as cache
import untils.tools as tools

CAN_CACHE = os.getenv("CAN_CACHE", "true").lower() == "true"

log = logging.getLogger(__name__)

log.info(f"cache status: {CAN_CACHE}")


async def parse(queue: int) -> list[int] | None:
    """
    Returns a list of 48 half-hour slots for TODAY for queue code (11, 12 ... 62):
    1 - outage, 0 - power is on. None if data is unavailable.
    """
    queue = int(queue)

    if CAN_CACHE:
        return await cache.get_cache(queue)

    schedule = await tools.get_schedule()
    if not schedule:
        return None
    today_key = tools.today_str()
    days = schedule.get("days")
    if isinstance(days, dict):
        today_queues = days.get(today_key) or {}
        slots = today_queues.get(queue)
        if slots is None:
            slots = today_queues.get(str(queue))
        return list(slots) if slots is not None else None
    if schedule.get("date") != today_key:
        return None
    slots = (schedule.get("queues") or {}).get(queue)
    return list(slots) if slots is not None else None


async def parse_tomorrow(queue: int, today: str | None = None) -> list[int] | None:
    """
    Returns a list of 48 half-hour slots for TOMORROW (today + 1 in Europe/Kyiv)
    when valid, else None.
    """
    queue = int(queue)

    if CAN_CACHE:
        return await cache.get_tomorrow_cache(queue, today=today)

    schedule = await tools.get_schedule()
    if not schedule:
        return None
    today_key = today or tools.today_str()
    tomorrow_key = tools.tomorrow_str(today_key)
    days = schedule.get("days")
    if not isinstance(days, dict):
        return None
    tomorrow_queues = days.get(tomorrow_key)
    if not tools.is_complete_day(tomorrow_queues):
        return None
    slots = tomorrow_queues.get(queue)
    if slots is None:
        slots = tomorrow_queues.get(str(queue))
    return list(slots) if slots is not None else None


async def parse_days(queue: int, today: str | None = None) -> list[dict]:
    """
    Returns available valid day entries for `queue`:
        [{"date": "dd.mm.yyyy", "is_today": bool, "slots": [0/1 * 48]}, ...]
    Tomorrow is included only when valid.
    """
    queue = int(queue)

    if CAN_CACHE:
        return await cache.get_schedule_days(queue, today=today)

    schedule = await tools.get_schedule()
    if not schedule:
        return []

    today_key = today or tools.today_str()
    tomorrow_key = tools.tomorrow_str(today_key)
    raw_days = schedule.get("days")
    if not isinstance(raw_days, dict):
        if schedule.get("date") == today_key and schedule.get("queues"):
            raw_days = {today_key: schedule["queues"]}
        else:
            return []

    valid_days = tools.filter_valid_days(raw_days, today=today_key)
    result: list[dict] = []
    if today_key in valid_days and queue in valid_days[today_key]:
        result.append(
            {
                "date": today_key,
                "is_today": True,
                "slots": list(valid_days[today_key][queue]),
            }
        )
    if tomorrow_key in valid_days and queue in valid_days[tomorrow_key]:
        result.append(
            {
                "date": tomorrow_key,
                "is_today": False,
                "slots": list(valid_days[tomorrow_key][queue]),
            }
        )
    return result
