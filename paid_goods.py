"""Stage paid digital orders for exactly one registered sender."""
from __future__ import annotations

import json
import logging
import sqlite3
import time

import database
from digital_checkout import product_terms
from financial_service import capture_holds
from goods_fulfillment import FulfillmentError, FulfillmentEvidenceMissing, _prepare_file, _prepare_inventory
from goods_service import reserve_inventory
from operation_service import _atomic
from order_payment import valid_payment
from order_service import expire_unpaid_orders
from outbox_service import enqueue_delivery
from quote_service import load_quote_for_actor


PURPOSE = "digital_goods"
RESOURCE = "goods_order"
JOB_PREFIX = "fulfill:order:"
EVENT_PREFIX = "digital-order:"
logger = logging.getLogger(__name__)


def _job_state(conn, order_id, state):
    conn.execute(
        "UPDATE scheduled_jobs SET state=?,lease_token=NULL,lease_until=NULL WHERE job_key=? "
        "AND kind='fulfill_order' AND state IN ('pending','running')", (state, JOB_PREFIX + order_id),
    )


def _approved_order(conn, order_id, source, receipt_id):
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
    if (order is None or order["purpose"] != "digital_product_buy"
            or not valid_payment(conn, order, source, receipt_id, fundable=True)):
        raise FulfillmentError("queued payment does not match the accepted digital order")
    return order


def _prepare(conn, job, now):
    order_id = job["order_id"]
    payload = json.loads(job["result_json"])
    if payload.get("order_id") != order_id:
        raise FulfillmentError("fulfillment job does not match the order")
    order = _approved_order(conn, order_id, payload.get("source"), payload.get("receipt_id"))
    quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"], order["bot_id"],
                                 now=order["created_at"])
    if (quote["purpose"], quote["amount_toman"], quote["merchant_key"]) != (
        order["purpose"], order["amount_toman"], order["merchant_key"]
    ):
        raise FulfillmentError("paid quote does not match the order")
    product = conn.execute("SELECT * FROM digital_products WHERE id=?", (quote["product_id"],)).fetchone()
    if product is None:
        raise FulfillmentError("paid product is unavailable")
    terms = quote["spec"]
    if "delivery_type" not in terms:
        raise FulfillmentEvidenceMissing("legacy order lacks frozen delivery evidence")
    kind = terms["delivery_type"]
    existing = conn.execute("SELECT state,payload_cipher FROM goods_fulfillments WHERE order_id=?",
                            (order_id,)).fetchone()
    if kind == "manual_fulfill":
        if existing is None:
            conn.execute("INSERT INTO goods_fulfillments(order_id,state) VALUES(?,'awaiting_manual')", (order_id,))
        if existing is None or existing["state"] in {"awaiting_manual", "preparing"}:
            _job_state(conn, order_id, "running")
            return
        if existing["state"] != "ready" or not existing["payload_cipher"]:
            raise FulfillmentError("manual fulfillment has no stored payload")
    else:
        if existing is not None:
            # Older direct fulfillments have no durable Telegram send evidence.
            raise FulfillmentError("existing fulfillment requires an explicit delivery review")
        if kind == "auto_inventory":
            reservation = reserve_inventory(product["id"], order_id, now=now, conn=conn)
            if reservation is None:
                raise FulfillmentError("paid order has no reserved or available inventory")
            _prepare_inventory(order_id, now, conn=conn)
        elif kind == "file_document":
            _prepare_file(order_id, now, conn=conn)
        else:
            raise FulfillmentError("unsupported paid delivery type")
    if order["payment_rail"] == "wallet":
        capture_holds(conn, order_id=order_id, actor_id=order["actor_tg_id"], now=now, complete_order=False)
    enqueue_delivery(conn, event_key=EVENT_PREFIX + order_id, bot_id=order["bot_id"],
                     chat_id=order["actor_tg_id"], thread_id=None, purpose=PURPOSE,
                     resource_type=RESOURCE, resource_id=order_id)
    _job_state(conn, order_id, "running")


