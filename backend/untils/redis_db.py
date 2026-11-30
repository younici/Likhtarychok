import json
import os
import logging

import redis.asyncio as redis
from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)


_redis_client: redis.Redis | None = None

TG_RULES_HASH_KEY = "tg_rules:items"
TG_RULES_NEXT_ID_KEY = "tg_rules:next_id"
TG_RULES_MIGRATION_KEY = "tg_rules:migration:tg_rules_v1"


async def init_redis() -> redis.Redis | None:
    global _redis_client

    redis_url = os.getenv("REDIS_URL")

    if not redis_url:
        return None

    _redis_client = redis.from_url(redis_url, decode_responses=True)

    try:
        await _redis_client.ping()
    except Exception as e:
        log.error(e)
        _redis_client = None

    return _redis_client


def get_redis_client() -> redis.Redis | None:
    return _redis_client


async def save_push_subscriptions(subscriptions: list[dict]) -> bool:
    """Persist HTTP push subscriptions to Redis list."""
    if not _redis_client:
        return False

    payload = [json.dumps(item) for item in subscriptions if item]
    await _redis_client.delete("subscriptions")

    if payload:
        await _redis_client.rpush("subscriptions", *payload)

    log.info("Saved %s push subscriptions to Redis", len(payload))
    return True


async def load_push_subscriptions_raw() -> list[str]:
    if not _redis_client:
        return []

    return await _redis_client.lrange("subscriptions", 0, -1)


async def load_tg_subscriptions_raw() -> list[str]:
    """Read legacy Telegram subscription entries for one-time migration to tg_rules."""
    if not _redis_client:
        return []

    return await _redis_client.hvals("tg_subscriptions")


async def load_all_into_subcription() -> bool:
    """
    Load web-push subscriptions from Redis straight into the in-memory
    cache maintained by untils.subcription.
    """
    if not _redis_client:
        return False

    from untils import subcription

    push_raw = await load_push_subscriptions_raw()
    subcription.replace_push_subscriptions(push_raw)

    log.info("Loaded push subscriptions from Redis: push=%s", len(push_raw))
    return True


async def delete_push_subscription(endpoint: str) -> bool:
    """Remove a web push subscription from Redis list by its endpoint."""
    if not _redis_client:
        return False

    raw_subs = await load_push_subscriptions_raw()
    updated_subs = []
    found = False

    for s in raw_subs:
        try:
            if json.loads(s).get("endpoint") == endpoint:
                found = True
                continue
            updated_subs.append(s)
        except (json.JSONDecodeError, AttributeError):
            updated_subs.append(s)

    if found:
        await _redis_client.delete("subscriptions")
        if updated_subs:
            await _redis_client.rpush("subscriptions", *updated_subs)
        log.info("Deleted push subscription: %s", endpoint)
        return True

    return False


# --- Telegram notification rules (mirror / DB-offline storage) ---


async def save_tg_rules(rules: list[dict]) -> bool:
    """Replace all Telegram notification rules in Redis hash."""
    if not _redis_client:
        return False

    await _redis_client.delete(TG_RULES_HASH_KEY)
    mapping = {
        str(item["id"]): json.dumps(item)
        for item in rules
        if isinstance(item, dict) and item.get("id") is not None
    }
    if mapping:
        await _redis_client.hset(TG_RULES_HASH_KEY, mapping=mapping)
    return True


async def save_tg_rule(rule: dict) -> bool:
    """Save or update a single Telegram notification rule in Redis hash."""
    if not _redis_client or not isinstance(rule, dict) or rule.get("id") is None:
        return False

    await _redis_client.hset(TG_RULES_HASH_KEY, str(rule["id"]), json.dumps(rule))
    return True


async def delete_tg_rule(rule_id: int) -> bool:
    """Delete a single Telegram notification rule from Redis hash."""
    if not _redis_client:
        return False

    await _redis_client.hdel(TG_RULES_HASH_KEY, str(rule_id))
    return True


async def delete_tg_rules(rule_ids: list[int]) -> bool:
    """Delete multiple Telegram notification rules from Redis hash."""
    if not _redis_client or not rule_ids:
        return False

    await _redis_client.hdel(TG_RULES_HASH_KEY, *[str(rid) for rid in rule_ids])
    return True


async def load_tg_rules_raw() -> list[str]:
    """Load raw serialized Telegram notification rules from Redis hash."""
    if not _redis_client:
        return []

    return await _redis_client.hvals(TG_RULES_HASH_KEY)


async def is_tg_rules_migrated() -> bool:
    """Return True if legacy Redis tg_subscriptions -> tg_rules migration already ran."""
    if not _redis_client:
        return False

    val = await _redis_client.get(TG_RULES_MIGRATION_KEY)
    return bool(val)


async def mark_tg_rules_migrated() -> bool:
    """Mark legacy Redis tg_subscriptions -> tg_rules migration as complete."""
    if not _redis_client:
        return False

    await _redis_client.set(TG_RULES_MIGRATION_KEY, "1")
    return True


async def next_tg_rule_id(min_id: int = 1) -> int | None:
    """Generate a monotonically increasing rule ID in Redis when DB is offline."""
    if not _redis_client:
        return None

    new_id = int(await _redis_client.incr(TG_RULES_NEXT_ID_KEY))
    if new_id < min_id:
        await _redis_client.set(TG_RULES_NEXT_ID_KEY, str(min_id))
        return min_id
    return new_id
