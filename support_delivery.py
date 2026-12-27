"""Reference-backed support notices, with fresh routing and private abuse delivery."""
from __future__ import annotations

import asyncio
import hmac
import json
import time
from datetime import datetime, timezone

import database
import forum_manager
import support_service as support
from crypto_store import decrypt_secret
from outbox_service import _atomic, enqueue_delivery
from outbox_worker import DeliveryRejected, StaleDeliveryLease, deliver_one
from runtime_workers import run_in_thread

PURPOSES = ('support_ticket_created', 'support_root_forum', 'support_root_dm', 'abuse_report', 'support_reply')

ALERT_PURPOSE = 'support_terminal_alert'
TERMINAL = ('delivery_unknown', 'delivery_blocked')
ALERT_REASONS = {
    'lease_expired': 'مهلت ارسال پایان یافته است',
    'send_timeout_effect_unknown': 'پاسخ قطعی از تلگرام دریافت نشد',
    'send_result_missing_message_id': 'شناسه پیام تأیید نشد',
    'acl_revoked': 'مجوز مسیر ارسال تأیید نشد',
    'telegram_forbidden': 'تلگرام اجازه ارسال نداد',
    'telegram_delivery_rejected': 'تلگرام ارسال را رد کرد',
}


def _stage_terminal_alerts(conn, bot_id, now, limit):
    # Scan durable terminal records, including claim-time failures and work
    # committed by a prior process. Alerts are never themselves incident sources.
    with _atomic(conn):
        root = support._root_id()
        if not root or _primary(conn) != bot_id:
            return
        rows = conn.execute(
            "SELECT d.id,d.bot_id,d.state FROM delivery_outbox d "
            "WHERE d.purpose IN (?,?,?,?,?) AND d.state IN (?,?) "
            "AND NOT EXISTS (SELECT 1 FROM delivery_outbox a WHERE a.purpose=? "
            "AND a.event_key='support-terminal:'||d.bot_id||':'||d.id||':'||d.state) "
            "ORDER BY d.id LIMIT ?",
            (*PURPOSES, *TERMINAL, ALERT_PURPOSE, limit),
        ).fetchall()
        for row in rows:
            key = f"support-terminal:{row['bot_id']}:{row['id']}:{row['state']}"
            enqueue_delivery(conn, event_key=key, bot_id=bot_id, chat_id=root,
                             thread_id=None, purpose=ALERT_PURPOSE, resource_type=ALERT_PURPOSE,
                             resource_id=f"{key}:{now}")


