"""Idempotent automatic and manual digital-goods fulfillment services.

All database exposure and claim transitions are committed before an optional
injected delivery callback runs. A timeout is never treated as proof that a
payload was not delivered and cannot put an exposed item back into stock.
"""
from __future__ import annotations

import json
import secrets
from collections.abc import Mapping

from crypto_store import decrypt_secret, encrypt_secret
from goods_service import (
    GoodsValidationError,
    _atomic,
    _database_connection,
    _timestamp,
)

_COLUMNS_LABEL = "hstagent/columns/v1"
_PAID_STATES = frozenset({"accepted", "completed"})


class FulfillmentError(ValueError):
    """Raised when an order cannot be fulfilled safely."""


class FulfillmentEvidenceMissing(FulfillmentError):
    """A historical order needs explicit evidence review."""


class ManualClaimConflict(FulfillmentError):
    """Raised when a manual claim is absent, expired, or owned by another operator."""


def _order_product(db, order_id: str) -> dict:
    row = db.execute(
        """
        SELECT o.order_id,o.actor_tg_id,o.purpose,o.status,
               q.quote_id,q.product_id,q.spec_json,o.bot_id,o.merchant_key,p.delivery_type,p.file_telegram_id,p.file_bot_id
        FROM payment_orders o
        JOIN quotes q ON q.quote_id=o.quote_id
        JOIN digital_products p ON p.id=q.product_id
        WHERE o.order_id=?
        """,
        (order_id,),
    ).fetchone()
    if row is None:
        raise FulfillmentError("digital-goods order or product does not exist")
    result = dict(row)
    if result["purpose"] != "digital_product_buy" or result["status"] not in _PAID_STATES:
        raise FulfillmentError("order is not in a paid, fulfillable state")
    terms = json.loads(result["spec_json"]).get("spec",{})
    if "delivery_type" not in terms:
        raise FulfillmentEvidenceMissing("legacy order lacks frozen delivery evidence")
    result["delivery_type"] = terms["delivery_type"]
    if result["delivery_type"] == "file_document":
        from crypto_store import decrypt_secret
        try:
            row=db.execute("SELECT reference_cipher FROM goods_quote_files WHERE quote_id=?",(result["quote_id"],)).fetchone()
            frozen=json.loads(decrypt_secret(row[0],_COLUMNS_LABEL))
            import hashlib
            if hashlib.sha256(frozen["file_telegram_id"].encode()).hexdigest()!=terms["file_digest"] or frozen["file_bot_id"]!=result["bot_id"]:
                raise ValueError("frozen file mismatch")
            result.update(frozen)
        except Exception:
            raise FulfillmentEvidenceMissing("frozen file reference cannot be authenticated") from None
    return result


def authorize_operator(db, order_id, operator_id, bot_id=None):
    from payment_service import _reviewer_authorized
    order = _order_product(db,order_id)
    if bot_id is not None and bot_id != order["bot_id"]:
        raise PermissionError("manual order belongs to another bot")
    bot = db.execute("SELECT * FROM bot_registry WHERE bot_id=? AND status='active'",(order["bot_id"],)).fetchone()
    merchant = "root" if bot and bot["is_primary"] else f"rep:{bot['rep_id']}" if bot else None
    if merchant != order["merchant_key"] or not _reviewer_authorized(
            db,reviewer_tg_id=operator_id,merchant_key=order["merchant_key"]):
        raise PermissionError("manual operator no longer authorized")
    if operator_id == order["actor_tg_id"]:
        raise PermissionError("buyer cannot claim manual delivery")
    return order


def _healthy_payload(db, order_id):
    row=db.execute("SELECT f.inventory_id,i.status,i.order_id,i.sold_to_tg_id,i.product_id,o.actor_tg_id,q.product_id AS expected_product "
                   "FROM goods_fulfillments f JOIN payment_orders o ON o.order_id=f.order_id "
                   "JOIN quotes q ON q.quote_id=o.quote_id LEFT JOIN digital_inventory i ON i.id=f.inventory_id "
                   "WHERE f.order_id=?",(order_id,)).fetchone()
    if row is None or (row["inventory_id"] is not None and (
            row["status"]!="sold" or row["order_id"]!=order_id
            or row["sold_to_tg_id"]!=row["actor_tg_id"] or row["product_id"]!=row["expected_product"])):
        raise FulfillmentError("delivery inventory is unhealthy or reassigned")


