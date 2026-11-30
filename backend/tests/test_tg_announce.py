import asyncio
import os

os.environ["DB_ONLINE"] = "false"
os.environ["REDIS_ONLINE"] = "false"
os.environ["ONLINE"] = "false"

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from db.orm import session as db_session
from db.orm.base import Base
from untils import redis_db, states, tg_announce, tg_rules


class AsyncSessionAdapter:
    def __init__(self, sync_session):
        self._s = sync_session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._s.close()

    def add(self, obj):
        self._s.add(obj)

    async def execute(self, stmt, *args, **kwargs):
        return self._s.execute(stmt, *args, **kwargs)

    async def delete(self, obj):
        self._s.delete(obj)

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)


class FakeAsyncRedis:
    def __init__(self):
        self.kv: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(self, key: str, value, nx: bool = False, ex: int | None = None):
        if nx and key in self.kv:
            return False
        self.kv[key] = str(value)
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def expire(self, key: str, seconds: int):
        if key in self.kv:
            self.ttls[key] = seconds
            return True
        return False

    async def delete(self, key: str):
        removed = 1 if (key in self.kv or key in self.sets or key in self.hashes) else 0
        self.kv.pop(key, None)
        self.sets.pop(key, None)
        self.hashes.pop(key, None)
        self.ttls.pop(key, None)
        return removed

    async def sadd(self, key: str, *values):
        bucket = self.sets.setdefault(key, set())
        added = 0
        for v in values:
            s = str(v)
            if s not in bucket:
                bucket.add(s)
                added += 1
        return added

    async def smembers(self, key: str):
        return set(self.sets.get(key, set()))

    async def hset(self, key: str, field: str | None = None, value: str | None = None, mapping: dict | None = None):
        bucket = self.hashes.setdefault(key, {})
        if mapping:
            for k, v in mapping.items():
                bucket[str(k)] = str(v)
        elif field is not None:
            bucket[str(field)] = str(value)
        return 1

    async def hdel(self, key: str, *fields):
        bucket = self.hashes.get(key, {})
        removed = 0
        for f in fields:
            if str(f) in bucket:
                del bucket[str(f)]
                removed += 1
        return removed

    async def hvals(self, key: str):
        return list(self.hashes.get(key, {}).values())

    async def incr(self, key: str):
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val


def _setup_sqlite_db(monkeypatch):
    sync_engine = create_engine("sqlite:///:memory:")
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)
    Base.metadata.create_all(sync_engine)
    monkeypatch.setattr(db_session, "engine", sync_engine)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", lambda: AsyncSessionAdapter(SyncSession()))
    return sync_engine, SyncSession


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.setattr(db_session, "engine", None)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", None)
    monkeypatch.setattr(redis_db, "_redis_client", None)
    monkeypatch.setattr(states, "closing", False)
    monkeypatch.delenv("TG_ANNOUNCE_ENABLED", raising=False)
    monkeypatch.setenv("NOTIFY_BOT_ONLINE", "true")
    tg_rules.clear_cache()
    yield
    tg_rules.clear_cache()
    states.closing = False


async def _noop_sleep(_seconds: float) -> None:
    return None


# ---------------------------------------------------------------------------
# Message text formatting tests
# ---------------------------------------------------------------------------


def test_format_announcement_text_migrated_user():
    rules = [
        {"id": 2, "tg_id": 100, "queue": 31, "event": "on", "lead_minutes": 30, "enabled": True},
        {"id": 1, "tg_id": 100, "queue": 31, "event": "off", "lead_minutes": 60, "enabled": True},
    ]

    msg = tg_announce.format_announcement_text(rules)

    assert "до 10 власних сповіщень" in msg
    assert "кілька черг" in msg
    assert "«за скільки»" in msg
    assert "вимкнення та увімкнення" in msg
    assert "перенесено" in msg
    assert "• 🔌 Вимкнення · черга 3.1 · за 1 год" in msg
    assert "• 💡 Увімкнення · черга 3.1 · за 30 хв" in msg
    # "off" is sorted before "on" for the same queue
    assert msg.index("🔌 Вимкнення") < msg.index("💡 Увімкнення")
    assert "кнопку нижче" in msg
    assert "«Сповіщення»" in msg
    assert "/settings" in msg
    assert "фінансування" not in msg


