"""Offline-safe activation workflow for already-paid reserved packages.

The caller obtains a prepared ticket, performs any panel request after this
function has committed, then calls finish_activation with the ticket and the
definitive external outcome. UNKNOWN deliberately keeps both persistent locks.
"""
from __future__ import annotations

import secrets
import sqlite3
import time
from typing import Any


PERSISTENT_LOCK_EXPIRY = 253402300799.0


class ReservationActivationError(ValueError):
    """A reservation, account binding, or lock state is not safe to activate."""


def ensure_schema(conn):
    if "order_id" not in {r[1] for r in conn.execute("PRAGMA table_info(reserved_packages)")}:
        conn.execute("ALTER TABLE reserved_packages ADD COLUMN order_id TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS reserved_order ON reserved_packages(order_id) WHERE order_id IS NOT NULL")
    if "account_id" in {r[1] for r in conn.execute("PRAGMA table_info(reserved_packages)")}:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS reserved_open_account ON reserved_packages(account_id) "
                     "WHERE status='pending' AND order_id IS NOT NULL")


def thresholds(conn, updates=None):
    from decimal import Decimal, InvalidOperation
    settings = dict(conn.execute("SELECT key,value FROM system_settings WHERE key IN "
                                 "('watchdog_interval_sec','reserve_trigger_gb','reserve_lead_sec')"))
    settings.update(updates or {})
    try:
        interval = int(settings.get("watchdog_interval_sec", 300))
        lead = int(settings.get("reserve_lead_sec", 600))
        gb = Decimal(settings.get("reserve_trigger_gb", "0.15"))
        if not (1 <= interval <= 86400 and interval <= lead < 2**63
                and gb.is_finite() and 0 < gb < 2**33 and int(gb * 1024**3) > 0):
            raise ValueError
        return int(gb * 1024**3), lead, interval
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValueError("حجم باید مثبت، فاصلهٔ بررسی ۱ تا ۸۶۴۰۰ ثانیه و آستانهٔ زمان حداقل برابر فاصله باشد.") from None


def due(client, now, settings):
    volume, lead, _ = settings
    if (client.time_mode != "dated" or client.quota_mode != "finite"
            or type(client.quota_bytes) is not int or client.quota_bytes <= 0
            or type(client.used_bytes) is not int or client.used_bytes < 0
            or type(client.expires_at) is not int or client.expires_at <= 0
            or type(client.enabled) is not bool):
        return None
    remaining = client.quota_bytes - client.used_bytes
    if not client.enabled and remaining > 0 and client.expires_at > now:
        return None
    return remaining <= volume or client.expires_at <= now + lead


def pending(conn, account):
    return conn.execute("SELECT * FROM reserved_packages WHERE status='pending' AND (account_id=? "
                        "OR (account_id IS NULL AND account_code=? COLLATE NOCASE AND email=? COLLATE NOCASE))",
                        (account["id"], account["account_code"], account["email"])).fetchone()


def root_exempt(conn, quote):
    import config
    aid, actor = quote["account_id"], quote["actor_tg_id"]
    return bool(quote["purpose"] == "vpn_renew" and quote["spec"].get("personal_use") is True
                and quote["spec"].get("mode") == "reserve" and quote["amount_toman"] == 0
                and not quote["price_edges"] and actor == int(config.ADMIN_TELEGRAM_ID)
                and quote["merchant_key"] == "root" and quote["spec"]["payer_tg_id"] == actor
                and conn.execute("SELECT 1 FROM accounts a JOIN bot_registry b ON b.bot_id=? "
                                 "WHERE a.id=? AND a.owner_tg_id=? AND a.seller_key='root' AND a.is_personal_use=1 "
                                 "AND a.deleted_at IS NULL AND b.is_primary=1 AND b.rep_id IS NULL AND b.status='active'",
                                 (quote["bot_id"], aid, actor)).fetchone())