def _decrypt_payload(cipher: str, *, as_json: bool = False):
    try:
        plaintext = decrypt_secret(cipher, _COLUMNS_LABEL)
        return json.loads(plaintext) if as_json else plaintext
    except Exception as exc:
        raise FulfillmentError("stored fulfillment payload could not be authenticated") from exc


def _dispatch(order_id: str, payload, sender, state: str) -> dict:
    """Invoke an injected sender only after exposure has been durably committed."""
    if sender is None or state != "ready":
        return {
            "order_id": order_id,
            "state": state,
            "payload": payload,
            "replayed": state in {"ready", "exception", "delivered"},
        }
    with _database_connection() as db, _atomic(db):
        _healthy_payload(db,order_id)
        claim = db.execute(
            "UPDATE goods_fulfillments SET state='preparing',revision=revision+1 WHERE order_id=? AND state='ready' "
            "AND NOT EXISTS(SELECT 1 FROM delivery_outbox WHERE event_key=? AND purpose='digital_goods')",
            (order_id, f"digital-order:{order_id}"),
        )
        if claim.rowcount != 1:
            current = db.execute("SELECT state FROM goods_fulfillments WHERE order_id=?", (order_id,)).fetchone()
            return {"order_id": order_id, "state": current[0], "payload": payload, "replayed": True}
    try:
        result = sender(payload)
    except Exception:
        with _database_connection() as db, _atomic(db):
            db.execute(
                """
                UPDATE goods_fulfillments SET state='exception',revision=revision+1
                WHERE order_id=? AND state='preparing'
                """,
                (order_id,),
            )
        raise
    message_id = result.get("message_id") if isinstance(result, Mapping) else getattr(result, "message_id", result)
    state = "delivered" if type(message_id) is int and message_id > 0 else "exception"
    with _database_connection() as db, _atomic(db):
        db.execute(
            """
            UPDATE goods_fulfillments SET state=?,revision=revision+1
            WHERE order_id=? AND state='preparing'
            """,
            (state, order_id),
        )
    return {
        "order_id": order_id,
        "state": state,
        "payload": payload,
        "delivery_result": result,
        "replayed": state in {"ready", "exception", "delivered"},
    }


def _prepare_inventory(order_id: str, now: int, *, conn=None):
    """Expose one reserved item, or recover an already exposed payload."""
    with _database_connection(conn) as db, _atomic(db):
        order = _order_product(db, order_id)
        if order["delivery_type"] != "auto_inventory":
            raise FulfillmentError("order is not an automatic-inventory product")
        existing = db.execute(
            "SELECT state,payload_cipher FROM goods_fulfillments WHERE order_id=?",
            (order_id,),
        ).fetchone()
        if existing is not None:
            _healthy_payload(db,order_id)
            if not existing["payload_cipher"]:
                raise FulfillmentError("fulfillment exists without an authenticated payload")
            return (
                _decrypt_payload(existing["payload_cipher"]),
                str(existing["state"]),
                True,
            )

        inventory = db.execute(
            """
            SELECT id,secret_cipher FROM digital_inventory
            WHERE order_id=? AND product_id=? AND status='reserved'
              AND exposed_at IS NULL
              AND sold_to_tg_id=?
            """,
            (order_id, int(order["product_id"]), order["actor_tg_id"]),
        ).fetchone()
        if inventory is None:
            raise FulfillmentError("paid order has no reserved inventory item")
        payload = decrypt_secret(inventory["secret_cipher"], _COLUMNS_LABEL)
        payload_cipher = encrypt_secret(payload, _COLUMNS_LABEL)
        cursor = db.execute(
            """
            UPDATE digital_inventory
            SET status='sold',reservation_until=NULL,sold_at=?,exposed_at=?
            WHERE id=? AND order_id=? AND status='reserved' AND exposed_at IS NULL
            """,
            (now, now, int(inventory["id"]), order_id),
        )
        if cursor.rowcount != 1:
            raise FulfillmentError("inventory exposure lost a concurrent update")
        db.execute(
            """
            INSERT INTO goods_fulfillments(
                order_id,state,inventory_id,payload_cipher,exposed_at,revision
            ) VALUES(?,'ready',?,?,?,1)
            """,
            (order_id, int(inventory["id"]), payload_cipher, now),
        )
        return payload, "ready", False


