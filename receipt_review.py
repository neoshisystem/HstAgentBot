"""Nonce-bound invoice review and bank-evidence resolution for receipt cards."""
import hashlib
import html
import json
import logging
import secrets
import time

import config
import database
import payment_service as payments
import receipt_file_evidence
from confirmation_service import create_confirmation
from order_service import release_order_resources
from payment_service import _atomic

logger = logging.getLogger(__name__)
APPROVE = "admin_approve_rcp_"
REJECT = "admin_reject_rcp_"
RESOLVE = "admin_resolve_rcp_"
DETAIL = "admin_detail_rcp_"
CONFIRM = "rreview:"
CALLBACKS = (APPROVE, REJECT, RESOLVE, DETAIL, CONFIRM)
WARNING = "⚠️ فایل دقیقاً یکسان در سابقهٔ مجاز پیدا شد. حساب مقصد را بررسی کنید."
LIMITATION = "تطابق یا نبود تطابق فایل، واریز را تأیید نمی‌کند. حساب مقصد همان رسید را بررسی کنید."


def _authorized_receipt(conn, receipt_id, actor, bot_id):
    row = database._receipt_row(conn.cursor(), receipt_id)
    if row is None:
        raise PermissionError("رسید در محدودهٔ دسترسی این بات و کاربر نیست.")
    receipt = dict(row)
    if receipt["user_id"] == actor:
        raise PermissionError("ثبت‌کننده نمی‌تواند رسید خودش را بررسی کند.")
    order_id = receipt.get("order_id")
    if order_id:
        source = receipt["bot_id"]
    else:
        route = conn.execute("SELECT source_bot_id FROM receipt_notification_outbox WHERE receipt_id=?",
                             (receipt["id"],)).fetchone()
        source = route[0] if route else None
    if source is None or source != bot_id:
        raise PermissionError("رسید در محدودهٔ دسترسی این بات و کاربر نیست.")
    if order_id or database._table_present(conn, "bot_registry"):
        bot = conn.execute("SELECT status FROM bot_registry WHERE bot_id=?", (source,)).fetchone()
        if (bot is not None and bot[0] != "active") or (order_id and bot is None):
            raise PermissionError("بات مبدأ برای بررسی رسید فعال نیست.")
    owner = payments.review_merchant(conn, order_id, receipt["merchant_key"]) if order_id else "root"
    if not payments._reviewer_authorized(conn, reviewer_tg_id=actor, merchant_key=owner):
        raise PermissionError("رسید در محدودهٔ دسترسی این بات و کاربر نیست.")
    return receipt, owner


def _destination(conn, receipt):
    if receipt.get("order_id"):
        attempt = conn.execute(
            "SELECT * FROM payment_attempts WHERE attempt_id=? AND order_id=? AND assigned_card_id=?",
            (receipt["payment_attempt_id"], receipt["order_id"], receipt["bank_card_id"]),
        ).fetchone()
        if attempt is not None:
            try:
                card = payments._open_attempt_result(conn, attempt)["card"]
                digits = "".join(ch for ch in card["card_number"] if ch.isdecimal())
            except (payments.PaymentError, KeyError, TypeError):
                digits = ""
            if len(digits) >= 4:
                return f"کارت مقصد ثبت‌شده •••• {digits[-4:]}"
    return "برای شناسایی حساب مقصد از دستور پرداخت همین رسید استفاده کنید."


def _matches(conn, receipt, owner, actor, bot_id):
    return receipt_file_evidence.matches(conn, receipt_id=receipt["id"], bot_id=bot_id,
                                         merchant_key=owner, root=actor == config.ADMIN_TELEGRAM_ID)


def warning_lines(matches):
    if not matches:
        return LIMITATION
    statuses = {"pending": "در انتظار", "approved": "تأییدشده", "rejected": "ردشده", "cancelled": "لغوشده"}
    lines = [WARNING]
    lines.extend(f"• {row['tracking_code'][:64]} ({statuses.get(row['status'], 'نامشخص')})" for row in matches)
    lines.append(LIMITATION)
    return "\n".join(lines)


