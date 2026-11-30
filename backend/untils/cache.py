import asyncio
import json
import logging
import time

import untils.tools as tools
from untils.redis_db import get_redis_client

log = logging.getLogger(__name__)

REDIS_KEY = "cache_schedule"

# {
#   "date": "dd.mm.yyyy" | None,            # today's date (backward-compatible mirror)
#   "queues": {"11": [...48], ...},         # today's queues (backward-compatible mirror)
#   "days": {
#       "dd.mm.yyyy": {"11": [...48], ...}, # keyed by real dd.mm.yyyy date
#   },
# }
_cache: dict | None = None
_lock = asyncio.Lock()
_first_boot = True

# Min seconds between on-demand refreshes when the cached schedule is stale/empty.
ON_DEMAND_MIN_INTERVAL = 60
EMPTY_CACHE_RETRY_INTERVAL = 15
_last_on_demand = 0.0

_refresh_task: asyncio.Task | None = None
REQUEST_WAIT_TIMEOUT = 10


def _normalize_queues(raw_queues: dict | None) -> dict[str, list[int]]:
    if not isinstance(raw_queues, dict):
        return {}
    out: dict[str, list[int]] = {}
    for code, slots in raw_queues.items():
        if not isinstance(slots, (list, tuple)) or len(slots) != tools.SLOTS_PER_DAY:
            continue
        out[str(code)] = [1 if v else 0 for v in slots]
    return out


def _extract_days(data: dict | None) -> dict[str, dict[str, list[int]]]:
    """Extract {dd.mm.yyyy: {queue_str: [48 ints]}} from new or legacy cache payloads."""
    if not isinstance(data, dict):
        return {}

    days_out: dict[str, dict[str, list[int]]] = {}

    raw_days = data.get("days")
    if isinstance(raw_days, dict):
        for date_key, qmap in raw_days.items():
            if not isinstance(date_key, str) or tools.parse_date_str(date_key) is None:
                continue
            norm_q = _normalize_queues(qmap)
            if norm_q:
                days_out[date_key] = norm_q

    # Backward compatibility: legacy {"date": "dd.mm.yyyy", "queues": {...}}
    if not days_out:
        date_val = data.get("date")
        if isinstance(date_val, str) and tools.parse_date_str(date_val) is not None:
            norm_q = _normalize_queues(data.get("queues"))
            if norm_q:
                days_out[date_val] = norm_q

    return days_out


def _filter_current_days(
    days: dict[str, dict[str, list[int]]],
    today: str | None = None,
) -> dict[str, dict[str, list[int]]]:
    """
    Keep only valid entries for today and tomorrow (today + 1 in Europe/Kyiv).
    Tomorrow is accepted ONLY when all 12 queues are present with 48 slots.
    Stale past days or unexpected future days are always excluded.
    """
    today_key = today or tools.today_str()
    tomorrow_key = tools.tomorrow_str(today_key)
    valid: dict[str, dict[str, list[int]]] = {}

    if today_key in days and days[today_key]:
        valid[today_key] = dict(days[today_key])

    if tomorrow_key in days and tools.is_complete_day(days[tomorrow_key]):
        valid[tomorrow_key] = dict(days[tomorrow_key])

    return valid


def _build_cache_state(
    valid_days: dict[str, dict[str, list[int]]],
    today: str | None = None,
) -> dict:
    today_key = today or tools.today_str()
    today_queues = valid_days.get(today_key) or {}
    return {
        "date": today_key if today_queues else None,
        "queues": dict(today_queues),
        "days": {d: dict(q) for d, q in valid_days.items()},
    }


def _is_fresh(data: dict | None, today: str | None = None) -> bool:
    """Cache is fresh when it contains today's schedule."""
    if not data:
        return False
    today_key = today or tools.today_str()
    days = _extract_days(data)
    return bool(days.get(today_key))