def _candidates(conn, *, now, limit):
    return conn.execute(
        "SELECT o.order_id,j.state,j.result_json FROM scheduled_jobs j "
        "JOIN payment_orders o ON j.job_key=?||o.order_id "
        "LEFT JOIN goods_fulfillments f ON f.order_id=o.order_id "
        "WHERE j.kind='fulfill_order' AND j.due_at<=? AND o.purpose='digital_product_buy' "
        "AND o.payment_rail IN ('card_to_card','wallet') AND (j.state='pending' OR (j.state='running' AND f.state='ready')) "
        "AND NOT EXISTS(SELECT 1 FROM delivery_outbox d WHERE d.purpose=? AND d.event_key=?||o.order_id) "
        "ORDER BY j.due_at,j.job_key LIMIT ?",
        (JOB_PREFIX, now, PURPOSE, EVENT_PREFIX, limit),
    ).fetchall()


_next_warning = 0.0


def _warn_backlog(conn, now):
    global _next_warning
    tick = time.monotonic()
    if tick < _next_warning:
        return
    count, oldest = conn.execute(
        "SELECT COUNT(*),MIN(j.due_at) FROM scheduled_jobs j "
        "JOIN payment_orders o ON j.job_key=?||o.order_id "
        "WHERE o.purpose='digital_product_buy' AND j.kind='fulfill_order' "
        "AND (j.state='operator_review' OR (j.state='pending' AND j.due_at<=?))",
        (JOB_PREFIX, now - 300),
    ).fetchone()
    if count:
        _next_warning = tick + 300
        logger.warning("Digital fulfillment backlog count=%d oldest_seconds=%d",
                       count, max(0, now - int(oldest or 0)))


def process_pending(*, limit=10, clock=time.time):
    """Stage accepted liabilities even while new checkout is disabled."""
    now = int(clock())
    with database.get_db() as conn:
        if not database._table_present(conn, "payment_orders"):
            return
        expire_unpaid_orders(conn, now=now, purpose="digital_product_buy")
        orders = _candidates(conn, now=now, limit=limit)
    for job in orders:
        try:
            with database.get_db() as conn, _atomic(conn):
                current = conn.execute(
                    "SELECT state,result_json FROM scheduled_jobs WHERE job_key=? AND kind='fulfill_order'",
                    (JOB_PREFIX + job["order_id"],),
                ).fetchone()
                if (current is None or current["state"] not in {"pending", "running"}
                        or current["result_json"] != job["result_json"] or conn.execute(
                            "SELECT 1 FROM delivery_outbox WHERE event_key=? AND purpose=?",
                            (EVENT_PREFIX + job["order_id"], PURPOSE),
                        ).fetchone()):
                    continue
                # A concurrent worker may just have staged the manual placeholder.
                manual = conn.execute(
                    "SELECT state FROM goods_fulfillments WHERE order_id=?", (job["order_id"],),
                ).fetchone()
                if current["state"] == "running" and (manual is None or manual["state"] != "ready"):
                    continue
                _prepare(conn, job, now)
        except sqlite3.Error:
            # Transaction rolled back before any sender was involved. A later
            # tick may retry staging under the same order and outbox keys.
            continue
        except Exception:
            # A rolled-back preparation (including key/authentication failure)
            # is not evidence of a failed purchase. Preserve holds and stock.
            with database.get_db() as conn, _atomic(conn):
                conn.execute(
                    "UPDATE scheduled_jobs SET state='operator_review',lease_token=NULL,lease_until=NULL "
                    "WHERE kind='fulfill_order' AND job_key=? AND state=? AND result_json IS ? "
                    "AND NOT EXISTS(SELECT 1 FROM delivery_outbox WHERE event_key=? AND purpose=?)",
                    (JOB_PREFIX + job["order_id"], job["state"], job["result_json"],
                     EVENT_PREFIX + job["order_id"], PURPOSE),
                )
    with database.get_db() as conn:
        _warn_backlog(conn, now)
