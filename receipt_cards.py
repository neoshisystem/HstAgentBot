"""Track receipt card copies and refresh their terminal status with the issuing bot."""
import database
import logging
import sqlite3
import time

logger = logging.getLogger(__name__)
import finance_manager
from telegram.constants import ParseMode


def track(bot, receipt_id, message, *, is_photo):
    bot_id, message_id = getattr(bot, "id", None), getattr(message, "message_id", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if not all(type(value) is int and value != 0 for value in (bot_id, message_id, chat_id)):
        return
    try:
        with database.get_db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO receipt_message_copies(receipt_id,bot_id,chat_id,message_id,is_photo) "
                "VALUES(?,?,?,?,?)", (receipt_id, bot_id, chat_id, message_id, int(is_photo)),
            )
    except sqlite3.Error:
        logger.exception("Receipt card copy could not be recorded for receipt %s", receipt_id)



async def refresh(bot, limit=20):
    with database.get_db() as conn:
        rows = conn.execute(
            "SELECT c.*,r.status FROM receipt_message_copies c JOIN payment_receipts r ON r.id=c.receipt_id "
            "WHERE c.bot_id=? AND r.status IN ('approved','rejected') AND c.displayed_status<>r.status "
            "ORDER BY c.last_attempt_at,c.receipt_id,c.message_id LIMIT ?", (bot.id, limit),
        ).fetchall()
    for row in rows:
        with database.get_db() as conn:
            conn.execute(
                "UPDATE receipt_message_copies SET last_attempt_at=? WHERE bot_id=? AND chat_id=? AND message_id=?",
                (time.time_ns(), bot.id, row["chat_id"], row["message_id"]),
            )
        receipt = database.get_payment_receipt(row["receipt_id"])
        body = finance_manager.format_admin_receipt_card(receipt)
        kwargs = dict(chat_id=row["chat_id"], message_id=row["message_id"], parse_mode=ParseMode.MARKDOWN,
                      reply_markup=finance_manager.build_admin_reviewed_keyboard(receipt["status"], receipt["user_id"], receipt["id"], order_id=receipt.get("order_id")))
        try:
            if row["is_photo"]:
                await bot.edit_message_caption(caption=body, **kwargs)
            else:
                await bot.edit_message_text(text=body, **kwargs)
        except Exception as error:
            if "message is not modified" not in str(error).casefold():
                continue
        with database.get_db() as conn:
            conn.execute(
                "UPDATE receipt_message_copies SET displayed_status=? WHERE bot_id=? AND chat_id=? AND message_id=?",
                (receipt["status"], bot.id, row["chat_id"], row["message_id"]),
            )
