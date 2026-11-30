import asyncio
import json
import os

os.environ["DB_ONLINE"] = "false"
os.environ["REDIS_ONLINE"] = "false"
os.environ["ONLINE"] = "false"

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from db.orm import session as db_session
from db.orm import utils as db_utils
from db.orm.base import Base
from db.orm.models import TgNotificationRule, TgSub
from untils import redis_db, tg_rules


class AsyncConnAdapter:
    def __init__(self, sync_conn):
        self._conn = sync_conn

    async def run_sync(self, fn, *args, **kwargs):
        return fn(self._conn, *args, **kwargs)


class AsyncBeginCtx:
    def __init__(self, sync_engine):
        self._engine = sync_engine
        self._ctx = None

    async def __aenter__(self):
        self._ctx = self._engine.begin()
        sync_conn = self._ctx.__enter__()
        return AsyncConnAdapter(sync_conn)

    async def __aexit__(self, exc_type, exc, tb):
        return self._ctx.__exit__(exc_type, exc, tb)


class AsyncEngineAdapter:
    def __init__(self, sync_engine):
        self._engine = sync_engine

    def begin(self):
        return AsyncBeginCtx(self._engine)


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
        self.hashes: dict[str, dict[str, str]] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(self, key: str, value):
        self.kv[key] = str(value)
        return True

    async def incr(self, key: str):
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def delete(self, key: str):
        self.kv.pop(key, None)
        self.hashes.pop(key, None)
        return 1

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


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.setattr(db_session, "engine", None)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", None)
    monkeypatch.setattr(redis_db, "_redis_client", None)
    tg_rules.clear_cache()
    yield
    tg_rules.clear_cache()


def test_db_migration_is_idempotent_and_respects_deletes(monkeypatch):
    sync_engine = create_engine("sqlite:///:memory:")
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)

    # Simulate legacy DB state: tables exist with tg_sub populated, no schema_migrations yet
    Base.metadata.create_all(sync_engine)
    with SyncSession() as s:
        s.add_all(
            [
                TgSub(tg_id=1001, queue_id=31),
                TgSub(tg_id=1002, queue_id=62),
                TgSub(tg_id=1003, queue_id=1),  # legacy default invalid queue -> normalized to 11
            ]
        )
        s.commit()

    async_engine = AsyncEngineAdapter(sync_engine)
    monkeypatch.setattr(db_utils, "engine", async_engine)
    monkeypatch.setattr(db_utils, "db_available", lambda: True)
    monkeypatch.setattr(db_session, "engine", async_engine)
    monkeypatch.setattr(
        db_session, "AsyncSessionLocal", lambda: AsyncSessionAdapter(SyncSession())
    )

    async def run():
        # First init_db runs tg_rules_v1 migration
        await db_utils.init_db()

        with SyncSession() as s:
            mig = s.execute(
                text("SELECT key FROM schema_migrations WHERE key = :k"),
                {"k": db_utils.TG_RULES_MIGRATION_KEY},
            ).fetchall()
            assert len(mig) == 1

            # tg_sub preserved
            subs = s.execute(select(TgSub)).scalars().all()
            assert len(subs) == 3

            rules = s.execute(
                select(TgNotificationRule).order_by(TgNotificationRule.tg_id, TgNotificationRule.event)
            ).scalars().all()
            assert len(rules) == 6
            by_user = {}
            for r in rules:
                by_user.setdefault(r.tg_id, []).append((r.queue_id, r.event, r.lead_minutes, r.enabled))

            assert set(by_user[1001]) == {(31, "off", 60, True), (31, "on", 30, True)}
            assert set(by_user[1002]) == {(62, "off", 60, True), (62, "on", 30, True)}
            assert set(by_user[1003]) == {(11, "off", 60, True), (11, "on", 30, True)}

        # Second init_db is a no-op (no duplicate rules)
        await db_utils.init_db()
        with SyncSession() as s:
            assert len(s.execute(select(TgNotificationRule)).scalars().all()) == 6

        # User 1001 deletes ALL of their rules
        await tg_rules.load_rules(force_db=True)
        u101_rules = await tg_rules.list_rules(1001)
        assert len(u101_rules) == 2
        for rule in u101_rules:
            assert await tg_rules.delete_rule(1001, rule["id"]) is True
        assert await tg_rules.list_rules(1001) == []

        # Restart: init_db + load_rules must NOT recreate user 1001's deleted rules!
        await db_utils.init_db()
        tg_rules.clear_cache()
        await tg_rules.load_rules(force_db=True)

        assert await tg_rules.list_rules(1001) == []
        assert len(await tg_rules.list_rules(1002)) == 2
        assert len(await tg_rules.list_rules(1003)) == 2

    asyncio.run(run())