def test_format_announcement_text_edge_leads_and_disabled():
    rules = [
        {"id": 1, "tg_id": 100, "queue": 12, "event": "off", "lead_minutes": 90, "enabled": True},
        {"id": 2, "tg_id": 100, "queue": 41, "event": "on", "lead_minutes": 0, "enabled": True},
        {"id": 3, "tg_id": 100, "queue": 21, "event": "off", "lead_minutes": 15, "enabled": False},
    ]

    msg = tg_announce.format_announcement_text(rules)

    assert "• 🔌 Вимкнення · черга 1.2 · за 1 год 30 хв" in msg
    assert "• 🔌 Вимкнення · черга 2.1 · за 15 хв (вимкнено)" in msg
    assert "• 💡 Увімкнення · черга 4.1 · у момент події" in msg

    empty_msg = tg_announce.format_announcement_text([])
    assert "перенесено" not in empty_msg
    assert "/settings" in empty_msg


# ---------------------------------------------------------------------------
# Guard & persistence tests (DB, Redis, no-storage, kill-switch, concurrency)
# ---------------------------------------------------------------------------


def test_db_guard_prevents_second_send(monkeypatch):
    _, SyncSession = _setup_sqlite_db(monkeypatch)
    sent: list[tuple[int, str, object]] = []

    async def fake_send(tg_id: int, text_msg: str, reply_markup):
        sent.append((tg_id, text_msg, reply_markup))

    async def run():
        await tg_rules.create_rule(1001, 31, "off", 60)
        await tg_rules.create_rule(1001, 31, "on", 30)
        await tg_rules.create_rule(1002, 52, "off", 60)
        await tg_rules.create_rule(1002, 52, "on", 30)

        first = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert first["skipped"] is False
        assert first["storage"] == "db"
        assert first["sent"] == 2
        assert first["errors"] == []
        assert [uid for uid, _, _ in sent] == [1001, 1002]
        assert "черга 3.1" in sent[0][1]
        assert "черга 5.2" in sent[1][1]
        assert isinstance(sent[0][2], InlineKeyboardMarkup)
        assert sent[0][2].inline_keyboard[0][0].web_app is not None

        # Verify persistent guard row exists in schema_migrations and lock is cleaned up
        with SyncSession() as s:
            rows = s.execute(
                text("SELECT key FROM schema_migrations WHERE key = :k"),
                {"k": tg_announce.ANNOUNCE_KEY},
            ).fetchall()
            assert len(rows) == 1
            locks = s.execute(text("SELECT campaign FROM tg_announce_locks")).fetchall()
            assert locks == []

        # Second run must NOT send again
        second = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert second["skipped"] is True
        assert second["reason"] == "already_done"
        assert second["sent"] == 0
        assert len(sent) == 2

    asyncio.run(run())


