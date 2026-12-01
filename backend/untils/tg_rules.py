import asyncio
import json
import logging
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select

from db.orm import session as db_session
from db.orm.models import TgNotificationRule, TgSub
from untils import redis_db as redis_un
from untils.variebles import QUEUE_LABELS

log = logging.getLogger(__name__)

MAX_RULES = 10
VALID_EVENTS = frozenset({"off", "on"})
MIN_LEAD_MINUTES = 0
MAX_LEAD_MINUTES = 1440


class RuleLimitError(ValueError):
    """Raised when a Telegram user tries to exceed MAX_RULES notification rules."""


_rules_by_id: dict[int, dict[str, Any]] = {}
_rules_by_user: dict[int, dict[int, dict[str, Any]]] = {}
_rules_by_queue: dict[int, list[dict[str, Any]]] = {}
_next_local_id: int = 1
_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_lock() -> asyncio.Lock:
    """Return an asyncio.Lock bound to the currently running event loop."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock


def clear_cache() -> None:
    """Reset in-memory caches and local ID counter (primarily for tests)."""
    global _next_local_id
    _rules_by_id.clear()
    _rules_by_user.clear()
    _rules_by_queue.clear()
    _next_local_id = 1


def _validate_tg_id(tg_id: Any) -> int:
    if isinstance(tg_id, bool) or not isinstance(tg_id, int) or tg_id <= 0:
        raise ValueError("Invalid tg_id: must be a positive integer")
    return tg_id


def _validate_queue(queue_id: Any) -> int:
    if isinstance(queue_id, bool) or not isinstance(queue_id, int):
        raise ValueError(f"Invalid queue: {queue_id!r} (must be an integer queue code)")
    if queue_id not in QUEUE_LABELS:
        raise ValueError(f"Invalid queue: {queue_id} (not in supported queues)")
    return queue_id


def _validate_event(event: Any) -> str:
    if not isinstance(event, str) or event not in VALID_EVENTS:
        raise ValueError(f"Invalid event: {event!r} (must be 'off' or 'on')")
    return event


def _validate_lead_minutes(lead_minutes: Any) -> int:
    if isinstance(lead_minutes, bool) or not isinstance(lead_minutes, int):
        raise ValueError("Invalid lead_minutes: must be an integer between 0 and 1440")
    if lead_minutes < MIN_LEAD_MINUTES or lead_minutes > MAX_LEAD_MINUTES:
        raise ValueError(
            f"Invalid lead_minutes: {lead_minutes} (must be between {MIN_LEAD_MINUTES} and {MAX_LEAD_MINUTES})"
        )
    return lead_minutes


def _validate_enabled(enabled: Any) -> bool:
    if not isinstance(enabled, bool):
        raise ValueError("Invalid enabled: must be a boolean")
    return enabled


def _row_to_dict(row: TgNotificationRule) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "tg_id": int(row.tg_id),
        "queue": int(row.queue_id),
        "event": str(row.event),
        "lead_minutes": int(row.lead_minutes),
        "enabled": bool(row.enabled),
    }


def _normalize_cached_rule(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    try:
        rule_id = int(raw["id"])
        tg_id = _validate_tg_id(int(raw["tg_id"]))
        q_raw = raw.get("queue") if raw.get("queue") is not None else raw.get("queue_id")
        queue = _validate_queue(int(q_raw))
        event = _validate_event(raw["event"])
        lead_minutes = _validate_lead_minutes(int(raw["lead_minutes"]))
        enabled = bool(raw.get("enabled", True))
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "id": rule_id,
        "tg_id": tg_id,
        "queue": queue,
        "event": event,
        "lead_minutes": lead_minutes,
        "enabled": enabled,
    }


def _normalize_legacy_queue(raw_queue: Any) -> int:
    try:
        q = int(raw_queue)
    except (TypeError, ValueError):
        return 11
    return q if q in QUEUE_LABELS else 11


def _rebuild_queue_index() -> None:
    _rules_by_queue.clear()
    for rule in sorted(_rules_by_id.values(), key=lambda r: r["id"]):
        if rule["enabled"]:
            _rules_by_queue.setdefault(rule["queue"], []).append(rule)


def _replace_cache(rules: list[dict[str, Any]]) -> None:
    global _next_local_id
    _rules_by_id.clear()
    _rules_by_user.clear()
    max_id = 0
    for rule in rules:
        copy = dict(rule)
        rid = copy["id"]
        uid = copy["tg_id"]
        _rules_by_id[rid] = copy
        _rules_by_user.setdefault(uid, {})[rid] = copy
        if rid > max_id:
            max_id = rid
    _rebuild_queue_index()
    if max_id >= _next_local_id:
        _next_local_id = max_id + 1


def _put_in_cache(rule: dict[str, Any]) -> None:
    global _next_local_id
    copy = dict(rule)
    rid = copy["id"]
    uid = copy["tg_id"]
    _rules_by_id[rid] = copy
    _rules_by_user.setdefault(uid, {})[rid] = copy
    if rid >= _next_local_id:
        _next_local_id = rid + 1
    _rebuild_queue_index()


def _remove_from_cache(rule_id: int) -> dict[str, Any] | None:
    existing = _rules_by_id.pop(rule_id, None)
    if existing is None:
        return None
    uid = existing["tg_id"]
    user_bucket = _rules_by_user.get(uid)
    if user_bucket is not None:
        user_bucket.pop(rule_id, None)
        if not user_bucket:
            _rules_by_user.pop(uid, None)
    _rebuild_queue_index()
    return existing


def _replace_user_in_cache(tg_id: int, rules: list[dict[str, Any]]) -> None:
    global _next_local_id
    old_bucket = _rules_by_user.pop(tg_id, {})
    for old_id in old_bucket:
        _rules_by_id.pop(old_id, None)
    for rule in rules:
        copy = dict(rule)
        rid = copy["id"]
        _rules_by_id[rid] = copy
        _rules_by_user.setdefault(tg_id, {})[rid] = copy
        if rid >= _next_local_id:
            _next_local_id = rid + 1
    _rebuild_queue_index()


def _parse_legacy_redis_subs(raw_items: list[str]) -> list[tuple[int, int]]:
    parsed: list[tuple[int, int]] = []
    seen_users: set[int] = set()
    for raw in raw_items:
        item = raw
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except json.JSONDecodeError:
                continue
        if not isinstance(item, dict):
            continue
        raw_tg_id = item.get("tg_id") if item.get("tg_id") is not None else item.get("id")
        raw_queue = item.get("queue") if item.get("queue") is not None else item.get("queue_id")
        try:
            tg_id = int(raw_tg_id)
        except (TypeError, ValueError):
            continue
        if tg_id <= 0 or tg_id in seen_users:
            continue
        seen_users.add(tg_id)
        parsed.append((tg_id, _normalize_legacy_queue(raw_queue)))
    return parsed


async def _allocate_local_id() -> int:
    global _next_local_id
    candidate = _next_local_id
    if redis_un.get_redis_client() is not None:
        try:
            redis_id = await redis_un.next_tg_rule_id(min_id=candidate)
            if redis_id is not None:
                _next_local_id = max(_next_local_id, redis_id + 1)
                return redis_id
        except Exception as exc:
            log.warning("Redis next_tg_rule_id failed, falling back to local counter: %s", exc)
    _next_local_id = candidate + 1
    return candidate


async def load_rules(force_db: bool = False) -> None:
    """Load Telegram notification rules into memory from DB (source of truth) or Redis."""
    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            try:
                async with db_session.AsyncSessionLocal() as session:
                    res = await session.execute(
                        select(TgNotificationRule).order_by(TgNotificationRule.id.asc())
                    )
                    rows = list(res.scalars().all())
                loaded = [_row_to_dict(row) for row in rows]
                _replace_cache(loaded)
                if redis_un.get_redis_client() is not None:
                    try:
                        await redis_un.save_tg_rules(loaded)
                        await redis_un.mark_tg_rules_migrated()
                    except Exception as exc:
                        log.warning("Failed to mirror tg_rules to Redis: %s", exc)
                log.info("Loaded %d Telegram notification rules from DB.", len(loaded))
                return
            except Exception as exc:
                log.warning("Failed to load tg_rules from DB: %s", exc)
                if force_db:
                    raise

        if force_db:
            log.warning("load_rules(force_db=True): DB not available.")
            return

        if redis_un.get_redis_client() is not None:
            try:
                raw_rules = await redis_un.load_tg_rules_raw()
                loaded: list[dict[str, Any]] = []
                for raw in raw_rules:
                    norm = _normalize_cached_rule(raw)
                    if norm is not None:
                        loaded.append(norm)
                loaded.sort(key=lambda r: r["id"])
                max_id = max((r["id"] for r in loaded), default=0)

                migrated = await redis_un.is_tg_rules_migrated()
                if not migrated:
                    legacy_raw = await redis_un.load_tg_subscriptions_raw()
                    legacy_subs = _parse_legacy_redis_subs(legacy_raw)
                    if legacy_subs:
                        next_id = max_id + 1
                        for tg_id, queue_id in legacy_subs:
                            loaded.append(
                                {
                                    "id": next_id,
                                    "tg_id": tg_id,
                                    "queue": queue_id,
                                    "event": "off",
                                    "lead_minutes": 60,
                                    "enabled": True,
                                }
                            )
                            next_id += 1
                            loaded.append(
                                {
                                    "id": next_id,
                                    "tg_id": tg_id,
                                    "queue": queue_id,
                                    "event": "on",
                                    "lead_minutes": 30,
                                    "enabled": True,
                                }
                            )
                            next_id += 1
                        await redis_un.save_tg_rules(loaded)
                        await redis_un.next_tg_rule_id(min_id=next_id - 1)
                        log.info(
                            "Migrated %d legacy Redis tg_subscriptions into %d rules.",
                            len(legacy_subs),
                            len(legacy_subs) * 2,
                        )
                    await redis_un.mark_tg_rules_migrated()

                _replace_cache(loaded)
                log.info("Loaded %d Telegram notification rules from Redis.", len(loaded))
                return
            except Exception as exc:
                log.warning("Failed to load tg_rules from Redis: %s", exc)

        log.info("tg_rules running in pure in-memory mode (%d rules cached).", len(_rules_by_id))


def get_rules_by_queue() -> dict[int, list[dict[str, Any]]]:
    """Return enabled rules grouped by queue code."""
    return {
        queue_code: [dict(rule) for rule in rules]
        for queue_code, rules in _rules_by_queue.items()
        if rules
    }


def all_tg_ids() -> set[int]:
    """Return all distinct tg_ids that currently have at least one rule."""
    return set(_rules_by_user.keys())


async def _sync_from_redis_unlocked() -> None:
    """Refresh in-memory rules from Redis when DB is disabled (caller holds _get_lock())."""
    if db_session.db_available() and db_session.AsyncSessionLocal is not None:
        return
    if redis_un.get_redis_client() is None:
        return
    try:
        raw_rules = await redis_un.load_tg_rules_raw()
        loaded: list[dict[str, Any]] = []
        for raw in raw_rules:
            norm = _normalize_cached_rule(raw)
            if norm is not None:
                loaded.append(norm)
        loaded.sort(key=lambda r: r["id"])
        _replace_cache(loaded)
    except Exception as exc:
        log.warning("Failed to sync tg_rules from Redis: %s", exc)


async def list_rules(tg_id: int) -> list[dict[str, Any]]:
    """Return all rules (enabled and disabled) belonging to tg_id."""
    uid = _validate_tg_id(tg_id)

    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            async with db_session.AsyncSessionLocal() as session:
                res = await session.execute(
                    select(TgNotificationRule)
                    .where(TgNotificationRule.tg_id == uid)
                    .order_by(TgNotificationRule.id.asc())
                )
                rows = list(res.scalars().all())
            rules = [_row_to_dict(row) for row in rows]
            _replace_user_in_cache(uid, rules)
            return [dict(r) for r in rules]

        await _sync_from_redis_unlocked()
        user_bucket = _rules_by_user.get(uid, {})
        return [dict(r) for r in sorted(user_bucket.values(), key=lambda r: r["id"])]


async def create_rule(
    tg_id: int,
    queue_id: int,
    event: str,
    lead_minutes: int,
    enabled: bool = True,
) -> dict[str, Any]:
    """Create a notification rule for tg_id. Raises ValueError / RuleLimitError on invalid data or limit."""
    uid = _validate_tg_id(tg_id)
    q = _validate_queue(queue_id)
    ev = _validate_event(event)
    lead = _validate_lead_minutes(lead_minutes)
    en = _validate_enabled(enabled)

    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            async with db_session.AsyncSessionLocal() as session:
                try:
                    count_res = await session.execute(
                        select(func.count())
                        .select_from(TgNotificationRule)
                        .where(TgNotificationRule.tg_id == uid)
                    )
                    current_count = int(count_res.scalar() or 0)
                    if current_count >= MAX_RULES:
                        raise RuleLimitError(
                            f"Maximum of {MAX_RULES} notification rules per user reached"
                        )

                    row = TgNotificationRule(
                        tg_id=uid,
                        queue_id=q,
                        event=ev,
                        lead_minutes=lead,
                        enabled=en,
                    )
                    session.add(row)
                    await session.commit()
                    await session.refresh(row)
                    rule_dict = _row_to_dict(row)
                except ValueError:
                    await session.rollback()
                    raise
                except Exception:
                    await session.rollback()
                    raise

                # Best-effort upsert of tg_sub(tg_id) user registry in an isolated transaction
                try:
                    sub_res = await session.execute(select(TgSub).where(TgSub.tg_id == uid))
                    sub_row = sub_res.scalar_one_or_none()
                    if sub_row is None:
                        session.add(TgSub(tg_id=uid, queue_id=q))
                    else:
                        sub_row.queue_id = q
                    await session.commit()
                except Exception as exc:
                    await session.rollback()
                    log.warning("Best-effort tg_sub upsert failed for tg_id=%s: %s", uid, exc)

            _put_in_cache(rule_dict)
            if redis_un.get_redis_client() is not None:
                try:
                    await redis_un.save_tg_rule(rule_dict)
                except Exception as exc:
                    log.warning("Failed to mirror created tg_rule to Redis: %s", exc)
            return dict(rule_dict)

        # DB disabled: in-memory (+ optional Redis)
        await _sync_from_redis_unlocked()
        current_count = len(_rules_by_user.get(uid, {}))
        if current_count >= MAX_RULES:
            raise RuleLimitError(f"Maximum of {MAX_RULES} notification rules per user reached")

        new_id = await _allocate_local_id()
        rule_dict = {
            "id": new_id,
            "tg_id": uid,
            "queue": q,
            "event": ev,
            "lead_minutes": lead,
            "enabled": en,
        }
        _put_in_cache(rule_dict)
        if redis_un.get_redis_client() is not None:
            try:
                await redis_un.save_tg_rule(rule_dict)
            except Exception as exc:
                log.warning("Failed to save created tg_rule to Redis: %s", exc)
        return dict(rule_dict)


async def update_rule(tg_id: int, rule_id: int, **fields: Any) -> dict[str, Any] | None:
    """Partially update an existing rule owned by tg_id. Returns updated rule or None if missing/foreign."""
    uid = _validate_tg_id(tg_id)
    if isinstance(rule_id, bool) or not isinstance(rule_id, int) or rule_id <= 0:
        return None

    allowed_keys = {"queue", "queue_id", "event", "lead_minutes", "enabled"}
    unknown = set(fields.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"Unknown rule fields: {', '.join(sorted(unknown))}")

    if "queue" in fields and "queue_id" in fields and fields["queue"] != fields["queue_id"]:
        raise ValueError("Conflicting 'queue' and 'queue_id' values")

    validated: dict[str, Any] = {}
    if "queue" in fields:
        validated["queue"] = _validate_queue(fields["queue"])
    elif "queue_id" in fields:
        validated["queue"] = _validate_queue(fields["queue_id"])
    if "event" in fields:
        validated["event"] = _validate_event(fields["event"])
    if "lead_minutes" in fields:
        validated["lead_minutes"] = _validate_lead_minutes(fields["lead_minutes"])
    if "enabled" in fields:
        validated["enabled"] = _validate_enabled(fields["enabled"])

    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            async with db_session.AsyncSessionLocal() as session:
                try:
                    res = await session.execute(
                        select(TgNotificationRule).where(
                            TgNotificationRule.id == rule_id,
                            TgNotificationRule.tg_id == uid,
                        )
                    )
                    row = res.scalar_one_or_none()
                    if row is None:
                        return None

                    if "queue" in validated:
                        row.queue_id = validated["queue"]
                    if "event" in validated:
                        row.event = validated["event"]
                    if "lead_minutes" in validated:
                        row.lead_minutes = validated["lead_minutes"]
                    if "enabled" in validated:
                        row.enabled = validated["enabled"]

                    await session.commit()
                    await session.refresh(row)
                    rule_dict = _row_to_dict(row)
                except Exception:
                    await session.rollback()
                    raise

            _put_in_cache(rule_dict)
            if redis_un.get_redis_client() is not None:
                try:
                    await redis_un.save_tg_rule(rule_dict)
                except Exception as exc:
                    log.warning("Failed to mirror updated tg_rule to Redis: %s", exc)
            return dict(rule_dict)

        await _sync_from_redis_unlocked()
        existing = _rules_by_id.get(rule_id)
        if existing is None or existing["tg_id"] != uid:
            return None

        updated = dict(existing)
        updated.update(validated)
        _put_in_cache(updated)
        if redis_un.get_redis_client() is not None:
            try:
                await redis_un.save_tg_rule(updated)
            except Exception as exc:
                log.warning("Failed to save updated tg_rule to Redis: %s", exc)
        return dict(updated)


async def delete_rule(tg_id: int, rule_id: int) -> bool:
    """Delete a rule owned by tg_id. Returns True if deleted, False if missing/foreign."""
    uid = _validate_tg_id(tg_id)
    if isinstance(rule_id, bool) or not isinstance(rule_id, int) or rule_id <= 0:
        return False

    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            async with db_session.AsyncSessionLocal() as session:
                try:
                    res = await session.execute(
                        select(TgNotificationRule).where(
                            TgNotificationRule.id == rule_id,
                            TgNotificationRule.tg_id == uid,
                        )
                    )
                    row = res.scalar_one_or_none()
                    if row is None:
                        return False
                    await session.delete(row)
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

            _remove_from_cache(rule_id)
            if redis_un.get_redis_client() is not None:
                try:
                    await redis_un.delete_tg_rule(rule_id)
                except Exception as exc:
                    log.warning("Failed to delete tg_rule from Redis: %s", exc)
            return True

        await _sync_from_redis_unlocked()
        existing = _rules_by_id.get(rule_id)
        if existing is None or existing["tg_id"] != uid:
            return False

        _remove_from_cache(rule_id)
        if redis_un.get_redis_client() is not None:
            try:
                await redis_un.delete_tg_rule(rule_id)
            except Exception as exc:
                log.warning("Failed to delete tg_rule from Redis: %s", exc)
        return True


async def delete_all_for_user(tg_id: int) -> int:
    """Delete all rules for tg_id (e.g., on TelegramForbiddenError / chat not found)."""
    uid = _validate_tg_id(tg_id)

    async with _get_lock():
        if db_session.db_available() and db_session.AsyncSessionLocal is not None:
            async with db_session.AsyncSessionLocal() as session:
                try:
                    res = await session.execute(
                        select(TgNotificationRule.id).where(TgNotificationRule.tg_id == uid)
                    )
                    db_ids = [int(row[0]) for row in res.all()]
                    if db_ids:
                        await session.execute(
                            sa_delete(TgNotificationRule).where(TgNotificationRule.tg_id == uid)
                        )
                        await session.commit()
                except Exception:
                    await session.rollback()
                    raise

            cached_ids = list(_rules_by_user.get(uid, {}).keys())
            for rid in set(db_ids) | set(cached_ids):
                _remove_from_cache(rid)
            all_removed_ids = list(set(db_ids) | set(cached_ids))
            if all_removed_ids and redis_un.get_redis_client() is not None:
                try:
                    await redis_un.delete_tg_rules(all_removed_ids)
                except Exception as exc:
                    log.warning("Failed to delete user tg_rules from Redis: %s", exc)
            return len(db_ids)

        await _sync_from_redis_unlocked()
        cached_ids = list(_rules_by_user.get(uid, {}).keys())
        for rid in cached_ids:
            _remove_from_cache(rid)
        if cached_ids and redis_un.get_redis_client() is not None:
            try:
                await redis_un.delete_tg_rules(cached_ids)
            except Exception as exc:
                log.warning("Failed to delete user tg_rules from Redis: %s", exc)
        return len(cached_ids)
