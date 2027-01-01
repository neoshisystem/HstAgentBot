"""Deliver terminal panel operation notices through their registered bot."""
from __future__ import annotations

import asyncio
import hmac
import json
from html import escape
from io import BytesIO
import time

import database
from runtime_workers import run_in_thread
from access_service import _actor, _authorize_row
from outbox_worker import DeliveryRejected, StaleDeliveryLease, deliver_one


_PURPOSE = "panel_operation_result"
_AUDIENCE_PURPOSE = "order_audience_notice"
_OUTCOMES = {"succeeded": "succeeded", "definite_failure": "failed"}
_ORDER_STATES = {
    "succeeded": {"completed"},
    "definite_failure": {"cancelled", "closed_refunded", "exception"},
}


def _audience_notice(conn, row):
    """SVC-10 seller/parent/root notice; re-authorized, config-free."""
    if row["thread_id"] is not None or row["purpose"] != _AUDIENCE_PURPOSE or row["resource_type"] != "order":
        return None
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (row["resource_id"],)).fetchone()
    if order is None:
        return None
    if row["event_key"] == f"reservation-cancel:{order['order_id']}":
        from authorization_policy import current
        from checkout_ui import display_reference
        if (order["bot_id"] != row["bot_id"] or order["purpose"] != "vpn_renew"
                or order["status"] not in ("closed_refunded", "cancelled")
                or not conn.execute("SELECT 1 FROM reserved_packages r JOIN accounts a ON a.id=r.account_id "
                                    "WHERE r.order_id=? AND r.status='cancelled' AND ? IN (?,a.owner_tg_id)",
                                    (order["order_id"], row["chat_id"], order["actor_tg_id"])).fetchone()):
            return None
        try:
            current(conn, row["chat_id"], bot_id=row["bot_id"])
        except PermissionError:
            return None
        ref = display_reference("S", order["order_id"], conn=conn)
        return {"text": f"رزرو سفارش {ref} لغو شد. سرویس فعال تغییر نکرد."}
    parts = str(row["event_key"]).split(":")
    if len(parts) != 4 or parts[0] != "order-audience" or parts[1] != str(order["order_id"]):
        return None
    outcome, audience = parts[2], parts[3]
    if outcome not in {"completed", "failed", "exception"} or audience not in {"seller", "parent_stats", "root_failure"}:
        return None
    if outcome == "completed" and order["status"] != "completed":
        return None
    if outcome in {"failed", "exception"} and order["status"] not in {"cancelled", "closed_refunded", "exception"}:
        return None
    from checkout_ui import _actor_order_audience, _ORDER_PURPOSES_FA, _label_fa
    ctx = {"actor_tg_id": int(row["chat_id"]), "chat_id": int(row["chat_id"]),
           "chat_type": "private", "bot_id": int(row["bot_id"])}
    if _actor_order_audience(conn, ctx, order) != audience:
        return None
    purpose = _label_fa(order["purpose"], _ORDER_PURPOSES_FA)
    from checkout_ui import display_reference

    reference = display_reference("S", order["order_id"], conn=conn)
    if audience == "parent_stats":
        text = f"آمار فروش زیرمجموعه: {purpose} · سفارش {reference} · نتیجه: {'تکمیل شده' if outcome=='completed' else 'نیازمند پیگیری'}"
    elif audience == "root_failure":
        text = f"خطای سفارش {reference} ({purpose}) نیازمند پیگیری مدیر اصلی است."
    else:
        text = f"فروش شما: {purpose} · سفارش {reference} · مبلغ {int(order['amount_toman']):,} تومان · نتیجه: {'تکمیل شده' if outcome=='completed' else 'انجام نشد/نیازمند پیگیری'}"
    return {"text": text + "\nکانفیگ و اطلاعات حساب مشتری در این اعلان ارسال نمی‌شود."}