def delivery_text_for(order_id: str, item: str, *, conn=None) -> str:
    """Compose the buyer-facing delivery message for one order and item.

    The stored payload stays the raw secret — it is the authenticated artifact and
    the replay key — while this function builds what the buyer actually reads:
    the product's fixed usage guide plus the item in a copyable block.
    """
    from goods_service import compose_delivery_text, get_product_usage_guide

    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    with _database_connection(conn) as db:
        row = db.execute(
            """
            SELECT p.id,p.title
            FROM payment_orders o
            JOIN quotes q ON q.quote_id=o.quote_id
            JOIN digital_products p ON p.id=q.product_id
            WHERE o.order_id=?
            """,
            (order_id,),
        ).fetchone()
    if row is None:
        raise FulfillmentError("digital-goods order or product does not exist")
    guide = get_product_usage_guide(int(row[0]), conn=conn)
    return compose_delivery_text(
        str(row[1]), item, usage_guide=guide, order_id=order_id
    )


def fulfill_inventory(order_id: str, *, sender=None, now: int | None = None) -> dict:
    """Expose one reserved code exactly once; timeout leaves it sold and replayable."""
    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    timestamp = _timestamp(now)
    payload, state, replayed = _prepare_inventory(order_id, timestamp)
    if sender is None:
        return {
            "order_id": order_id,
            "state": state,
            "payload": payload,
            "delivery_text": delivery_text_for(order_id, payload),
            "replayed": replayed,
        }
    result = _dispatch(order_id, payload, sender, state)
    result["replayed"] = replayed
    result["delivery_text"] = delivery_text_for(order_id, payload)
    return result


def _prepare_file(order_id: str, now: int, *, conn=None):
    with _database_connection(conn) as db, _atomic(db):
        order = _order_product(db, order_id)
        if order["delivery_type"] != "file_document":
            raise FulfillmentError("order is not a file-document product")
        existing = db.execute(
            "SELECT state,payload_cipher FROM goods_fulfillments WHERE order_id=?",
            (order_id,),
        ).fetchone()
        if existing is not None:
            if not existing["payload_cipher"]:
                raise FulfillmentError("fulfillment exists without an authenticated file payload")
            return _decrypt_payload(existing["payload_cipher"], as_json=True), str(existing["state"]), True
        file_id = order["file_telegram_id"]
        bot_id = order["file_bot_id"]
        if not isinstance(file_id, str) or not file_id.strip() or bot_id is None:
            raise FulfillmentError("file product requires a Telegram file id and registered bot id")
        payload = {
            "file_telegram_id": file_id,
            "file_bot_id": int(bot_id),
            "order_id": order_id,
        }
        cipher = encrypt_secret(
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            _COLUMNS_LABEL,
        )
        db.execute(
            """
            INSERT INTO goods_fulfillments(
                order_id,state,payload_cipher,exposed_at,revision
            ) VALUES(?,'ready',?,?,1)
            """,
            (order_id, cipher, now),
        )
        return payload, "ready", False


def fulfill_file(order_id: str, *, sender=None, now: int | None = None) -> dict:
    """Prepare or deliver the configured file via an optional injected sender."""
    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    timestamp = _timestamp(now)
    payload, state, replayed = _prepare_file(order_id, timestamp)
    if sender is None:
        return {
            "order_id": order_id,
            "state": state,
            "payload": payload,
            "replayed": replayed,
        }
    result = _dispatch(order_id, payload, sender, state)
    result["replayed"] = replayed
    return result


