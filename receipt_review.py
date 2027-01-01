"""Nonce-bound invoice review and bank-evidence resolution for receipt cards."""
import hashlib
import html
import json
import logging
import re
import unicodedata
import secrets
import time

import config
import database
import payment_service as payments
import receipt_file_evidence
from receipt_decision_notice import is_legacy_topup, legacy_source
from confirmation_service import create_confirmation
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


def _queued_legacy_topup(conn, receipt):
    # Unmigrated installations have neither a bot registry nor a delivery outbox.
    # Once the new schema is present, an absent registry identity must fail closed.
    return is_legacy_topup(receipt) and (
        database._table_present(conn, "bot_registry") or database._table_present(conn, "payment_orders")
    )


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
    if _queued_legacy_topup(conn, receipt):
        source = legacy_source(conn, receipt)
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


def preview(receipt_id, actor, bot_id, action, *, verified_amount=None, bank_evidence=None, destination_suffix=None, reason=None):
    if action not in {"approve", "reject"}:
        raise ValueError("تصمیم رسید نامعتبر است.")
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        receipt, owner = _authorized_receipt(conn, receipt_id, actor, bot_id)
        if receipt["status"] != "pending":
            raise payments.ReviewConflict("این رسید دیگر در انتظار تصمیم نیست.")
        if receipt.get("order_id"):
            payload = {}
            if action == "approve":
                binding, suffix = payments.review_binding(conn, receipt["id"])
                payload["binding"] = binding
                if any(v is not None for v in (verified_amount, bank_evidence, destination_suffix)):
                    from authorization_policy import current
                    current(conn, actor, root=True, bot_id=bot_id)
                    row = payments._receipt_context(conn, receipt["id"])
                    if type(verified_amount) is not int or verified_amount != row[10]:
                        raise ValueError("مبلغ با سفارش برابر نیست. رسید در انتظار بررسی می‌ماند.")
                    if destination_suffix != suffix:
                        raise ValueError("چهار رقم آخر مقصد را از گردش حساب مقصد بررسی کنید.")
                    ref = unicodedata.normalize("NFKC", bank_evidence if isinstance(bank_evidence, str) else "")
                    ref = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in ref.casefold())
                    if not re.fullmatch(r"[a-z0-9]+(?:[-_/][a-z0-9]+)*", ref) or not 8 <= len(ref) <= 200:
                        raise ValueError("شناسهٔ تراکنش گردش حساب باید ۸ تا ۲۰۰ نویسه باشد.")
                    payload.update(verified_amount=verified_amount, destination_suffix=suffix,
                                   reference_hash=hashlib.sha256(ref.encode()).hexdigest())
            confirmation = create_confirmation(
                conn, actor_tg_id=actor, bot_id=bot_id, action="receipt."+action, target_type="receipt",
                target_id=receipt["id"], expected_revision=1, payload=payload, now=now,
            )
        else:
            if verified_amount is not None or bank_evidence is not None or destination_suffix is not None:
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
        confirmation["customer_note_allowed"] = bool(receipt.get("order_id")) or _queued_legacy_topup(conn, receipt)
        if receipt.get("order_id") and action == "approve":
            from checkout_ui import receipt_reference
            from purchase_references import display

            confirmation["review_title"] = (
                f"رسید {display(receipt_reference(receipt, conn=conn))} با مبلغ {receipt['amount_toman']:,} تومان\n"
                f"کارت مقصد ثبت‌شده •••• {suffix}"
            )
        return confirmation


