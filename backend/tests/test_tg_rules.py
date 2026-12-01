import asyncio
import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode

os.environ["DB_ONLINE"] = "false"
os.environ["REDIS_ONLINE"] = "false"
os.environ["ONLINE"] = "false"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import main
from db.orm.base import Base
from db.orm import session as db_session
from db.orm.models import TgNotificationRule, TgSub
from untils import redis_db, tg_rules
from untils.variebles import QUEUE_LABELS

TEST_BOT_TOKEN = "999888:TEST_TOKEN_FOR_RULES_SUITE"


def make_auth_header(tg_id: int, bot_token: str = TEST_BOT_TOKEN) -> dict[str, str]:
    params = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": tg_id, "first_name": f"User{tg_id}"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {"X-Telegram-Init-Data": urlencode(params)}


class AsyncSessionAdapter:
    """Minimal async wrapper over a sync SQLAlchemy Session backed by SQLite."""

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


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.setenv("NOTIFY_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setattr(db_session, "engine", None)
    monkeypatch.setattr(db_session, "AsyncSessionLocal", None)
    monkeypatch.setattr(redis_db, "_redis_client", None)
    tg_rules.clear_cache()
    yield
    tg_rules.clear_cache()


def test_crud_in_memory_mode():
    async def run():
        r1 = await tg_rules.create_rule(101, 31, "off", 60, enabled=True)
        r2 = await tg_rules.create_rule(101, 31, "on", 30, enabled=False)
        r3 = await tg_rules.create_rule(202, 11, "off", 0, enabled=True)

        assert r1 == {
            "id": r1["id"],
            "tg_id": 101,
            "queue": 31,
            "event": "off",
            "lead_minutes": 60,
            "enabled": True,
        }

        # list_rules returns both enabled and disabled for the user
        u101 = await tg_rules.list_rules(101)
        assert [r["id"] for r in u101] == [r1["id"], r2["id"]]

        # get_rules_by_queue returns ONLY enabled rules
        by_q = tg_rules.get_rules_by_queue()
        assert set(by_q.keys()) == {11, 31}
        assert len(by_q[31]) == 1
        assert by_q[31][0]["id"] == r1["id"]

        # all_tg_ids returns all distinct users with rules
        assert tg_rules.all_tg_ids() == {101, 202}

        # Update rule: enable r2 and move it to queue 62
        updated = await tg_rules.update_rule(101, r2["id"], enabled=True, queue=62, lead_minutes=1440)
        assert updated is not None
        assert updated["enabled"] is True
        assert updated["queue"] == 62
        assert updated["lead_minutes"] == 1440
        assert set(tg_rules.get_rules_by_queue().keys()) == {11, 31, 62}

        # Foreign update/delete returns None / False
        assert await tg_rules.update_rule(202, r1["id"], lead_minutes=10) is None
        assert await tg_rules.delete_rule(202, r1["id"]) is False

        # Delete single rule
        assert await tg_rules.delete_rule(101, r1["id"]) is True
        assert await tg_rules.delete_rule(101, r1["id"]) is False
        assert [r["id"] for r in await tg_rules.list_rules(101)] == [r2["id"]]
        assert 31 not in tg_rules.get_rules_by_queue()

        # delete_all_for_user
        await tg_rules.create_rule(101, 21, "off", 15)
        deleted_count = await tg_rules.delete_all_for_user(101)
        assert deleted_count == 2
        assert await tg_rules.list_rules(101) == []
        assert tg_rules.all_tg_ids() == {202}
        assert len(await tg_rules.list_rules(202)) == 1

    asyncio.run(run())


def test_validation_and_max_rules_limit():
    async def run():
        # Invalid queue
        for bad_q in (0, 1, 99, "31", True):
            with pytest.raises(ValueError, match="queue"):
                await tg_rules.create_rule(101, bad_q, "off", 30)

        # Invalid event
        for bad_ev in ("maybe", "OFF", "", None):
            with pytest.raises(ValueError, match="event"):
                await tg_rules.create_rule(101, 11, bad_ev, 30)

        # Invalid lead_minutes
        for bad_lead in (-1, 1441, True, 12.5, "15"):
            with pytest.raises(ValueError, match="lead_minutes"):
                await tg_rules.create_rule(101, 11, "off", bad_lead)

        # Invalid enabled
        with pytest.raises(ValueError, match="enabled"):
            await tg_rules.create_rule(101, 11, "off", 30, enabled="yes")  # type: ignore[arg-type]

        # Fill up to MAX_RULES (10)
        created = []
        for idx in range(tg_rules.MAX_RULES):
            created.append(await tg_rules.create_rule(101, 11, "off", idx * 10))

        # 11th rule fails with RuleLimitError (subclass of ValueError)
        with pytest.raises(tg_rules.RuleLimitError):
            await tg_rules.create_rule(101, 11, "on", 30)

        # Another user can still create rules
        other = await tg_rules.create_rule(202, 11, "off", 30)
        assert other["tg_id"] == 202

        # Deleting one rule frees a slot
        assert await tg_rules.delete_rule(101, created[0]["id"]) is True
        replacement = await tg_rules.create_rule(101, 12, "on", 15)
        assert replacement["queue"] == 12

    asyncio.run(run())


def test_db_backed_crud_and_tg_sub_upsert(monkeypatch):
    sync_engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(sync_engine)
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)

    monkeypatch.setattr(db_session, "engine", sync_engine)
    monkeypatch.setattr(
        db_session, "AsyncSessionLocal", lambda: AsyncSessionAdapter(SyncSession())
    )

    async def run():
        r1 = await tg_rules.create_rule(5001, 32, "off", 45, enabled=True)
        r2 = await tg_rules.create_rule(5001, 41, "on", 15, enabled=False)

        # Verify tg_sub user registry was upserted
        with SyncSession() as s:
            sub = s.execute(select(TgSub).where(TgSub.tg_id == 5001)).scalar_one_or_none()
            assert sub is not None
            assert sub.tg_id == 5001
            assert sub.queue_id == 41

        # Simulate restart: wipe cache and reload from DB
        tg_rules.clear_cache()
        assert tg_rules.get_rules_by_queue() == {}
        await tg_rules.load_rules(force_db=True)

        assert tg_rules.all_tg_ids() == {5001}
        by_q = tg_rules.get_rules_by_queue()
        assert list(by_q.keys()) == [32]
        assert by_q[32][0]["id"] == r1["id"]

        # Update via DB
        updated = await tg_rules.update_rule(5001, r2["id"], enabled=True, lead_minutes=20)
        assert updated is not None and updated["enabled"] is True and updated["lead_minutes"] == 20
        assert set(tg_rules.get_rules_by_queue().keys()) == {32, 41}

        # Delete one and then delete_all_for_user
        assert await tg_rules.delete_rule(5001, r1["id"]) is True
        assert await tg_rules.delete_all_for_user(5001) == 1
        assert await tg_rules.list_rules(5001) == []

        with SyncSession() as s:
            remaining = s.execute(select(TgNotificationRule)).scalars().all()
            assert remaining == []
            # tg_sub stays as user registry
            sub = s.execute(select(TgSub).where(TgSub.tg_id == 5001)).scalar_one_or_none()
            assert sub is not None

    asyncio.run(run())