def confirm_personal(conn, ctx, row, now):
    from confirmation_service import consume_confirmation
    from quote_service import load_quote_for_actor
    from order_service import create_order, _atomic
    import json
    actor, bot = ctx["actor_tg_id"], ctx["bot_id"]
    if (ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor
            or row["action"] != "renew.personal" or row["consumed_at"] is not None):
        raise PermissionError("تأیید معافیت شخصی معتبر نیست.")
    with _atomic(conn):
        qid = row["target_id"]
        quote = load_quote_for_actor(conn, qid, actor, bot, now=now)
        if not root_exempt(conn, quote) or json.loads(row["payload_json"])["quote_fingerprint"] != quote["fingerprint"]:
            raise PermissionError("مصرف شخصی تأیید نشد.")
        order = create_order(conn, quote_id=qid, actor_tg_id=actor, bot_id=bot, payment_rail="exempt", now=now)
        oid = order["order_id"]
        consume_confirmation(conn, nonce=row["nonce"], actor_tg_id=actor, bot_id=bot,
                             action="renew.personal", target_type="quote", target_id=qid,
                             expected_revision=1, operation_id=oid, now=now)
        if conn.execute("UPDATE payment_orders SET status='accepted',revision=revision+1 WHERE order_id=? "
                        "AND status='awaiting_payment' AND payment_rail='exempt' AND amount_toman=0", (oid,)).rowcount != 1:
            raise ReservationActivationError("سفارش تغییر کرده است.")
        accept(conn, conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (oid,)).fetchone(), now)
        return oid


def accept(conn, order, now, receipt_id=None):
    """Inside the existing acceptance transaction. Never schedule immediate execution."""
    if order["purpose"] != "vpn_renew":
        return False
    from quote_service import load_accepted_order_quote
    from financial_service import capture_holds
    from order_payment import valid_payment
    from order_service import _validate_account

    quote = load_accepted_order_quote(conn, order)
    spec, rail = quote["spec"], order["payment_rail"]
    if spec.get("mode") != "reserve":
        return False
    if not conn.in_transaction or spec["renewal_method"] != "reset_volume_time":
        raise ReservationActivationError("invalid reservation terms")
    _validate_account(conn, quote, order["actor_tg_id"], order["merchant_key"], rail=rail)
    account = conn.execute("SELECT * FROM accounts WHERE id=?", (quote["account_id"],)).fetchone()
    ensure_schema(conn)
    if pending(conn, account):
        raise ReservationActivationError("یک بسته در انتظار فعال‌سازی است.")
    if rail == "exempt":
        if not root_exempt(conn, quote):
            raise PermissionError("معافیت معتبر نیست.")
    elif not valid_payment(conn, order, rail, receipt_id):
        raise ReservationActivationError("پرداخت رزرو تأیید نشد.")
    elif rail == "wallet":
        capture_holds(conn, order_id=order["order_id"], actor_id=order["actor_tg_id"], now=now, complete_order=False)
    conn.execute("INSERT INTO reserved_packages(order_id,account_id,panel_id,rep_id,account_code,email,"
                 "plan_code,plan_name,gb,days,on_first_connect,charge_amount,actor_id,status) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,'pending')",
                 (order["order_id"], account["id"], account["panel_id"], account["rep_id"],
                  account["account_code"], account["email"], quote["plan_code"], spec["plan_name"],
                  spec["plan_quota_bytes"]/1024**3, spec["days"], order["amount_toman"], order["actor_tg_id"]))
    return True