def _purchase_account(conn, operation, order, recipient, *, beneficiary=False):
    from authorization_policy import current
    from checkout_identity import accepted_purchase_identity
    from quote_service import QuoteError, _bot_context

    try:
        identity = accepted_purchase_identity(conn, order)
        if order["merchant_key"] != _bot_context(conn, order["bot_id"])["merchant_key"]:
            return None
        current(conn, recipient, bot_id=order["bot_id"])
    except (QuoteError, PermissionError):
        return None
    if recipient != identity["owner"] or (beneficiary and recipient == identity["payer"]):
        return None
    account = conn.execute(
        "SELECT * FROM accounts WHERE id=? AND panel_id=? AND owner_tg_id=? "
        "AND seller_key=? AND rep_id IS ? AND deleted_at IS NULL",
        (operation["account_id"], operation["panel_id"], recipient, identity["seller"], identity["rep"]),
    ).fetchone()
    return account["id"] if account is not None and _authorize_row(
        conn, _actor({"actor_tg_id": recipient}), account, "view_config",
    ) else None


def _beneficiary_notice(conn, row):
    operation = conn.execute(
        "SELECT * FROM panel_operations WHERE operation_id=? AND bot_id=? "
        "AND state='succeeded' AND kind='vpn_buy'", (row["resource_id"], row["bot_id"]),
    ).fetchone()
    if operation is None:
        return None
    order = conn.execute(
        "SELECT * FROM payment_orders WHERE order_id=? AND status='completed' "
        "AND bot_id=? AND actor_tg_id=? AND purpose='vpn_buy'",
        (operation["order_id"], operation["bot_id"], operation["actor_tg_id"]),
    ).fetchone()
    if order is None:
        return None
    account_id = _purchase_account(conn, operation, order, row["chat_id"], beneficiary=True)
    if account_id is None:
        return None
    from checkout_ui import display_reference

    reference = display_reference("S", order["order_id"], conn=conn)
    return {"text": f"سرویس سفارش {reference} برای حساب شما آماده است.", "account_id": account_id}


def _rotation_access(conn, row):
    """An owner gets a private retrieval button, never an inline secret."""
    import json
    from crypto_store import decrypt_secret
    from authorization_policy import current
    from rotation_service import KINDS
    record = conn.execute(
        "SELECT p.kind,p.request_cipher,p.actor_tg_id,a.id,a.seller_key,a.panel_id,a.owner_tg_id,"
        "a.acl_revision,b.is_primary,b.rep_id FROM panel_operations p JOIN accounts a "
        "ON a.id=p.account_id AND a.panel_id=p.panel_id AND a.deleted_at IS NULL "
        "JOIN bot_registry b ON b.bot_id=p.bot_id AND b.status='active' "
        "WHERE p.operation_id=? AND p.bot_id=? AND p.state='succeeded' "
        "AND p.order_id IS NULL AND a.owner_tg_id=?",
        (row["resource_id"],row["bot_id"],row["chat_id"])).fetchone()
    if not record or record["kind"] not in KINDS.values():
        return None
    merchant = "root" if record["is_primary"] else f"rep:{record['rep_id']}"
    suffix = "succeeded" if record["actor_tg_id"] == row["chat_id"] else "rotation_owner"
    if row["event_key"] != f"panel-operation:{row['resource_id']}:{suffix}" or merchant != record["seller_key"]:
        return None
    try:
        current(conn,row["chat_id"],bot_id=row["bot_id"])
        binding = json.loads(decrypt_secret(record["request_cipher"],"hstagent/columns/v1"))["request"]["binding"]
        if any(binding[k] != record[k] for k in ("owner_tg_id","panel_id","seller_key","acl_revision")):
            return None
    except (ValueError, TypeError, KeyError, PermissionError):
        return None
    from account_actions_ui import _action_label
    return {"text": _action_label(record["kind"]) + " تأیید شد. دسترسی تازه را از کارت سرویس بگیرید.",
            "account_id":record["id"]}


