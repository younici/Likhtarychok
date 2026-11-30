import asyncio
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from bots.notifier_bot.keyboards.webapp import webapp_settings_kb
from db.orm import session as db_session
from untils import redis_db, states, tg_rules
from untils.variebles import QUEUE_LABELS

log = logging.getLogger(__name__)

ANNOUNCE_KEY = "tg_announce_v1"
REDIS_GUARD_KEY = f"tg_announce:{ANNOUNCE_KEY}"
REDIS_LOCK_KEY = f"tg_announce:lock:{ANNOUNCE_KEY}"
REDIS_SENT_KEY = f"tg_announce:sent:{ANNOUNCE_KEY}"

MAX_MESSAGES_PER_SECOND = 20.0
MIN_SEND_INTERVAL = 1.0 / MAX_MESSAGES_PER_SECOND
LOCK_TTL_SECONDS = 600
LOCK_REFRESH_INTERVAL = 60.0
DEFAULT_STARTUP_DELAY_SECONDS = 3.0
MAX_RETRY_AFTER_ATTEMPTS = 3

SendFn = Callable[[int, str, Any], Awaitable[None]]


def is_announce_enabled() -> bool:
    """Env kill-switch TG_ANNOUNCE_ENABLED (enabled by default)."""
    raw = os.getenv("TG_ANNOUNCE_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_notify_bot_online_env() -> bool:
    return os.getenv("NOTIFY_BOT_ONLINE", "false").strip().lower() == "true"


def _is_bot_initialized() -> bool:
    try:
        from bots.notifier_bot.bot import get_bot

        return get_bot() is not None
    except Exception:
        return False


def format_lead_label(lead_minutes: int) -> str:
    lead = int(lead_minutes)
    if lead <= 0:
        return "у момент події"
    if lead < 60:
        return f"за {lead} хв"
    hours, mins = divmod(lead, 60)
    if mins == 0:
        return f"за {hours} год"
    return f"за {hours} год {mins} хв"


def format_rule_line(rule: dict[str, Any]) -> str:
    event = rule.get("event")
    event_label = "🔌 Вимкнення" if event == "off" else "💡 Увімкнення"
    queue_code = int(rule["queue"])
    queue_lbl = QUEUE_LABELS.get(queue_code, str(queue_code))
    lead_lbl = format_lead_label(int(rule["lead_minutes"]))
    suffix = " (вимкнено)" if not rule.get("enabled", True) else ""
    return f"• {event_label} · черга {queue_lbl} · {lead_lbl}{suffix}"


def format_announcement_text(rules: Sequence[dict[str, Any]]) -> str:
    """Render the one-time Ukrainian announcement message listing the user's current rules."""
    valid_rules = [
        r
        for r in rules
        if isinstance(r, dict)
        and r.get("event") in ("off", "on")
        and r.get("queue") is not None
        and r.get("lead_minutes") is not None
    ]
    sorted_rules = sorted(
        valid_rules,
        key=lambda r: (
            int(r["queue"]),
            0 if r["event"] == "off" else 1,
            int(r["lead_minutes"]),
            int(r.get("id", 0)),
        ),
    )

    parts = [
        "✨ Ми оновили сповіщення у Ліхтаричку!",
        (
            "Тепер ви можете створити до 10 власних сповіщень: "
            "додати кілька черг і обрати зручний час «за скільки» "
            "попереджати про вимкнення та увімкнення світла."
        ),
    ]

    if sorted_rules:
        lines = [format_rule_line(r) for r in sorted_rules]
        parts.append("Ваші попередні налаштування вже перенесено:\n" + "\n".join(lines))

    parts.append(
        "Змінити або додати сповіщення можна в будь-який момент — "
        "натисніть кнопку нижче, кнопку «Сповіщення» в меню чату або надішліть /settings."
    )

    return "\n\n".join(parts)


async def _send_raw(tg_id: int, text_msg: str, reply_markup: Any = None) -> None:
    from bots.notifier_bot.untils.notifier import send_notify

    if reply_markup is not None:
        await send_notify(int(tg_id), text_msg, reply_markup=reply_markup)
    else:
        await send_notify(int(tg_id), text_msg)


async def deliver_announcement_message(
    tg_id: int,
    text_msg: str,
    reply_markup: Any = None,
    *,
    send_fn: SendFn | None = None,
    delete_user_cb: Callable[[int], Awaitable[int]] | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> tuple[str, str | None]:
    """
    Deliver a Telegram announcement message with RetryAfter handling and dead-chat cleanup,
    matching tg_scheduler.deliver_telegram_message semantics while supporting reply_markup.

    Returns (status, error_message) where status is "sent", "deleted", or "error".
    """
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

    sender = send_fn or _send_raw

    async def _cleanup_dead_user(uid: int) -> None:
        if delete_user_cb is not None:
            await delete_user_cb(uid)
            return
        try:
            await tg_rules.delete_all_for_user(uid)
        except Exception as cleanup_exc:
            log.warning("tg_announce: failed to delete rules for user %s: %s", uid, cleanup_exc)

    uid = int(tg_id)
    for attempt in range(MAX_RETRY_AFTER_ATTEMPTS):
        try:
            await sender(uid, text_msg, reply_markup)
            return "sent", None
        except TelegramRetryAfter as exc:
            if attempt + 1 < MAX_RETRY_AFTER_ATTEMPTS:
                wait_seconds = max(0.0, float(exc.retry_after)) + 1.0
                log.warning(
                    "tg_announce: RetryAfter %.1fs for %s (attempt %d/%d)",
                    wait_seconds,
                    uid,
                    attempt + 1,
                    MAX_RETRY_AFTER_ATTEMPTS,
                )
                await sleep_fn(wait_seconds)
                continue
            log.warning("tg_announce: RetryAfter exhausted for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"
        except TelegramForbiddenError as exc:
            log.warning("tg_announce: user %s unreachable, removing all rules: %s", uid, exc)
            await _cleanup_dead_user(uid)
            return "deleted", f"{uid}: {exc}"
        except TelegramBadRequest as exc:
            if "chat not found" in str(exc).lower():
                log.warning("tg_announce: chat not found for %s, removing all rules: %s", uid, exc)
                await _cleanup_dead_user(uid)
                return "deleted", f"{uid}: {exc}"
            log.warning("tg_announce: send failed for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"
        except Exception as exc:
            log.warning("tg_announce: send failed for %s: %s", uid, exc)
            return "error", f"{uid}: {exc}"

    return "error", f"{uid}: delivery failed"


def _decode_str(val: Any) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="ignore")
    return str(val)


class _DbAnnounceStore:
    """
    PostgreSQL / SQLite persistent guard & progress store.

    - Permanent completion key: `schema_migrations(key='tg_announce_v1')`
    - Atomic in-progress lease: `tg_announce_locks(campaign, owner, expires_at)`
      claimed via `INSERT ... ON CONFLICT DO NOTHING` before sending any message,
      preventing concurrent processes from double-sending.
    - Per-recipient progress: `tg_announce_sent(campaign, tg_id)` so a crash or
      shutdown mid-broadcast resumes cleanly without re-sending to already-sent users.
    """

    name = "db"

    def __init__(
        self,
        campaign_key: str,
        owner: str,
        lock_ttl_seconds: int = LOCK_TTL_SECONDS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.campaign_key = campaign_key
        self.owner = owner
        self.lock_ttl_seconds = lock_ttl_seconds
        self._now_fn = now_fn
        self._redis_guard_key = f"tg_announce:{campaign_key}"
        self._redis_sent_key = f"tg_announce:sent:{campaign_key}"

    async def _ensure_tables(self, session) -> None:
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    key TEXT PRIMARY KEY,
                    applied_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS tg_announce_locks (
                    campaign TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at BIGINT NOT NULL
                )
                """
            )
        )
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS tg_announce_sent (
                    campaign TEXT NOT NULL,
                    tg_id BIGINT NOT NULL,
                    sent_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (campaign, tg_id)
                )
                """
            )
        )

    async def _redis_reports_done(self) -> bool:
        client = redis_db.get_redis_client()
        if client is None:
            return False
        try:
            return bool(await client.get(self._redis_guard_key))
        except Exception:
            return False

    async def try_claim(self) -> str:
        for attempt in range(2):
            async with db_session.AsyncSessionLocal() as session:
                try:
                    await self._ensure_tables(session)
                    already = (
                        await session.execute(
                            text("SELECT 1 FROM schema_migrations WHERE key = :key"),
                            {"key": self.campaign_key},
                        )
                    ).first()
                    if already:
                        await session.commit()
                        return "already_done"

                    if await self._redis_reports_done():
                        await session.execute(
                            text(
                                "INSERT INTO schema_migrations (key) VALUES (:key) "
                                "ON CONFLICT (key) DO NOTHING"
                            ),
                            {"key": self.campaign_key},
                        )
                        await session.commit()
                        return "already_done"

                    now_ts = int(self._now_fn())
                    expires_at = now_ts + int(self.lock_ttl_seconds)

                    await session.execute(
                        text(
                            "DELETE FROM tg_announce_locks "
                            "WHERE campaign = :key AND expires_at <= :now_ts"
                        ),
                        {"key": self.campaign_key, "now_ts": now_ts},
                    )
                    await session.execute(
                        text(
                            "INSERT INTO tg_announce_locks (campaign, owner, expires_at) "
                            "VALUES (:key, :owner, :expires_at) "
                            "ON CONFLICT (campaign) DO NOTHING"
                        ),
                        {
                            "key": self.campaign_key,
                            "owner": self.owner,
                            "expires_at": expires_at,
                        },
                    )
                    row = (
                        await session.execute(
                            text("SELECT owner FROM tg_announce_locks WHERE campaign = :key"),
                            {"key": self.campaign_key},
                        )
                    ).first()

                    if row and row[0] == self.owner:
                        # Re-check permanent guard after acquiring lock to close the completion race window.
                        already_after = (
                            await session.execute(
                                text("SELECT 1 FROM schema_migrations WHERE key = :key"),
                                {"key": self.campaign_key},
                            )
                        ).first()
                        if already_after:
                            await session.execute(
                                text(
                                    "DELETE FROM tg_announce_locks "
                                    "WHERE campaign = :key AND owner = :owner"
                                ),
                                {"key": self.campaign_key, "owner": self.owner},
                            )
                            await session.commit()
                            return "already_done"
                        await session.commit()
                        return "claimed"

                    await session.commit()
                    return "in_progress"
                except IntegrityError:
                    await session.rollback()
                    if attempt == 0:
                        continue
                    raise
                except Exception:
                    await session.rollback()
                    raise
        return "in_progress"

    async def load_sent_ids(self) -> set[int]:
        sent_ids: set[int] = set()
        async with db_session.AsyncSessionLocal() as session:
            res = await session.execute(
                text("SELECT tg_id FROM tg_announce_sent WHERE campaign = :key"),
                {"key": self.campaign_key},
            )
            for row in res.all():
                try:
                    sent_ids.add(int(row[0]))
                except (TypeError, ValueError):
                    continue

        client = redis_db.get_redis_client()
        if client is not None:
            try:
                raw_redis_ids = await client.smembers(self._redis_sent_key)
                for raw in raw_redis_ids or ():
                    try:
                        sent_ids.add(int(_decode_str(raw)))
                    except (TypeError, ValueError):
                        continue
            except Exception as exc:
                log.debug("tg_announce: failed to read Redis sent set mirror: %s", exc)

        return sent_ids

    async def mark_sent(self, tg_id: int) -> None:
        uid = int(tg_id)
        async with db_session.AsyncSessionLocal() as session:
            try:
                await session.execute(
                    text(
                        "INSERT INTO tg_announce_sent (campaign, tg_id) "
                        "VALUES (:key, :tg_id) ON CONFLICT (campaign, tg_id) DO NOTHING"
                    ),
                    {"key": self.campaign_key, "tg_id": uid},
                )
                await session.commit()
            except Exception:
                await session.rollback()
                raise

        client = redis_db.get_redis_client()
        if client is not None:
            try:
                await client.sadd(self._redis_sent_key, str(uid))
            except Exception as exc:
                log.debug("tg_announce: failed to mirror sent tg_id to Redis: %s", exc)

    async def refresh_lock(self) -> None:
        expires_at = int(self._now_fn()) + int(self.lock_ttl_seconds)
        async with db_session.AsyncSessionLocal() as session:
            try:
                await session.execute(
                    text(
                        "UPDATE tg_announce_locks SET expires_at = :expires_at "
                        "WHERE campaign = :key AND owner = :owner"
                    ),
                    {
                        "key": self.campaign_key,
                        "owner": self.owner,
                        "expires_at": expires_at,
                    },
                )
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def mark_done(self) -> None:
        async with db_session.AsyncSessionLocal() as session:
            try:
                await session.execute(
                    text(
                        "INSERT INTO schema_migrations (key) VALUES (:key) "
                        "ON CONFLICT (key) DO NOTHING"
                    ),
                    {"key": self.campaign_key},
                )
                await session.execute(
                    text(
                        "DELETE FROM tg_announce_locks "
                        "WHERE campaign = :key AND owner = :owner"
                    ),
                    {"key": self.campaign_key, "owner": self.owner},
                )
                await session.commit()
            except Exception:
                await session.rollback()
                raise

        client = redis_db.get_redis_client()
        if client is not None:
            try:
                await client.set(self._redis_guard_key, "done")
            except Exception as exc:
                log.debug("tg_announce: failed to mirror done key to Redis: %s", exc)

    async def release_lock(self) -> None:
        async with db_session.AsyncSessionLocal() as session:
            try:
                await session.execute(
                    text(
                        "DELETE FROM tg_announce_locks "
                        "WHERE campaign = :key AND owner = :owner"
                    ),
                    {"key": self.campaign_key, "owner": self.owner},
                )
                await session.commit()
            except Exception:
                await session.rollback()
                raise


class _RedisAnnounceStore:
    """
    Redis-backed persistent guard & progress store used when DB is disabled.

    - Permanent completion key: `tg_announce:<campaign_key>`
    - Atomic in-progress lease: `tg_announce:lock:<campaign_key>` via `SET NX EX`
    - Per-recipient progress set: `tg_announce:sent:<campaign_key>`
    """

    name = "redis"

    def __init__(
        self,
        client,
        campaign_key: str,
        owner: str,
        lock_ttl_seconds: int = LOCK_TTL_SECONDS,
    ) -> None:
        self.client = client
        self.campaign_key = campaign_key
        self.owner = owner
        self.lock_ttl_seconds = lock_ttl_seconds
        self.guard_key = f"tg_announce:{campaign_key}"
        self.lock_key = f"tg_announce:lock:{campaign_key}"
        self.sent_key = f"tg_announce:sent:{campaign_key}"

    async def try_claim(self) -> str:
        if await self.client.get(self.guard_key):
            return "already_done"

        acquired = await self.client.set(
            self.lock_key,
            self.owner,
            nx=True,
            ex=int(self.lock_ttl_seconds),
        )
        if not acquired:
            return "in_progress"

        # Re-check permanent guard after acquiring lock to close the completion race window.
        if await self.client.get(self.guard_key):
            await self.release_lock()
            return "already_done"

        return "claimed"

    async def load_sent_ids(self) -> set[int]:
        raw_ids = await self.client.smembers(self.sent_key)
        sent_ids: set[int] = set()
        for raw in raw_ids or ():
            try:
                sent_ids.add(int(_decode_str(raw)))
            except (TypeError, ValueError):
                continue
        return sent_ids

    async def mark_sent(self, tg_id: int) -> None:
        await self.client.sadd(self.sent_key, str(int(tg_id)))

    async def refresh_lock(self) -> None:
        current = await self.client.get(self.lock_key)
        if current is not None and _decode_str(current) == self.owner:
            if hasattr(self.client, "expire"):
                await self.client.expire(self.lock_key, int(self.lock_ttl_seconds))

    async def mark_done(self) -> None:
        await self.client.set(self.guard_key, "done")
        await self.release_lock()

    async def release_lock(self) -> None:
        current = await self.client.get(self.lock_key)
        if current is not None and _decode_str(current) == self.owner:
            await self.client.delete(self.lock_key)


def _build_store(
    campaign_key: str,
    owner: str,
    lock_ttl_seconds: int = LOCK_TTL_SECONDS,
    now_fn: Callable[[], float] = time.time,
) -> _DbAnnounceStore | _RedisAnnounceStore | None:
    if db_session.db_available() and db_session.AsyncSessionLocal is not None:
        return _DbAnnounceStore(
            campaign_key=campaign_key,
            owner=owner,
            lock_ttl_seconds=lock_ttl_seconds,
            now_fn=now_fn,
        )
    client = redis_db.get_redis_client()
    if client is not None:
        return _RedisAnnounceStore(
            client=client,
            campaign_key=campaign_key,
            owner=owner,
            lock_ttl_seconds=lock_ttl_seconds,
        )
    return None


async def run_announcement_once(
    *,
    campaign_key: str = ANNOUNCE_KEY,
    startup_delay_seconds: float = DEFAULT_STARTUP_DELAY_SECONDS,
    rate_limit_per_sec: float = MAX_MESSAGES_PER_SECOND,
    lock_ttl_seconds: int = LOCK_TTL_SECONDS,
    send_fn: SendFn | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """
    Send the one-time Telegram update announcement to every distinct subscriber
    who currently has notification rules.

    Safety guarantees:
    - Respects TG_ANNOUNCE_ENABLED kill-switch (default true).
    - Refuses to send if neither DB nor Redis is available (no persistent guard).
    - Atomically claims an exclusive lease before sending so concurrent workers
      cannot double-send.
    - Persists sent tg_ids incrementally so an interrupted broadcast resumes
      without re-sending to already-notified subscribers.
    - Permanently records `campaign_key` (`tg_announce_v1`) once the pass completes.
    - Throttles delivery to <= 20 msg/s, handles RetryAfter, and cleans up dead chats.
    """
    result: dict[str, Any] = {
        "sent": 0,
        "deleted": 0,
        "skipped_already_sent": 0,
        "errors": [],
        "skipped": False,
        "reason": None,
        "storage": None,
    }

    if not is_announce_enabled():
        log.info("tg_announce: disabled via TG_ANNOUNCE_ENABLED; skipping.")
        result["skipped"] = True
        result["reason"] = "disabled"
        return result

    if send_fn is None and not _is_notify_bot_online_env():
        log.info("tg_announce: NOTIFY_BOT_ONLINE is false; skipping.")
        result["skipped"] = True
        result["reason"] = "bot_offline"
        return result

    if startup_delay_seconds > 0:
        if states.closing:
            result["skipped"] = True
            result["reason"] = "closing"
            return result
        await sleep_fn(startup_delay_seconds)
        if states.closing:
            result["skipped"] = True
            result["reason"] = "closing"
            return result

    if send_fn is None and not _is_bot_initialized():
        log.warning("tg_announce: notifier bot is not initialized; skipping.")
        result["skipped"] = True
        result["reason"] = "bot_unavailable"
        return result

    owner = f"{os.getpid()}-{uuid.uuid4().hex}"
    store = _build_store(
        campaign_key=campaign_key,
        owner=owner,
        lock_ttl_seconds=lock_ttl_seconds,
        now_fn=now_fn,
    )
    if store is None:
        log.warning(
            "tg_announce: neither DB nor Redis is available; skipping announcement "
            "to avoid duplicate sends on restart."
        )
        result["skipped"] = True
        result["reason"] = "no_storage"
        return result

    result["storage"] = store.name

    try:
        claim_status = await store.try_claim()
    except Exception as exc:
        log.error(
            "tg_announce: failed to claim persistent guard in %s; aborting to stay safe: %s",
            store.name,
            exc,
        )
        result["skipped"] = True
        result["reason"] = "storage_error"
        result["errors"].append(str(exc))
        return result

    if claim_status != "claimed":
        log.info("tg_announce: skipping (%s) via %s.", claim_status, store.name)
        result["skipped"] = True
        result["reason"] = claim_status
        return result

    completed_pass = False
    done_persisted = False
    try:
        already_sent = await store.load_sent_ids()
        recipients = sorted(tg_rules.all_tg_ids())
        reply_markup = webapp_settings_kb()

        min_interval = (1.0 / rate_limit_per_sec) if rate_limit_per_sec and rate_limit_per_sec > 0 else 0.0
        last_send_ts: float | None = None
        last_refresh_ts = clock_fn()

        log.info(
            "tg_announce: starting campaign %s via %s (recipients=%d, already_sent=%d).",
            campaign_key,
            store.name,
            len(recipients),
            len(already_sent),
        )

        for tg_id in recipients:
            if states.closing:
                log.info("tg_announce: app closing mid-broadcast; pausing for resume on next start.")
                break

            if tg_id in already_sent:
                result["skipped_already_sent"] += 1
                continue

            rules = await tg_rules.list_rules(tg_id)
            if not rules:
                continue

            now_mono = clock_fn()
            if now_mono - last_refresh_ts >= LOCK_REFRESH_INTERVAL:
                try:
                    await store.refresh_lock()
                except Exception as exc:
                    log.warning("tg_announce: failed to refresh lock lease: %s", exc)
                last_refresh_ts = now_mono

            if min_interval > 0 and last_send_ts is not None:
                elapsed = now_mono - last_send_ts
                if elapsed < min_interval:
                    await sleep_fn(min_interval - elapsed)

            last_send_ts = clock_fn()
            message_text = format_announcement_text(rules)
            status, err = await deliver_announcement_message(
                tg_id,
                message_text,
                reply_markup=reply_markup,
                send_fn=send_fn,
                delete_user_cb=tg_rules.delete_all_for_user,
                sleep_fn=sleep_fn,
            )

            if status == "sent":
                result["sent"] += 1
                already_sent.add(tg_id)
                try:
                    await store.mark_sent(tg_id)
                except Exception as exc:
                    log.warning("tg_announce: failed to persist sent state for %s: %s", tg_id, exc)
            elif status == "deleted":
                result["deleted"] += 1
                already_sent.add(tg_id)
                try:
                    await store.mark_sent(tg_id)
                except Exception as exc:
                    log.warning("tg_announce: failed to persist deleted state for %s: %s", tg_id, exc)
            elif err:
                result["errors"].append(err)
        else:
            completed_pass = True

        if completed_pass:
            await store.mark_done()
            done_persisted = True
            log.info(
                "tg_announce: finished campaign %s (sent=%d, deleted=%d, skipped_already_sent=%d, errors=%d).",
                campaign_key,
                result["sent"],
                result["deleted"],
                result["skipped_already_sent"],
                len(result["errors"]),
            )
    finally:
        if not done_persisted:
            try:
                await store.release_lock()
            except Exception as exc:
                log.warning("tg_announce: failed to release lock on early exit: %s", exc)

    return result
