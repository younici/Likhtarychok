import ipaddress
import json
import re
import logging
from typing import Dict, List, Tuple, Optional, Any
from urllib.parse import urlparse

import untils.redis_db as redis_un
import db.orm.utils as db
from db.orm.session import AsyncSessionLocal
from db.orm.models import Subscription
from sqlalchemy import select

from untils.variebles import QUEUE_LABELS

log = logging.getLogger(__name__)

# In-memory storage for web-push subscriptions
push_subscriptions: Dict[int, List[dict]] = {}

_redis_client = None


def set_redis_client(client):
    global _redis_client
    _redis_client = client


def queue_code_from_input(value) -> int:
    default_queue = 11
    if value is None:
        return default_queue

    raw = value
    if isinstance(raw, str):
        raw = raw.strip()

        match = re.match(r"^([1-6])\.([12])$", raw)
        if match:
            code = int(match.group(1)) * 10 + int(match.group(2))
            return code if code in QUEUE_LABELS else default_queue

        try:
            if "." in raw:
                raw_numeric = float(raw)
            else:
                raw_numeric = int(raw)
        except (TypeError, ValueError):
            raw_numeric = None
    else:
        raw_numeric = raw

    if isinstance(raw_numeric, float):
        if raw_numeric.is_integer():
            raw_numeric = int(raw_numeric)
        else:
            major = int(raw_numeric)
            minor = int(round((raw_numeric - major) * 10))
            code = major * 10 + minor
            return code if code in QUEUE_LABELS else default_queue

    try:
        numeric = int(raw_numeric)
    except (TypeError, ValueError):
        return default_queue

    return numeric if numeric in QUEUE_LABELS else default_queue


def queue_label(queue_code: int) -> str:
    return QUEUE_LABELS.get(queue_code, str(queue_code))


def get_push_subs(queue: Optional[int] = None) -> List[dict]:
    if queue is None:
        combined = []
        for bucket in push_subscriptions.values():
            combined.extend(bucket)
        return combined

    queue_code = queue_code_from_input(queue)
    return push_subscriptions.get(queue_code, [])


def find_push_subscription(endpoint: str) -> Tuple[Optional[int], Optional[int]]:
    for queue_id, bucket in push_subscriptions.items():
        for idx, item in enumerate(bucket):
            if (item or {}).get("endpoint") == endpoint:
                return queue_id, idx
    return None, None


def remember_push_subscription(sub_data: dict):
    queue = queue_code_from_input(sub_data.get("queue"))
    sub_data["queue"] = queue
    push_subscriptions.setdefault(queue, []).append(sub_data)


def forget_push_subscription(endpoint: str):
    if not endpoint:
        return False
    for queue_id, bucket in list(push_subscriptions.items()):
        for idx, item in enumerate(bucket):
            if (item or {}).get("endpoint") == endpoint:
                try:
                    bucket.pop(idx)
                except Exception:
                    pass
                return True
    return False


_ALLOWED_PUSH_HOSTS = (
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
    "web.push.apple.com",
    "push.apple.com",
    "notify.windows.com",
    "webpush.services.mozilla.com",
    "push.samsungosp.com",
)


