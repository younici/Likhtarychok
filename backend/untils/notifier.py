import asyncio
import json
import os
import logging
from datetime import datetime, timedelta

from pywebpush import webpush, WebPushException
import requests

import untils.db_untils as dbM
from untils.parser import parse, parse_tomorrow
from untils import subcription
from untils import stats_tracker
from untils.variebles import QUEUE_LABELS

VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY")
NOTIFY_BOT_ONLINE = os.getenv("NOTIFY_BOT_ONLINE", "false").lower() == "true"

log = logging.getLogger(__name__)

notified_slots = set()

def _cleanup_notified(current_date):
    today_prefix = current_date.strftime("%Y-%m-%d")
    tomorrow_prefix = (current_date + timedelta(days=1)).strftime("%Y-%m-%d")
    stale = [
        key
        for key in notified_slots
        if not (key.startswith(today_prefix) or key.startswith(tomorrow_prefix))
    ]
    for key in stale:
        notified_slots.discard(key)

def _slot_key(current_date, queue, hour, minute=None):
    queue_code = subcription.queue_code_from_input(queue)
    queue_lbl = subcription.queue_label(queue_code)
    time_part = f"{hour:02d}" if minute is None else f"{hour:02d}:{minute:02d}"
    return f"{current_date.strftime('%Y-%m-%d')}-q{queue_lbl}-{time_part}"

def _hour_state(status, hour):
    if not status or hour < 0:
        return None

    total = len(status)
    if total >= 48:
        if hour >= 24 or hour * 2 >= total:
            return None
        start = hour * 2
        end = min(start + 2, total)
        block = status[start:end]
        return 1 if any(block) else 0

    if total >= 24:
        idx = min(hour, total - 1)
        return 1 if status[idx] else 0

    idx = min(hour * 2, total - 1)
    return 1 if status[idx] else 0

async def parse_status_for_queue(queue_code: int):
    label = subcription.queue_label(queue_code)
    try:
        return await parse(queue_code)
    except Exception as exc:
        log.error("parse failed for queue %s, %s: %s", queue_code, label, exc)
        return []

async def parse_tomorrow_for_queue(queue_code: int):
    label = subcription.queue_label(queue_code)
    try:
        return await parse_tomorrow(queue_code)
    except Exception as exc:
        log.error("parse_tomorrow failed for queue %s, %s: %s", queue_code, label, exc)
        return None

async def load_subscriptions_from_storage(force_db: bool = False):
    await subcription.load_subscriptions_from_storage(force_db=force_db)

async def save_all_to_redis():
    await subcription.save_all_to_redis()

def _get_broadcast_tg_ids() -> list[int]:
    try:
        from untils import tg_rules
    except Exception as exc:
        log.warning("tg_rules unavailable for Telegram broadcast: %s", exc)
        return []

    if hasattr(tg_rules, "all_tg_ids"):
        return sorted({int(uid) for uid in tg_rules.all_tg_ids()})

    ids: set[int] = set()
    for rules in (tg_rules.get_rules_by_queue() or {}).values():
        for rule in rules or []:
            tg_id = (rule or {}).get("tg_id")
            if tg_id is not None:
                ids.add(int(tg_id))
    return sorted(ids)


async def _send_telegram_notifications(text: str):
    if not NOTIFY_BOT_ONLINE:
        log.info("Telegram broadcast skipped: NOTIFY_BOT_ONLINE is false")
        return 0, []

    try:
        from untils import tg_scheduler
    except Exception as exc:
        log.warning("Telegram scheduler helper unavailable: %s", exc)
        return 0, [str(exc)]

    tg_ids = _get_broadcast_tg_ids()
    log.info("Telegram broadcast recipients: %d", len(tg_ids))
    sent = 0
    errors: list[str] = []

    for tg_id in tg_ids:
        status, err = await tg_scheduler.deliver_telegram_message(tg_id, text)
        if status == "sent":
            sent += 1
        elif err:
            errors.append(err)

    log.info("tg broadcast sent: %s, errors: %s", sent, errors)
    return sent, errors