def preview(receipt_id, actor, bot_id, action, *, verified_amount=None, bank_evidence=None, reason=None):
    if action not in {"approve", "reject"}:
        raise ValueError("تصمیم رسید نامعتبر است.")
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        receipt, owner = _authorized_receipt(conn, receipt_id, actor, bot_id)
        if receipt["status"] != "pending":
            raise payments.ReviewConflict("این رسید دیگر در انتظار تصمیم نیست.")
        if receipt.get("order_id"):
            payload = {"verified_amount": verified_amount, "bank_evidence": bank_evidence}
            confirmation = create_confirmation(
                conn, actor_tg_id=actor, bot_id=bot_id, action="receipt."+action, target_type="receipt",
                target_id=receipt["id"], expected_revision=1, payload=payload, now=now,
            )
        else:
            if verified_amount is not None or bank_evidence is not None:
                raise ValueError("حل مغایرت مبلغ فقط برای رسید سفارش پشتیبانی می‌شود.")
            if action == "reject" and (not reason or len(reason) > 500):
                raise ValueError("دلیل رد رسید لازم است.")
            nonce = "l." + secrets.token_urlsafe(18)
            conn.execute("DELETE FROM legacy_receipt_confirmations WHERE expires_at<=?", (now,))
            conn.execute(
                "INSERT INTO legacy_receipt_confirmations(nonce,receipt_id,actor_tg_id,bot_id,action,reason,expires_at) "
                "VALUES(?,?,?,?,?,?,?)", (nonce, receipt["id"], actor, bot_id, action, reason, now + config.ACTION_CONFIRMATION_TTL_SECONDS),
            )
            confirmation = {"nonce": nonce}
        confirmation["matches"] = _matches(conn, receipt, owner, actor, bot_id)
        return confirmation


def resolve_amount(conn, *, receipt_id, reviewer_tg_id, bot_id, nonce, amount, evidence, now):
    if type(amount) is not int or amount <= 0 or not isinstance(evidence, str) or not 8 <= len(evidence.strip()) <= 200:
        raise ValueError("positive bank amount and evidence reference are required")
    with _atomic(conn):
        row = payments._receipt_context(conn, receipt_id)
        if (row is None or row[1] != "pending" or row[6] != bot_id or row[8] not in {"exception", "pending_review"}
                or not payments._reviewer_authorized(conn, reviewer_tg_id=reviewer_tg_id, merchant_key=payments.review_merchant(conn, row[4], row[7]))):
            raise PermissionError("receipt is not awaiting an authorized amount decision")
        from authorization_policy import current
        current(conn, reviewer_tg_id, root=True, bot_id=bot_id)
        if reviewer_tg_id == row[3] or len("".join(evidence.split())) < 8 or not any(c.isalnum() for c in evidence):
            raise PermissionError("مرجع بانکی یا بررسی‌کننده معتبر نیست.")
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
    with database.get_db() as conn, _atomic(conn):
        if nonce.startswith("l."):
            draft = conn.execute("SELECT * FROM legacy_receipt_confirmations WHERE nonce=?", (nonce,)).fetchone()
            if draft is None or (draft["actor_tg_id"], draft["bot_id"]) != (actor, bot_id):
                raise PermissionError("تأیید به این بررسی‌کننده یا بات تعلق ندارد.")
            receipt, _ = _authorized_receipt(conn, draft["receipt_id"], actor, bot_id)
            if draft["consumed_at"] is not None or draft["expires_at"] <= now or receipt["status"] != "pending":
                raise payments.ReviewConflict("این تصمیم قبلاً ثبت شده یا مهلت آن گذشته است.")
            conn.execute("UPDATE legacy_receipt_confirmations SET consumed_at=? WHERE nonce=?", (now, nonce))
            receipt = database._review_legacy_receipt(conn, receipt, actor, "Receipt reviewer",
                                                      action=draft["action"], reason=draft["reason"])
            return receipt, {"status": receipt["status"]}
        confirmation = conn.execute("SELECT * FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if (confirmation is None or confirmation["target_type"] != "receipt"
                or confirmation["action"] not in {"receipt.approve", "receipt.reject"}
                or (confirmation["actor_tg_id"], confirmation["bot_id"]) != (actor, bot_id)):
            raise PermissionError("confirmation belongs to another reviewer or bot")
        receipt_id = int(confirmation["target_id"])
        _authorized_receipt(conn, receipt_id, actor, bot_id)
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