def test_redis_guard_prevents_second_send_when_db_off(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(2001, 11, "off", 60)
        await tg_rules.create_rule(2002, 22, "on", 30)

        first = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert first["skipped"] is False
        assert first["storage"] == "redis"
        assert first["sent"] == 2
        assert fake_redis.kv.get(tg_announce.REDIS_GUARD_KEY) == "done"
        assert tg_announce.REDIS_LOCK_KEY not in fake_redis.kv

        second = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert second["skipped"] is True
        assert second["reason"] == "already_done"
        assert sent == [2001, 2002]

    asyncio.run(run())


def test_no_storage_skips_and_logs(caplog):
    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(3001, 31, "off", 60)
        with caplog.at_level("WARNING"):
            res = await tg_announce.run_announcement_once(
                startup_delay_seconds=0,
                rate_limit_per_sec=0,
                send_fn=fake_send,
                sleep_fn=_noop_sleep,
            )
        assert res["skipped"] is True
        assert res["reason"] == "no_storage"
        assert res["sent"] == 0
        assert sent == []
        assert any("neither DB nor Redis" in rec.message for rec in caplog.records)

    asyncio.run(run())


def test_env_kill_switch_disables_announcement(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(4001, 31, "off", 60)

        for val in ("false", "0", "off", "no"):
            monkeypatch.setenv("TG_ANNOUNCE_ENABLED", val)
            assert tg_announce.is_announce_enabled() is False
            res = await tg_announce.run_announcement_once(
                startup_delay_seconds=0,
                rate_limit_per_sec=0,
                send_fn=fake_send,
                sleep_fn=_noop_sleep,
            )
            assert res["skipped"] is True
            assert res["reason"] == "disabled"
            assert sent == []
            # Must not burn the persistent guard key while disabled
            assert tg_announce.REDIS_GUARD_KEY not in fake_redis.kv

        monkeypatch.delenv("TG_ANNOUNCE_ENABLED", raising=False)
        assert tg_announce.is_announce_enabled() is True
        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert res["sent"] == 1
        assert sent == [4001]

    asyncio.run(run())


def test_bot_offline_does_not_burn_guard(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    monkeypatch.setenv("NOTIFY_BOT_ONLINE", "false")

    async def run():
        await tg_rules.create_rule(4501, 31, "off", 60)
        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            sleep_fn=_noop_sleep,
        )
        assert res["skipped"] is True
        assert res["reason"] == "bot_offline"
        assert tg_announce.REDIS_GUARD_KEY not in fake_redis.kv

    asyncio.run(run())


def test_atomic_claim_blocks_concurrent_worker(monkeypatch):
    _setup_sqlite_db(monkeypatch)
    sent: list[int] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)
        started.set()
        await release.wait()

    async def run():
        await tg_rules.create_rule(5001, 31, "off", 60)

        t1 = asyncio.create_task(
            tg_announce.run_announcement_once(
                startup_delay_seconds=0,
                rate_limit_per_sec=0,
                send_fn=slow_send,
                sleep_fn=_noop_sleep,
            )
        )
        await started.wait()

        # Second concurrent process tries to claim while first is mid-send
        r2 = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=slow_send,
            sleep_fn=_noop_sleep,
        )
        assert r2["skipped"] is True
        assert r2["reason"] == "in_progress"
        assert r2["sent"] == 0

        release.set()
        r1 = await t1
        assert r1["sent"] == 1
        assert sent == [5001]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Resume after crash / cancellation tests (DB and Redis)
# ---------------------------------------------------------------------------


def test_resume_after_cancellation_skips_already_sent_db(monkeypatch):
    _, SyncSession = _setup_sqlite_db(monkeypatch)
    sent: list[int] = []
    should_crash = True

    async def crashing_send(tg_id: int, _text: str, _markup):
        if should_crash and tg_id == 6003:
            raise asyncio.CancelledError("simulated shutdown")
        sent.append(tg_id)

    async def run():
        nonlocal should_crash
        for uid in (6001, 6002, 6003, 6004):
            await tg_rules.create_rule(uid, 31, "off", 60)

        with pytest.raises(asyncio.CancelledError):
            await tg_announce.run_announcement_once(
                startup_delay_seconds=0,
                rate_limit_per_sec=0,
                send_fn=crashing_send,
                sleep_fn=_noop_sleep,
            )

        assert sent == [6001, 6002]
        # Guard key must NOT be finalized yet, and lock must be released
        with SyncSession() as s:
            assert s.execute(text("SELECT key FROM schema_migrations")).fetchall() == []
            assert s.execute(text("SELECT campaign FROM tg_announce_locks")).fetchall() == []

        # Restart & resume: skips 6001 and 6002, sends only to 6003 and 6004
        should_crash = False
        resumed = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=crashing_send,
            sleep_fn=_noop_sleep,
        )
        assert resumed["skipped"] is False
        assert resumed["skipped_already_sent"] == 2
        assert resumed["sent"] == 2
        assert sent == [6001, 6002, 6003, 6004]

        # Next run sees finalized guard key
        again = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=crashing_send,
            sleep_fn=_noop_sleep,
        )
        assert again["skipped"] is True
        assert again["reason"] == "already_done"
        assert sent == [6001, 6002, 6003, 6004]

    asyncio.run(run())