def _notice(conn, row):
    if row["thread_id"] is not None or row["purpose"] != _PURPOSE or row["resource_type"] != "operation":
        return None
    if row["event_key"] == f"panel-operation:{row['resource_id']}:beneficiary":
        return _beneficiary_notice(conn, row)
    if row["event_key"] == f"panel-operation:{row['resource_id']}:reservation_owner":
        account = conn.execute(
            "SELECT a.*, b.is_primary, b.rep_id AS bot_rep FROM panel_operations p JOIN accounts a "
            "ON a.id=p.account_id AND p.panel_id=a.panel_id JOIN bot_registry b ON b.bot_id=p.bot_id "
            "JOIN bot_users u ON u.telegram_id=a.owner_tg_id WHERE p.operation_id=? AND p.bot_id=? "
            "AND a.owner_tg_id=? AND a.deleted_at IS NULL AND b.status='active' AND u.is_blocked=0 "
            "AND p.state='succeeded' AND p.kind='renew_client' AND p.idempotency_key LIKE 'reservation:%'",
            (row["resource_id"], row["bot_id"], row["chat_id"])).fetchone()
        if not account or (not account["is_primary"] and (not account["bot_rep"]
                or not database.account_in_tenant(dict(account), account["bot_rep"]))):
            return None
        from authorization_policy import current
        try:
            current(conn, row["chat_id"], bot_id=row["bot_id"])
        except PermissionError:
            return None
        return {"account_id": account["id"], "text": "✅ بستهٔ رزرو فعال شد. اعتبار و حجم تازه را در کارت سرویس ببینید."}
    if row["event_key"].endswith(":rotation_owner"):
        return _rotation_access(conn, row)
    operation = conn.execute(
        "SELECT p.operation_id,p.state,p.order_id,p.account_id,p.panel_id,p.kind,"
        "CASE WHEN json_valid(p.evidence_json) THEN json_extract(p.evidence_json,'$.proof') END AS proof,"
        "u.rep_id AS actor_rep_id,b.is_primary,b.rep_id AS bot_rep_id "
        "FROM panel_operations p "
        "JOIN bot_users u ON u.telegram_id=p.actor_tg_id AND u.is_blocked=0 "
        "JOIN bot_registry b ON b.bot_id=p.bot_id AND b.status='active' "
        "WHERE p.operation_id=? AND p.bot_id=? AND p.actor_tg_id=?",
        (row["resource_id"], row["bot_id"], row["chat_id"]),
    ).fetchone()
    if operation is None:
        return None
    state = operation["state"]
    unknown = state == "needs_reconciliation"
    if not unknown and state not in _OUTCOMES:
        return None
    suffix = "unknown" if unknown else _OUTCOMES[state]
    if row["event_key"] != f"panel-operation:{operation['operation_id']}:{suffix}":
        return None
    rep_id = operation["bot_rep_id"]
    if bool(operation["is_primary"]) != (rep_id is None):
        return None
    merchant = "root" if rep_id is None else f"rep:{rep_id}"
    if operation["order_id"] is None:
        account = conn.execute(
            "SELECT id,rep_id,owner_tg_id FROM accounts "
            "WHERE id=? AND panel_id=? AND seller_key=? AND deleted_at IS NULL",
            (operation["account_id"], operation["panel_id"], merchant),
        ).fetchone()
        actor = _actor({"actor_tg_id": row["chat_id"], "rep_id": operation["actor_rep_id"]})
        if not _authorize_row(conn, actor, account, "view_config"):
            return None
        if (state == "succeeded" and operation["kind"] in ("rotate_subscription_url","rotate_connection_credentials")
                and account["owner_tg_id"] == row["chat_id"]):
            return _rotation_access(conn, row)
        if unknown:
            return {"text": "عملیات حساب در حال بررسی است؛ نتیجهٔ قطعی پس از تطبیق اعلام می‌شود."}
        if state == "definite_failure":
            from panel_effects import version_guidance
            guidance = version_guidance(operation["proof"])
            if guidance:
                return {"text": guidance}
        return {"text": "عملیات حساب با موفقیت انجام شد." if state == "succeeded" else "عملیات حساب انجام نشد."}

    order = conn.execute(
        "SELECT o.* FROM payment_orders o "
        "WHERE o.order_id=? AND o.bot_id=? AND o.actor_tg_id=? AND o.merchant_key=? "
        "AND o.purpose IN ('vpn_renew','vpn_addon','vpn_buy')",
        (operation["order_id"], row["bot_id"], row["chat_id"], merchant),
    ).fetchone()
    if order is None:
        return None
    from checkout_ui import display_reference

    reference = display_reference("S", order["order_id"], conn=conn)
    if unknown:
        if order["status"] != "accepted":
            return None
        return {"text": f"سفارش {reference} در حال بررسی است؛ نتیجهٔ قطعی پس از تطبیق با پنل اعلام می‌شود."}
    if order["status"] not in _ORDER_STATES[state]:
        return None
    if order["status"] == "closed_refunded":
        return {"text": f"مبلغ سفارش {reference} به کیف پول شما نزد همان فروشنده برگشت."}
    if order["status"] == "cancelled" and order["payment_rail"] == "wallet":
        return {"text": f"سفارش {reference} انجام نشد و رزرو کیف پول آزاد شد."}
    if state == "definite_failure":
        return {"text": f"عملیات سفارش {reference} انجام نشد."}
    if order["purpose"] == "vpn_buy":
        account_id = _purchase_account(conn, operation, order, row["chat_id"])
        return {"text": f"حساب سفارش {reference} ساخته شد.", "account_id": account_id}
    kind = "افزونهٔ" if order["purpose"] == "vpn_addon" else "تمدید"
    return {"text": f"{kind} سفارش {reference} تکمیل شد."}


