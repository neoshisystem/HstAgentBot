"""Dispatch reference-backed goods through the order's registered Telegram bot."""
from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import re
import time

import database
from runtime_workers import run_in_thread
from goods_fulfillment import _decrypt_payload, delivery_text_for
from operation_service import _atomic
from order_payment import valid_payment
from outbox_worker import DeliveryRejected, deliver_one
from paid_goods import EVENT_PREFIX, JOB_PREFIX, PURPOSE, RESOURCE, _job_state


logger = logging.getLogger(__name__)


def _bound_order(conn, claim):
    if (claim["thread_id"] is not None or claim["purpose"] != PURPOSE
            or claim["resource_type"] != RESOURCE
            or claim["event_key"] != EVENT_PREFIX + claim["resource_id"]):
        return None
    order = conn.execute(
        "SELECT o.*,q.spec_json,q.product_id,p.delivery_type,f.payload_cipher,f.inventory_id "
        "FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id "
        "JOIN digital_products p ON p.id=q.product_id JOIN goods_fulfillments f ON f.order_id=o.order_id "
        "JOIN bot_users u ON u.telegram_id=o.actor_tg_id AND u.is_blocked=0 "
        "JOIN bot_registry b ON b.bot_id=o.bot_id AND b.status='active' "
        "WHERE o.order_id=? AND o.bot_id=? AND o.actor_tg_id=? AND o.status IN ('accepted','completed') AND f.state='ready' "
        "AND o.purpose='digital_product_buy' AND o.amount_toman>0 "
        "AND ((o.payment_rail='card_to_card' AND o.received_toman=o.amount_toman) OR o.payment_rail='wallet') "
        "AND ((b.is_primary=1 AND b.rep_id IS NULL AND o.merchant_key='root') "
        "OR (b.is_primary=0 AND b.rep_id IS NOT NULL AND o.merchant_key='rep:'||b.rep_id)) "
        "AND (f.inventory_id IS NULL OR EXISTS(SELECT 1 FROM digital_inventory i "
        "WHERE i.id=f.inventory_id AND i.product_id=q.product_id AND i.order_id=o.order_id "
        "AND i.sold_to_tg_id=o.actor_tg_id AND i.status='sold' AND i.exposed_at IS NOT NULL))",
        (claim["resource_id"], claim["bot_id"], claim["chat_id"]),
    ).fetchone()
    if order is not None and order["payment_rail"] == "wallet" and not valid_payment(
        conn, order, "wallet", None, hold_state="captured",
    ):
        return None
    return order


def _allowed(conn, claim):
    return _bound_order(conn, claim) is not None


def _resource(conn, claim):
    order = _bound_order(conn, claim)
    if order is None:
        raise ValueError("digital delivery route changed")
    terms = json.loads(order["spec_json"]).get("spec", {})
    kind = terms.get("delivery_type")
    if (kind == "auto_inventory") != (order["inventory_id"] is not None):
        raise ValueError("digital delivery inventory binding changed")
    if kind == "file_document":
        payload = _decrypt_payload(order["payload_cipher"], as_json=True)
        if payload["order_id"] != order["order_id"]:
            raise ValueError("digital file belongs to another order")
        if payload["file_bot_id"] != claim["bot_id"]:
            raise ValueError("digital file belongs to another bot")
        columns = {col["name"] for col in conn.execute("PRAGMA table_info(digital_products)")}
        guide = ""
        if "usage_guide" in columns:
            guide = conn.execute("SELECT usage_guide FROM digital_products WHERE id=?",
                                 (order["product_id"],)).fetchone()[0] or ""
        caption = guide.strip()
        encoded = caption.encode("utf-16-le")
        if len(encoded) > 2048:
            caption = encoded[:1960].decode("utf-16-le", errors="ignore") + "…"
        return {"file_id": payload["file_telegram_id"], "file_bot_id": payload["file_bot_id"], "caption": caption}
    if kind not in {"auto_inventory", "manual_fulfill"}:
        raise ValueError("stored digital delivery type is unsupported")
    text = delivery_text_for(order["order_id"], _decrypt_payload(order["payload_cipher"]), conn=conn)
    if len(text.encode("utf-16-le")) // 2 > 4096:
        plain_text = html.unescape(re.sub(r"</?(?:b|code|pre)>", "", text))
        return {"document": plain_text.encode("utf-8")}
    return {"text": text}