def test_resume_after_expired_lock_hard_crash_db(monkeypatch):
    _, SyncSession = _setup_sqlite_db(monkeypatch)
    sent: list[int] = []
    fake_now = [1_000_000.0]

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        for uid in (7001, 7002, 7003):
            await tg_rules.create_rule(uid, 31, "off", 60)

        # Simulate a hard SIGKILL: stale lock left behind + 7001 already recorded as sent
        with SyncSession() as s:
            s.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS tg_announce_locks ("
                    "campaign TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at BIGINT NOT NULL)"
                )
            )
            s.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS tg_announce_sent ("
                    "campaign TEXT NOT NULL, tg_id BIGINT NOT NULL, "
                    "sent_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP, "
                    "PRIMARY KEY (campaign, tg_id))"
                )
            )
            s.execute(
                text(
                    "INSERT INTO tg_announce_locks (campaign, owner, expires_at) "
                    "VALUES (:k, 'dead-worker', :exp)"
                ),
                {"k": tg_announce.ANNOUNCE_KEY, "exp": int(fake_now[0] + 60)},
            )
            s.execute(
                text("INSERT INTO tg_announce_sent (campaign, tg_id) VALUES (:k, 7001)"),
                {"k": tg_announce.ANNOUNCE_KEY},
            )
            s.commit()

        # Before expiry -> blocked
        blocked = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
            now_fn=lambda: fake_now[0],
        )
        assert blocked["reason"] == "in_progress"
        assert sent == []

        # After lock expiry -> takes over, skips 7001, sends 7002 & 7003
        fake_now[0] += 120.0
        recovered = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
            now_fn=lambda: fake_now[0],
        )
        assert recovered["skipped"] is False
        assert recovered["skipped_already_sent"] == 1
        assert recovered["sent"] == 2
        assert sent == [7002, 7003]

    asyncio.run(run())


def test_resume_skips_already_sent_redis(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        for uid in (7501, 7502, 7503):
            await tg_rules.create_rule(uid, 21, "off", 60)

        await fake_redis.sadd(tg_announce.REDIS_SENT_KEY, "7501")

        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert res["skipped"] is False
        assert res["skipped_already_sent"] == 1
        assert res["sent"] == 2
        assert sent == [7502, 7503]
        assert fake_redis.kv.get(tg_announce.REDIS_GUARD_KEY) == "done"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Delivery resilience: Forbidden cleanup, chat-not-found, RetryAfter, throttle
# ---------------------------------------------------------------------------


def test_forbidden_and_chat_not_found_remove_user_rules(monkeypatch):
    _setup_sqlite_db(monkeypatch)
    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        method = SendMessage(chat_id=tg_id, text="test")
        if tg_id == 8001:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        if tg_id == 8002:
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(8001, 31, "off", 60)
        await tg_rules.create_rule(8001, 31, "on", 30)
        await tg_rules.create_rule(8002, 41, "off", 60)
        await tg_rules.create_rule(8003, 51, "off", 60)

        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert res["sent"] == 1
        assert res["deleted"] == 2
        assert res["errors"] == []
        assert sent == [8003]

        # Dead users' rules must be deleted from both DB and cache
        assert await tg_rules.list_rules(8001) == []
        assert await tg_rules.list_rules(8002) == []
        assert len(await tg_rules.list_rules(8003)) == 1
        assert tg_rules.all_tg_ids() == {8003}

    asyncio.run(run())


def test_retry_after_sleeps_and_succeeds(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    attempts = 0
    sleeps: list[float] = []
    sent: list[int] = []

    async def fake_sleep(sec: float):
        sleeps.append(sec)

    async def flaky_send(tg_id: int, _text: str, _markup):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=tg_id, text="test"),
                message="Too Many Requests: retry after 2",
                retry_after=2,
            )
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(9001, 31, "off", 60)
        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=flaky_send,
            sleep_fn=fake_sleep,
        )
        assert res["sent"] == 1
        assert attempts == 2
        assert sleeps == [3.0]
        assert sent == [9001]

    asyncio.run(run())


