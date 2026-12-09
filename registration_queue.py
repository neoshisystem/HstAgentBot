"""Scoped registration decisions and frozen, one-use queue page approvals."""
import json
import time

import confirmation_service as confirmations
import registration_service as reg
from operation_service import _atomic

PAGE_SIZE = 10
_FIELDS = ("telegram_id", "registration_status", "origin_bot_id", "assigned_rep_id",
           "registration_decided_at", "referred_by_user_id")


def authorize(conn, *, actor_id, bot_id, scope, rep_id):
    import config
    blocked = conn.execute("SELECT is_blocked FROM bot_users WHERE telegram_id=?", (actor_id,)).fetchone()
    if blocked is not None and blocked[0]:
        raise reg.RegistrationError("اپراتور مسدود است.")
    owner = reg.registration_tenant(conn, bot_id)
    if scope == "admin":
        if int(actor_id) != int(config.ADMIN_TELEGRAM_ID) or rep_id is not None:
            raise reg.RegistrationError("دسترسی مدیریت مجاز نیست.")
    elif scope == "rep":
        row = conn.execute("SELECT telegram_id FROM representatives WHERE id=? AND is_active=1 "
                           "AND deleted_at IS NULL", (rep_id,)).fetchone()
        if row is None or row[0] != actor_id or (owner is not None and owner != rep_id):
            raise reg.RegistrationError("درخواست متعلق به این نمایندگی نیست.")
    else:
        raise reg.RegistrationError("محدودهٔ دسترسی معتبر نیست.")


def _snapshot(conn, user_id):
    row = conn.execute("SELECT " + ",".join(_FIELDS) + " FROM bot_users WHERE telegram_id=?",
                       (user_id,)).fetchone()
    return dict(row) if row is not None else None


def _in_scope(row, rep_id):
    return row and row["registration_status"] in (reg.STATUS_PENDING, reg.STATUS_AWAITING_REFERRAL) \
        and (rep_id is None or row["assigned_rep_id"] == rep_id)


def page(conn, *, actor_id, bot_id, scope, rep_id, page_number=1, now=None):
    now = int(time.time()) if now is None else now
    with _atomic(conn):
        authorize(conn, actor_id=actor_id, bot_id=bot_id, scope=scope, rep_id=rep_id)
        total = reg.pending_count(conn, rep_id=rep_id)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        number = max(1, min(int(page_number), pages))
        rows = reg.list_pending(conn, rep_id=rep_id, limit=PAGE_SIZE, offset=(number-1)*PAGE_SIZE)
        frozen = [_snapshot(conn, row["telegram_id"]) for row in rows]
        preview = confirmations.create_confirmation(
            conn, actor_tg_id=actor_id, bot_id=bot_id, action="registration_batch",
            target_type="registration_queue", target_id=scope, expected_revision=1,
            payload={"rep_id": rep_id, "rows": frozen}, now=now, ttl_seconds=300)
        return rows, number, pages, total, preview["nonce"]


def decide(conn, *, actor_id, bot_id, scope, rep_id, user_id, approved):
    with _atomic(conn):
        authorize(conn, actor_id=actor_id, bot_id=bot_id, scope=scope, rep_id=rep_id)
        if not _in_scope(_snapshot(conn, user_id), rep_id):
            raise reg.RegistrationError("درخواست دیگر در صف مجاز شما نیست؛ فهرست را تازه کنید.")
        decision = reg.approve if approved else reg.reject
        return decision(conn, user_id=user_id, actor_id=actor_id)


def approve_page(conn, *, actor_id, bot_id, scope, rep_id, nonce, now=None):
    now = int(time.time()) if now is None else now
    with _atomic(conn):
        authorize(conn, actor_id=actor_id, bot_id=bot_id, scope=scope, rep_id=rep_id)
        result = confirmations.consume_confirmation(
            conn, nonce=nonce, actor_tg_id=actor_id, bot_id=bot_id, action="registration_batch",
            target_type="registration_queue", target_id=scope, expected_revision=1, now=now)
        if result["replayed"]:
            return []
        payload = json.loads(conn.execute("SELECT payload_json FROM action_confirmations WHERE nonce=?",
                                         (nonce,)).fetchone()[0])
        if payload["rep_id"] != rep_id:
            raise reg.RegistrationError("محدودهٔ صف تغییر کرده است.")
        changed = []
        for before in payload["rows"]:
            current = _snapshot(conn, before["telegram_id"])
            if current == before and _in_scope(current, rep_id):
                reg.approve(conn, user_id=before["telegram_id"], actor_id=actor_id)
                changed.append(before["telegram_id"])
        return changed