def _record(conn, order_id, state, *, delivery_id=None, now=None):
    if state == "sent":
        moved = conn.execute(
            "UPDATE payment_orders SET status='completed',revision=revision+1 WHERE order_id=? AND status IN ('accepted','completed')",
            (order_id,),
        )
        fulfillment = conn.execute(
            "UPDATE goods_fulfillments SET state='delivered',revision=revision+1 WHERE order_id=? AND state='ready'",
            (order_id,),
        )
        if moved.rowcount != 1 or fulfillment.rowcount != 1:
            raise ValueError("digital delivery acknowledgment no longer owns the order")
        from goods_service import record_confirmed_validity
        if delivery_id is None or now is None:
            raise ValueError("digital delivery acknowledgment lacks its durable event")
        record_confirmed_validity(conn, order_id, delivery_id, event_key=EVENT_PREFIX + order_id,
                                  purpose=PURPOSE, resource_type=RESOURCE, now=now)
        from checkout_promotions import complete_delivered_promotions
        complete_delivered_promotions(conn, order_id, now=now)
        from checkout_ui import enqueue_order_audience_notices
        enqueue_order_audience_notices(conn, order_id, "completed")
        _job_state(conn, order_id, "complete")
    elif state in {"delivery_unknown", "delivery_blocked"}:
        conn.execute(
            "UPDATE goods_fulfillments SET state='exception',revision=revision+1 WHERE order_id=? AND state='ready'",
            (order_id,),
        )
        _job_state(conn, order_id, "operator_review")


def _deliver(bot_id, send, clock, limit):
    now = int(clock())
    with database.get_db() as conn:
        rows = conn.execute(
            "SELECT d.id,d.event_key FROM delivery_outbox d LEFT JOIN scheduled_jobs j "
            "ON j.job_key=?||substr(d.event_key,?) AND j.kind='fulfill_order' "
            "WHERE d.bot_id=? AND d.purpose=? AND d.resource_type=? "
            "AND ((d.state='pending' AND d.next_attempt_at<=?) OR (d.state='sending' AND d.lease_until<=?) "
            "OR (d.state IN ('delivery_unknown','delivery_blocked') AND j.state IN ('pending','running'))) "
            "ORDER BY d.next_attempt_at,d.id LIMIT ?",
            (JOB_PREFIX, len(EVENT_PREFIX) + 1, bot_id, PURPOSE, RESOURCE, now, now, limit),
        ).fetchall()
        for row in rows:
            try:
                outcome = deliver_one(
                    conn, delivery_id=row["id"], now=int(clock()), send=send, resolve_resource=_resource,
                    authorize_delivery=_allowed, lease_seconds=60, clock=clock,
                    on_record=lambda db, claim, state: _record(
                        db, claim["resource_id"], state, delivery_id=row["id"], now=int(clock()),
                    ),
                )
                if outcome["state"] == "not_claimed" and row["event_key"].startswith(EVENT_PREFIX):
                    with _atomic(conn):
                        current = conn.execute("SELECT state FROM delivery_outbox WHERE id=?", (row["id"],)).fetchone()
                        if current is not None and current["state"] in {"delivery_unknown", "delivery_blocked"}:
                            _record(conn, row["event_key"][len(EVENT_PREFIX):], current["state"])
            except Exception as exc:
                logger.warning("Digital delivery %s is still queued: %s", row["id"], type(exc).__name__)


async def deliver_pending(bot, *, clock=time.time, limit=10):
    from telegram import InputFile
    from telegram.error import BadRequest, Forbidden, RetryAfter

    loop = asyncio.get_running_loop()

    def send(_bot_id, token, chat_id, _thread_id, resource):
        if not hmac.compare_digest(token, bot.token):
            raise DeliveryRejected("registered bot credential differs from the running bot")
        if "file_id" in resource:
            caption = {"caption": resource["caption"], "parse_mode": None} if resource["caption"] else {}
            request = bot.send_document(chat_id=chat_id, document=resource["file_id"], **caption)
        elif "document" in resource:
            request = bot.send_document(chat_id=chat_id, document=InputFile(resource["document"], filename="order.txt"))
        else:
            request = bot.send_message(chat_id=chat_id, text=resource["text"], parse_mode="HTML")
        future = asyncio.run_coroutine_threadsafe(request, loop)
        try:
            return future.result(timeout=30)
        except RetryAfter:
            raise
        except (BadRequest, Forbidden) as exc:
            raise DeliveryRejected("Telegram rejected the goods delivery") from exc
        except Exception as exc:
            future.cancel()
            raise TimeoutError("goods delivery acknowledgment is unknown") from exc

    await run_in_thread(_deliver, int(bot.id), send, clock, limit)
