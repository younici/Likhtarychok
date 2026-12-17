from apscheduler.schedulers.asyncio import AsyncIOScheduler

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
import os

from contextlib import asynccontextmanager

from typing import Any, Literal

from fastapi.responses import Response
from dotenv import load_dotenv

load_dotenv()
_backend_env = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_backend_env):
    load_dotenv(_backend_env)

import bots.notifier_bot.bot as notify_bot
import bots.help_bot.bot as help_bot

import untils.states as states

import untils.redis_db as redis_un
from untils import notifier
from untils import subcription
from untils import cache
from untils import parser
from untils import addresses
from untils import tg_announce
from untils import tg_auth
from untils import tg_rules
from untils import tg_scheduler
from untils.variebles import QUEUE_LABELS
import db.orm.utils as db

import asyncio
import json
import secrets
import time

import logging as log

from proto import status_pb2
from untils import stats_tracker

log.basicConfig(
    level=log.INFO,
    format="! [%(levelname)s] %(message)s"
)

BASE_PATH = "/api"
ISDB = True

DB_ONLINE = os.getenv("DB_ONLINE") == "true"
NOTIFY_PASS = (os.getenv("NOTIFY_PASS") or "").strip() or None
ADMIN_STATS_PASSWORD = (os.getenv("ADMIN_STATS_PASSWORD") or "").strip() or NOTIFY_PASS
ONLINE = os.getenv("ONLINE", "false").lower() == "true"
REDIS_ONLINE = os.getenv("REDIS_ONLINE", "true").lower() == "true"
CAN_CACHE = os.getenv("CAN_CACHE", "true").lower() == "true"

VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY")

@asynccontextmanager
async def lifespan(app: FastAPI):
    global DB_ONLINE

    if DB_ONLINE:
        try:
            await db.init_db()
        except Exception as exc:
            log.warning(f"init_db() failed: {exc}")
            db.disable_db()
            global ISDB
            ISDB = False
            DB_ONLINE = False
    else:
        log.info("db disabled, offline mode")

    if REDIS_ONLINE:
        redis_client = await redis_un.init_redis()
        subcription.set_redis_client(redis_client)
        await subcription.load_subscriptions_from_storage()
        try:
            await stats_tracker.sync_stats_from_redis()
        except Exception as exc:
            log.warning(f"sync_stats_from_redis() failed: {exc}")

    try:
        await tg_rules.load_rules()
    except Exception as exc:
        log.warning(f"tg_rules.load_rules() failed: {exc}")

    scheduler = AsyncIOScheduler()
    if ONLINE:
        scheduler.add_job(notifier.check_and_notify, "cron", minute="*/30")
        scheduler.add_job(tg_scheduler.check_and_notify_tg, "cron", minute="*")
    else:
        log.info("app started in offline mode")

    if CAN_CACHE:
        scheduler.add_job(cache.cache_loop, "cron", minute="*/5")
        scheduler.add_job(addresses.sync_addresses_from_ztoe, "interval", hours=12)
    scheduler.start()

    tasks = [
        notify_bot.start_bot,
        help_bot.start_bot
    ]

    app.state.bg_tasks = [asyncio.create_task(task()) for task in tasks]
    if notify_bot.BOT_ONLINE and tg_announce.is_announce_enabled():
        app.state.bg_tasks.append(asyncio.create_task(tg_announce.run_announcement_once()))
    if CAN_CACHE:
        app.state.bg_tasks.append(asyncio.create_task(cache.warmup()))
    app.state.bg_tasks.append(asyncio.create_task(addresses.ensure_addresses_loaded()))

    yield

    states.closing = True

    for task in app.state.bg_tasks:
        task.cancel()
    scheduler.shutdown()

app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan
)

_DEFAULT_CORS_ORIGINS = [
    "https://likhtarychok.org",
    "https://www.likhtarychok.org",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]
_raw_cors_origins = os.getenv("CORS_ORIGINS", "")
CORS_ORIGINS = [
    origin.strip() for origin in _raw_cors_origins.split(",") if origin.strip()
] or _DEFAULT_CORS_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data", "X-Admin-Password", "X-Grpc-Web"],
)

_RATE_LIMIT_BUCKETS: dict[tuple[str, str], list[float]] = {}
_RATE_LIMIT_MAX_KEYS = 4096


