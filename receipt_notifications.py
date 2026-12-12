"""Deliver receipt notifications with the exact photo bot and destination."""

import logging
from datetime import timedelta

from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter

import database
import finance_manager

logger = logging.getLogger(__name__)


def _finance_destination():
    import forum_manager

    chat_id, thread_id = forum_manager.resolve_topic_destination("pendingreceipts")
    if chat_id and int(chat_id) < 0 and thread_id and int(thread_id) > 0:
        return int(chat_id), int(thread_id)
    return None


def _primary_destination(item):
    chat_id = item["recipient_chat_id"]
    if not chat_id:
        from config import ADMIN_TELEGRAM_ID
        chat_id = database.get_setting("admin_telegram_id", default=ADMIN_TELEGRAM_ID, cast_type=int)
    if not chat_id:
        return None
    chat_id = int(chat_id)
    if chat_id > 0:
        return chat_id, None
    thread_id = int(item.get("recipient_thread_id") or 0)
    if thread_id <= 0:
        raise RuntimeError("Finance topic is missing for the stored group destination")
    return chat_id, thread_id


async def _send_card(bot, item, destination):
    chat_id, thread_id = destination
    if chat_id < 0 and (thread_id is None or thread_id <= 0):
        raise RuntimeError("Finance topic is missing for the stored group destination")
    receipt = dict(item, id=item["receipt_id"], status=item.get("status") or "pending")
    text = finance_manager.format_admin_receipt_card(
        receipt, item.get("sender_name") or "", item.get("sender_username") or "",
    )
    common = {
        "chat_id": chat_id, "message_thread_id": thread_id, "parse_mode": ParseMode.MARKDOWN,
        "reply_markup": finance_manager.build_admin_receipt_review_keyboard(
            int(item["receipt_id"]), int(item["user_id"]),
        ),
    }
    if not item.get("receipt_photo_id"):
        sent = await bot.send_message(**common, text=text)
        import receipt_cards
        receipt_cards.track(bot, item["receipt_id"], sent, is_photo=False)
        return "text_fallback"
    try:
        sent = await bot.send_photo(**common, photo=item["receipt_photo_id"], caption=text)
        import receipt_cards
        receipt_cards.track(bot, item["receipt_id"], sent, is_photo=True)
        return "photo"
    except BadRequest as error:
        detail = str(error).lower()
        if chat_id < 0 or "thread" in detail or "topic" in detail:
            raise
    except (RetryAfter, NetworkError, TimeoutError):
        raise
    except Exception:
        if chat_id < 0:
            raise
        logger.warning("Receipt photo delivery failed; trying text at the same destination")
    try:
        sent = await bot.send_message(**common, text=text + "\n\n⚠️ ارسال تصویر ناموفق بود؛ فیش در پایگاه داده ثبت است.")
        import receipt_cards
        receipt_cards.track(bot, item["receipt_id"], sent, is_photo=False)
    except (RetryAfter, NetworkError, TimeoutError):
        raise
    except Exception as error:
        raise RuntimeError("Receipt text fallback failed") from error
    return "text_fallback"


async def mirror_receipt_to_finance_topic(bot, item: dict) -> str:
    """Report the result of an explicit finance-topic copy."""
    try:
        destination = _finance_destination()
        if destination is None:
            return "unconfigured"
        await _send_card(bot, item, destination)
        return "mirrored"
    except Exception as error:
        return f"failed:{type(error).__name__}"


async def _deliver_notification(bot, item):
    primary = _primary_destination(item)
    if primary is not None and primary[0] < 0:
        # The explicit group/topic is the finance copy itself.
        return await _send_card(bot, item, primary)

    row_key = item["notification_id"], item["lease_token"]
    if item["finance_chat_id"] is not None:
        finance = item["finance_chat_id"], item["finance_thread_id"]
    else:
        finance = _finance_destination()
        if finance is not None and not database.bind_receipt_notification_finance_route(*row_key, *finance):
            raise RuntimeError("Receipt alert lease changed before finance route was recorded")
    method = item["delivery_method"]
    if method is None and (primary is not None or finance is not None):
        dm_enabled = database.get_setting("dm_alert_new_receipt", default="0", cast_type=str)
        if primary is not None and str(dm_enabled or "0").strip() == "1":
            method = await _send_card(bot, item, primary)
        else:
            method = "dm_silenced"
        if not database.checkpoint_receipt_notification_dm(*row_key, method):
            raise RuntimeError("Receipt alert lease changed before checkpoint")

    if finance is not None:
        finance_method = await _send_card(bot, item, finance)
        return finance_method if method in (None, "dm_silenced") else method
    if method in ("photo", "text_fallback"):
        return method
    raise RuntimeError("Receipt notification destination is not configured")


async def process_receipt_notification_outbox(bot, limit: int = 10, now: float | None = None) -> dict:
    """Drain receipts submitted through this application's Telegram bot."""
    bot_id = bot.id
    attempted = sent = 0
    for _ in range(max(1, int(limit))):
        item = database.claim_next_receipt_notification(bot_id=bot_id, now=now)
        if not item:
            break
        attempted += 1
        try:
            method = await _deliver_notification(bot, item)
            if database.mark_receipt_notification_sent(item["notification_id"], item["lease_token"], method):
                sent += 1
            else:
                logger.warning("Receipt notification %s lost its delivery lease", item["notification_id"])
        except Exception as error:
            try:
                retry_after = error.retry_after if isinstance(error, RetryAfter) else None
                if isinstance(retry_after, timedelta):
                    retry_after = retry_after.total_seconds()
                if not database.retry_receipt_notification(
                    item["notification_id"], item["lease_token"], str(error), now=now,
                    retry_after=retry_after,
                ):
                    logger.warning("Receipt notification %s could not be rescheduled", item["notification_id"])
            except Exception:
                logger.exception("Failed to persist retry state for receipt notification %s", item["notification_id"])
    return {"attempted": attempted, "sent": sent}