async def notify_all(title: str, message: str):
    sent = 0
    errors: list[str] = []

    for raw in subcription.get_push_subs():
        sub = subcription.normalize_subscription(raw)
        if not sub:
            continue

        endpoint = sub.get("endpoint", "")

        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=sub,
                data=json.dumps({"title": title, "body": message}),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": "mailto:kostantinreksa@gmail.com"},
                timeout=10,
            )
            sent += 1

        except WebPushException as ex:
            status_code = getattr(getattr(ex, "response", None), "status_code", None)
            log.warning("Push failed for %s...: %s (status=%s)", endpoint[:80], ex, status_code)

            if status_code in (404, 410):
                await dbM.notify_delete_web_sub(endpoint)
                continue

            errors.append(f"{endpoint[:80]}...: {ex}")

        except Exception as ex:
            log.error("Unexpected push error for %s...: %s", endpoint[:80], ex)
            errors.append(f"{endpoint[:80]}...: {ex}")

    tg_sent, tg_errors = await _send_telegram_notifications(f"{title}\n{message}")
    stats_tracker.record_push_event(web_sent=sent, tg_sent=tg_sent, title=title)

    return {"sent": sent, "errors": errors, "tg_sent": tg_sent, "tg_errors": tg_errors}

async def check_and_notify():
    try:
        now = datetime.now()
        _cleanup_notified(now.date())

        for queue_code in QUEUE_LABELS:
            if not subcription.push_subscriptions.get(queue_code):
                continue

            try:
                status = await parse_status_for_queue(queue_code)
                log.info(f"status: {status}")
            except Exception as parse_err:
                log.error("Failed to parse queue %s: %s", queue_code, parse_err)
                continue

            tomorrow_status = None
            if now.hour >= 23:
                try:
                    tomorrow_status = await parse_tomorrow_for_queue(queue_code)
                except Exception as parse_err:
                    log.error("Failed to parse tomorrow queue %s: %s", queue_code, parse_err)
                    tomorrow_status = None

            await _process_queue_schedule(queue_code, status, now, tomorrow_status=tomorrow_status)

    except Exception as e:
        log.error("check_and_notify failed: %s", e)

