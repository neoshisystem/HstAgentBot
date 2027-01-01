"""Persist expiry warning plans and deliver them through the account seller's bot."""
import asyncio
import hmac
import time

import database
from runtime_workers import run_in_thread
from notification_service import notification_bot
from outbox_service import _atomic, enqueue_delivery
from outbox_worker import DeliveryEvidencePending, DeliveryRejected, StaleDeliveryLease, deliver_one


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
            "SELECT id,owner_tg_id,expiry_time,seller_key FROM accounts "
            "WHERE id=? AND deleted_at IS NULL", (warning["account_id"],),
        ).fetchone()
        bot = notification_bot(conn, account["seller_key"]) if account is not None else None
        if bot is None:
            return False, "no_active_seller_or_primary_bot"
        if account["owner_tg_id"] is None:
            return False, "owner_unknown"
        if account["expiry_time"] != warning["expiry_time"]:
            return False, "expiry_changed"
        reference = f'{account["id"]}:{account["expiry_time"]}:{warning["tehran_date"]}'
        enqueue_delivery(
            conn, event_key="expiry-warning:" + reference, bot_id=bot["bot_id"],
            chat_id=account["owner_tg_id"], thread_id=None, purpose=PURPOSE,
            resource_type="expiry_warning", resource_id=reference,
        )
        conn.execute(
            "UPDATE scheduled_jobs SET state='complete',lease_token=NULL,lease_until=NULL "
            "WHERE job_key=? AND state='running' AND lease_token=?",
            (warning["job_key"], warning["lease_token"]),
        )
        return True, "staged_primary_fallback" if bot["is_primary"] else "staged_seller_bot"


def stage_warning(conn, warning, *, now):
    return stage_warning_result(conn, warning, now=now)[0]


def _account(conn, claim, *, clock=time.time):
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
    from usage_monitor import unsettled, telemetry_binding, exhaustion
    bound = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account_id,)).fetchone()
    if not bound or unsettled(conn, bound):
        return None
    bot = notification_bot(conn, bound["seller_key"])
    if bot is None or bot["bot_id"] != claim["bot_id"]:
        return None
    account = conn.execute(
        "SELECT a.id,a.account_code FROM accounts a "
        "JOIN bot_users u ON u.telegram_id=a.owner_tg_id AND u.is_blocked=0 "
        "WHERE a.id=? AND a.owner_tg_id=? AND a.expiry_time=? AND a.deleted_at IS NULL",
        (account_id, claim["chat_id"], expiry),
    ).fetchone()
    if not account:
        return None
    hint = conn.execute("SELECT * FROM service_telemetry WHERE account_id=?", (account_id,)).fetchone()
    if hint:
        import json
        from scheduler_service import tehran_period
        state = json.loads(hint["state_json"])
        now = int(clock())
        if hint["binding"] != telemetry_binding(bound):
            return None
        expected_expiry = expiry//1000 if expiry > 100000000000 else expiry
        if (hint["observed_at"] < now-300 and expected_expiry > now
                and day == tehran_period(now)[0]):
            # Wait for the existing monitor to refresh; never send using a
            # stale hint or reopen a terminal/ambiguous Telegram delivery.
            raise DeliveryEvidencePending("stale expiry evidence")
        if (not now-300 <= hint["observed_at"] <= now
                or state.get("time_mode") != "dated" or state.get("enabled") is not True
                or state.get("expires_at") != expected_expiry
                or exhaustion(state, now) or state["expires_at"] <= now):
            return None
    return account


def _resource(conn, claim, *, clock=time.time):
    account = _account(conn, claim, clock=clock)
    if account is None:
        raise DeliveryRejected("expiry warning access changed")
    if claim["purpose"] == "operational_report":
        return account
    label = " ".join(str(account["account_code"] or "").split())[:64]
    service = f"سرویس {label}" if label else "سرویس شما"
    if claim["purpose"] == "usage_notice":
        if claim["event_key"].startswith("ended:"):
            reason = {"both":"حجم و اعتبار زمانی", "volume":"حجم", "time":"اعتبار زمانی"}[claim["event_key"].split(":")[1]]
            return {"text": f"🔴 {reason} {service} به پایان رسید. برای بررسی، سرویس‌های من را باز کنید."}
        return {"text": f"⏳ حجم باقیماندهٔ {service} کم است. برای بررسی و افزایش حجم، سرویس‌های من را باز کنید."}
    return {"text": f"⏳ اعتبار {service} رو به پایان است. برای تمدید، سرویس‌های من را باز کنید."}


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
                    authorize_delivery=lambda db, claim: _account(db, claim, clock=clock) is not None,
                    resolve_resource=lambda db, claim: _resource(db, claim, clock=clock), send=send,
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