def authorized_order(conn, reservation, account):
    """Validate the original obligation without repricing or requiring an unexpired quote."""
    from quote_service import load_accepted_order_quote
    from checkout_identity import validate_account_checkout
    if not dict(reservation).get("order_id"):
        return None
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (reservation["order_id"],)).fetchone()
    quote = load_accepted_order_quote(conn, order)
    spec = quote["spec"]
    if (order["status"] != "accepted" or order["purpose"] != "vpn_renew"
            or order["actor_tg_id"] != reservation["actor_id"] or order["amount_toman"] != reservation["charge_amount"]
            or quote["account_id"] != account["id"] or quote["panel_id"] != account["panel_id"]
            or spec.get("mode") != "reserve" or spec["plan_quota_bytes"] != reservation["gb"] * 1024**3
            or spec["days"] != reservation["days"] or account["rep_id"] != reservation["rep_id"]
            or (order["payment_rail"] == "exempt" and not root_exempt(conn, quote))):
        raise ReservationActivationError("reservation scope changed")
    validate_account_checkout(conn, account, quote, rail=order["payment_rail"])
    from order_payment import valid_payment
    from payment_service import approved_card_receipts
    if order["payment_rail"] == "exempt":
        if not conn.execute("SELECT 1 FROM action_confirmations WHERE actor_tg_id=? AND bot_id=? "
                            "AND action='renew.personal' AND target_id=? AND consumed_at IS NOT NULL "
                            "AND operation_id=? AND json_extract(payload_json,'$.quote_fingerprint')=?",
                            (order["actor_tg_id"], order["bot_id"], order["quote_id"],
                             order["order_id"], quote["fingerprint"])).fetchone():
            raise ReservationActivationError("personal confirmation missing")
    else:
        receipts = approved_card_receipts(conn, order) if order["payment_rail"] == "card_to_card" else []
        receipt_id = receipts[0][0] if receipts else None
        if not valid_payment(conn, order, order["payment_rail"], receipt_id, hold_state="captured"):
            raise ReservationActivationError("reservation funding mismatch")
    return order