def _check_rate_limit(bucket: str, ip: str, limit: int = 10, window_seconds: int = 60) -> bool:
    """Enforce a sliding-window per-IP rate limit in memory."""
    now = time.monotonic()
    cutoff = now - window_seconds
    key = (bucket, ip)

    timestamps = [ts for ts in _RATE_LIMIT_BUCKETS.get(key, ()) if ts > cutoff]
    if not timestamps and key in _RATE_LIMIT_BUCKETS:
        del _RATE_LIMIT_BUCKETS[key]

    if len(timestamps) >= limit:
        _RATE_LIMIT_BUCKETS[key] = timestamps
        return False

    if key not in _RATE_LIMIT_BUCKETS and len(_RATE_LIMIT_BUCKETS) >= _RATE_LIMIT_MAX_KEYS:
        stale_keys = [
            k for k, vals in _RATE_LIMIT_BUCKETS.items()
            if not any(ts > cutoff for ts in vals)
        ]
        for k in stale_keys:
            del _RATE_LIMIT_BUCKETS[k]
        if len(_RATE_LIMIT_BUCKETS) >= _RATE_LIMIT_MAX_KEYS:
            del _RATE_LIMIT_BUCKETS[next(iter(_RATE_LIMIT_BUCKETS))]

    timestamps.append(now)
    _RATE_LIMIT_BUCKETS[key] = timestamps
    return True


_TG_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
    "CDN-Cache-Control": "no-store",
    "Cloudflare-CDN-Cache-Control": "no-store",
    "Surrogate-Control": "no-store",
}