def _resolve(conn, row):
    from receipt_decision_notice import PURPOSE, resolve
    if row["purpose"] == PURPOSE:
        return resolve(conn, row)
    if row["purpose"] == _AUDIENCE_PURPOSE:
        return _audience_notice(conn, row)
    return _notice(conn, row)


def _allowed(conn, row):
    return _resolve(conn, row) is not None


def _resource(conn, row):
    notice = _resolve(conn, row)
    if notice is None:
        raise ValueError("notice route changed")
    aid = notice.get("account_id")
    if not aid:
        return notice
    record = conn.execute(
        "SELECT a.sub_id_cipher,p.evidence_json,a.expiry_time,q.spec_json,o.created_at,"
        " p.request_cipher FROM accounts a JOIN panel_operations p ON p.account_id=a.id "
        "AND p.panel_id=a.panel_id JOIN payment_orders o ON o.order_id=p.order_id "
        "JOIN quotes q ON q.quote_id=o.quote_id AND q.bot_id=o.bot_id "
        "WHERE a.id=? AND a.owner_tg_id=? AND a.deleted_at IS NULL "
        "AND p.operation_id=? AND p.kind='vpn_buy' AND p.state='succeeded' "
        "AND p.bot_id=? AND o.bot_id=p.bot_id AND o.status='completed'",
        (aid, row["chat_id"], row["resource_id"], row["bot_id"]),
    ).fetchone()
    if not record:
        return notice
    from account_card_service import purchase_summary
    from crypto_store import decrypt_secret
    from sub_manager import get_subscription_url

    notice["text"] += "\n" + purchase_summary(record)
    notice["purchase"] = True
    pending = conn.execute(
        "SELECT 1 FROM panel_operations WHERE account_id=? AND kind='rotate_subscription_url' "
        "AND state IN ('prepared','dispatching','needs_reconciliation') LIMIT 1", (aid,),
    ).fetchone()
    if record["sub_id_cipher"] and not pending:
        sid = decrypt_secret(record["sub_id_cipher"], "hstagent/columns/v1")
        notice["url"] = get_subscription_url(sid, account_ref=aid)
    return notice