def resolve_amount(conn, *, receipt_id, reviewer_tg_id, bot_id, nonce, now):
    """Commit a private root attestation against the frozen invoice, never a free credit."""
    from authorization_policy import current
    with _atomic(conn):
        _authorized_receipt(conn, receipt_id, reviewer_tg_id, bot_id)
        current(conn, reviewer_tg_id, root=True, bot_id=bot_id)
        row = payments._receipt_context(conn, receipt_id)
        confirmation = conn.execute(
            "SELECT payload_json FROM action_confirmations WHERE nonce=? AND action='receipt.approve'",
            (nonce,),
        ).fetchone()
        if not confirmation or not row or row[1] != "pending" or row[8] not in {"exception", "pending_review"}:
            raise payments.ReviewConflict("not pending manual reconciliation")
        if row[8] == "exception":
            job = conn.execute(
                "SELECT result_json FROM scheduled_jobs WHERE job_key=? AND kind='payment_amount_exception' "
                "AND state='operator_review'", (f"payment-amount-exception:{receipt_id}",),
            ).fetchone()
            detail = json.loads(job[0]) if job and job[0] else {}
            if (detail.get("reason") not in {"amount_mismatch", "card_daily_limit"}
                    or detail.get("receipt_id") != receipt_id or detail.get("order_id") != row[4]
                    or detail.get("expected_toman") != row[10] or detail.get("received_toman") != row[2]):
                raise payments.ReviewConflict("unrelated or stale payment exception")
        # CP0166 SVC-46: an expired settlement with bank evidence still
        # posts (partial to debt, excess to tenant wallet) in approve.
        payload = json.loads(confirmation[0])
        binding, suffix = payments.review_binding(conn, receipt_id, posting=True)
        fingerprint = payload.get("reference_hash")
        amount = row[10]
        if (payload.get("binding") != binding or payload.get("verified_amount") != amount
                or payload.get("destination_suffix") != suffix
                or not re.fullmatch(r"[a-f0-9]{64}", fingerprint or "")):
            raise PermissionError("stale or incomplete bank review")
        inserted = conn.execute(
            "INSERT INTO receipt_bank_evidence(reference_hash,receipt_id) VALUES(?,?) ON CONFLICT DO NOTHING",
            (fingerprint, receipt_id))
        if inserted.rowcount != 1:
            raise payments.ReviewConflict("duplicate bank evidence")
        conn.execute("UPDATE payment_receipts SET amount_toman=? WHERE id=? AND status='pending'", (amount, receipt_id))
        conn.execute("UPDATE payment_orders SET status='pending_review',received_toman=0 WHERE order_id=?", (row[4],))
        result = payments._approve_order_receipt(
            conn, receipt_id=receipt_id, reviewer_tg_id=reviewer_tg_id, bot_id=bot_id, nonce=nonce, now=now,
            resolved=True,
        )
        database._insert_audit(conn.cursor(), None, "", "", "receipt_amount_resolved", reviewer_tg_id,
                               "Receipt reviewer", {"receipt_id": receipt_id, "source": "manual_statement",
                                                    "declared_amount": row[2], "verified_amount": amount,
                                                    "result": result}, result["status"])
        conn.execute("UPDATE scheduled_jobs SET state='complete' WHERE job_key=? AND state='operator_review'",
                     (f"payment-amount-exception:{receipt_id}",))
        return result


def confirm(nonce, actor, bot_id, *, note=None):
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
            result = {"status": receipt["status"]}
            if is_legacy_topup(receipt):
                result["wallet_credit"] = int(receipt["amount_toman"]) if draft["action"] == "approve" else 0
                if _queued_legacy_topup(conn, receipt):
                    from receipt_decision_notice import enqueue
                    enqueue(conn, receipt, result, actor, note)
                    result["decision_notice_queued"] = True
                else:
                    wallet = conn.execute("SELECT balance_toman FROM user_wallets WHERE user_id=?",
                                          (receipt["user_id"],)).fetchone()
                    result["wallet_balance"] = int(wallet[0]) if wallet is not None else 0
            return receipt, result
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
            result = resolve_amount(conn, **args)
        elif confirmation["action"] == "receipt.approve":
            if not payload.get("binding"):
                raise payments.ReviewConflict("stale receipt preview")
            result = payments.approve_order_receipt(conn, **args)
        elif confirmation["action"] == "receipt.reject":
            result = payments.reject_order_receipt(conn, **args)
        else:
            raise PermissionError("unsupported receipt decision")
        receipt = dict(conn.execute("SELECT * FROM payment_receipts WHERE id=?", (receipt_id,)).fetchone())
        from receipt_decision_notice import enqueue
        enqueue(conn, receipt, result, actor, note)
        return receipt, result


_NOTE_PROMPT = "receipt_decision_note_prompt"
_NOTE_VALUE = "receipt_decision_note_value"