def _positive_id(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _timestamp(now: int | None) -> int:
    value = int(time.time()) if now is None else now
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("now must be a non-negative UTC epoch-seconds integer")
    return value


def _row_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        return dict(row)
    except (TypeError, ValueError):
        keys = getattr(row, "keys", None)
        if keys is None:
            raise TypeError("SQLite connection must use sqlite3.Row row_factory")
        return {key: row[key] for key in keys()}


def _normalized(value: Any) -> str:
    return str(value or "").strip().casefold()


def prepare_activation(
    conn: sqlite3.Connection,
    account_id: int,
    reservation_id: int,
    *,
    now: int | None = None,
    requester: dict | None = None,
) -> dict[str, Any] | None:
    """Claim account then reservation locks and re-read one pending reservation.

    A clean connection is required so the transaction is fully committed before
    the caller can dispatch a panel request. Existing reservation charges are
    authoritative; this workflow never writes a debit or a second ledger row.
    Returns None when another worker owns either lock or the reservation is no
    longer pending.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    account_id = _positive_id(account_id, "account_id")
    reservation_id = _positive_id(reservation_id, "reservation_id")
    if conn.in_transaction:
        raise ReservationActivationError(
            "prepare_activation requires a clean connection; panel I/O must not run inside a transaction"
        )

    account_lock = f"account:{account_id}"
    reservation_lock = f"reservation-activation:{reservation_id}"
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS reservation_activation_claims (reservation_id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, account_token TEXT NOT NULL, reservation_token TEXT NOT NULL)")
        timestamp = _timestamp(now)
        conn.execute(
            "DELETE FROM operation_locks WHERE expires_at <= ?",
            (timestamp,),
        )

        # Keep the exact pending-row predicate from the frozen task contract.
        row = conn.execute(
            "SELECT * FROM reserved_packages WHERE id=? AND status='pending'",
            (reservation_id,),
        ).fetchone()
        reservation = _row_dict(row)
        if reservation is None:
            conn.commit()
            return None

        account = _row_dict(conn.execute(
            "SELECT * FROM accounts WHERE id=?",
            (account_id,),
        ).fetchone())
        if account is None or account.get("deleted_at") is not None:
            raise ReservationActivationError("active account binding is unavailable")
        if reservation.get("account_id") is not None and int(reservation["account_id"]) != account_id:
            raise ReservationActivationError("reservation is bound to a different account")
        if (
            _normalized(reservation.get("account_code")) != _normalized(account.get("account_code"))
            or _normalized(reservation.get("email")) != _normalized(account.get("email"))
        ):
            raise ReservationActivationError("reservation account identity does not match")

        from access_service import connection_block
        if connection_block(conn, account_id):
            conn.commit()
            return None
        authorized_order(conn, reservation, account)
        if requester is not None:
            from reservation_dispatch import authorize_manual
            if not authorize_manual(conn, requester, reservation, account):
                raise PermissionError('reservation activation permission changed')

        from operation_service import account_operation_busy
        if account_operation_busy(conn, account_id, account["account_code"], timestamp) or conn.execute(
            "SELECT 1 FROM operation_locks WHERE lock_key=?", (reservation_lock,),
        ).fetchone():
            conn.commit()
            return None

        account_token = secrets.token_hex(16)
        reservation_token = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO operation_locks(lock_key,token,expires_at) VALUES(?,?,?)",
            (account_lock, account_token, PERSISTENT_LOCK_EXPIRY),
        )
        conn.execute(
            "INSERT INTO operation_locks(lock_key,token,expires_at) VALUES(?,?,?)",
            (reservation_lock, reservation_token, PERSISTENT_LOCK_EXPIRY),
        )
        conn.execute("INSERT INTO reservation_activation_claims VALUES(?,?,?,?) ON CONFLICT(reservation_id) DO UPDATE SET account_id=excluded.account_id,account_token=excluded.account_token,reservation_token=excluded.reservation_token",
                     (reservation_id, account_id, account_token, reservation_token))
        conn.commit()
        return {
            "state": "prepared",
            "requester": requester,
            "account_id": account_id,
            "reservation_id": reservation_id,
            "lock_order": [account_lock, reservation_lock],
            "locks": [
                {"key": account_lock, "token": account_token},
                {"key": reservation_lock, "token": reservation_token},
            ],
            "reservation": reservation,
            "legacy_charge_already_recorded": True,
            "network_must_run_after_commit": True,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def finish_activation(
    conn: sqlite3.Connection,
    prepared: dict[str, Any],
    *,
    outcome: str,
    _record_readback=None,
) -> dict[str, Any]:
    """Finalize a prepared activation without charging again.

    success marks the package activated and releases both owned locks.
    definite_failure leaves it pending and releases both locks.
    unknown leaves it pending and retains both persistent locks for
    reconciliation. Replays are idempotent and cannot consume another worker's
    locks.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    if not isinstance(prepared, dict):
        raise TypeError("prepared must be the ticket returned by prepare_activation")
    account_id = _positive_id(prepared.get("account_id"), "account_id")
    reservation_id = _positive_id(prepared.get("reservation_id"), "reservation_id")
    normalized = str(outcome or "").strip().lower()
    if normalized not in {"success", "definite_failure", "unknown"}:
        raise ValueError("outcome must be success, definite_failure, or unknown")
    locks = prepared.get("locks")
    if not isinstance(locks, list) or len(locks) != 2:
        raise ValueError("prepared ticket must contain the ordered account and reservation locks")
    expected = [f"account:{account_id}", f"reservation-activation:{reservation_id}"]
    tokens: list[str] = []
    for index, item in enumerate(locks):
        if not isinstance(item, dict) or item.get("key") != expected[index]:
            raise ValueError("prepared lock order or key is invalid")
        token = item.get("token")
        if not isinstance(token, str) or len(token) < 16:
            raise ValueError("prepared lock token is invalid")
        tokens.append(token)
    if conn.in_transaction:
        raise ReservationActivationError("finish_activation requires a clean connection")

    conn.execute("BEGIN IMMEDIATE")
    try:
        current = _row_dict(conn.execute(
            "SELECT * FROM reserved_packages WHERE id=?",
            (reservation_id,),
        ).fetchone())
        if current is None:
            raise ReservationActivationError("reservation does not exist")

        owned = []
        present = []
        for key, token in zip(expected, tokens):
            row = conn.execute(
                "SELECT token FROM operation_locks WHERE lock_key=?",
                (key,),
            ).fetchone()
            present.append(row is not None)
            owned.append(row is not None and str(row[0]) == token)

        if not any(present):
            conn.commit()
            return {
                "state": "already_finalized",
                "reservation_id": reservation_id,
                "reservation_status": str(current["status"]),
                "idempotent_replay": True,
            }
        if not all(owned):
            raise ReservationActivationError("both exact persistent locks must still belong to this activation")
        if str(current["status"]) not in {"pending", "activated"}:
            raise ReservationActivationError("reservation is no longer pending or activated")

        if normalized == "unknown":
            conn.commit()
            return {
                "state": "unknown",
                "reservation_id": reservation_id,
                "reservation_status": str(current["status"]),
                "locks_retained": True,
                "ledger_debit_created": False,
            }

        if _record_readback is not None:
            _record_readback(conn)

        if normalized == "success" and str(current["status"]) == "pending":
            cursor = conn.execute(
                "UPDATE reserved_packages SET status='activated',activated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='pending'",
                (reservation_id,),
            )
            if cursor.rowcount != 1:
                raise ReservationActivationError("pending reservation changed during activation")
        elif normalized == "definite_failure" and str(current["status"]) != "pending":
            raise ReservationActivationError("a failed activation cannot reopen an activated reservation")

        from reservation_dispatch import finish_operation
        finish_operation(conn, prepared, normalized)
        if normalized == "success" and prepared.get("operation_id"):
            from operation_service import _insert_operation_notice
            op = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?",
                              (prepared["operation_id"],)).fetchone()
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            if current.get("order_id"):
                from checkout_promotions import complete_promotions
                from checkout_ui import enqueue_order_audience_notices
                order = authorized_order(conn, current, account)
                if (op["order_id"] != order["order_id"] or order["bot_id"] != op["bot_id"]
                        or order["actor_tg_id"] != op["actor_tg_id"]):
                    raise ReservationActivationError("activation order changed")
                if conn.execute("UPDATE payment_orders SET status='completed',revision=revision+1 "
                                "WHERE order_id=? AND status='accepted'", (order["order_id"],)).rowcount != 1:
                    raise ReservationActivationError("order state changed")
                if order["payment_rail"] != "exempt":
                    complete_promotions(conn, order["order_id"], now=int(time.time()))
                    enqueue_order_audience_notices(conn, order["order_id"], "completed")
            if account["owner_tg_id"]:
                _insert_operation_notice(conn, operation_id=op["operation_id"], bot_id=op["bot_id"],
                                         recipient_tg_id=account["owner_tg_id"], outcome="reservation_owner")
        elif normalized == "success" and current.get("order_id"):
            raise ReservationActivationError("paid activation requires verified operation")
        if prepared.get('requester') or prepared.get('operation_id'):
            import database
            ctx = prepared.get('requester') or {}
            actor = ctx.get('actor_tg_id')
            if actor is None:
                actor = conn.execute('SELECT actor_tg_id FROM panel_operations WHERE operation_id=?',
                                     (prepared['operation_id'],)).fetchone()[0]
            reservation=conn.execute('SELECT * FROM reserved_packages WHERE id=?',(reservation_id,)).fetchone()
            database._insert_audit(conn.cursor(),reservation['rep_id'],reservation['account_code'],reservation['email'],
                                   'activate_reservation' if normalized=='success' else 'reservation_activation_rejected',
                                   int(actor),str(ctx.get('actor_name') or 'Watchdog'),
                                   {'reservation_id':reservation_id,'operation_id':prepared.get('operation_id'),'outcome':normalized},'success')
        for key, token in zip(expected, tokens):
            cursor = conn.execute(
                "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
                (key, token),
            )
            if cursor.rowcount != 1:
                raise ReservationActivationError("could not release the exact activation lock pair")

        conn.execute('DELETE FROM reservation_activation_claims WHERE reservation_id=?', (reservation_id,))
        conn.commit()
        final_status = "activated" if normalized == "success" else "pending"
        return {
            "state": normalized,
            "reservation_id": reservation_id,
            "reservation_status": final_status,
            "locks_retained": False,
            "ledger_debit_created": False,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