def _normalize(data: dict, today: str | None = None) -> dict:
    today_key = today or tools.today_str()
    days = _filter_current_days(_extract_days(data), today=today_key)
    return _build_cache_state(days, today=today_key)


async def _save_cache_to_redis(data: dict):
    redis = get_redis_client()
    if not redis or not data:
        return
    try:
        await redis.set(REDIS_KEY, json.dumps(data))
        log.info("Schedule cache saved to Redis")
    except Exception as e:
        log.error(f"Redis save error: {e}")


async def _get_cache_from_redis() -> dict | None:
    redis = get_redis_client()
    if not redis:
        return None
    try:
        raw = await redis.get(REDIS_KEY)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except Exception as e:
        log.error(f"Redis load error: {e}")
    return None


async def _load_initial_from_redis():
    global _cache, _first_boot
    if not _first_boot:
        return
    _first_boot = False
    data = await _get_cache_from_redis()
    if not data:
        return
    today_key = tools.today_str()
    valid_days = _filter_current_days(_extract_days(data), today=today_key)
    if valid_days:
        _cache = _build_cache_state(valid_days, today=today_key)
        log.info("Schedule cache loaded from Redis (days=%s)", list(_cache["days"].keys()))
    else:
        log.info("Ignoring stale schedule cache from Redis (today=%s)", today_key)


async def cache_loop():
    """Downloads the ZTOE page once and refreshes the schedule for all queues."""
    global _cache

    await _load_initial_from_redis()

    if _lock.locked():
        # Another refresh is in progress: wait for it instead of returning stale/empty data.
        async with _lock:
            return

    async with _lock:
        try:
            schedule = await tools.get_schedule()
        except Exception as e:
            log.error(f"Error in cache_loop: {e!r}")
            schedule = None

        if not schedule:
            log.warning("Schedule fetch/parse failed, keeping previous cache")
            return

        today_key = tools.today_str()
        tomorrow_key = tools.tomorrow_str(today_key)
        incoming_days = _filter_current_days(_extract_days(schedule), today=today_key)
        if not incoming_days:
            log.warning(
                "Fetched schedule has no valid data for today (%s) or tomorrow (%s), keeping previous cache",
                today_key,
                tomorrow_key,
            )
            return

        prev_days = _filter_current_days(_extract_days(_cache), today=today_key)
        new_days: dict[str, dict[str, list[int]]] = {}

        # Today: merge any missing queues from previous today's cache;
        # if today wasn't on the fetched page (e.g. only-tomorrow page), keep previous today.
        if today_key in incoming_days:
            merged_today = dict(incoming_days[today_key])
            if today_key in prev_days:
                for code, value in prev_days[today_key].items():
                    merged_today.setdefault(code, value)
            new_days[today_key] = merged_today
        elif today_key in prev_days:
            log.warning(
                "Today's schedule (%s) missing from fetched page; keeping previous today cache",
                today_key,
            )
            new_days[today_key] = dict(prev_days[today_key])

        # Tomorrow: only keep when valid on the latest fetch.
        if tomorrow_key in incoming_days:
            new_days[tomorrow_key] = dict(incoming_days[tomorrow_key])

        _cache = _build_cache_state(new_days, today=today_key)
        log.info(
            "Schedule cache updated: days=%s, today_queues=%d, has_tomorrow=%s",
            list(_cache["days"].keys()),
            len(_cache["queues"]),
            tomorrow_key in _cache["days"],
        )
        await _save_cache_to_redis(_cache)


async def warmup():
    """Preload fresh cache from Redis and immediately trigger a live fetch on startup."""
    await _load_initial_from_redis()
    await cache_loop()