@app.middleware("http")
async def prevent_tg_api_caching(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    path = request.url.path
    is_tg_path = path == f"{BASE_PATH}/tg" or path.startswith(f"{BASE_PATH}/tg/")
    is_no_cache_path = (
        path.startswith(f"{BASE_PATH}/admin/")
        or path.startswith(f"{BASE_PATH}{BASE_PATH}/admin/")
        or path.startswith("/admin/")
        or path == f"{BASE_PATH}/stats"
        or path.startswith(f"{BASE_PATH}/stats/")
        or path == "/stats"
        or path.startswith("/stats/")
        or path == f"{BASE_PATH}/notify"
        or path.startswith(f"{BASE_PATH}/notify/")
    )

    if is_tg_path or is_no_cache_path:
        for header, value in _TG_NO_CACHE_HEADERS.items():
            response.headers[header] = value

    if is_tg_path:
        existing_vary = response.headers.get("Vary", "")
        vary_parts = [part.strip() for part in existing_vary.split(",") if part.strip()]
        if not any(part.lower() == "x-telegram-init-data" for part in vary_parts):
            vary_parts.append("X-Telegram-Init-Data")
        response.headers["Vary"] = ", ".join(vary_parts)
    return response

@app.get(f"{BASE_PATH}/vapid_public_key")
def vapid_key():
    return {"key": VAPID_PUBLIC_KEY}

@app.post(f"{BASE_PATH}/subscribe")
async def subscribe(req: Request):
    data = await req.json()

    sub = data.get("subscription") if isinstance(data, dict) else None
    if not isinstance(sub, dict):
        return {"ok": False, "msg": "Invalid subscription data"}

    queue = subcription.queue_code_from_input(data.get("queue"))

    endpoint = sub.get("endpoint")
    keys = sub.get("keys")
    if not isinstance(keys, dict):
        return Response(
            content=json.dumps({"ok": False, "msg": "Invalid subscription data"}),
            status_code=400,
            media_type="application/json",
        )
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if (
        not subcription.is_valid_push_endpoint(endpoint)
        or not subcription.is_valid_push_key(p256dh)
        or not subcription.is_valid_push_key(auth)
    ):
        return Response(
            content=json.dumps({"ok": False, "msg": "Invalid subscription data"}),
            status_code=400,
            media_type="application/json",
        )

    sub_push = {
        "endpoint": endpoint,
        "keys": {"p256dh": p256dh, "auth": auth},
        "queue": queue,
    }

    existing_queue, existing_idx = subcription.find_push_subscription(endpoint)

    if existing_idx is None:
        subcription.remember_push_subscription(sub_push)
        created = True
    else:
        subcription.forget_push_subscription(endpoint)
        subcription.remember_push_subscription(sub_push)
        created = False

    await subcription.save_subscription_db(queue, sub_push)

    await subcription.save_all_to_redis()

    return {"ok": True, "msg": "Ви пiдписались на сповiщення" if created else "Данi пiдписки оновлено"}

@app.post(f"{BASE_PATH}/unsubscribe")
async def unsubscribe(req: Request):
    data = await req.json()
    sub = data.get("subscription")

    normalized = subcription.normalize_subscription(sub)
    if not normalized:
        return {"ok": False, "msg": "Invalid subscription data"}

    endpoint = normalized.get("endpoint")
    removed = subcription.forget_push_subscription(endpoint)

    if ISDB:
        try:
            await db.delete_sub(endpoint)
        except Exception as ex:
            log.warning(f"delete_sub failed: {ex}")

    await subcription.save_all_to_redis()
    return {"ok": True, "msg": "Підписку скасовано" if removed else "Підписка не знайдена"}


@app.post(f"{BASE_PATH}/notify")
async def notify(req: Request):
    client_ip = req.client.host if req.client else "unknown"
    if not _check_rate_limit("notify", client_ip, limit=10, window_seconds=60):
        return Response(
            content=json.dumps({"ok": False, "msg": "Too many requests"}),
            status_code=429,
            media_type="application/json",
        )

    if not NOTIFY_PASS:
        return Response(
            content=json.dumps({"ok": False, "msg": "Notify service is not configured"}),
            status_code=503,
            media_type="application/json",
        )

    try:
        body: dict[str, Any] = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    message = body.get("message")
    title = body.get("title")

    if not secrets.compare_digest(
        str(body.get("pass") or "").encode("utf-8"),
        NOTIFY_PASS.encode("utf-8"),
    ):
        return Response(
            content=json.dumps({"ok": False, "msg": "incorrect password"}),
            status_code=401,
            media_type="application/json",
        )

    return await notifier.notify_all(title=title, message=message)


@app.post(f"{BASE_PATH}/admin/stats")
@app.post(f"{BASE_PATH}{BASE_PATH}/admin/stats")
@app.post("/admin/stats")
@app.post(f"{BASE_PATH}/stats")
@app.post("/stats")
async def get_admin_stats(req: Request):
    client_ip = req.client.host if req.client else "unknown"
    if not _check_rate_limit("admin_stats", client_ip, limit=10, window_seconds=60):
        return Response(
            content=json.dumps({"ok": False, "error": "Too many requests"}),
            status_code=429,
            media_type="application/json",
        )

    if not NOTIFY_PASS and not ADMIN_STATS_PASSWORD:
        return Response(
            content=json.dumps({"ok": False, "error": "Admin stats password is not configured"}),
            status_code=503,
            media_type="application/json",
        )

    password = None
    try:
        body = await req.json()
        if isinstance(body, dict):
            password = body.get("password")
    except Exception:
        pass

    if not password:
        password = req.headers.get("x-admin-password")

    given_pass = str(password or "").encode("utf-8")
    is_valid = False
    if NOTIFY_PASS and secrets.compare_digest(given_pass, str(NOTIFY_PASS).encode("utf-8")):
        is_valid = True
    elif ADMIN_STATS_PASSWORD and secrets.compare_digest(
        given_pass, str(ADMIN_STATS_PASSWORD).encode("utf-8")
    ):
        is_valid = True

    if not password or not is_valid:
        return Response(
            content=json.dumps({"ok": False, "error": "Невірний пароль"}),
            status_code=401,
            media_type="application/json",
        )

    data = await stats_tracker.get_full_stats()
    return {"ok": True, "stats": data}


@app.get(f"{BASE_PATH}/status")
async def get_status(queue: str | None = None):
    queue_code = subcription.queue_code_from_input(queue)
    stats_tracker.record_graph_request(queue_code)
    return {"Status": await notifier.parse_status_for_queue(queue_code)}


@app.get(f"{BASE_PATH}/schedule")
@app.post(f"{BASE_PATH}/schedule")
async def get_schedule(req: Request, queue: str | None = None):
    raw_queue: Any = queue
    if raw_queue is None and req.method == "POST":
        try:
            body = await req.json()
            if isinstance(body, dict) and body.get("queue") is not None:
                raw_queue = body.get("queue")
        except Exception:
            pass
    queue_code = subcription.queue_code_from_input(raw_queue)
    stats_tracker.record_graph_request(queue_code)
    try:
        days = await parser.parse_days(queue_code)
    except Exception as exc:
        log.error("parse_days failed for queue %s: %s", queue_code, exc)
        days = []
    return {"queue": queue_code, "days": days}


def _extract_grpc_web_message(raw: bytes) -> bytes:
    """Return the protobuf payload from a gRPC-web frame or raw body."""
    if len(raw) >= 5 and raw[0] in (0x00, 0x01, 0x80):
        try:
            msg_len = int.from_bytes(raw[1:5], "big")
            return raw[5 : 5 + msg_len]
        except Exception:
            return raw
    return raw


def _grpc_status_payload(statuses: list[int]) -> bytes:
    response_msg = status_pb2.StatusResponse(status=statuses)
    message_bytes = response_msg.SerializeToString()
    data_frame = b"\x00" + len(message_bytes).to_bytes(4, "big") + message_bytes

    trailers = b"grpc-status:0\r\ngrpc-message:\r\n"
    trailer_frame = b"\x80" + len(trailers).to_bytes(4, "big") + trailers

    return data_frame + trailer_frame


@app.post(f"{BASE_PATH}/grpc/StatusService/GetStatus")
async def grpc_get_status(req: Request):
    """gRPC-web endpoint for status polling."""
    body = await req.body()
    message = _extract_grpc_web_message(body)

    queue = None
    try:
        parsed = status_pb2.StatusRequest()
        parsed.ParseFromString(message)
        queue = parsed.queue
    except Exception:
        queue = req.query_params.get("queue")

    queue_code = subcription.queue_code_from_input(queue)
    stats_tracker.record_graph_request(queue_code)
    statuses = await notifier.parse_status_for_queue(queue_code) or []
    payload = _grpc_status_payload(statuses)

    return Response(
        content=payload,
        media_type="application/grpc-web+proto",
        headers={
            "grpc-status": "0",
            "grpc-message": "",
            "Access-Control-Expose-Headers": "grpc-status, grpc-message",
        },
    )


@app.get(f"{BASE_PATH}/addresses/search")
@app.get("/addresses/search")
async def search_addresses(
    q: str = "", limit: int = 16, rem: str = "", city: str = ""
):
    limit = max(1, min(40, limit))
    meta = addresses.get_meta()
    if meta["total_indexed"] == 0 and ONLINE:
        addresses.trigger_background_load()
    results = await addresses.search_addresses_async(q, limit=limit, rem=rem, city=city)
    return {
        "ok": True,
        "query": q,
        "rem": rem,
        "city": city,
        "results": results,
        "total_indexed": meta["total_indexed"],
        "updated_at": meta["updated_at"],
        "source": meta["source"],
    }


@app.get(f"{BASE_PATH}/addresses/locations")
@app.get("/addresses/locations")
async def get_addresses_locations():
    if addresses.get_meta()["total_indexed"] == 0 and ONLINE:
        addresses.trigger_background_load()
    return {"ok": True, **addresses.get_locations()}


@app.get(f"{BASE_PATH}/addresses/meta")
@app.get("/addresses/meta")
async def get_addresses_meta():
    return {"ok": True, **addresses.get_meta()}


class TgRuleCreate(BaseModel):
    queue: int
    event: Literal["off", "on"]
    lead_minutes: int = Field(ge=0, le=1440)
    enabled: bool = True

    @field_validator("queue", "lead_minutes", mode="before")
    @classmethod
    def _reject_bool_for_int(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("must be an integer, not boolean")
        return v


class TgRuleUpdate(BaseModel):
    queue: int | None = None
    event: Literal["off", "on"] | None = None
    lead_minutes: int | None = Field(default=None, ge=0, le=1440)
    enabled: bool | None = None

    @field_validator("queue", "lead_minutes", mode="before")
    @classmethod
    def _reject_bool_for_int(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("must be an integer, not boolean")
        return v


@app.get(f"{BASE_PATH}/tg/rules")
@app.post(f"{BASE_PATH}/tg/rules/list")
async def get_tg_rules(
    tg_user: dict[str, Any] = Depends(tg_auth.get_current_tg_user),
):
    rules = await tg_rules.list_rules(int(tg_user["id"]))
    return {
        "rules": rules,
        "max": tg_rules.MAX_RULES,
        "queues": {str(code): label for code, label in QUEUE_LABELS.items()},
    }


@app.post(f"{BASE_PATH}/tg/rules")
async def create_tg_rule(
    payload: TgRuleCreate,
    tg_user: dict[str, Any] = Depends(tg_auth.get_current_tg_user),
):
    try:
        return await tg_rules.create_rule(
            tg_id=int(tg_user["id"]),
            queue_id=payload.queue,
            event=payload.event,
            lead_minutes=payload.lead_minutes,
            enabled=payload.enabled,
        )
    except tg_rules.RuleLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.put(f"{BASE_PATH}/tg/rules/{{rule_id}}")
@app.post(f"{BASE_PATH}/tg/rules/{{rule_id}}/update")
async def update_tg_rule(
    rule_id: int,
    payload: TgRuleUpdate,
    tg_user: dict[str, Any] = Depends(tg_auth.get_current_tg_user),
):
    updates = payload.model_dump(exclude_unset=True)
    if any(value is None for value in updates.values()):
        raise HTTPException(status_code=422, detail="Rule fields cannot be null")
    try:
        updated = await tg_rules.update_rule(int(tg_user["id"]), rule_id, **updates)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    return updated


@app.delete(f"{BASE_PATH}/tg/rules/{{rule_id}}")
@app.post(f"{BASE_PATH}/tg/rules/{{rule_id}}/delete")
async def delete_tg_rule(
    rule_id: int,
    tg_user: dict[str, Any] = Depends(tg_auth.get_current_tg_user),
):
    deleted = await tg_rules.delete_rule(int(tg_user["id"]), rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"ok": True}