def claim_manual_order(
    order_id: str,
    operator_id: int,
    *,
    lease_seconds: int = 300,
    bot_id: int | None = None,
    now: int | None = None,
) -> dict | None:
    """Acquire a single-operator expiring claim for a manual-fulfillment order."""
    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    if isinstance(operator_id, bool) or not isinstance(operator_id, int) or operator_id <= 0:
        raise GoodsValidationError("operator_id must be a positive integer")
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, int)
        or not 1 <= lease_seconds <= 3600
    ):
        raise GoodsValidationError("lease_seconds must be between 1 and 3600")
    timestamp = _timestamp(now)
    token = f"{operator_id}.{secrets.token_urlsafe(24)}"
    with _database_connection() as db, _atomic(db):
        order = authorize_operator(db, order_id, operator_id, bot_id)
        if order["delivery_type"] != "manual_fulfill":
            raise FulfillmentError("order is not a manual-fulfillment product")
        db.execute(
            """
            INSERT OR IGNORE INTO goods_fulfillments(order_id,state,revision)
            VALUES(?,'awaiting_manual',1)
            """,
            (order_id,),
        )
        prior = db.execute("SELECT state,claim_token,lease_until FROM goods_fulfillments WHERE order_id=?",(order_id,)).fetchone()
        if (prior["state"]=="preparing" and prior["claim_token"] and prior["claim_token"].startswith(f"{operator_id}.")
                and prior["lease_until"]>timestamp):
            return {"order_id":order_id,"operator_id":operator_id,"claim_token":prior["claim_token"],
                    "lease_until":prior["lease_until"],"state":"preparing"}
        cursor = db.execute(
            """
            UPDATE goods_fulfillments
            SET state='preparing',claim_token=?,lease_until=?,revision=revision+1
            WHERE order_id=? AND (
                state='awaiting_manual'
                OR (state='preparing' AND lease_until IS NOT NULL AND lease_until<=?)
            )
            """,
            (token, timestamp + lease_seconds, order_id, timestamp),
        )
        if cursor.rowcount != 1:
            return None
        return {
            "order_id": order_id,
            "operator_id": operator_id,
            "claim_token": token,
            "lease_until": timestamp + lease_seconds,
            "state": "preparing",
        }


def complete_manual_order(
    order_id: str,
    operator_id: int,
    payload: str,
    *,
    claim_token: str,
    bot_id: int | None = None,
    now: int | None = None,
) -> dict:
    """Complete only the current unexpired operator claim and encrypt its payload."""
    order_id = str(order_id).strip()
    payload = str(payload)
    if not order_id or not payload.strip():
        raise GoodsValidationError("order_id and non-empty manual payload are required")
    if isinstance(operator_id, bool) or not isinstance(operator_id, int) or operator_id <= 0:
        raise GoodsValidationError("operator_id must be a positive integer")
    if not isinstance(claim_token, str) or not claim_token.startswith(f"{operator_id}."):
        raise ManualClaimConflict("claim token does not belong to this operator")
    timestamp = _timestamp(now)
    with _database_connection() as db, _atomic(db):
        order = authorize_operator(db, order_id, operator_id, bot_id)
        if order["delivery_type"] != "manual_fulfill":
            raise FulfillmentError("order is not a manual-fulfillment product")
        current = db.execute(
            """
            SELECT state,claim_token,lease_until,payload_cipher
            FROM goods_fulfillments WHERE order_id=?
            """,
            (order_id,),
        ).fetchone()
        if current is None:
            raise ManualClaimConflict("manual order has not been claimed")
        if current["state"] == "ready" and current["payload_cipher"]:
            stored = _decrypt_payload(current["payload_cipher"])
            if secrets.compare_digest(stored.encode("utf-8"), payload.encode("utf-8")):
                return {"order_id": order_id, "state": "ready", "replayed": True}
            raise ManualClaimConflict("manual order is already completed with a different payload")
        if (
            current["state"] != "preparing"
            or current["claim_token"] != claim_token
            or current["lease_until"] is None
            or int(current["lease_until"]) <= timestamp
        ):
            raise ManualClaimConflict("manual claim is not current or has expired")
        cipher = encrypt_secret(payload, _COLUMNS_LABEL)
        db.execute(
            """
            UPDATE goods_fulfillments
            SET state='ready',payload_cipher=?,claim_token=NULL,lease_until=NULL,
                exposed_at=?,revision=revision+1
            WHERE order_id=? AND state='preparing' AND claim_token=?
            """,
            (cipher, timestamp, order_id, claim_token),
        )
        import database
        database._insert_audit(db.cursor(),None,"","","goods_manual_completed",operator_id,"Goods operator",
                               {"order_id":order_id},"ready")
        return {"order_id": order_id, "state": "ready", "replayed": False}


