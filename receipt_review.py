"""Nonce-bound invoice review and bank-evidence resolution for receipt cards."""
import json
import hashlib
import time
import logging

import database
import payment_service as payments
from confirmation_service import create_confirmation
from order_service import release_order_resources
from payment_service import _atomic

logger = logging.getLogger(__name__)


def preview(receipt_id, actor, bot_id, action, *, verified_amount=None, bank_evidence=None):
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        receipt = conn.execute("SELECT * FROM payment_receipts WHERE id=?", (receipt_id,)).fetchone()
        if (receipt is None or receipt["status"] != "pending" or receipt["bot_id"] != bot_id
                or not payments._reviewer_authorized(conn, reviewer_tg_id=actor, merchant_key=payments.review_merchant(conn, receipt["order_id"], receipt["merchant_key"]))):
            raise PermissionError("receipt is outside the current reviewer or bot scope")
        payload = {"verified_amount": verified_amount, "bank_evidence": bank_evidence}
        confirmation = create_confirmation(
            conn, actor_tg_id=actor, bot_id=bot_id, action="receipt."+action, target_type="receipt",
            target_id=receipt_id, expected_revision=1, payload=payload, now=now,
        )
        confirmation["similar_receipts"] = conn.execute(
            "SELECT COUNT(*) FROM payment_receipts WHERE id<>? AND bot_id=? AND receipt_photo_id=?",
            (receipt_id, bot_id, receipt["receipt_photo_id"]),
        ).fetchone()[0]
        return confirmation


