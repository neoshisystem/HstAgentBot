"""Consume encrypted backup references using the existing fenced Telegram outbox."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import backup
from outbox_worker import DeliveryRejected, deliver_one
from report_router import primary_bot_id, route_event
from runtime_workers import run_in_thread


def _authorized(conn, row):
    if primary_bot_id(conn) != row["bot_id"]:
        return False
    destination = backup.resolve_backup_destination()
    if destination["configured"]:
        chat, thread = destination["chat_id"], destination["topic_id"]
    else:
        current = route_event({"logical_key": "backupfile"}, conn=conn)
        chat, thread = current["chat_id"], current["thread_id"]
    return (chat, thread) == (row["chat_id"], row["thread_id"])


def _resource(_conn, row):
    path = Path(json.loads(row["resource_id"])["path"])
    if not path.is_absolute() or path.is_symlink() or not path.name.endswith(".tar.gz.enc"):
        raise ValueError("encrypted archive is unavailable")
    backup.verify_backup_archive(str(path))
    return {"path": path}


def _process(bot_id, send, now, limit):
    import database

    selected_at = int(time.time()) if now is None else now
    with database.get_db() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_outbox'").fetchone():
            return []
        rows = conn.execute(
            "SELECT id FROM delivery_outbox WHERE purpose='backup_document' "
            "AND resource_type='encrypted_backup' AND bot_id=? "
            "AND ((state='pending' AND next_attempt_at<=?) OR (state='sending' AND lease_until<=?)) "
            "ORDER BY next_attempt_at,id LIMIT ?", (bot_id, selected_at, selected_at, limit)
        ).fetchall()
        return [
            deliver_one(
                conn, delivery_id=row[0], now=int(time.time()) if now is None else now,
                send=send, resolve_resource=_resource, authorize_delivery=_authorized, lease_seconds=120,
            )
            for row in rows
        ]


async def process_backup_deliveries(bot, *, now=None, limit=5):
    """Deliver due backup rows through the initialized primary bot."""
    from telegram.error import BadRequest, NetworkError

    loop = asyncio.get_running_loop()

    async def upload(chat, thread, path):
        with path.open("rb") as document:
            return await bot.send_document(chat_id=chat, message_thread_id=thread,
                                           document=document, filename=path.name)

    def send(_bot_id, _token, chat, thread, resource):
        future = asyncio.run_coroutine_threadsafe(upload(chat, thread, resource["path"]), loop)
        try:
            return future.result(timeout=90)
        except BadRequest as exc:
            raise DeliveryRejected("Telegram rejected the backup document") from exc
        except (NetworkError, TimeoutError) as exc:
            future.cancel()
            raise TimeoutError("backup upload result is unknown") from exc

    return await run_in_thread(_process, int(bot.id), send, now, limit)
