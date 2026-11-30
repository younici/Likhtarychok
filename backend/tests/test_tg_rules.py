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