def test_http_api_crud_errors_isolation_and_cors():
    client = TestClient(main.app)
    user_a = make_auth_header(7001)
    user_b = make_auth_header(7002)

    # GET empty rules + metadata
    resp = client.get("/api/tg/rules", headers=user_a)
    assert resp.status_code == 200
    body = resp.json()
    assert body["rules"] == []
    assert body["max"] == 10
    assert body["queues"] == {str(k): v for k, v in QUEUE_LABELS.items()}

    # POST valid rule
    resp = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 31, "event": "off", "lead_minutes": 45},
    )
    assert resp.status_code == 200
    rule = resp.json()
    assert rule["tg_id"] == 7001
    assert rule["queue"] == 31
    assert rule["event"] == "off"
    assert rule["lead_minutes"] == 45
    assert rule["enabled"] is True
    rule_id = rule["id"]

    # POST invalid payloads -> 422
    assert (
        client.post(
            "/api/tg/rules",
            headers=user_a,
            json={"queue": 99, "event": "off", "lead_minutes": 30},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/tg/rules",
            headers=user_a,
            json={"queue": 31, "event": "invalid", "lead_minutes": 30},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/tg/rules",
            headers=user_a,
            json={"queue": 31, "event": "off", "lead_minutes": 1441},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/tg/rules",
            headers=user_a,
            json={"queue": 31, "event": "off", "lead_minutes": -5},
        ).status_code
        == 422
    )

    # PUT partial update by owner -> 200
    resp = client.put(
        f"/api/tg/rules/{rule_id}",
        headers=user_a,
        json={"enabled": False, "lead_minutes": 0},
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["enabled"] is False
    assert updated["lead_minutes"] == 0
    assert updated["queue"] == 31

    # PUT null field -> 422
    assert (
        client.put(f"/api/tg/rules/{rule_id}", headers=user_a, json={"queue": None}).status_code
        == 422
    )

    # PUT / DELETE by another user -> 404
    assert (
        client.put(f"/api/tg/rules/{rule_id}", headers=user_b, json={"enabled": True}).status_code
        == 404
    )
    assert client.delete(f"/api/tg/rules/{rule_id}", headers=user_b).status_code == 404

    # Fill to limit (10) -> 11th returns 409
    for i in range(9):
        r = client.post(
            "/api/tg/rules",
            headers=user_a,
            json={"queue": 11, "event": "on", "lead_minutes": i * 5},
        )
        assert r.status_code == 200

    overflow = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 11, "event": "off", "lead_minutes": 60},
    )
    assert overflow.status_code == 409

    # DELETE own rule -> 200 {"ok": True}, second delete -> 404
    del_resp = client.delete(f"/api/tg/rules/{rule_id}", headers=user_a)
    assert del_resp.status_code == 200
    assert del_resp.json() == {"ok": True}
    assert client.delete(f"/api/tg/rules/{rule_id}", headers=user_a).status_code == 404

    # CORS preflight allows X-Telegram-Init-Data, PUT, and DELETE
    for method in ("PUT", "DELETE"):
        pre = client.options(
            f"/api/tg/rules/{rule_id}",
            headers={
                "Origin": "https://likhtarychok.org",
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "X-Telegram-Init-Data, Content-Type",
            },
        )
        assert pre.status_code == 200
        assert method in pre.headers.get("access-control-allow-methods", "")
        assert "X-Telegram-Init-Data" in pre.headers.get("access-control-allow-headers", "")


