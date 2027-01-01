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


def is_legacy_topup(receipt):
    return not receipt.get("order_id") and receipt.get("role") == "end_user"


def legacy_source(conn, receipt):
    from quote_service import _bot_context

    row = conn.execute(
        "SELECT source_bot_id FROM receipt_notification_outbox WHERE receipt_id=?", (receipt["id"],),
    ).fetchone()
    bot = row[0] if row is not None else None
    if (type(bot) is not int or bot <= 0 or receipt.get("bot_id") not in (None, bot)
            or receipt.get("merchant_key") != "root" or _bot_context(conn, bot)["merchant_key"] != "root"):
        raise PermissionError("مسیر بات اصلی برای این شارژ قدیمی قابل تأیید نیست.")
    return bot


def enqueue(conn, receipt, result, reviewer, note):
    legacy = is_legacy_topup(receipt)
    if receipt["status"] not in {"approved", "rejected"} or (not legacy and not receipt.get("order_id")):
        return
    buyer = int(receipt["user_id"])
    bot = legacy_source(conn, receipt) if legacy else int(receipt["bot_id"])
    merchant = receipt["merchant_key"]
    status = receipt["status"]
    credit = int(result.get("wallet_credit", 0)) if status == "approved" else 0
    from database import _financial_cutover_recorded
    from telegram_identity import current

    if legacy and not _financial_cutover_recorded(conn):
        cached = conn.execute("SELECT balance_toman FROM user_wallets WHERE user_id=?",
                              (current(conn, buyer),)).fetchone()
        wallet_balance = int(cached[0]) if cached is not None else 0
    else:
        wallet_balance = _wallet_balance(conn, merchant, buyer)
    snapshot = {
        "receipt": int(receipt["id"]), "bot": bot, "buyer": buyer, "merchant": merchant,
        "status": status, "amount": int(receipt["amount_toman"]), "wallet_credit": credit,
        "wallet_balance": wallet_balance, "note": normalize_note(note),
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
        match = conn.execute("SELECT * FROM payment_receipts WHERE id=?", (details["receipt"],)).fetchone()
        if match is None:
            return None
        receipt = dict(match)
        legacy = is_legacy_topup(receipt)
        if not legacy and not receipt.get("order_id"):
            return None
        bot = legacy_source(conn, receipt) if legacy else receipt["bot_id"]
        if (receipt["user_id"], bot, receipt["merchant_key"], receipt["status"],
                receipt["reviewed_by"], receipt["amount_toman"]) != (
            row["chat_id"], row["bot_id"], details["merchant"], details["status"], audit[1], details["amount"],
        ):
            return None
        if details["buyer"] != row["chat_id"] or details["bot"] != row["bot_id"]:
            return None
        if row["event_key"] != f"receipt-decision:{receipt['id']}:{receipt['status']}":
            return None
        from authorization_policy import current
        from quote_service import _bot_context

        current(conn, int(row["chat_id"]), bot_id=int(row["bot_id"]))
        if _bot_context(conn, int(row["bot_id"]))["merchant_key"] != details["merchant"]:
            return None
        status = "تأیید شد" if receipt["status"] == "approved" else "رد شد"
        from checkout_ui import receipt_reference
        from purchase_references import display

        text = (f"رسید {display(receipt_reference(receipt, conn=conn))} {status}.\nمبلغ رسید: {details['amount']:,} تومان"
                f"\nواریز به کیف پول: {details['wallet_credit']:,} تومان"
                f"\nماندهٔ کیف پول پس از تصمیم: {details['wallet_balance']:,} تومان")
        if details["note"]:
            text += f"\nیادداشت بررسی‌کننده: {details['note']}"
        return {"text": text}
    except (CryptoStoreError, PermissionError, ValueError, TypeError, KeyError):
        return None