def resolve_amount(conn, *, receipt_id, reviewer_tg_id, bot_id, nonce, amount, evidence, now):
    if type(amount) is not int or amount <= 0 or not isinstance(evidence, str) or not 8 <= len(evidence.strip()) <= 200:
        raise ValueError("positive bank amount and evidence reference are required")
    with _atomic(conn):
        row = payments._receipt_context(conn, receipt_id)
        if (row is None or row[1] != "pending" or row[6] != bot_id or row[8] not in {"exception", "pending_review"}
                or not payments._reviewer_authorized(conn, reviewer_tg_id=reviewer_tg_id, merchant_key=payments.review_merchant(conn, row[4], row[7]))):
            raise PermissionError("receipt is not awaiting an authorized amount decision")
        confirmation = conn.execute("SELECT payload_json FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if confirmation is None or json.loads(confirmation[0]) != {"verified_amount": amount, "bank_evidence": evidence}:
            raise PermissionError("bank evidence does not match the confirmation")
        reference_hash = hashlib.sha256("".join(evidence.casefold().split()).encode()).hexdigest()
        conn.execute("INSERT INTO receipt_bank_evidence(reference_hash,receipt_id) VALUES(?,?)",
                     (reference_hash, receipt_id))
        conn.execute("UPDATE payment_receipts SET amount_toman=? WHERE id=? AND status='pending'", (amount, receipt_id))
        if amount == row[10] and (now < row[12] or row[9] == "wallet_topup"):
            state = "pending_review" if now < row[12] else "expired"
            conn.execute("UPDATE payment_orders SET status=?,received_toman=0 WHERE order_id=?", (state, row[4]))
            result = payments._approve_order_receipt(
                conn, receipt_id=receipt_id, reviewer_tg_id=reviewer_tg_id,
                bot_id=bot_id, nonce=nonce, now=now,
            )
        else:
            payments._consume_nonce(conn, nonce=nonce, reviewer_tg_id=reviewer_tg_id,
                                    bot_id=bot_id, action="approve", receipt_id=receipt_id, now=now)
            conn.execute("UPDATE payment_receipts SET status='approved',reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
                         (reviewer_tg_id, receipt_id))
            conn.execute("UPDATE payment_attempts SET state='succeeded',verified_at=? WHERE attempt_id=?",
                         (now, row[5]))
            payments._credit_wallet_once(conn, receipt_id=receipt_id, order_id=row[4], user_id=row[3],
                                         merchant_key=row[7], amount=amount, actor_id=reviewer_tg_id)
            conn.execute("UPDATE payment_orders SET status='closed_refunded',received_toman=?,revision=revision+1 WHERE order_id=?",
                         (amount, row[4]))
            release_order_resources(conn, order_id=row[4], now=now)
            result = {"status": "closed_refunded", "wallet_credit": amount}
        database._insert_audit(conn.cursor(), None, "", "", "receipt_amount_resolved", reviewer_tg_id,
                               "Receipt reviewer", {"receipt_id": receipt_id, "bank_evidence": evidence,
                                                    "verified_amount": amount, "result": result}, result["status"])
        conn.execute("UPDATE scheduled_jobs SET state='complete' WHERE job_key=? AND state='operator_review'",
                     (f"payment-amount-exception:{receipt_id}",))
        return result


def confirm(nonce, actor, bot_id):
    now = int(time.time())
    with database.get_db() as conn:
        confirmation = conn.execute("SELECT * FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if confirmation is None or (confirmation["actor_tg_id"], confirmation["bot_id"]) != (actor, bot_id):
            raise PermissionError("confirmation belongs to another reviewer or bot")
        receipt_id = int(confirmation["target_id"])
        payload = json.loads(confirmation["payload_json"])
        args = dict(receipt_id=receipt_id, reviewer_tg_id=actor, bot_id=bot_id, nonce=nonce, now=now)
        if payload.get("verified_amount") is not None:
            result = resolve_amount(conn, **args, amount=payload["verified_amount"], evidence=payload["bank_evidence"])
        elif confirmation["action"] == "receipt.approve":
            result = payments.approve_order_receipt(conn, **args)
        elif confirmation["action"] == "receipt.reject":
            result = payments.reject_order_receipt(conn, **args)
        else:
            raise PermissionError("unsupported receipt decision")
        receipt = dict(conn.execute("SELECT * FROM payment_receipts WHERE id=?", (receipt_id,)).fetchone())
        return receipt, result


async def handle_callback(query, user, bot, context):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import message_edit
    import finance_manager
    data = query.data
    if data.startswith("rreview:"):
        try:
            receipt, result = confirm(data.split(":", 1)[1], user.id, bot.id)
        except Exception as error:
            await query.answer(f"تصمیم اجرا نشد: {error}", show_alert=True)
            return True
        if receipt["status"] == "pending":
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                "ثبت مبلغ و مدرک بانکی", callback_data=f"admin_resolve_rcp_{receipt['id']}")]])
            body = "مبلغ نیازمند بررسی بانکی است. مبلغ واقعی و شناسهٔ مدرک را ثبت کنید."
        else:
            markup = finance_manager.build_admin_reviewed_keyboard(receipt["status"], receipt["user_id"], receipt["id"], order_id=receipt.get("order_id"))
            body = finance_manager.format_admin_receipt_card(receipt)
        try:
            await message_edit.update_body(query, text=body, reply_markup=markup)
        except Exception:
            logger.exception("Receipt decision saved but current card refresh failed for %s", receipt["id"])
        await query.answer("تصمیم ثبت شد.")
        try:
            import receipt_cards
            await receipt_cards.refresh(bot)
        except Exception:
            logger.exception("Receipt decision saved but card copies refresh failed for %s", receipt["id"])
        return True

    prefixes = ("admin_approve_rcp_", "admin_reject_rcp_", "admin_resolve_rcp_")
    prefix = next((item for item in prefixes if data.startswith(item)), None)
    if prefix is None:
        return False
    receipt = database.get_payment_receipt(data[len(prefix):])
    if receipt is None or not receipt.get("order_id"):
        return False
    if prefix == "admin_resolve_rcp_":
        # preview performs fresh reviewer and bot authorization before a draft is opened.
        preview(receipt["id"], user.id, bot.id, "approve")
        context.user_data["admin_state"] = {
            "action": "receipt_amount_resolution", "receipt_id": receipt["id"], "ts": time.time(),
            "return_callback": f"admin_detail_rcp_{receipt['id']}",
        }
        await message_edit.update_body(query, text=(
            "در گفت‌وگوی خصوصی همین بات، مبلغ واقعی بانک به تومان و شناسهٔ مدرک بانکی را با فاصله وارد کنید.\n"
            "اگر مبلغ متفاوت باشد یا مهلت سفارش خرید گذشته باشد، مبلغ تأییدشده به کیف پول همان فروشنده برمی‌گردد."
        ), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بازگشت", callback_data=f"admin_detail_rcp_{receipt['id']}")]]))
    elif receipt["status"] != "pending":
        await message_edit.update_body(query, text=finance_manager.format_admin_receipt_card(receipt),
                                       reply_markup=finance_manager.build_admin_reviewed_keyboard(receipt["status"], receipt["user_id"], receipt["id"], order_id=receipt.get("order_id")))
    else:
        action = "approve" if prefix == prefixes[0] else "reject"
        nonce = preview(receipt["id"], user.id, bot.id, action)
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("تأیید تصمیم", callback_data="rreview:"+nonce["nonce"])],
            [InlineKeyboardButton("ثبت مبلغ و مدرک بانکی", callback_data=f"admin_resolve_rcp_{receipt['id']}")],
            [InlineKeyboardButton("بازگشت", callback_data=f"admin_detail_rcp_{receipt['id']}")],
        ])
        await message_edit.update_body(query, text=(
            f"رسید {receipt['tracking_code']} با مبلغ {receipt['amount_toman']:,} تومان\n"
            f"تعداد مدارک با شناسهٔ تصویر یکسان {nonce['similar_receipts']}\n"
            f"تصمیم {'تأیید' if action=='approve' else 'رد'} را پس از تطبیق با بانک تأیید کنید."
        ), reply_markup=markup)
    await query.answer()
    return True
