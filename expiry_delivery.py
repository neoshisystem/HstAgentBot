"""Persist expiry warning plans and deliver them through the account seller's bot."""
import asyncio
import hmac
import time

import database
from runtime_workers import run_in_thread
from outbox_service import _atomic, enqueue_delivery
from outbox_worker import DeliveryRejected, StaleDeliveryLease, deliver_one


PURPOSE = "scheduled_expiry_warning"


def stage_warning_result(conn, warning, *, now):
    """Stage via seller bot, falling back to the primary bot (SVC-60).

    Returns (staged, reason); reason is operator-visible and secret-free.
    Quota-exhausted / on-hold (enable=0) accounts still warn: expiry is the
    renewal trigger regardless of the panel-side enable flag.
    """
    with _atomic(conn):
        job = conn.execute(
            "SELECT 1 FROM scheduled_jobs WHERE job_key=? AND state='running' AND lease_token=? AND lease_until>?",
            (warning["job_key"], warning["lease_token"], now),
        ).fetchone()
        if job is None:
            return False, "job_lease_lost"
        account = conn.execute(
            "SELECT a.id,a.owner_tg_id,a.expiry_time,b.bot_id,b.is_primary FROM accounts a "
            "JOIN bot_registry b ON b.status='active' AND ("
            "(a.seller_key='root' AND b.is_primary=1 AND b.rep_id IS NULL) "
            "OR (a.seller_key='rep:'||b.rep_id AND b.is_primary=0) "
            "OR b.is_primary=1) "
            "WHERE a.id=? AND a.deleted_at IS NULL "
            "ORDER BY CASE WHEN a.seller_key='rep:'||b.rep_id THEN 0 ELSE 1 END LIMIT 1",
            (warning["account_id"],),
        ).fetchone()
        if account is None:
            return False, "no_active_seller_or_primary_bot"
        if account["owner_tg_id"] is None:
            return False, "owner_unknown"
        if account["expiry_time"] != warning["expiry_time"]:
            return False, "expiry_changed"
        reference = f'{account["id"]}:{account["expiry_time"]}:{warning["tehran_date"]}'
        enqueue_delivery(
            conn, event_key="expiry-warning:" + reference, bot_id=account["bot_id"],
            chat_id=account["owner_tg_id"], thread_id=None, purpose=PURPOSE,
            resource_type="expiry_warning", resource_id=reference,
        )
        conn.execute(
            "UPDATE scheduled_jobs SET state='complete',lease_token=NULL,lease_until=NULL "
            "WHERE job_key=? AND state='running' AND lease_token=?",
            (warning["job_key"], warning["lease_token"]),
        )
        return True, "staged_primary_fallback" if account["is_primary"] else "staged_seller_bot"


def stage_warning(conn, warning, *, now):
    return stage_warning_result(conn, warning, now=now)[0]


def _account(conn, claim):
    if claim["purpose"] == "operational_report":
        from operational_reporting import notice
        return notice(conn, claim)
    if claim["purpose"] == "usage_notice":
        from usage_monitor import notice_account
        return notice_account(conn, claim)
    try:
        account_id, expiry, day = claim["resource_id"].split(":")
        account_id, expiry = int(account_id), int(expiry)
    except (ValueError, AttributeError):
        return None
    if (claim["purpose"] != PURPOSE or claim["resource_type"] != "expiry_warning"
            or claim["thread_id"] is not None or claim["event_key"] != "expiry-warning:" + claim["resource_id"]):
        return None
    return conn.execute(
        "SELECT a.id FROM accounts a JOIN bot_registry b ON b.bot_id=? AND b.status='active' "
        "JOIN bot_users u ON u.telegram_id=a.owner_tg_id AND u.is_blocked=0 "
        "WHERE a.id=? AND a.owner_tg_id=? AND a.expiry_time=? AND a.deleted_at IS NULL "
        "AND ((a.seller_key='root' AND b.is_primary=1 AND b.rep_id IS NULL) "
        "OR (a.seller_key='rep:'||b.rep_id AND b.is_primary=0) OR b.is_primary=1)",
        (claim["bot_id"], account_id, claim["chat_id"], expiry),
    ).fetchone()


def _resource(conn, claim):
    account = _account(conn, claim)
    if account is None:
        raise DeliveryRejected("expiry warning access changed")
    if claim["purpose"] == "operational_report":
        return account
    if claim["purpose"] == "usage_notice":
        return {"text": "⏳ حجم باقیماندهٔ سرویس شما کم است. برای بررسی و افزایش حجم، سرویس‌های من را باز کنید."}
    return {"text": "⏳ اعتبار سرویس شما رو به پایان است. برای تمدید، سرویس‌های من را باز کنید."}


def _deliver(bot_id, send, clock, limit):
    with database.get_db() as conn:
        rows = conn.execute(
            "SELECT id FROM delivery_outbox WHERE bot_id=? AND purpose IN (?, 'usage_notice', 'operational_report') "
            "AND ((state='pending' AND next_attempt_at<=?) OR (state='sending' AND lease_until<=?)) "
            "ORDER BY next_attempt_at,id LIMIT ?", (bot_id, PURPOSE, int(clock()), int(clock()), limit),
        ).fetchall()
        for row in rows:
            try:
                deliver_one(
                    conn, delivery_id=row[0], now=int(clock()), clock=clock, lease_seconds=60,
                    authorize_delivery=lambda db, claim: _account(db, claim) is not None,
                    resolve_resource=_resource, send=send,
                )
            except StaleDeliveryLease:
                continue


async def deliver_pending(bot, *, clock=time.time, limit=10):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import BadRequest, NetworkError, RetryAfter
    loop = asyncio.get_running_loop()

    def send(bot_id, token, chat_id, thread_id, resource):
        if not hmac.compare_digest(token, bot.token):
            raise DeliveryRejected("registered bot credential changed")
        future = asyncio.run_coroutine_threadsafe(bot.send_message(
            chat_id=chat_id, text=resource["text"], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("مدیریت" if resource.get("admin_report") else "سرویس‌های من", callback_data="v52:home:admin" if resource.get("admin_report") else "user:services")],
                [InlineKeyboardButton("خانه", callback_data="v52:home:admin" if resource.get("admin_report") else "v52:home:user")],
            ]),
        ), loop)
        try:
            return future.result(timeout=30)
        except RetryAfter:
            raise
        except BadRequest as error:
            raise DeliveryRejected("expiry warning rejected") from error
        except (NetworkError, TimeoutError) as error:
            future.cancel()
            raise TimeoutError("expiry warning outcome unknown") from error

    await run_in_thread(_deliver, int(bot.id), send, clock, limit)
