"""Immutable private receipt-decision notices, delivered by the normal outbox."""
import json

from audit_service import record_audit, redact_sensitive
from crypto_store import CryptoStoreError, decrypt_secret
from financial_service import _wallet_balance
from outbox_service import enqueue_delivery

PURPOSE = "receipt_decision"
_RESOURCE = "receipt_decision_audit"
_DOMAIN = "hstagent/columns/v1"


def normalize_note(value):
    text = str(value or "").strip()
    if len(text.encode("utf-16-le")) // 2 > 300:
        raise ValueError("یادداشت حداکثر ۳۰۰ نویسه است.")
    return redact_sensitive(text)


def enqueue(conn, receipt, result, reviewer, note):
    if receipt["status"] not in {"approved", "rejected"} or not receipt.get("order_id"):
        return
    buyer = int(receipt["user_id"])
    bot = int(receipt["bot_id"])
    merchant = receipt["merchant_key"]
    status = receipt["status"]
    credit = int(result.get("wallet_credit", 0)) if status == "approved" else 0
    snapshot = {
        "receipt": int(receipt["id"]), "bot": bot, "buyer": buyer, "merchant": merchant,
        "status": status, "amount": int(receipt["amount_toman"]), "wallet_credit": credit,
        "wallet_balance": _wallet_balance(conn, merchant, buyer), "note": normalize_note(note),
    }
    audit_id = record_audit(PURPOSE, reviewer, "Receipt reviewer", details=snapshot,
                            result_status=status, connection=conn)
    enqueue_delivery(conn, event_key=f"receipt-decision:{receipt['id']}:{status}",
                     bot_id=bot, chat_id=buyer, thread_id=None, purpose=PURPOSE,
                     resource_type=_RESOURCE, resource_id=str(audit_id))


def resolve(conn, row):
    if (row["thread_id"] is not None or row["purpose"] != PURPOSE
            or row["resource_type"] != _RESOURCE):
        return None
    audit = conn.execute(
        "SELECT details_cipher,actor_id FROM audit_logs WHERE id=? AND action=?",
        (row["resource_id"], PURPOSE),
    ).fetchone()
    if not audit or not audit[0]:
        return None
    try:
        details = json.loads(decrypt_secret(audit[0], _DOMAIN))
        receipt = conn.execute(
            "SELECT id,user_id,bot_id,merchant_key,status,tracking_code,reviewed_by,amount_toman "
            "FROM payment_receipts WHERE id=? AND order_id IS NOT NULL", (details["receipt"],),
        ).fetchone()
        if receipt is None or (receipt[1], receipt[2], receipt[3], receipt[4], receipt[6], receipt[7]) != (
            row["chat_id"], row["bot_id"], details["merchant"], details["status"], audit[1], details["amount"],
        ):
            return None
        if details["buyer"] != row["chat_id"] or details["bot"] != row["bot_id"]:
            return None
        if row["event_key"] != f"receipt-decision:{receipt[0]}:{receipt[4]}":
            return None
        from authorization_policy import current
        from quote_service import _bot_context

        current(conn, int(row["chat_id"]), bot_id=int(row["bot_id"]))
        if _bot_context(conn, int(row["bot_id"]))["merchant_key"] != details["merchant"]:
            return None
        status = "تأیید شد" if receipt[4] == "approved" else "رد شد"
        text = (f"رسید {receipt[5]} {status}.\nمبلغ رسید: {details['amount']:,} تومان"
                f"\nواریز به کیف پول: {details['wallet_credit']:,} تومان"
                f"\nماندهٔ کیف پول پس از تصمیم: {details['wallet_balance']:,} تومان")
        if details["note"]:
            text += f"\nیادداشت بررسی‌کننده: {details['note']}"
        return {"text": text}
    except (CryptoStoreError, PermissionError, ValueError, TypeError, KeyError):
        return None