async def handle_callback(query, user, bot, context, *, in_topic=False, data=None):
    from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
    import finance_manager
    import message_edit

    data = data if data is not None else query.data
    if data.startswith(CONFIRM):
        if in_topic:
            await query.answer("تأیید را در گفت‌وگوی خصوصی همین بات انجام دهید.", show_alert=True)
            return True
        try:
            receipt, _ = confirm(data.removeprefix(CONFIRM), user.id, bot.id)
        except (PermissionError, payments.PaymentError, ValueError):
            await query.answer("تصمیم اجرا نشد؛ وضعیت یا مجوز جاری رسید را بررسی کنید.", show_alert=True)
            return True
        if receipt["status"] == "pending":
            markup = Markup([[Button("ثبت مبلغ و مدرک بانکی", callback_data=RESOLVE + str(receipt["id"]))]])
            body = "مبلغ نیازمند بررسی بانکی است. مبلغ واقعی و شناسهٔ مدرک را ثبت کنید."
        else:
            markup = finance_manager.build_admin_reviewed_keyboard(
                receipt["status"], receipt["user_id"], receipt["id"], order_id=receipt.get("order_id"))
            body = finance_manager.format_admin_receipt_card(receipt)
        try:
            await message_edit.update_body(query, text=body, reply_markup=markup)
        except Exception:
            logger.exception("Receipt decision saved but current card refresh failed for %s", receipt["id"])
        await query.answer("تصمیم ثبت شد.")
        try:
            import receipt_cards
            await receipt_cards.refresh(bot)
            if not receipt.get("order_id"):
                from rep_bot import build_actor_navigation_keyboard
                outcome = "تأیید شد" if receipt["status"] == "approved" else "رد شد"
                notice = f"رسید {receipt['tracking_code']} {outcome}."
                if receipt["status"] == "rejected":
                    notice += f"\nعلت: {receipt['rejection_reason']}"
                await bot.send_message(chat_id=receipt["user_id"], text=notice,
                                       reply_markup=build_actor_navigation_keyboard(receipt["role"]))
        except Exception:
            logger.exception("Receipt decision saved but notification refresh failed for %s", receipt["id"])
        return True

    prefix = next((item for item in (APPROVE, REJECT, RESOLVE, DETAIL) if data.startswith(item)), None)
    if prefix is None:
        return False
    with database.get_db() as conn:
        conn.execute("BEGIN")
        receipt, owner = _authorized_receipt(conn, data.removeprefix(prefix), user.id, bot.id)
        matches = _matches(conn, receipt, owner, user.id, bot.id)
        destination = _destination(conn, receipt)
    receipt_id = str(receipt["id"])
    pending = receipt["status"] == "pending"
    legacy = not receipt.get("order_id")
    detail_callback = DETAIL + receipt_id
    back = [Button("بازگشت به رسید", callback_data=detail_callback)]
    title = f"رسید {receipt['tracking_code']} با مبلغ {receipt['amount_toman']:,} تومان\n{destination}"
    if prefix == DETAIL or not pending:
        status = finance_manager.receipt_status_label(receipt["status"])
        body = f"{title}\nوضعیت رسید: {status}\n{warning_lines(matches)}"
        if prefix == DETAIL:
            note = str(receipt.get("receipt_note") or "ندارد")[:180]
            body += f"\nفرستنده: {receipt['user_id']}\nتوضیحات: {note}"
        if pending:
            markup = finance_manager.build_admin_receipt_review_keyboard(receipt["id"], receipt["user_id"])
        else:
            markup = finance_manager.build_admin_reviewed_keyboard(
                receipt["status"], receipt["user_id"], receipt["id"], order_id=receipt.get("order_id"))
    elif prefix == RESOLVE or (legacy and prefix == REJECT):
        if legacy and prefix == RESOLVE:
            raise ValueError("این رسید مسیر ثبت مغایرت مبلغ سفارش ندارد.")
        action = "receipt_reject_reason" if legacy else "receipt_amount_resolution"
        context.user_data["admin_state"] = {
            "action": action, "receipt_id": receipt["id"], "ts": time.time(),
            "return_callback": detail_callback, "review_bot_id": bot.id, "review_actor_id": user.id,
        }
        instruction = ("دلیل رد را در پیام بعد وارد کنید." if legacy else
                       "مبلغ واقعی بانک به تومان و شناسهٔ مدرک بانکی را با فاصله وارد کنید.")
        body = f"{title}\n{warning_lines(matches)}\n{instruction}"
        markup = Markup([back])
    else:
        action = "approve" if prefix == APPROVE else "reject"
        draft = preview(receipt["id"], user.id, bot.id, action)
        matches = draft["matches"]
        rows = [[Button("تأیید تصمیم", callback_data=CONFIRM + draft["nonce"])]]
        if not legacy:
            rows.append([Button("ثبت مبلغ و مدرک بانکی", callback_data=RESOLVE + receipt_id)])
        rows.append(back)
        markup = Markup(rows)
        decision = "تأیید" if action == "approve" else "رد"
        body = f"{title}\n{warning_lines(matches)}\nپس از بررسی حساب مقصد، تصمیم {decision} را ثبت کنید."
    if in_topic:
        try:
            await bot.send_message(chat_id=user.id, text=body, reply_markup=markup)
        except Exception:
            await query.answer("ابتدا گفت‌وگوی خصوصی همین بات را باز کنید.", show_alert=True)
            return True
        await query.answer(WARNING if matches else "بررسی رسید در گفت‌وگوی خصوصی همین بات ادامه دارد.",
                           show_alert=bool(matches))
    elif prefix == DETAIL and getattr(query.message, "reply_photo", None) is not None:
        await finance_manager.reply_with_receipt_detail(query.message, receipt, html.escape(body), reply_markup=markup)
        await query.answer()
    else:
        await message_edit.update_body(query, text=body, reply_markup=markup)
        await query.answer()
    return True