def _assert_no_cache_tg_headers(resp):
    cc = resp.headers.get("cache-control", "").lower()
    for directive in ("no-store", "no-cache", "must-revalidate", "private"):
        assert directive in cc, f"Expected {directive!r} in Cache-Control={cc!r}"
    assert resp.headers.get("pragma", "").lower() == "no-cache"
    assert resp.headers.get("expires") == "0"
    assert resp.headers.get("cdn-cache-control", "").lower() == "no-store"
    assert resp.headers.get("cloudflare-cdn-cache-control", "").lower() == "no-store"
    assert resp.headers.get("surrogate-control", "").lower() == "no-store"
    vary_tokens = [t.strip().lower() for t in resp.headers.get("vary", "").split(",") if t.strip()]
    assert "x-telegram-init-data" in vary_tokens, f"Missing X-Telegram-Init-Data in Vary={resp.headers.get('vary')!r}"


def test_tg_api_responses_disable_caching_and_vary_on_init_data():
    client = TestClient(main.app)
    user_a = make_auth_header(8101)

    # 401 unauthenticated GET must also carry no-store + Vary
    unauth = client.get("/api/tg/rules")
    assert unauth.status_code == 401
    _assert_no_cache_tg_headers(unauth)

    # GET with cache-busting query param
    get_resp = client.get("/api/tg/rules?_=1700000000000", headers=user_a)
    assert get_resp.status_code == 200
    _assert_no_cache_tg_headers(get_resp)

    # POST create
    post_resp = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 52, "event": "off", "lead_minutes": 15},
    )
    assert post_resp.status_code == 200
    _assert_no_cache_tg_headers(post_resp)
    rule_id = post_resp.json()["id"]

    # PUT update
    put_resp = client.put(
        f"/api/tg/rules/{rule_id}",
        headers=user_a,
        json={"enabled": False},
    )
    assert put_resp.status_code == 200
    _assert_no_cache_tg_headers(put_resp)

    # 404 error response
    not_found = client.delete("/api/tg/rules/999999", headers=user_a)
    assert not_found.status_code == 404
    _assert_no_cache_tg_headers(not_found)

    # DELETE rule
    del_resp = client.delete(f"/api/tg/rules/{rule_id}", headers=user_a)
    assert del_resp.status_code == 200
    _assert_no_cache_tg_headers(del_resp)

    # Non-/api/tg endpoints are not forced to vary on X-Telegram-Init-Data
    other = client.get("/api/vapid_public_key")
    assert other.status_code == 200
    assert "x-telegram-init-data" not in other.headers.get("vary", "").lower()


