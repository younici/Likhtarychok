import asyncio
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Awaitable, Callable, Sequence

from untils import cache, parser, redis_db, stats_tracker
from untils.variebles import QUEUE_LABELS

try:
    from untils import tg_rules
except ImportError:  # pragma: no cover
    tg_rules = None  # type: ignore[assignment]

try:
    from zoneinfo import ZoneInfo

    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # pragma: no cover - fallback when tzdata is absent
    KYIV_TZ = None

log = logging.getLogger(__name__)

NOTIFY_BOT_ONLINE = os.getenv("NOTIFY_BOT_ONLINE", "false").lower() == "true"

FIRE_WINDOW_MINUTES = 3
DEDUPE_TTL_SECONDS = 48 * 3600  # 48 hours
REDIS_DEDUPE_PREFIX = "tg_notif_sent:"

# In-memory fallback for deduplication: {dedupe_key: expires_at_unix_ts}
_sent_memory: dict[str, float] = {}


@dataclass(frozen=True)
class ScheduleEvent:
    event: str  # "off" | "on"
    dt: datetime


@dataclass(frozen=True)
class DueNotification:
    rule_id: int
    tg_id: int
    queue: int
    event: str  # "off" | "on"
    lead_minutes: int
    event_dt: datetime
    dedupe_key: str
    text: str


def _get_tg_rules_module():
    global tg_rules
    if tg_rules is None:
        from untils import tg_rules as _mod

        tg_rules = _mod
    return tg_rules


def _normalize_now(now: datetime | None, tz=KYIV_TZ) -> datetime:
    if now is None:
        return datetime.now(tz) if tz is not None else datetime.now()
    if now.tzinfo is None:
        return now.replace(tzinfo=tz) if tz is not None else now
    return now.astimezone(tz) if tz is not None else now


def _to_comparable_utc(dt: datetime, fallback_tz=KYIV_TZ) -> datetime:
    if dt.tzinfo is None:
        if fallback_tz is not None:
            return dt.replace(tzinfo=fallback_tz).astimezone(timezone.utc)
        return dt
    return dt.astimezone(timezone.utc)


