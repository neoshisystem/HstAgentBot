"""Stage paid digital orders for exactly one registered sender."""
from __future__ import annotations

import json
import logging
import time

import database
from digital_checkout import product_terms
from goods_fulfillment import FulfillmentError, _prepare_file, _prepare_inventory
from goods_service import reserve_inventory
from operation_service import _atomic
from order_service import expire_unpaid_orders
from outbox_service import enqueue_delivery
from payment_service import approved_card_receipts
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


def _approved_order(conn, order_id, receipt_id):
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
    if (order is None or order["status"] != "accepted" or order["purpose"] != "digital_product_buy"
            or order["payment_rail"] != "card_to_card" or order["amount_toman"] <= 0
            or order["received_toman"] != order["amount_toman"] or type(receipt_id) is not int
            or conn.execute(
                "SELECT 1 FROM financial_holds WHERE order_id=? AND state IN ('active','captured')", (order_id,),
            ).fetchone()):
        raise FulfillmentError("order has no eligible card payment")
    receipts = approved_card_receipts(conn, order)
    if len(receipts) != 1 or receipts[0][0] != receipt_id:
        raise FulfillmentError("queued receipt does not match the approved payment")
    return order


def _prepare(conn, job, now):
    order_id = job["order_id"]
    payload = json.loads(job["result_json"])
    if payload.get("order_id") != order_id or payload.get("source") != "card_to_card":
        raise FulfillmentError("fulfillment job does not match the order")
    order = _approved_order(conn, order_id, payload.get("receipt_id"))
    quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"], order["bot_id"],
                                 now=order["created_at"])
    if (quote["purpose"], quote["amount_toman"], quote["merchant_key"]) != (
        order["purpose"], order["amount_toman"], order["merchant_key"]
    ):
        raise FulfillmentError("paid quote does not match the order")
    product = conn.execute("SELECT * FROM digital_products WHERE id=?", (quote["product_id"],)).fetchone()
    if product is None:
        raise FulfillmentError("paid product is unavailable")
    terms = product_terms(product)
    if ("delivery_type" in quote["spec"] and any(quote["spec"].get(k) != v for k, v in terms.items())
            or terms.get("file_bot_id", order["bot_id"]) != order["bot_id"]):
        raise FulfillmentError("paid delivery terms have changed")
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
    enqueue_delivery(conn, event_key=EVENT_PREFIX + order_id, bot_id=order["bot_id"],
                     chat_id=order["actor_tg_id"], thread_id=None, purpose=PURPOSE,
                     resource_type=RESOURCE, resource_id=order_id)
    _job_state(conn, order_id, "running")


def _candidates(conn, *, now, limit):
    return conn.execute(
        "SELECT o.order_id,j.result_json FROM scheduled_jobs j "
        "JOIN payment_orders o ON j.job_key=?||o.order_id "
        "LEFT JOIN goods_fulfillments f ON f.order_id=o.order_id "
        "WHERE j.kind='fulfill_order' AND j.due_at<=? AND o.purpose='digital_product_buy' "
        "AND o.payment_rail='card_to_card' AND (j.state='pending' OR (j.state='running' AND f.state='ready')) "
        "AND NOT EXISTS(SELECT 1 FROM delivery_outbox d WHERE d.purpose=? AND d.event_key=?||o.order_id) "
        "ORDER BY j.due_at,j.job_key LIMIT ?",
        (JOB_PREFIX, now, PURPOSE, EVENT_PREFIX, limit),
    ).fetchall()


def process_pending(*, limit=10, clock=time.time):
    if not (database.v52_feature_available("digital") and database.v52_feature_available("corefinance")):
        return
    now = int(clock())
    with database.get_db() as conn:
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
        except ValueError as exc:
            with database.get_db() as conn, _atomic(conn):
                if not conn.execute("SELECT 1 FROM delivery_outbox WHERE event_key=? AND purpose=?",
                                    (EVENT_PREFIX + job["order_id"], PURPOSE)).fetchone():
                    _job_state(conn, job["order_id"], "operator_review")
            logger.info("Digital order %s requires review: %s", job["order_id"], type(exc).__name__)
        except Exception as exc:
            logger.warning("Digital staging for %s will retry: %s", job["order_id"], type(exc).__name__)
