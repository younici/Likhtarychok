import untils.subcription as sub
import untils.redis_db as redis_db
import db.orm.utils as db


async def notify_delete_web_sub(endpoint):
    subAnsw = sub.forget_push_subscription(endpoint)
    redisAnsw = await redis_db.delete_push_subscription(endpoint)
    dbAnsw = await db.delete_sub(endpoint)
    return subAnsw, redisAnsw, dbAnsw