def _parse_dd_mm_yyyy(raw: str | None) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.strptime(raw.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def normalize_day_slots(status: Sequence[int] | None) -> list[int] | None:
    """
    Normalize a day's schedule array into 48 half-hour binary slots (1 = outage, 0 = power on).
    Accepts 48 half-hour slots or 24 hourly slots. Returns None if unusable.
    """
    if not status:
        return None

    total = len(status)
    if total >= 48:
        return [1 if v else 0 for v in status[:48]]
    if total >= 24:
        return [1 if v else 0 for v in status[:24] for _ in range(2)]
    return None


def extract_events(
    day_schedules: Sequence[tuple[date, Sequence[int] | None]],
    tz=KYIV_TZ,
) -> list[ScheduleEvent]:
    """
    Build chronologically ordered power transition events across all available days.
    0 -> 1 produces an "off" event; 1 -> 0 produces an "on" event.
    Includes midnight transitions (23:30 -> 00:00) between consecutive dates.
    """
    normalized_by_date: dict[date, list[int]] = {}
    for day_date, raw_status in day_schedules:
        slots = normalize_day_slots(raw_status)
        if slots is not None:
            normalized_by_date[day_date] = slots

    events: list[ScheduleEvent] = []
    prev_date: date | None = None
    prev_last_slot: int | None = None

    for day_date in sorted(normalized_by_date.keys()):
        slots = normalized_by_date[day_date]

        # Midnight boundary transition when the immediately preceding day is available.
        if (
            prev_date is not None
            and prev_last_slot is not None
            and day_date == prev_date + timedelta(days=1)
        ):
            curr_first = slots[0]
            if prev_last_slot == 0 and curr_first == 1:
                events.append(
                    ScheduleEvent(
                        event="off",
                        dt=datetime(day_date.year, day_date.month, day_date.day, 0, 0, tzinfo=tz),
                    )
                )
            elif prev_last_slot == 1 and curr_first == 0:
                events.append(
                    ScheduleEvent(
                        event="on",
                        dt=datetime(day_date.year, day_date.month, day_date.day, 0, 0, tzinfo=tz),
                    )
                )

        # Intra-day transitions (slot 0 -> 1 at 00:30, ..., slot 46 -> 47 at 23:30).
        for slot_idx in range(1, 48):
            prev_state = slots[slot_idx - 1]
            curr_state = slots[slot_idx]
            if prev_state == curr_state:
                continue
            hour = slot_idx // 2
            minute = 30 if slot_idx % 2 else 0
            ev_type = "off" if curr_state == 1 else "on"
            events.append(
                ScheduleEvent(
                    event=ev_type,
                    dt=datetime(day_date.year, day_date.month, day_date.day, hour, minute, tzinfo=tz),
                )
            )

        prev_date = day_date
        prev_last_slot = slots[-1]

    return events


def should_fire(
    event_dt: datetime,
    lead_minutes: int,
    now: datetime,
    window_minutes: int = FIRE_WINDOW_MINUTES,
) -> bool:
    """
    A rule fires when now is in [event - lead, event - lead + window_minutes).
    Events already in the past are skipped (for lead == 0, [event, event + window) is "now").
    """
    if lead_minutes < 0 or lead_minutes > 1440:
        return False

    event_cmp = _to_comparable_utc(event_dt)
    now_cmp = _to_comparable_utc(now)

    fire_at = event_cmp - timedelta(minutes=lead_minutes)
    window_end = fire_at + timedelta(minutes=window_minutes)

    if not (fire_at <= now_cmp < window_end):
        return False

    if lead_minutes > 0 and now_cmp >= event_cmp:
        return False

    return True


def make_dedupe_key(rule_id: int, event_dt: datetime, lead_minutes: int) -> str:
    return f"{rule_id}:{event_dt.isoformat()}:{lead_minutes}"


def format_lead_uk(lead_minutes: int) -> str:
    if lead_minutes <= 0:
        return ""
    if lead_minutes < 60:
        return f"{lead_minutes} хв"
    hours, mins = divmod(lead_minutes, 60)
    if mins == 0:
        return f"{hours} год"
    return f"{hours} год {mins} хв"


def format_notification_text(
    queue: int,
    event: str,
    event_dt: datetime,
    lead_minutes: int,
    now: datetime | None = None,
) -> str:
    queue_lbl = QUEUE_LABELS.get(int(queue), str(queue))
    time_str = event_dt.strftime("%H:%M")

    when_str = f"о {time_str}"
    if now is not None:
        tz = event_dt.tzinfo or KYIV_TZ
        now_local = _normalize_now(now, tz=tz)
        ev_local = event_dt.astimezone(tz) if (event_dt.tzinfo and tz) else event_dt
        day_diff = (ev_local.date() - now_local.date()).days
        if day_diff == 1:
            when_str = f"завтра о {time_str}"
        elif day_diff > 1 or day_diff < 0:
            when_str = f"{ev_local.strftime('%d.%m')} о {time_str}"

    if lead_minutes <= 0:
        if event == "off":
            return f"⚡ Зараз відключають світло ({when_str}) — черга {queue_lbl}"
        return f"💡 Зараз вмикають світло ({when_str}) — черга {queue_lbl}"

    lead_str = format_lead_uk(lead_minutes)
    if event == "off":
        return f"⚡ Через {lead_str} ({when_str}) відключать світло — черга {queue_lbl}"
    return f"💡 Через {lead_str} ({when_str}) увімкнуть світло — черга {queue_lbl}"


def find_due_notifications(
    rules: Sequence[dict],
    events: Sequence[ScheduleEvent],
    now: datetime,
    window_minutes: int = FIRE_WINDOW_MINUTES,
) -> list[DueNotification]:
    """
    Match enabled rules against schedule events at `now` and return due notifications.
    """
    due: list[DueNotification] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not rule.get("enabled", True):
            continue

        rule_event = rule.get("event")
        if rule_event not in ("off", "on"):
            continue

        try:
            rule_id = int(rule["id"])
            tg_id = int(rule["tg_id"])
            queue = int(rule["queue"])
            lead = int(rule["lead_minutes"])
        except (KeyError, TypeError, ValueError):
            continue

        if lead < 0 or lead > 1440:
            continue

        for ev in events:
            if ev.event != rule_event:
                continue
            if not should_fire(ev.dt, lead, now, window_minutes=window_minutes):
                continue

            due.append(
                DueNotification(
                    rule_id=rule_id,
                    tg_id=tg_id,
                    queue=queue,
                    event=ev.event,
                    lead_minutes=lead,
                    event_dt=ev.dt,
                    dedupe_key=make_dedupe_key(rule_id, ev.dt, lead),
                    text=format_notification_text(queue, ev.event, ev.dt, lead, now=now),
                )
            )

    return due


def group_notifications_by_user(
    notifications: Sequence[DueNotification],
) -> dict[int, list[DueNotification]]:
    grouped: dict[int, list[DueNotification]] = defaultdict(list)
    for item in notifications:
        grouped[item.tg_id].append(item)

    for items in grouped.values():
        items.sort(key=lambda x: (_to_comparable_utc(x.event_dt), x.queue, x.rule_id))

    return dict(grouped)


def clear_dedupe_cache() -> None:
    _sent_memory.clear()


def _prune_memory_dedupe(now_ts: float) -> None:
    expired = [key for key, expires_at in _sent_memory.items() if expires_at <= now_ts]
    for key in expired:
        _sent_memory.pop(key, None)


async def is_already_notified(dedupe_key: str) -> bool:
    now_ts = time.time()
    _prune_memory_dedupe(now_ts)

    if dedupe_key in _sent_memory:
        return True

    client = redis_db.get_redis_client()
    if client is not None:
        redis_key = f"{REDIS_DEDUPE_PREFIX}{dedupe_key}"
        try:
            val = await client.get(redis_key)
            if val:
                _sent_memory[dedupe_key] = now_ts + DEDUPE_TTL_SECONDS
                return True
        except Exception as exc:
            log.warning("tg_scheduler: Redis dedupe read failed, using memory fallback: %s", exc)

    return False


async def mark_notified(dedupe_key: str) -> None:
    now_ts = time.time()
    _sent_memory[dedupe_key] = now_ts + DEDUPE_TTL_SECONDS

    client = redis_db.get_redis_client()
    if client is not None:
        redis_key = f"{REDIS_DEDUPE_PREFIX}{dedupe_key}"
        try:
            try:
                await client.set(redis_key, "1", ex=DEDUPE_TTL_SECONDS)
            except TypeError:
                await client.set(redis_key, "1")
                if hasattr(client, "expire"):
                    await client.expire(redis_key, DEDUPE_TTL_SECONDS)
        except Exception as exc:
            log.warning("tg_scheduler: Redis dedupe write failed, kept in memory: %s", exc)


async def fetch_queue_schedules(queue_code: int, today: date) -> list[tuple[date, list[int]]]:
    """
    Fetch available daily schedules for `queue_code` (today, plus tomorrow when valid).
    """
    tomorrow = today + timedelta(days=1)
    today_str = today.strftime("%d.%m.%Y")

    parse_days_fn = getattr(parser, "parse_days", None)
    if callable(parse_days_fn):
        try:
            try:
                raw_days = await parse_days_fn(queue_code, today=today_str)
            except TypeError:
                raw_days = await parse_days_fn(queue_code)
        except Exception as exc:
            log.error("tg_scheduler: parse_days failed for queue %s: %s", queue_code, exc)
            raw_days = []

        days: list[tuple[date, list[int]]] = []
        seen_dates: set[date] = set()
        for entry in raw_days or []:
            if not isinstance(entry, dict):
                continue
            entry_date = _parse_dd_mm_yyyy(entry.get("date"))
            slots = entry.get("slots")
            if entry_date not in (today, tomorrow) or entry_date in seen_dates:
                continue
            if not slots:
                continue
            seen_dates.add(entry_date)
            days.append((entry_date, list(slots)))

        days.sort(key=lambda pair: pair[0])
        return days

    # Fallback if parser.parse_days is absent (e.g. monkeypatched in legacy tests)
    days = []
    try:
        status_today = await parser.parse(queue_code)
    except Exception as exc:
        log.error("tg_scheduler: parse failed for queue %s: %s", queue_code, exc)
        status_today = None

    if status_today:
        days.append((today, list(status_today)))

    get_tomorrow = getattr(parser, "parse_tomorrow", None) or getattr(
        cache, "get_tomorrow_cache", None
    )
    if callable(get_tomorrow):
        try:
            status_tomorrow = await get_tomorrow(queue_code)
            if status_tomorrow and all(d != tomorrow for d, _ in days):
                days.append((tomorrow, list(status_tomorrow)))
        except Exception as exc:
            log.debug("tg_scheduler: tomorrow schedule unavailable for queue %s: %s", queue_code, exc)

    return days


async def _send_raw(tg_id: int, text: str) -> None:
    from bots.notifier_bot.untils.notifier import send_notify

    await send_notify(int(tg_id), text)


async def deliver_telegram_message(
    tg_id: int,
    text: str,
    delete_user_cb: Callable[[int], Awaitable[int]] | None = None,
) -> tuple[str, str | None]:
    """
    Deliver a Telegram message with retry-after handling and dead-chat cleanup.
    Returns (status, error_message) where status is "sent", "deleted", or "error".
    """
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

    async def _cleanup_dead_user(uid: int) -> None:
        if delete_user_cb is not None:
            await delete_user_cb(uid)
            return
        try:
            rules_mod = _get_tg_rules_module()
            await rules_mod.delete_all_for_user(uid)
        except Exception as cleanup_exc:
            log.warning("tg_scheduler: failed to delete rules for user %s: %s", uid, cleanup_exc)

    uid = int(tg_id)
    for attempt in range(2):
        try:
            await _send_raw(uid, text)
            return "sent", None
        except TelegramRetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(exc.retry_after + 1)
                continue
            log.warning("Telegram retry-after failed for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"
        except TelegramForbiddenError as exc:
            log.warning("Telegram user %s unreachable, removing all rules: %s", uid, exc)
            await _cleanup_dead_user(uid)
            return "deleted", f"{uid}: {exc}"
        except TelegramBadRequest as exc:
            if "chat not found" in str(exc).lower():
                log.warning("Telegram chat not found for %s, removing all rules: %s", uid, exc)
                await _cleanup_dead_user(uid)
                return "deleted", f"{uid}: {exc}"
            log.warning("Telegram notify failed for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"
        except Exception as exc:
            log.warning("Telegram notify failed for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"

    return "error", f"{uid}: delivery failed"


async def check_and_notify_tg(now: datetime | None = None) -> dict:
    """
    Periodic 1-minute job: evaluates enabled Telegram notification rules against
    available schedules, deduplicates via Redis (48h TTL) with in-memory fallback,
    groups messages per user, and records delivery stats.
    """
    if not NOTIFY_BOT_ONLINE:
        log.debug("tg_scheduler: NOTIFY_BOT_ONLINE is false, skipping")
        return {"sent": 0, "errors": [], "skipped": True}

    try:
        rules_mod = _get_tg_rules_module()
    except Exception as exc:
        log.error("tg_scheduler: tg_rules unavailable: %s", exc)
        return {"sent": 0, "errors": [str(exc)]}

    load_fn = getattr(rules_mod, "load_rules", None)
    if callable(load_fn):
        from db.orm import session as db_session

        if db_session.db_available() or redis_db.get_redis_client() is not None:
            try:
                await load_fn()
            except Exception as exc:
                log.warning("tg_scheduler: load_rules() failed: %s", exc)

    raw_by_queue = rules_mod.get_rules_by_queue() or {}
    active_queues: dict[int, list[dict]] = {}
    for queue_key, rules in raw_by_queue.items():
        enabled_rules = [r for r in (rules or []) if isinstance(r, dict) and r.get("enabled", True)]
        if enabled_rules:
            active_queues[int(queue_key)] = enabled_rules

    if not active_queues:
        return {"sent": 0, "errors": []}

    now_dt = _normalize_now(now)
    pending: list[DueNotification] = []

    for queue_code, rules in active_queues.items():
        day_schedules = await fetch_queue_schedules(queue_code, now_dt.date())
        if not day_schedules:
            continue

        events = extract_events(day_schedules, tz=now_dt.tzinfo)
        if not events:
            continue

        due = find_due_notifications(rules, events, now_dt)
        for item in due:
            if not await is_already_notified(item.dedupe_key):
                pending.append(item)

    if not pending:
        return {"sent": 0, "errors": []}

    grouped = group_notifications_by_user(pending)
    sent_messages = 0
    errors: list[str] = []
    sent_by_queue: dict[int, int] = defaultdict(int)
    events_by_queue: dict[int, set[str]] = defaultdict(set)

    for tg_id, items in grouped.items():
        unique_lines = list(dict.fromkeys(item.text for item in items))
        message_text = "\n".join(unique_lines)

        status, err = await deliver_telegram_message(
            tg_id,
            message_text,
            delete_user_cb=rules_mod.delete_all_for_user,
        )

        if status == "sent":
            sent_messages += 1
            for item in items:
                await mark_notified(item.dedupe_key)
            for q_code in {item.queue for item in items}:
                sent_by_queue[q_code] += 1
                events_by_queue[q_code].update(
                    item.event for item in items if item.queue == q_code
                )
        elif err:
            errors.append(err)

    for queue_code, count in sent_by_queue.items():
        ev_types = events_by_queue[queue_code]
        if ev_types == {"off"}:
            title = "Скоро відключать світло"
        elif ev_types == {"on"}:
            title = "Скоро увімкнуть світло"
        else:
            title = "Сповіщення про графік"

        stats_tracker.record_push_event(
            web_sent=0,
            tg_sent=count,
            title=title,
            queue=queue_code,
        )

    if sent_messages or errors:
        log.info("tg_scheduler: sent=%s errors=%s", sent_messages, len(errors))

    return {"sent": sent_messages, "errors": errors}