def delivery_status(ctx, order_id):
    with _database_connection() as db:
        authorize_operator(db,order_id,ctx["actor_tg_id"],ctx["bot_id"])
        row=db.execute("SELECT f.state AS fulfillment_state,f.revision,d.state AS outbox_state,d.message_id "
                       "FROM goods_fulfillments f LEFT JOIN delivery_outbox d ON d.event_key=? "
                       "AND d.purpose='digital_goods' WHERE f.order_id=?",
                       (f"digital-order:{order_id}",order_id)).fetchone()
        return dict(row) if row else {"fulfillment_state":"awaiting_manual","outbox_state":None}


def resend_delivery(ctx, order_id=None, *, nonce=None, now=None):
    from confirmation_service import create_confirmation,consume_confirmation
    timestamp=_timestamp(now)
    actor,bot=ctx["actor_tg_id"],ctx["bot_id"]
    if ctx.get("chat_type")!="private" or ctx.get("chat_id")!=actor:
        raise PermissionError("resend requires the operator private chat")
    with _database_connection() as db,_atomic(db):
        if nonce:
            confirmation=db.execute("SELECT * FROM action_confirmations WHERE nonce=?",(nonce,)).fetchone()
            if confirmation is None or confirmation["action"]!="goods.resend":
                raise PermissionError("resend confirmation unavailable")
            order_id=confirmation["target_id"]
        authorize_operator(db,order_id,actor,bot)
        _healthy_payload(db,order_id)
        row=db.execute("SELECT f.*,d.id AS delivery_id,d.state AS delivery_state FROM goods_fulfillments f "
                       "JOIN delivery_outbox d ON d.event_key=? AND d.purpose='digital_goods' "
                       "WHERE f.order_id=?",(f"digital-order:{order_id}",order_id)).fetchone()
        if row is None or row["delivery_state"] not in {"sent","delivery_unknown","delivery_blocked"} or not row["payload_cipher"]:
            raise FulfillmentError("delivery is already queued or in flight")
        import hashlib
        digest=hashlib.sha256(_decrypt_payload(row["payload_cipher"]).encode()).hexdigest()
        if nonce is None:
            return create_confirmation(db,actor_tg_id=actor,bot_id=bot,action="goods.resend",target_type="order",
                                       target_id=order_id,expected_revision=row["revision"],payload={"digest":digest},now=timestamp)
        if json.loads(confirmation["payload_json"])!={"digest":digest}:
            raise FulfillmentError("stored delivery content changed")
        consume_confirmation(db,nonce=nonce,actor_tg_id=actor,bot_id=bot,action="goods.resend",
                             target_type="order",target_id=order_id,expected_revision=row["revision"],now=timestamp)
        db.execute("UPDATE goods_fulfillments SET state='ready',revision=revision+1 WHERE order_id=?",(order_id,))
        db.execute("UPDATE delivery_outbox SET state='pending',message_id=NULL,lease_token=NULL,lease_until=NULL,"
                   "next_attempt_at=0 WHERE id=?",(row["delivery_id"],))
        import database
        database._insert_audit(db.cursor(),None,"","","goods_resend_confirmed",actor,"Goods operator",
                               {"order_id":order_id},"pending")
        return {"order_id":order_id,"state":"pending"}