def test_migrated_user_different_queue_create_toggle_delete_and_reload(monkeypatch):
    from sqlalchemy.pool import StaticPool

    from db.orm import utils as db_utils
    from tests.test_tg_migration import AsyncEngineAdapter

    sync_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)
    Base.metadata.create_all(sync_engine)
    with SyncSession() as s:
        s.add(TgSub(tg_id=8201, queue_id=31))
        s.commit()

    async_engine = AsyncEngineAdapter(sync_engine)
    monkeypatch.setattr(db_utils, "engine", async_engine)
    monkeypatch.setattr(db_utils, "db_available", lambda: True)
    monkeypatch.setattr(db_session, "engine", async_engine)
    monkeypatch.setattr(
        db_session, "AsyncSessionLocal", lambda: AsyncSessionAdapter(SyncSession())
    )

    asyncio.run(db_utils.init_db())
    asyncio.run(tg_rules.load_rules(force_db=True))

    client = TestClient(main.app)
    headers = make_auth_header(8201)

    # Initial GET shows the 2 migrated rules on queue 31
    initial = client.get("/api/tg/rules?_=1", headers=headers)
    assert initial.status_code == 200
    _assert_no_cache_tg_headers(initial)
    migrated = initial.json()["rules"]
    assert len(migrated) == 2
    assert {(r["queue"], r["event"], r["lead_minutes"]) for r in migrated} == {
        (31, "off", 60),
        (31, "on", 30),
    }

    # Create a new rule on a DIFFERENT queue (52)
    created_resp = client.post(
        "/api/tg/rules",
        headers=headers,
        json={"queue": 52, "event": "off", "lead_minutes": 20},
    )
    assert created_resp.status_code == 200
    created = created_resp.json()
    assert created["queue"] == 52

    # GET returns all 3 rules
    after_create = client.get("/api/tg/rules?_=2", headers=headers).json()["rules"]
    assert len(after_create) == 3

    # Disable one migrated rule and delete the other
    mig_off = next(r for r in migrated if r["event"] == "off")
    mig_on = next(r for r in migrated if r["event"] == "on")

    put_resp = client.put(
        f"/api/tg/rules/{mig_off['id']}",
        headers=headers,
        json={"enabled": False},
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["enabled"] is False

    del_resp = client.delete(f"/api/tg/rules/{mig_on['id']}", headers=headers)
    assert del_resp.status_code == 200

    # Simulate backend restart (init_db + clear_cache + load_rules)
    asyncio.run(db_utils.init_db())
    tg_rules.clear_cache()
    asyncio.run(tg_rules.load_rules(force_db=True))

    after_restart = client.get("/api/tg/rules?_=3", headers=headers).json()["rules"]
    assert len(after_restart) == 2
    by_id = {r["id"]: r for r in after_restart}
    assert mig_on["id"] not in by_id
    assert by_id[mig_off["id"]]["enabled"] is False
    assert by_id[created["id"]]["queue"] == 52
    assert by_id[created["id"]]["enabled"] is True


def test_post_update_and_delete_routes_work_for_proxies_blocking_put_delete():
    client = TestClient(main.app)
    user_a = make_auth_header(8301)
    user_b = make_auth_header(8302)

    created = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 31, "event": "off", "lead_minutes": 60},
    )
    assert created.status_code == 200
    rule_id = created.json()["id"]

    # POST /api/tg/rules/{id}/update updates fields and returns anti-cache headers
    upd = client.post(
        f"/api/tg/rules/{rule_id}/update",
        headers=user_a,
        json={"queue": 52, "enabled": False, "lead_minutes": 15},
    )
    assert upd.status_code == 200
    _assert_no_cache_tg_headers(upd)
    assert upd.json()["queue"] == 52
    assert upd.json()["enabled"] is False
    assert upd.json()["lead_minutes"] == 15

    # Foreign user gets 404 on POST update & delete
    assert (
        client.post(
            f"/api/tg/rules/{rule_id}/update",
            headers=user_b,
            json={"enabled": True},
        ).status_code
        == 404
    )
    assert client.post(f"/api/tg/rules/{rule_id}/delete", headers=user_b).status_code == 404

    # POST /api/tg/rules/{id}/delete removes rule
    deleted = client.post(f"/api/tg/rules/{rule_id}/delete", headers=user_a)
    assert deleted.status_code == 200
    _assert_no_cache_tg_headers(deleted)
    assert deleted.json() == {"ok": True}
    assert client.post(f"/api/tg/rules/{rule_id}/delete", headers=user_a).status_code == 404
    assert client.get("/api/tg/rules?_=1", headers=user_a).json()["rules"] == []


