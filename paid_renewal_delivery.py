"""Deliver paid VPN order notices through the registered bot and fenced outbox."""
from __future__ import annotations

import asyncio
import hmac
import time

import database
from outbox_worker import DeliveryRejected, deliver_one


def _order(conn, row):
    return conn.execute(
        "SELECT o.order_id,o.actor_tg_id,o.bot_id,o.status,o.purpose,a.id AS account_id FROM panel_operations p "
        "JOIN payment_orders o ON o.order_id=p.order_id "
        "JOIN bot_users u ON u.telegram_id=o.actor_tg_id AND u.is_blocked=0 "
        "LEFT JOIN accounts a ON a.id=p.account_id AND a.owner_tg_id=o.actor_tg_id "
        "AND a.seller_key=o.merchant_key AND a.deleted_at IS NULL "
        "WHERE p.operation_id=? AND p.kind=o.purpose AND p.kind IN ('vpn_renew','vpn_addon','vpn_buy') "
        "AND p.idempotency_key=(CASE p.kind WHEN 'vpn_addon' THEN 'paid-addon:' "
        "WHEN 'vpn_buy' THEN 'paid-purchase:' ELSE 'paid-renewal:' END)||o.order_id "
        "AND o.payment_rail IN ('card_to_card','wallet') "
        "AND ((p.state='succeeded' AND o.status='completed' "
        "AND ?='panel-operation:'||p.operation_id||':succeeded') "
        "OR (p.state='definite_failure' AND o.status IN ('closed_refunded','cancelled') "
        "AND ?='panel-operation:'||p.operation_id||':failed'))",
        (row["resource_id"], row["event_key"], row["event_key"]),
    ).fetchone()


def _allowed(conn, row):
    order = _order(conn, row)
    return (order is not None and row["thread_id"] is None
            and (row["chat_id"], row["bot_id"]) == (order["actor_tg_id"], order["bot_id"]))


def _resource(conn, row):
    order = _order(conn, row)
    if order is None:
        raise ValueError("completed renewal is unavailable")
    if order["status"] == "closed_refunded":
        return {"text": f"مبلغ سفارش {order['order_id']} به کیف پول شما نزد همان فروشنده برگشت."}
    if order["status"] == "cancelled":
        return {"text": f"سفارش {order['order_id']} انجام نشد و رزرو کیف پول آزاد شد."}
    if order["purpose"] == "vpn_buy":
        return {"text": f"حساب سفارش {order['order_id']} ساخته شد.", "account_id": order["account_id"]}
    kind = "افزونهٔ" if order["purpose"] == "vpn_addon" else "تمدید"
    return {"text": f"{kind} سفارش {order['order_id']} تکمیل شد."}


def _deliver(bot_id, send, now, limit):
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_outbox'").fetchone() is None:
            return
        selected = int(now())
        rows = conn.execute(
            "SELECT d.id FROM delivery_outbox d JOIN panel_operations p "
            "ON d.event_key='panel-operation:'||p.operation_id||':succeeded' "
            "OR d.event_key='panel-operation:'||p.operation_id||':failed' "
            "WHERE p.kind IN ('vpn_renew','vpn_addon','vpn_buy') AND "
            "p.idempotency_key=(CASE p.kind WHEN 'vpn_addon' THEN 'paid-addon:' "
            "WHEN 'vpn_buy' THEN 'paid-purchase:' ELSE 'paid-renewal:' END)||p.order_id "
            "AND d.bot_id=? AND d.purpose='panel_operation_result' AND d.resource_type='operation' "
            "AND ((d.state='pending' AND d.next_attempt_at<=?) OR (d.state='sending' AND d.lease_until<=?)) "
            "ORDER BY d.next_attempt_at,d.id LIMIT ?", (bot_id, selected, selected, limit),
        ).fetchall()
        for row in rows:
            deliver_one(conn, delivery_id=row[0], now=int(now()), authorize_delivery=_allowed,
                        resolve_resource=_resource, send=send, lease_seconds=60)


async def deliver_pending(bot, *, clock=time.time, limit=5):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import BadRequest, NetworkError

    loop = asyncio.get_running_loop()

    def send(_bot_id, token, chat_id, _thread_id, resource):
        if not hmac.compare_digest(token, bot.token):
            raise DeliveryRejected("registered bot credential does not match the running bot")
        message = {"chat_id": chat_id, "text": resource["text"]}
        if account_id := resource.get("account_id"):
            message["reply_markup"] = InlineKeyboardMarkup([[
                InlineKeyboardButton("باز کردن حساب", callback_data=f"v52:account:{account_id}"),
            ]])
        result = asyncio.run_coroutine_threadsafe(bot.send_message(**message), loop)
        try:
            return result.result(timeout=30)
        except BadRequest as exc:
            raise DeliveryRejected("Telegram rejected the renewal notice") from exc
        except (NetworkError, TimeoutError) as exc:
            result.cancel()
            raise TimeoutError("renewal notice result is unknown") from exc

    await asyncio.to_thread(_deliver, int(bot.id), send, clock, limit)