async def _process_queue_schedule(
    queue: int,
    status: list[int] | None,
    now: datetime,
    tomorrow_status: list[int] | None = None,
):
    if not status:
        return

    queue_lbl = subcription.queue_label(queue)

    if len(status) >= 48:
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        if current_slot >= len(status):
            return

        last_slot_to_check = min(len(status) - 1, current_slot + 2)  # look ahead ~1h
        prev_state = 1 if status[current_slot] else 0

        for slot_idx in range(current_slot + 1, last_slot_to_check + 1):
            state = 1 if status[slot_idx] else 0
            if prev_state == 0 and state == 1:
                target_hour = slot_idx // 2
                target_minute = 30 if slot_idx % 2 else 0
                slot_id = _slot_key(now.date(), queue, target_hour, target_minute)

                if slot_id not in notified_slots:
                    await send_push_all(
                        title="Скоро відключать світло",
                        body=(
                            f"По графіку (черга {queue_lbl}) світло відключать в "
                            f"{target_hour:02d}:{target_minute:02d}."
                        ),
                        queue=queue,
                    )
                    notified_slots.add(slot_id)
                break

            prev_state = state

        next_slot = current_slot + 1
        if next_slot < 48 and next_slot < len(status):
            if int(bool(status[current_slot])) == 1 and int(bool(status[next_slot])) == 0:
                target_hour = next_slot // 2
                target_minute = 30 if next_slot % 2 else 0
                on_slot_id = f"{_slot_key(now.date(), queue, target_hour, target_minute)}-on"

                if on_slot_id not in notified_slots:
                    await send_push_all(
                        title="Скоро увімкнуть світло",
                        body=(
                            f"Світло увімкнуть через пів години у "
                            f"{target_hour:02d}:{target_minute:02d} по черзі {queue_lbl}."
                        ),
                        queue=queue,
                    )
                    notified_slots.add(on_slot_id)

        if tomorrow_status and len(tomorrow_status) >= 1 and current_slot >= 46:
            tomorrow_date = (now + timedelta(days=1)).date()
            s47 = int(bool(status[47]))
            t0 = int(bool(tomorrow_status[0]))
            if (
                (current_slot == 46 and int(bool(status[46])) == 0 and s47 == 0 and t0 == 1)
                or (current_slot == 47 and s47 == 0 and t0 == 1)
            ):
                slot_id = _slot_key(tomorrow_date, queue, 0, 0)
                if slot_id not in notified_slots:
                    await send_push_all(
                        title="Скоро відключать світло",
                        body=f"По графіку (черга {queue_lbl}) світло відключать в 00:00.",
                        queue=queue,
                    )
                    notified_slots.add(slot_id)

            if current_slot == 47 and s47 == 1 and t0 == 0:
                on_slot_id = f"{_slot_key(tomorrow_date, queue, 0, 0)}-on"
                if on_slot_id not in notified_slots:
                    await send_push_all(
                        title="Скоро увімкнуть світло",
                        body=f"Світло увімкнуть через пів години у 00:00 по черзі {queue_lbl}.",
                        queue=queue,
                    )
                    notified_slots.add(on_slot_id)
        return

    current_hour = now.hour
    next_hour = current_hour + 1

    current_state = _hour_state(status, current_hour)
    next_state = _hour_state(status, next_hour)
    slot_id = _slot_key(now.date(), queue, next_hour)

    if current_state == 0 and next_state == 1 and slot_id not in notified_slots:
        await send_push_all(
            title="Скоро відключать світло",
            body=f"По графіку (черга {queue_lbl}) світло відключать в {next_hour:02d}:00.",
            queue=queue,
        )
        notified_slots.add(slot_id)

    if current_state == 1 and next_state == 0 and now.minute >= 30:
        on_slot_id = f"{_slot_key(now.date(), queue, next_hour, 0)}-on"
        if on_slot_id not in notified_slots:
            await send_push_all(
                title="Скоро увімкнуть світло",
                body=f"Світло увімкнуть через пів години у {next_hour:02d}:00 по черзі {queue_lbl}.",
                queue=queue,
            )
            notified_slots.add(on_slot_id)

async def send_push_all(title: str, body: str, queue: int):
    target_queue = subcription.queue_code_from_input(queue)
    subs = list(subcription.get_push_subs(target_queue))

    sent = 0
    for raw in subs:
        endpoint = ""
        try:
            sub = subcription.normalize_subscription(raw)
            if not sub:
                continue
            endpoint = sub.get("endpoint", "")
            await asyncio.to_thread(
                webpush,
                subscription_info=sub,
                data=json.dumps({"title": title, "body": body}),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": "mailto:kostantinreksa@gmail.com"},
                timeout=10,
            )
            sent += 1
        except WebPushException as ex:
            status_code = getattr(getattr(ex, "response", None), "status_code", None)
            log.warning("Push failed for %s...: %s (status=%s)", endpoint[:80], ex, status_code)

            if status_code in (404, 410):
                await dbM.notify_delete_web_sub(endpoint)
                continue
        except Exception as ex:
            log.warning("Push failed: %s", ex)
    stats_tracker.record_push_event(web_sent=sent, tg_sent=0, title=title, queue=target_queue)

    log.info(
        "Web push notifications sent for queue %s: push=%s",
        subcription.queue_label(target_queue),
        sent,
    )

def send_notification(message: str, title: str):
    """
    Отправляет уведомление всем подписанным клиентам через /notify
    """

    PASS = os.getenv("NOTIFY_PASS")
    SERVER_URL = os.getenv("NOTIFY_URL")

    data = {"message": message, "title": title, "pass": PASS}
    response = requests.post(
        f"{SERVER_URL}/notify",
        headers={"Content-Type": "application/json"},
        data=json.dumps(data)
    )

    if response.status_code == 200:
        res = response.json()
        print(f"Уведомление отправлено {res.get('sent', 0)} клиентам. \n{res.get('msg', '')}")
    else:
        print(f"Ошибка {response.status_code}: {response.text}")