async def _refresh_if_stale(today: str | None = None):
    """Never blocks an API request for long: refresh runs as a background task."""
    global _last_on_demand, _refresh_task

    if _first_boot:
        await _load_initial_from_redis()

    if _is_fresh(_cache, today=today):
        return

    if _refresh_task is None or _refresh_task.done():
        now = time.monotonic()
        has_any_valid = bool(_filter_current_days(_extract_days(_cache), today=today))
        min_interval = ON_DEMAND_MIN_INTERVAL if has_any_valid else EMPTY_CACHE_RETRY_INTERVAL
        if _last_on_demand > 0 and now - _last_on_demand < min_interval:
            return
        _last_on_demand = now
        _refresh_task = asyncio.create_task(cache_loop())

    try:
        await asyncio.wait_for(asyncio.shield(_refresh_task), REQUEST_WAIT_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("Schedule refresh is slow, answering with current cache")
    except Exception as e:
        log.error(f"Schedule refresh failed: {e!r}")


def _current_days(today: str | None = None) -> dict[str, dict[str, list[int]]]:
    """Return valid today/tomorrow days from _cache, syncing roll-over when using wall-clock today."""
    global _cache
    today_key = today or tools.today_str()
    valid_days = _filter_current_days(_extract_days(_cache), today=today_key)

    # On midnight roll-over, keep _cache["date"]/["queues"]/["days"] consistent with current day.
    if today is None and _cache is not None and valid_days:
        if _cache.get("date") != (today_key if today_key in valid_days else None) or set(
            (_cache.get("days") or {}).keys()
        ) != set(valid_days.keys()):
            _cache = _build_cache_state(valid_days, today=today_key)

    return valid_days


async def get_cache(queue_code: int) -> list[int] | None:
    """Returns 48 slot statuses (1 = outage) for TODAY for queue code like 11, 12 ... 62."""
    await _refresh_if_stale()

    today_key = tools.today_str()
    valid_days = _current_days()
    today_queues = valid_days.get(today_key)
    if not today_queues:
        if _cache:
            log.warning(
                "No schedule cached for today (%s); refusing to serve stale day(s) %s",
                today_key,
                list(_extract_days(_cache).keys()),
            )
        return None

    status = today_queues.get(str(queue_code))
    if status is None:
        log.error(f"Queue {queue_code} not found in cache")
        return None
    return list(status)


async def get_tomorrow_cache(queue_code: int, today: str | None = None) -> list[int] | None:
    """Returns 48 slot statuses for TOMORROW (today + 1) when valid, else None."""
    await _refresh_if_stale(today=today)

    today_key = today or tools.today_str()
    tomorrow_key = tools.tomorrow_str(today_key)
    valid_days = _current_days(today=today)
    tomorrow_queues = valid_days.get(tomorrow_key)
    if not tomorrow_queues:
        return None

    status = tomorrow_queues.get(str(queue_code))
    return list(status) if status is not None else None


async def get_schedule_days(queue_code: int, today: str | None = None) -> list[dict]:
    """
    Returns chronologically ordered day entries for `queue_code`:
        [{"date": "dd.mm.yyyy", "is_today": bool, "slots": [0/1 * 48]}, ...]
    Tomorrow is included only when valid (date == today+1 and all 12 queues complete).
    """
    await _refresh_if_stale(today=today)

    today_key = today or tools.today_str()
    tomorrow_key = tools.tomorrow_str(today_key)
    valid_days = _current_days(today=today)
    q_key = str(queue_code)

    result: list[dict] = []
    if today_key in valid_days and q_key in valid_days[today_key]:
        result.append(
            {
                "date": today_key,
                "is_today": True,
                "slots": list(valid_days[today_key][q_key]),
            }
        )
    if tomorrow_key in valid_days and q_key in valid_days[tomorrow_key]:
        result.append(
            {
                "date": tomorrow_key,
                "is_today": False,
                "slots": list(valid_days[tomorrow_key][q_key]),
            }
        )
    return result


async def get_all_cache() -> dict:
    await _refresh_if_stale()
    today_key = tools.today_str()
    valid_days = _current_days()
    return dict(valid_days.get(today_key) or {})