def _deliver(bot_id, send, now, limit):
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_outbox'").fetchone() is None:
            return
        selected = int(now())
        rows = conn.execute(
            "SELECT id FROM delivery_outbox WHERE bot_id=? AND ((purpose=? AND resource_type='operation') OR (purpose=? AND resource_type='order') "
            "OR (purpose='receipt_decision' AND resource_type='receipt_decision_audit')) "
            "AND ((state='pending' AND next_attempt_at<=?) OR (state='sending' AND lease_until<=?)) "
            "ORDER BY next_attempt_at,id LIMIT ?", (bot_id, _PURPOSE, _AUDIENCE_PURPOSE, selected, selected, limit),
        ).fetchall()
        for row in rows:
            try:
                deliver_one(conn, delivery_id=row[0], now=int(now()), authorize_delivery=_allowed,
                            resolve_resource=_resource, send=send, lease_seconds=60, clock=now)
            except StaleDeliveryLease:
                # The expired claim is picked up as UNKNOWN on the next cycle.
                continue


async def deliver_pending(bot, *, clock=time.time, limit=5):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import BadRequest, NetworkError, RetryAfter

    loop = asyncio.get_running_loop()

    def send(_bot_id, token, chat_id, _thread_id, resource):
        if not hmac.compare_digest(token, bot.token):
            raise DeliveryRejected("registered bot credential does not match the running bot")
        message = {"chat_id": chat_id, "text": resource["text"]}
        if account_id := resource.get("account_id"):
            message["reply_markup"] = InlineKeyboardMarkup([[
                InlineKeyboardButton("⚙️ مدیریت سرویس", callback_data=f"v52:account:{account_id}"),
            ]])
        sender = bot.send_message
        if resource.get("purchase") and account_id:
            from checkout_ui import reference_copy_row
            from config_delivery_ui import _qr_bytes, config_rows
            from qrcode.exceptions import DataOverflowError
            from ui_v52 import render_uri

            manage = [InlineKeyboardButton("⚙️ مدیریت سرویس", callback_data=f"v52:account:{account_id}")]
            rows = config_rows(account_id)
            url = resource.get("url")
            message["protect_content"] = False
            if url:
                copy = reference_copy_row("📋 کپی لینک اشتراک", url) if len(url.encode("utf-16-le")) <= 512 else []
                link = copy or [InlineKeyboardButton("لینک اشتراک", callback_data=f"v52:direct:{account_id}")]
                caption = escape(message["text"]) + "\n" + render_uri(url)
                if len(caption.encode("utf-16-le")) > 2048:
                    caption = escape(resource["text"]) + "\nلینک کامل با دکمهٔ اشتراک در دسترس است."
                try:
                    photo = _qr_bytes(url) if len(url.encode()) <= 2331 else None
                except (ValueError, DataOverflowError):
                    photo = None
                if photo:
                    sender = bot.send_photo
                    message.pop("text")
                    message.update(photo=BytesIO(photo), parse_mode="HTML",
                                   caption=caption)
                else:
                    message["text"] += "\nمتن لینک از کارت سرویس در دسترس است."
                rows = [link, *rows, manage]
            else:
                rows = [manage, *rows]
                message["text"] += "\nلینک اشتراک فعلاً در دسترس نیست."
            message["reply_markup"] = InlineKeyboardMarkup(rows)
        result = asyncio.run_coroutine_threadsafe(sender(**message), loop)
        try:
            return result.result(timeout=30)
        except RetryAfter:
            raise
        except BadRequest as exc:
            raise DeliveryRejected("Telegram rejected the renewal notice") from exc
        except (NetworkError, TimeoutError) as exc:
            result.cancel()
            raise TimeoutError("panel notice result is unknown") from exc

    await run_in_thread(_deliver, int(bot.id), send, clock, limit)