def is_valid_push_endpoint(endpoint: Any) -> bool:
    """Validate that a Web Push endpoint is an HTTPS URL for an allowlisted push service."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
        return False

    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except ValueError:
        return False

    if parsed.scheme != "https":
        return False
    if not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port not in (None, 443):
        return False

    host = parsed.hostname.lower()
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass

    return any(host == allowed or host.endswith("." + allowed) for allowed in _ALLOWED_PUSH_HOSTS)


def is_valid_push_key(value: Any) -> bool:
    """Validate a Web Push subscription key (p256dh or auth)."""
    if not isinstance(value, str):
        return False
    if not (8 <= len(value) <= 512):
        return False
    if any(ch.isspace() for ch in value):
        return False
    return True


def normalize_subscription(sub: Any):
    if not sub:
        return None

    if isinstance(sub, str):
        try:
            sub = json.loads(sub)
        except json.JSONDecodeError:
            return None

    endpoint = None
    p256dh = None
    auth = None
    queue_id = None

    if hasattr(sub, "endpoint"):
        endpoint = getattr(sub, "endpoint", None)
        p256dh = getattr(sub, "p256dh", None)
        auth = getattr(sub, "auth", None)

        queue_id = getattr(sub, "queue_id", None)
    elif isinstance(sub, dict):
        endpoint = sub.get("endpoint")
        queue_id = sub.get("queue")
        if queue_id is None:
            queue_id = sub.get("queue_id")
        keys = sub.get("keys") or {}
        p256dh = keys.get("p256dh") or sub.get("p256dh")
        auth = keys.get("auth") or sub.get("auth")

    if not endpoint or not p256dh or not auth:
        return None

    queue_id = queue_code_from_input(queue_id)

    normalized = {
        "endpoint": endpoint,
        "keys": {
            "p256dh": p256dh,
            "auth": auth
        },
        "queue": queue_id,
    }

    return normalized


def replace_push_subscriptions(raw_subscriptions: List[Any]):
    global push_subscriptions
    push_subscriptions = {}
    for item in raw_subscriptions:
        normalized = normalize_subscription(item)
        if normalized:
            remember_push_subscription(normalized)


async def save_subscription_db(queue: int, sub_payload: dict):
    if AsyncSessionLocal is None:
        log.warning("save_subscription_db(): DB not available, skipping.")
        return False

    endpoint = sub_payload.get("endpoint")
    keys = sub_payload.get("keys") or {}
    p256dh = keys.get("p256dh") or sub_payload.get("p256dh")
    auth = keys.get("auth") or sub_payload.get("auth")

    if not endpoint or not p256dh or not auth:
        log.warning("save_subscription_db(): invalid data %s", sub_payload)
        return False

    async with AsyncSessionLocal() as session:
        try:
            stmt = select(Subscription).where(Subscription.endpoint == endpoint)
            res = await session.execute(stmt)
            existing = res.scalar_one_or_none()

            if existing:
                existing.p256dh = p256dh
                existing.auth = auth
                existing.queue_id = queue

                await session.commit()
                return existing.id

            new_sub = Subscription(
                endpoint=endpoint,
                p256dh=p256dh,
                auth=auth,
                queue_id=queue,
            )
            session.add(new_sub)
            await session.commit()

            log.info("Subscription saved: %s...", endpoint[:50])
            return new_sub.id

        except Exception:
            await session.rollback()
            raise


async def save_all_to_redis():
    global _redis_client
    if not _redis_client:
        return

    try:
        await redis_un.save_push_subscriptions(list(get_push_subs()))
    except Exception as exc:
        log.warning("Redis sync failed, disabling cache: %s", exc)
        _redis_client = None


async def load_subscriptions_from_storage(force_db: bool = False):
    global push_subscriptions, _redis_client

    push_subscriptions = {}
    loaded = False

    if _redis_client and not force_db:
        try:
            loaded = await redis_un.load_all_into_subcription()
        except Exception as exc:
            log.warning("Failed to load subscriptions from Redis, disabling cache: %s", exc)
            _redis_client = None

    if loaded and push_subscriptions:
        return

    log.info("Loading web-push subscriptions from DB (Redis unavailable, empty or force_db=True).")
    db_subs = await db.get_all_http_sub()
    replace_push_subscriptions(db_subs or [])

    if _redis_client:
        await save_all_to_redis()


async def remove_push_subscription(endpoint: str):
    """Forget push subscription, delete from DB and sync cache."""
    if not endpoint:
        return False

    removed = forget_push_subscription(endpoint)

    try:
        await db.delete_sub(endpoint)
    except Exception as ex:
        log.warning("delete_sub failed for %s...: %s", endpoint[:80], ex)

    await save_all_to_redis()
    return removed