def test_throttling_enforces_max_20_msg_per_sec(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)

    now = [100.0]
    sleeps: list[float] = []
    send_times: list[float] = []

    async def fake_sleep(sec: float):
        sleeps.append(sec)
        now[0] += sec

    async def fast_send(_tg_id: int, _text: str, _markup):
        send_times.append(now[0])
        # Simulate a fast 10ms network call
        now[0] += 0.01

    async def run():
        for uid in (9501, 9502, 9503, 9504):
            await tg_rules.create_rule(uid, 31, "off", 60)

        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=20.0,
            send_fn=fast_send,
            sleep_fn=fake_sleep,
            clock_fn=lambda: now[0],
        )
        assert res["sent"] == 4
        assert len(sleeps) == 3
        for dt in (send_times[i + 1] - send_times[i] for i in range(len(send_times) - 1)):
            assert dt >= 0.05 - 1e-6

    asyncio.run(run())


def test_atomic_claim_blocks_concurrent_worker_redis(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    sent: list[int] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)
        started.set()
        await release.wait()

    async def run():
        await tg_rules.create_rule(9601, 31, "off", 60)

        t1 = asyncio.create_task(
            tg_announce.run_announcement_once(
                startup_delay_seconds=0,
                rate_limit_per_sec=0,
                send_fn=slow_send,
                sleep_fn=_noop_sleep,
            )
        )
        await started.wait()

        r2 = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=slow_send,
            sleep_fn=_noop_sleep,
        )
        assert r2["skipped"] is True
        assert r2["reason"] == "in_progress"
        assert r2["sent"] == 0

        release.set()
        r1 = await t1
        assert r1["sent"] == 1
        assert sent == [9601]

    asyncio.run(run())


def test_closing_mid_broadcast_pauses_and_resumes(monkeypatch):
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)
    sent: list[int] = []

    async def closing_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)
        if tg_id == 9701:
            states.closing = True

    async def run():
        await tg_rules.create_rule(9701, 31, "off", 60)
        await tg_rules.create_rule(9702, 31, "on", 30)

        first = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=closing_send,
            sleep_fn=_noop_sleep,
        )
        assert first["sent"] == 1
        assert sent == [9701]
        assert tg_announce.REDIS_GUARD_KEY not in fake_redis.kv
        assert tg_announce.REDIS_LOCK_KEY not in fake_redis.kv

        states.closing = False
        second = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=closing_send,
            sleep_fn=_noop_sleep,
        )
        assert second["skipped_already_sent"] == 1
        assert second["sent"] == 1
        assert sent == [9701, 9702]
        assert fake_redis.kv.get(tg_announce.REDIS_GUARD_KEY) == "done"

    asyncio.run(run())


def test_db_try_claim_rechecks_schema_migrations_after_lock_acquire(monkeypatch):
    """Simulate Worker A committing mark_done() between Worker B's initial SELECT and lock INSERT."""
    sync_engine = create_engine("sqlite:///:memory:")
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)
    Base.metadata.create_all(sync_engine)

    injected = False

    class RacingSessionAdapter(AsyncSessionAdapter):
        async def execute(self, stmt, *args, **kwargs):
            nonlocal injected
            sql = str(stmt)
            if not injected and "INSERT INTO tg_announce_locks" in sql:
                injected = True
                # Another worker commits schema_migrations right before our lock insert
                with SyncSession() as other:
                    other.execute(
                        text("INSERT INTO schema_migrations (key) VALUES (:k)"),
                        {"k": tg_announce.ANNOUNCE_KEY},
                    )
                    other.commit()
            return await super().execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "engine", sync_engine)
    monkeypatch.setattr(
        db_session, "AsyncSessionLocal", lambda: RacingSessionAdapter(SyncSession())
    )

    sent: list[int] = []

    async def fake_send(tg_id: int, _text: str, _markup):
        sent.append(tg_id)

    async def run():
        await tg_rules.create_rule(9801, 31, "off", 60)

        res = await tg_announce.run_announcement_once(
            startup_delay_seconds=0,
            rate_limit_per_sec=0,
            send_fn=fake_send,
            sleep_fn=_noop_sleep,
        )
        assert injected is True
        assert res["skipped"] is True
        assert res["reason"] == "already_done"
        assert res["sent"] == 0
        assert sent == []

        # Lock row must have been cleaned up
        with SyncSession() as s:
            assert s.execute(text("SELECT campaign FROM tg_announce_locks")).fetchall() == []

    asyncio.run(run())