def _decision_draft(conn, nonce, actor, bot_id):
    if nonce.startswith("l."):
        row = conn.execute(
            "SELECT receipt_id,'receipt.'||action,expires_at,consumed_at FROM legacy_receipt_confirmations "
            "WHERE nonce=? AND actor_tg_id=? AND bot_id=? AND action IN ('approve','reject')",
            (nonce, actor, bot_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT target_id,action,expires_at,consumed_at FROM action_confirmations "
            "WHERE nonce=? AND actor_tg_id=? AND bot_id=? AND target_type='receipt' "
            "AND action IN ('receipt.approve','receipt.reject')", (nonce, actor, bot_id),
        ).fetchone()
    if row is None or row[3] is not None or row[2] <= int(time.time()):
        raise payments.ReviewConflict("مهلت تصمیم گذشته یا تصمیم به این بررسی‌کننده تعلق ندارد.")
    receipt, _ = _authorized_receipt(conn, int(row[0]), actor, bot_id)
    if receipt["status"] != "pending" or (not receipt.get("order_id") and not _queued_legacy_topup(conn, receipt)):
        raise payments.ReviewConflict("این رسید دیگر در انتظار تصمیم کیف پول یا سفارش نیست.")
    return str(row[1])


async def handle_note_text(update, context):
    binding = context.user_data.get(_NOTE_PROMPT)
    if not binding:
        return False
    user, chat = update.effective_user, update.effective_chat
    bot_id = getattr(getattr(context, "bot", None), "id", None)
    nonce, actor, source_bot = binding
    if chat.type != "private" or chat.id != user.id or (actor, source_bot) != (user.id, bot_id):
        return False
    from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
    from receipt_decision_notice import normalize_note

    message = update.message
    try:
        with database.get_db() as conn:
            action = _decision_draft(conn, nonce, actor, source_bot)
        note = normalize_note(message.text)
    except (PermissionError, payments.ReviewConflict):
        context.user_data.pop(_NOTE_PROMPT, None)
        await message.reply_text("تصمیم قبلی دیگر معتبر نیست. رسید را دوباره باز کنید.")
        return True
    except ValueError as exc:
        await message.reply_text(str(exc))
        return True
    context.user_data.pop(_NOTE_PROMPT, None)
    if note.casefold() in {"لغو", "انصراف", "cancel"}:
        _cancel_decision(nonce, actor, source_bot)
        await message.reply_text("تصمیم لغو شد.")
        return True
    context.user_data[_NOTE_VALUE] = (*binding, note)
    decision = "تأیید" if action == "receipt.approve" else "رد"
    markup = Markup([[Button(f"تأیید نهایی {decision}", callback_data=CONFIRM + nonce)],
                     [Button("لغو", callback_data=CONFIRM + "cancel:" + nonce)]])
    await message.reply_text(f"یادداشت برای گیرندهٔ رسید:\n{note or 'بدون یادداشت'}",
                             reply_markup=markup, parse_mode=None)
    return True


def _cancel_decision(nonce, actor, bot_id):
    from confirmation_service import cancel_confirmation
    with database.get_db() as conn, _atomic(conn):
        _decision_draft(conn, nonce, actor, bot_id)
        if nonce.startswith("l."):
            conn.execute("UPDATE legacy_receipt_confirmations SET consumed_at=? WHERE nonce=?", (int(time.time()), nonce))
        else:
            cancel_confirmation(conn, nonce=nonce, actor_tg_id=actor, bot_id=bot_id, now=int(time.time()))


def decision_rows(nonce, label, *, allow_note):
    from telegram import InlineKeyboardButton as Button

    rows = [[Button(label, callback_data=CONFIRM + nonce)]]
    if allow_note:
        rows.extend([[Button("افزودن یادداشت", callback_data=CONFIRM + "note:" + nonce)],
                     [Button("لغو تصمیم", callback_data=CONFIRM + "cancel:" + nonce)]])
    return rows


async def handle_callback(query, user, bot, context, *, in_topic=False, data=None):
    from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
    import finance_manager
    import message_edit

    data = data if data is not None else query.data
    if data.startswith(CONFIRM):
        if in_topic:
            await query.answer("تأیید را در گفت‌وگوی خصوصی همین بات انجام دهید.", show_alert=True)
            return True
        private_chat = getattr(getattr(query, "message", None), "chat", None)
        if private_chat is not None and getattr(private_chat, "id", user.id) != user.id:
            await query.answer("تصمیم فقط در گفت‌وگوی خصوصی همین حساب مجاز است.", show_alert=True)
            return True
        value = data.removeprefix(CONFIRM)
        if value.startswith(("note:", "cancel:")):
            operation, nonce = value.split(":", 1)
            context.user_data.pop(_NOTE_PROMPT, None)
            context.user_data.pop(_NOTE_VALUE, None)
            if operation == "cancel":
                _cancel_decision(nonce, user.id, bot.id)
                await message_edit.update_body(query, text="تصمیم رسید لغو شد.", reply_markup=None)
            else:
                with database.get_db() as conn:
                    _decision_draft(conn, nonce, user.id, bot.id)
                context.user_data[_NOTE_PROMPT] = (nonce, user.id, bot.id)
                await message_edit.update_body(
                    query, text="یادداشت اختیاری را در پیام بعد بفرستید. اطلاعات بانکی و رمز وارد نکنید.",
                    reply_markup=Markup([[Button("ادامه بدون یادداشت", callback_data=CONFIRM + nonce)],
                                         [Button("لغو", callback_data=CONFIRM + "cancel:" + nonce)]]),
                )
            await query.answer()
            return True
        note = context.user_data.get(_NOTE_VALUE)
        context.user_data.pop(_NOTE_PROMPT, None)
        context.user_data.pop(_NOTE_VALUE, None)
        note = note[3] if note and note[:3] == (value, user.id, bot.id) else None
        try:
            receipt, result = confirm(value, user.id, bot.id, note=note)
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
            if not receipt.get("order_id") and not result.get("decision_notice_queued"):
                from rep_bot import build_actor_navigation_keyboard
                outcome = "تأیید شد" if receipt["status"] == "approved" else "رد شد"
                notice = f"رسید {receipt['tracking_code']} {outcome}."
                if is_legacy_topup(receipt):
                    notice += (f"\nواریز به کیف پول: {result['wallet_credit']:,} تومان"
                               f"\nماندهٔ کیف پول پس از تصمیم: {result['wallet_balance']:,} تومان")
                elif receipt["status"] == "rejected":
                    notice += f"\nعلت: {receipt['rejection_reason']}"
                await bot.send_message(chat_id=receipt["user_id"], text=notice,
                                       reply_markup=build_actor_navigation_keyboard(receipt["role"]))
        except Exception:
            logger.exception("Receipt decision saved but notification refresh failed for %s", receipt["id"])
        return True

    prefix = next((item for item in (APPROVE, REJECT, RESOLVE, DETAIL) if data.startswith(item)), None)
    if prefix is None:
        return False
    from checkout_ui import receipt_reference
    from purchase_references import display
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
    code = receipt_reference(receipt)
    title = f"رسید {display(code)} با مبلغ {receipt['amount_toman']:,} تومان\n{destination}"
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
        if not legacy:
            from authorization_policy import current
            with database.get_db() as conn:
                current(conn, user.id, root=True, bot_id=bot.id)
        action = "receipt_reject_reason" if legacy else "receipt_amount_resolution"
        context.user_data["admin_state"] = {
            "action": action, "receipt_id": receipt["id"], "ts": time.time(),
            "return_callback": detail_callback, "review_bot_id": bot.id, "review_actor_id": user.id,
        }
        instruction = ("دلیل داخلی رد را در پیام بعد وارد کنید. یادداشت مشتری در گام بعد اختیاری است." if legacy else
                       "فقط در خصوصی از گردش حساب مقصد، مبلغ تومان، چهار رقم آخر کارت مقصد و شناسهٔ تراکنش را با فاصله وارد کنید. مثال ساختگی ۲۰۰ ۱۲۳۴ ۱۲۳۴۵۶۷۸. برای خروج «لغو» را بفرستید.")
        body = f"{title}\n{warning_lines(matches)}\n{instruction}"
        markup = Markup([back])
    else:
        action = "approve" if prefix == APPROVE else "reject"
        draft = preview(receipt["id"], user.id, bot.id, action)
        matches = draft["matches"]
        if not legacy and action == "approve":
            title = draft["review_title"]
        label = "واریز را در حساب مقصد بررسی و تأیید کردم" if not legacy and action == "approve" else "تأیید تصمیم"
        rows = decision_rows(draft["nonce"], label, allow_note=draft["customer_note_allowed"])
        if not legacy:
            rows.append([Button("ثبت مبلغ و مدرک بانکی", callback_data=RESOLVE + receipt_id)])
        rows.append(back)
        markup = Markup(rows)
        decision = "تأیید" if action == "approve" else "رد"
        body = f"{title}\n{warning_lines(matches)}\nپس از بررسی حساب مقصد، تصمیم {decision} را ثبت کنید."
    from checkout_ui import reference_copy_row
    if copy := reference_copy_row("کپی کد رسید", code):
        markup = Markup([*markup.inline_keyboard, copy])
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