def test_redis_multi_worker_read_through_and_tg_sub_failure_isolation(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.pool import StaticPool
    from tests.test_tg_migration import FakeAsyncRedis

    fake_redis = FakeAsyncRedis()
    fake_redis.hashes["tg_subscriptions"] = {
        "8401": json.dumps({"id": 8401, "queue": 31}),
    }
    monkeypatch.setattr(redis_db, "_redis_client", fake_redis)

    async def run_redis_multi_worker():
        # Worker A boots and migrates legacy Redis sub -> 2 rules
        await tg_rules.load_rules()
        migrated = await tg_rules.list_rules(8401)
        assert len(migrated) == 2

        # Worker A creates a rule on queue 52
        created = await tg_rules.create_rule(8401, 52, "off", 25)

        # Simulate Worker B (stale/empty in-memory cache, same Redis):
        tg_rules.clear_cache()
        worker_b_list = await tg_rules.list_rules(8401)
        assert len(worker_b_list) == 3

        # Worker B disables one migrated rule and deletes the other
        mig_off = next(r for r in migrated if r["event"] == "off")
        mig_on = next(r for r in migrated if r["event"] == "on")

        tg_rules.clear_cache()
        updated = await tg_rules.update_rule(8401, mig_off["id"], enabled=False)
        assert updated is not None and updated["enabled"] is False

        tg_rules.clear_cache()
        assert await tg_rules.delete_rule(8401, mig_on["id"]) is True

        # Worker A (simulated by clearing local cache) sees exact updated state
        tg_rules.clear_cache()
        final_rules = await tg_rules.list_rules(8401)
        assert {r["id"]: (r["queue"], r["enabled"]) for r in final_rules} == {
            mig_off["id"]: (31, False),
            created["id"]: (52, True),
        }

    asyncio.run(run_redis_multi_worker())

    # Verify isolated TgSub upsert failure does NOT roll back TgNotificationRule creation
    monkeypatch.setattr(redis_db, "_redis_client", None)
    tg_rules.clear_cache()
    sync_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TgNotificationRule.__table__.create(sync_engine)
    # Intentionally omit creating `tg_sub` table so TgSub SELECT/INSERT fails!
    SyncSession = sessionmaker(bind=sync_engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", sync_engine)
    monkeypatch.setattr(
        db_session, "AsyncSessionLocal", lambda: AsyncSessionAdapter(SyncSession())
    )

    async def run_broken_tg_sub():
        rule = await tg_rules.create_rule(8501, 42, "on", 10)
        assert rule["queue"] == 42
        listed = await tg_rules.list_rules(8501)
        assert len(listed) == 1 and listed[0]["id"] == rule["id"]
        with SyncSession() as s:
            count = s.execute(text("SELECT COUNT(*) FROM tg_notification_rules")).scalar()
            assert count == 1

    asyncio.run(run_broken_tg_sub())


def test_post_list_rules_and_versioned_webapp_url(monkeypatch):
    from bots.notifier_bot.keyboards import webapp as webapp_kb

    client = TestClient(main.app)
    user_a = make_auth_header(8601)
    user_b = make_auth_header(8602)

    # Unauthenticated POST /api/tg/rules/list -> 401 with anti-cache headers
    unauth = client.post("/api/tg/rules/list", json={})
    assert unauth.status_code == 401
    _assert_no_cache_tg_headers(unauth)

    # User A creates 2 rules, User B creates 1 rule
    r1 = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 31, "event": "off", "lead_minutes": 60},
    ).json()
    r2 = client.post(
        "/api/tg/rules",
        headers=user_a,
        json={"queue": 52, "event": "on", "lead_minutes": 15, "enabled": False},
    ).json()
    client.post(
        "/api/tg/rules",
        headers=user_b,
        json={"queue": 11, "event": "off", "lead_minutes": 30},
    )

    # POST /api/tg/rules/list returns only User A's rules + metadata + anti-cache headers
    listed_a = client.post("/api/tg/rules/list", headers=user_a, json={})
    assert listed_a.status_code == 200
    _assert_no_cache_tg_headers(listed_a)
    body_a = listed_a.json()
    assert [r["id"] for r in body_a["rules"]] == [r1["id"], r2["id"]]
    assert body_a["max"] == 10
    assert body_a["queues"] == {str(k): v for k, v in QUEUE_LABELS.items()}

    # Versioned WebApp URL cache-buster tests
    monkeypatch.delenv("TG_WEBAPP_URL", raising=False)
    monkeypatch.delenv("TG_WEBAPP_VERSION", raising=False)
    assert webapp_kb.get_webapp_url() == f"https://likhtarychok.org/tg?v={webapp_kb.DEFAULT_WEBAPP_VERSION}"
    assert webapp_kb.DEFAULT_WEBAPP_VERSION == "3"

    # Explicit TG_WEBAPP_URL without query still gets ?v=3
    monkeypatch.setenv("TG_WEBAPP_URL", "https://likhtarychok.org/tg")
    assert webapp_kb.get_webapp_url() == "https://likhtarychok.org/tg?v=3"

    # Existing query string gets &v=<ver>
    monkeypatch.setenv("TG_WEBAPP_URL", "https://likhtarychok.org/tg?src=bot")
    monkeypatch.setenv("TG_WEBAPP_VERSION", "7")
    assert webapp_kb.get_webapp_url() == "https://likhtarychok.org/tg?src=bot&v=7"

    # Already-versioned URL does not duplicate v=
    monkeypatch.setenv("TG_WEBAPP_URL", "https://likhtarychok.org/tg?v=99")
    assert webapp_kb.get_webapp_url() == "https://likhtarychok.org/tg?v=99"

    # Empty TG_WEBAPP_VERSION disables appending
    monkeypatch.setenv("TG_WEBAPP_URL", "https://likhtarychok.org/tg")
    monkeypatch.setenv("TG_WEBAPP_VERSION", "")
    assert webapp_kb.get_webapp_url() == "https://likhtarychok.org/tg"