def _terminal_alert_resource(conn, row):
    if (row['resource_type'] != ALERT_PURPOSE or row['thread_id'] is not None
            or int(row['bot_id']) != _primary(conn) or int(row['chat_id']) != support._root_id()):
        return None
    parts = str(row['resource_id']).split(':')
    if len(parts) != 5 or parts[0] != 'support-terminal' or ':'.join(parts[:4]) != row['event_key']:
        return None
    _, origin_bot, delivery_id, state, observed = parts
    if (state not in TERMINAL or any(not value.isascii() or not value.isdecimal() or len(value) > 18
                                    for value in (origin_bot, delivery_id, observed))
            or int(observed) > 253402300799):
        return None
    source = conn.execute(
        'SELECT last_error_code FROM delivery_outbox WHERE id=? AND bot_id=? AND state=? '
        'AND purpose IN (?,?,?,?,?)', (int(delivery_id), int(origin_bot), state, *PURPOSES),
    ).fetchone()
    if source is None:
        return None
    reason = ALERT_REASONS.get(source['last_error_code'], 'ارسال نیازمند بررسی اپراتور است')
    state_label = 'نتیجه نامعلوم' if state == 'delivery_unknown' else 'ارسال مسدود'
    timestamp = datetime.fromtimestamp(int(observed), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    return {'text': f'هشدار تحویل پشتیبانی #{delivery_id}\nوضعیت: {state_label}\nعلت: {reason}\nزمان مشاهده: {timestamp}'}


def _setting(conn, key):
    row = conn.execute('SELECT value FROM system_settings WHERE key=?', (key,)).fetchone()
    return str(row[0] or '') if row else ''


def _primary(conn):
    row = conn.execute("SELECT bot_id FROM bot_registry WHERE is_primary=1 AND rep_id IS NULL AND status='active' ORDER BY bot_id LIMIT 1").fetchone()
    return int(row[0]) if row else None


def _operator_event(conn, row, ticket):
    tid = str(ticket['ticket_id'])
    key = row['event_key']
    if key == f'support-created:{tid}':
        return 'تیکت جدید'
    if key == f'support-escalated:{tid}' and ticket['assigned_key'] == 'root':
        return 'تیکت ارجاع‌شده'
    prefix = f'support-updated:{tid}:'
    if key.startswith(prefix):
        message = conn.execute("SELECT actor_tg_id,visibility FROM support_messages WHERE id=? AND ticket_id=?",
                               (key[len(prefix):], tid)).fetchone()
        if message and message['actor_tg_id'] == ticket['sender_tg_id'] and message['visibility'] == 'customer':
            return 'پیام تازهٔ تیکت'
    return None


def _prepare_root_routes(conn, limit, now):
    # Turn the durable creation event into the forum delivery atomically with
    # its optional DM copy. Missing forum configuration leaves the event pending.
    with _atomic(conn):
        rows = conn.execute("SELECT * FROM delivery_outbox WHERE purpose='support_ticket_created' AND state='pending' AND next_attempt_at<=? ORDER BY next_attempt_at,id LIMIT ?", (now, limit)).fetchall()
        for row in rows:
            try:
                ticket_id = decrypt_secret(row['resource_id'], 'hstagent/columns/v1')
            except Exception:
                continue  # the shared claim engine records authentication failure
            ticket = conn.execute('SELECT * FROM support_tickets WHERE ticket_id=?', (ticket_id,)).fetchone()
            if ticket is None or ticket['assigned_key'] != 'root' or ticket['ticket_type'] == 'abuse_report':
                continue
            # Do not reinterpret stale seller work as a new Root event.
            if int(row['chat_id']) != support._root_id():
                continue
            if row['resource_type'] != 'support_ticket' or not _operator_event(conn, row, ticket) or row['thread_id'] is not None:
                continue
            primary = _primary(conn)
            if not primary:
                continue
            if _setting(conn, 'dm_alert_new_ticket').strip() == '1':
                enqueue_delivery(conn, event_key=row['event_key'], bot_id=primary,
                                 chat_id=support._root_id(), thread_id=None,
                                 purpose='support_root_dm', resource_type='support_ticket', resource_id=ticket_id)
            chat, thread = forum_manager.resolve_topic_destination('supportreport', conn=conn)
            if chat and thread:
                conn.execute("UPDATE delivery_outbox SET purpose='support_root_forum',bot_id=?,chat_id=?,thread_id=? WHERE id=? AND state='pending'",
                             (primary, chat, thread, row['id']))
            else:
                conn.execute('UPDATE delivery_outbox SET next_attempt_at=? WHERE id=?', (now + 30, row['id']))


def _resource(conn, row):
    purpose = row['purpose']
    if purpose == ALERT_PURPOSE:
        return _terminal_alert_resource(conn, row)
    if purpose not in PURPOSES:
        return None
    if purpose == 'support_reply':
        if row['resource_type'] != 'support_message' or row['thread_id'] is not None:
            return None
        from authorization_policy import current

        reference = str(row["resource_id"])
        proof = None
        if reference.isdecimal() and len(reference) <= 18:
            message_id = int(reference)
        else:
            try:
                proof = json.loads(reference)
            except ValueError:
                return None
            if (not isinstance(proof, list) or len(proof) != 4 or proof[0] != "r1"
                    or type(proof[1]) is not int or not 0 < proof[1] < 2**63
                    or not isinstance(proof[2], str) or not isinstance(proof[3], str)):
                return None
            message_id = proof[1]
        message = conn.execute('SELECT * FROM support_messages WHERE id=?', (message_id,)).fetchone()
        if message is None or message['visibility'] != 'customer':
            return None
        ticket = conn.execute('SELECT * FROM support_tickets WHERE ticket_id=?', (message['ticket_id'],)).fetchone()
        if ticket is None or int(ticket['bot_id']) != int(row['bot_id']) or int(ticket['sender_tg_id']) != int(row['chat_id']):
            return None
        abuse = ticket['ticket_type'] == 'abuse_report'
        writer, recipient = int(message['actor_tg_id']), int(row['chat_id'])
        prefix = 'abuse-customer-reply' if abuse else 'support-reply'
        if row['event_key'] != f"{prefix}:{ticket['ticket_id']}:{message_id}":
            return None
        try:
            current(conn, writer)
            current(conn, recipient, bot_id=None if abuse else int(row['bot_id']))
        except PermissionError:
            return None
        if not conn.execute('SELECT 1 FROM bot_users WHERE telegram_id=?', (recipient,)).fetchone():
            return None
        if abuse:
            if writer != support._root_id() or support._rep_ids_for_actor(conn, recipient):
                return None
        else:
            # Old ordinary references lack proof of who was entitled to write.
            if proof is None or not hmac.compare_digest(proof[3], support.reply_delivery_digest(ticket, message)):
                return None
            issued_as = proof[2]
            if issued_as == 'root':
                if writer != support._root_id():
                    return None
            elif (not issued_as.startswith('rep:')
                  or not issued_as[4:].isascii() or not issued_as[4:].isdecimal()
                  or int(issued_as[4:]) not in support._rep_ids_for_actor(conn, writer)):
                return None
        decoded = support._decode_message(message, int(row['bot_id']))
        from support_ui import split_ticket_text

        header = f"پاسخ پرونده #{ticket['ticket_id']}\n"
        if decoded['attachment_reupload_required']:
            header += 'پیوست باید در بات مبدأ مشاهده یا دوباره بارگذاری شود.\n'
        body = decoded['body']
        limit = 900 if decoded['attachment_file_id'] else 3300
        callback = f"v52:ticket:{ticket['ticket_id']}" if not abuse else None
        if len((header + body).encode('utf-16-le')) // 2 > limit:
            guidance = "\nاین بخش گزیدهٔ پاسخ است. متن کامل را در گفت‌وگوی خصوصی باز کنید."
            remaining = limit - len((header + guidance).encode('utf-16-le')) // 2
            body = split_ticket_text(body, remaining)[0] + guidance
            callback = f"v52:tickettext:{message_id}:1"
        resource = {'text': header + body, 'callback': callback}
        if decoded['attachment_file_id']:
            resource.update(file_id=decoded['attachment_file_id'], file_bot_id=decoded['attachment_bot_id'])
        return resource
    if row['resource_type'] != 'support_ticket':
        return None
    ticket = conn.execute('SELECT * FROM support_tickets WHERE ticket_id=?', (row['resource_id'],)).fetchone()
    if ticket is None:
        return None
    tid = ticket['ticket_id']
    abuse = ticket['ticket_type'] == 'abuse_report'
    if abuse:
        if purpose != 'abuse_report' or row['event_key'] != f'abuse-report:{tid}' or int(row['bot_id']) != _primary(conn) or int(row['chat_id']) != support._root_id() or row['thread_id'] is not None:
            return None
    else:
        if not _operator_event(conn, row, ticket):
            return None
        if purpose == 'support_ticket_created':
            if ticket['assigned_key'] == 'root' or int(ticket['bot_id']) != int(row['bot_id']) or row['thread_id'] is not None:
                return None
            if not support._operator_for_ticket(conn, {'actor_tg_id': int(row['chat_id'])}, ticket):
                return None
        elif purpose in {'support_root_forum', 'support_root_dm'}:
            if ticket['assigned_key'] != 'root' or int(row['bot_id']) != _primary(conn):
                return None
            if purpose == 'support_root_dm':
                if row['thread_id'] is not None or int(row['chat_id']) != support._root_id() or _setting(conn, 'dm_alert_new_ticket').strip() != '1':
                    return None
            else:
                if (row['chat_id'], row['thread_id']) != forum_manager.resolve_topic_destination('supportreport', conn=conn):
                    return None
        else:
            return None
    # Operator notifications contain a reference, never private conversation text
    # or attachments in the forum. Opening the card rechecks the viewer's ACL.
    return {'text': f"{'گزارش تخلف جدید' if abuse else _operator_event(conn, row, ticket)} #{tid}",
            'callback': f"v52:abuse:view:{tid}" if abuse else f"v52:ticket:{tid}"}


def _allowed(conn, row):
    # This call verifies references and ACL before decrypting message contents.
    # _resource decrypts only after all metadata and actor checks above.
    return _resource(conn, row) is not None


def _deliver(bot_id, send, clock, limit):
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_outbox'").fetchone() is None:
            return
        _prepare_root_routes(conn, limit, int(clock()))
        now = int(clock())
        _stage_terminal_alerts(conn, bot_id, now, limit)
        rows = conn.execute("SELECT id FROM delivery_outbox WHERE bot_id=? AND purpose IN (?,?,?,?,?,?) AND ((state='pending' AND next_attempt_at<=?) OR (state='sending' AND lease_until<=?)) ORDER BY next_attempt_at,id LIMIT ?",
                            (bot_id, *PURPOSES, ALERT_PURPOSE, now, now, limit)).fetchall()
        for row in rows:
            # A Root creation awaiting forum configuration must remain retryable.
            pending = conn.execute('SELECT purpose,resource_id FROM delivery_outbox WHERE id=?', (row[0],)).fetchone()
            if pending['purpose'] == 'support_ticket_created':
                try:
                    tid = decrypt_secret(pending['resource_id'], 'hstagent/columns/v1')
                    ticket = conn.execute('SELECT assigned_key FROM support_tickets WHERE ticket_id=?', (tid,)).fetchone()
                    if ticket and ticket[0] == 'root':
                        # Only genuine Root-directed events wait for configuration.
                        target = conn.execute('SELECT chat_id,state FROM delivery_outbox WHERE id=?', (row[0],)).fetchone()
                        if target[0] == support._root_id() and target[1] == 'pending':
                            continue
                except Exception:
                    pass
            try:
                deliver_one(conn, delivery_id=row[0], now=int(clock()), send=send,
                            authorize_delivery=_allowed, resolve_resource=_resource, lease_seconds=60, clock=clock)
            except StaleDeliveryLease:
                continue


async def deliver_pending(bot, *, clock=time.time, limit=10):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import BadRequest, NetworkError, RetryAfter
    loop = asyncio.get_running_loop()

    def send(_bot_id, token, chat_id, thread_id, resource):
        if not hmac.compare_digest(token, bot.token):
            raise DeliveryRejected('registered credential differs from running bot')
        kwargs = {'chat_id': chat_id}
        if resource.get('callback'):
            kwargs['reply_markup'] = InlineKeyboardMarkup([[
                InlineKeyboardButton('متن کامل پاسخ' if resource['callback'].startswith('v52:tickettext:')
                                     else 'باز کردن پرونده', callback_data=resource['callback'])]])
        if thread_id is not None:
            kwargs['message_thread_id'] = thread_id
        if resource.get('file_id'):
            call = bot.send_photo(photo=resource['file_id'], caption=resource['text'], **kwargs)
        else:
            call = bot.send_message(text=resource['text'], **kwargs)
        future = asyncio.run_coroutine_threadsafe(call, loop)
        try:
            return future.result(timeout=30)
        except RetryAfter:
            raise
        except BadRequest as exc:
            raise DeliveryRejected('Telegram rejected support delivery') from exc
        except (NetworkError, TimeoutError) as exc:
            future.cancel()
            raise TimeoutError('support delivery outcome unknown') from exc

    await run_in_thread(_deliver, int(bot.id), send, clock, limit)