def test_db_migration_rolls_back_atomically_on_error(monkeypatch):
    sync_engine = create_engine("sqlite:///:memory:")
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)
    Base.metadata.create_all(sync_engine)
    with SyncSession() as s:
        s.add(TgSub(tg_id=2001, queue_id=21))
        s.commit()

    # Force an error during migration insert to verify rollback leaves no partial state
    original_normalize = db_utils._normalize_migration_queue

    def boom(_):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(db_utils, "_normalize_migration_queue", boom)
    async_engine = AsyncEngineAdapter(sync_engine)
    monkeypatch.setattr(db_utils, "engine", async_engine)
    monkeypatch.setattr(db_utils, "db_available", lambda: True)

    with pytest.raises(RuntimeError, match="simulated failure"):
        asyncio.run(db_utils.init_db())

    # Neither rules nor migration key should exist
    with SyncSession() as s:
        assert s.execute(select(TgNotificationRule)).scalars().all() == []
        tables = s.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
        ).fetchall()
        if tables:
            assert s.execute(text("SELECT key FROM schema_migrations")).fetchall() == []

    # Restore and re-run -> succeeds cleanly
    monkeypatch.setattr(db_utils, "_normalize_migration_queue", original_normalize)
    asyncio.run(db_utils.init_db())
    with SyncSession() as s:
        assert len(s.execute(select(TgNotificationRule)).scalars().all()) == 2
        assert len(s.execute(text("SELECT key FROM schema_migrations")).fetchall()) == 1


def test_redis_legacy_migration_when_db_disabled_and_deleted_rules_stay_deleted(monkeypatch):
    fake_redis = FakeAsyncRedis()
    # Legacy Redis hash written by old redis_db.save_tg_subscription
    fake_redis.hashes["tg_subscriptions"] = {
        "3001": json.dumps({"id": 3001, "queue": 31}),
        "3002": json.dumps({"id": 3002, "queue": 1}),  # invalid -> 11
    }
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)

    async def run():
        # First startup with DB disabled: migrates legacy Redis subs once
        await tg_rules.load_rules()

        assert fake_redis.kv.get(redis_db.TG_RULES_MIGRATION_KEY) == "1"
        u3001 = await tg_rules.list_rules(3001)
        u3002 = await tg_rules.list_rules(3002)
        assert {(r["queue"], r["event"], r["lead_minutes"], r["enabled"]) for r in u3001} == {
            (31, "off", 60, True),
            (31, "on", 30, True),
        }
        assert {(r["queue"], r["event"], r["lead_minutes"], r["enabled"]) for r in u3002} == {
            (11, "off", 60, True),
            (11, "on", 30, True),
        }

        # Second startup without deletes -> no duplicates
        tg_rules.clear_cache()
        await tg_rules.load_rules()
        assert len(await tg_rules.list_rules(3001)) == 2
        assert len(await tg_rules.list_rules(3002)) == 2

        # User 3001 deletes all their rules
        for r in await tg_rules.list_rules(3001):
            assert await tg_rules.delete_rule(3001, r["id"]) is True
        assert await tg_rules.list_rules(3001) == []

        # Restart again -> legacy tg_subscriptions is still in Redis,
        # but migration marker prevents user 3001's deleted rules from returning!
        tg_rules.clear_cache()
        await tg_rules.load_rules()
        assert await tg_rules.list_rules(3001) == []
        assert len(await tg_rules.list_rules(3002)) == 2

        # Creating a new rule gets a fresh non-colliding ID
        new_rule = await tg_rules.create_rule(3001, 52, "off", 15)
        existing_ids = {r["id"] for r in await tg_rules.list_rules(3002)}
        assert new_rule["id"] not in existing_ids

    asyncio.run(run())
