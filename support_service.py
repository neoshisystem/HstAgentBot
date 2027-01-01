"""Private support-ticket workflows with explicit visibility and offline-safe snapshots."""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Mapping
import html
import json
import logging
import secrets
import sqlite3
import time
from typing import Any

import config
import database
from access_service import authorize_account
from crypto_store import decrypt_secret, encrypt_secret
from outbox_service import enqueue_delivery

logger = logging.getLogger("HstAgentBot.Support")

_LABEL = "hstagent/columns/v1"
_TICKET_TYPES = frozenset({"general", "finance", "disorder", "delete_request"})
_VISIBILITIES = frozenset({"customer", "internal", "root_only"})


class SupportError(ValueError):
    """A support operation cannot be completed safely."""


def _value(ctx: Any, name: str, default=None):
    if isinstance(ctx, Mapping):
        return ctx.get(name, default)
    return getattr(ctx, name, default)


def _positive(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise SupportError(f"{name} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise SupportError(f"{name} must be a positive integer") from None
    if result <= 0:
        raise SupportError(f"{name} must be a positive integer")
    return result


def _actor_id(ctx: Any) -> int:
    return _positive(_value(ctx, "actor_tg_id", _value(ctx, "telegram_id")), "actor_tg_id")


def _root_id() -> int:
    value = getattr(config, "ADMIN_TELEGRAM_ID", 0)
    if isinstance(value, bool):
        return 0
    try:
        result = int(value)
    except (TypeError, ValueError):
        return 0
    return result if result > 0 else 0


def _is_root(ctx: Any) -> bool:
    return _root_id() > 0 and _actor_id(ctx) == _root_id()


def _bot_id(ctx: Any, explicit: int | None = None) -> int:
    value = explicit if explicit is not None else _value(ctx, "bot_id")
    return _positive(value, "bot_id")


def _timestamp(now: int | None = None) -> int:
    result = int(time.time()) if now is None else now
    if isinstance(result, bool) or not isinstance(result, int) or result < 0:
        raise SupportError("now must be a non-negative UTC epoch-seconds integer")
    return result


@contextmanager
def _atomic(conn: sqlite3.Connection):
    if conn.in_transaction:
        point = "w14_support_" + secrets.token_hex(5)
        conn.execute(f"SAVEPOINT {point}")
        try:
            yield
            conn.execute(f"RELEASE SAVEPOINT {point}")
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {point}")
            conn.execute(f"RELEASE SAVEPOINT {point}")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def _validate_bot(conn: sqlite3.Connection, bot_id: int) -> None:
    row = conn.execute(
        "SELECT status FROM bot_registry WHERE bot_id=?", (bot_id,)
    ).fetchone()
    if row is None or str(row["status"]) != "active":
        raise SupportError("the selected Telegram bot is not registered and active")


def _rep_ids_for_actor(conn: sqlite3.Connection, actor_id: int, requested=None) -> set[int]:
    if requested is not None:
        try:
            rep_id = _positive(requested, "rep_id")
        except SupportError:
            return set()
        rows = conn.execute(
            "SELECT id FROM representatives WHERE id=? AND telegram_id=? "
            "AND is_active=1 AND deleted_at IS NULL",
            (rep_id, actor_id),
        ).fetchall()
        return {int(row["id"]) for row in rows}
    rows = conn.execute(
        "SELECT id FROM representatives WHERE telegram_id=? "
        "AND is_active=1 AND deleted_at IS NULL ORDER BY id",
        (actor_id,),
    ).fetchall()
    return {int(row["id"]) for row in rows}


def _operator_for_ticket(conn: sqlite3.Connection, ctx: Any, ticket) -> bool:
    if _is_root(ctx):
        return True
    assigned = str(ticket["assigned_key"] or "")
    if not assigned.startswith("rep:"):
        return False
    try:
        assigned_id = int(assigned[4:])
    except (TypeError, ValueError):
        return False
    return assigned_id in _rep_ids_for_actor(
        conn, _actor_id(ctx), _value(ctx, "rep_id")
    )


def _insert_message(
    conn: sqlite3.Connection, *, ticket_id: str, actor_tg_id: int,
    visibility: str, body: str, attachment_file_id: str | None,
    attachment_bot_id: int | None, now: int,
) -> int:
    if visibility not in _VISIBILITIES:
        raise SupportError("unsupported message visibility")
    if not isinstance(body, str) or len(body) > 8000:
        raise SupportError("message body must be text of at most 8000 characters")
    if not body.strip() and not attachment_file_id:
        raise SupportError("a message must contain text or an attachment")
    if attachment_file_id is not None:
        if not isinstance(attachment_file_id, str) or not attachment_file_id.strip():
            raise SupportError("attachment_file_id must be non-empty text")
        if len(attachment_file_id) > 2048:
            raise SupportError("attachment reference is too long")
        attachment_cipher = encrypt_secret(attachment_file_id, _LABEL)
        attachment_bot_id = _positive(attachment_bot_id, "attachment_bot_id")
    else:
        attachment_cipher = None
        attachment_bot_id = None
    body_cipher = encrypt_secret(body, _LABEL)
    cursor = conn.execute(
        "INSERT INTO support_messages(ticket_id,actor_tg_id,visibility,body_cipher,"
        "attachment_file_id,attachment_bot_id,created_at) VALUES(?,?,?,?,?,?,?)",
        (ticket_id, actor_tg_id, visibility, body_cipher, attachment_cipher,
         attachment_bot_id, now),
    )
    return int(cursor.lastrowid)


def _decode_message(row, ticket_bot_id: int) -> dict:
    try:
        body = decrypt_secret(str(row["body_cipher"]), _LABEL)
        attachment = (
            decrypt_secret(str(row["attachment_file_id"]), _LABEL)
            if row["attachment_file_id"] else None
        )
    except Exception as exc:
        raise SupportError("stored support message failed authentication") from exc
    attachment_bot = (
        int(row["attachment_bot_id"]) if row["attachment_bot_id"] is not None else None
    )
    reupload = bool(attachment and attachment_bot != int(ticket_bot_id))
    return {
        "id": int(row["id"]),
        "ticket_id": str(row["ticket_id"]),
        "actor_tg_id": int(row["actor_tg_id"]),
        "visibility": str(row["visibility"]),
        "body": body,
        "attachment_file_id": None if reupload else attachment,
        "attachment_bot_id": attachment_bot,
        "attachment_reupload_required": reupload,
        "created_at": int(row["created_at"]),
    }


def require_service_context(conn, ctx, account_id):
    from authorization_policy import current
    from registration_service import registration_tenant
    actor, bot = _actor_id(ctx), _bot_id(ctx)
    current(conn, actor, bot_id=bot)
    tenant = registration_tenant(conn, bot)
    account = conn.execute(
        "SELECT rep_id,seller_key FROM accounts WHERE id=? AND deleted_at IS NULL", (account_id,),
    ).fetchone()
    if (not account or not authorize_account(ctx, account_id, "view_stats")
            or tenant is not None and account["rep_id"] != tenant and account["seller_key"] != f"rep:{tenant}"):
        raise PermissionError("service ticket is outside this account scope")


def build_diagnostic_snapshot(
    ctx: Any, account_id: int, *, panel_reader=None, now: int | None = None
) -> dict:
    """Read a minimal panel snapshot outside a write transaction; never include subscription secrets."""
    exact_id = _positive(account_id, "account_id")
    observed_at = _timestamp(now)
    if not authorize_account(ctx, exact_id, "view_stats"):
        raise PermissionError("actor cannot view diagnostics for this account")

    with database.get_db() as conn:
        require_service_context(conn, ctx, exact_id)
        row = conn.execute(
            "SELECT id,account_code,panel_id,deleted_at FROM accounts WHERE id=?",
            (exact_id,),
        ).fetchone()
    if row is None or row["deleted_at"] is not None:
        raise SupportError("account does not exist or is deleted")

    snapshot = {
        "account_id": exact_id,
        "account_code": str(row["account_code"]),
        "panel_id": int(row["panel_id"]) if row["panel_id"] is not None else None,
        "observed_at": observed_at,
        "state": "unavailable",
        "unavailable": True,
        "app": None,
        "last_seen": None,
    }
    if panel_reader is None:
        snapshot["unavailable_reason"] = "reader_unconfigured"
        return snapshot

    # The injected reader receives no subId, UUID, token, or open SQL connection.
    try:
        result = panel_reader({
            "account_id": exact_id,
            "account_code": snapshot["account_code"],
            "panel_id": snapshot["panel_id"],
            "observed_at": observed_at,
        })
        if not isinstance(result, Mapping):
            raise SupportError("diagnostic reader returned an invalid result")
        if result.get("available", True) is False:
            raise TimeoutError("panel unavailable")
        app = result.get("app")
        last_seen = result.get("last_seen")
        snapshot.update({
            "state": "available",
            "unavailable": False,
            "app": str(app)[:120] if app is not None else None,
            "last_seen": str(last_seen)[:120] if last_seen is not None else None,
        })
        for key in ("enabled", "quota_mode", "quota_bytes", "used_bytes", "time_mode", "expires_at"):
            value = result.get(key)
            if value is None or isinstance(value, (bool, int)) or (key.endswith("_mode") and isinstance(value, str) and value in {"finite", "unlimited", "unknown", "dated", "on_hold"}):
                snapshot[key] = value
    except Exception:
        snapshot["unavailable_reason"] = "panel_unavailable"
    return snapshot


def _sender_is_rep(conn: sqlite3.Connection, ctx: Any) -> bool:
    """True when the ticket author is themselves an active representative."""
    return bool(_rep_ids_for_actor(conn, _actor_id(ctx), _value(ctx, "rep_id")))


def _assignment(conn: sqlite3.Connection, account, *, sender_is_rep: bool = False) -> tuple[str, int | None]:
    if sender_is_rep:
        # A representative's own ticket belongs to global management, never to a
        # peer seller and never back into the representative's own queue.
        return "root", None
    seller_key = str(account["seller_key"] or "root")
    rep_id = account["rep_id"]
    if seller_key.startswith("rep:"):
        try:
            selected = int(seller_key[4:])
        except (TypeError, ValueError):
            return "root", None
        if rep_id is None or int(rep_id) != selected:
            return "root", None
        rep = conn.execute(
            "SELECT id FROM representatives WHERE id=? AND is_active=1 "
            "AND deleted_at IS NULL",
            (selected,),
        ).fetchone()
        if rep is not None:
            return f"rep:{selected}", selected
    return "root", None


TICKET_CODE_FLOOR = 10001

# The three standard lifecycle states the operator sees. ``unseen`` and
# ``escalated`` are both "open"; ``answered`` is "in progress". These are the
# fallback labels for a database that predates the editable catalog, so they carry
# no raw English: the operator-facing wording must be Persian on every path.
TICKET_STATUS_LABELS: dict[str, str] = {
    "unseen": "🟢 باز",
    "escalated": "🟠 باز (ارجاع‌شده)",
    "answered": "🟡 در حال بررسی / پاسخ‌داده‌شده",
    "closed": "🔴 بسته شده",
}
TICKET_OPEN_STATUSES = ("unseen", "escalated")


def ticket_code_label(ticket_id: Any) -> str:
    """Human-facing ticket code: ``#10001`` for the sequential ids."""
    text = str(ticket_id or "").strip()
    return f"#{text}" if text.isdigit() else text


def ticket_status_label(status: Any) -> str:
    """Persian lifecycle label for a raw status value.

    The label comes from the operator-editable catalog in
    :mod:`ticket_status_service`, so a status the root renamed or recoloured is
    reflected everywhere at once. A database that predates the catalog, or a code
    that was retired after a ticket was written, falls back to the historic
    static labels rather than rendering nothing.
    """
    text = str(status or "").strip().lower()
    if not text:
        return "نامشخص"
    try:
        import ticket_status_service
        with database.get_db() as conn:
            return ticket_status_service.label_for(conn, text)
    except Exception:  # noqa: BLE001 - a label must never break a ticket page
        return TICKET_STATUS_LABELS.get(text, "نامشخص")


def _next_ticket_code(conn: sqlite3.Connection) -> str:
    """Monotonic sequential ticket code starting at 10001.

    Five digits for the foreseeable range and six or more automatically once the
    sequence passes 99999, so the code stays a short, quotable reference instead
    of the 24-character random token it replaced. The counter lives in
    ``system_settings`` and is advanced inside the caller's transaction, and the
    highest existing numeric id is consulted as well so a restored backup can
    never hand out a code that is already taken.
    """
    row = conn.execute(
        "SELECT value FROM system_settings WHERE key='ticket_code_seq'").fetchone()
    stored = 0
    if row is not None:
        raw = row["value"] if not isinstance(row, tuple) else row[0]
        if str(raw or "").strip().isdigit():
            stored = int(str(raw).strip())
    highest = conn.execute(
        "SELECT COALESCE(MAX(CAST(ticket_id AS INTEGER)), 0) AS top FROM support_tickets "
        "WHERE ticket_id GLOB '[0-9]*'").fetchone()
    top = int(highest["top"] or 0) if highest is not None else 0
    nxt = max(stored, top, TICKET_CODE_FLOOR - 1) + 1
    conn.execute(
        "INSERT INTO system_settings(key,value,label,description) "
        "VALUES('ticket_code_seq',?,'','') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(nxt),))
    return str(nxt)


# Public name for the shared sequence. The abuse-report flow issues its code from
# the same counter so every operator-facing reference in the system — ticket or
# abuse report — is a short, quotable number instead of a random token.
next_ticket_code = _next_ticket_code


def migrate_legacy_ticket_codes(conn: sqlite3.Connection) -> int:
    """Rewrite long random legacy ticket ids as sequential five-digit codes.

    Idempotent: only ids that are not already numeric are touched, and the
    message rows are re-pointed in the same transaction so no thread is orphaned.
    Returns the number of tickets migrated.
    """
    rows = conn.execute(
        "SELECT ticket_id FROM support_tickets WHERE ticket_id NOT GLOB '[0-9]*' "
        "ORDER BY created_at ASC, ticket_id ASC").fetchall()
    if not rows:
        return 0
    # ``support_messages.ticket_id`` references ``support_tickets.ticket_id``, so a
    # plain UPDATE of either side trips the constraint. Copy the parent to its new
    # id first, re-point the children, then drop the old parent: every intermediate
    # state satisfies the foreign key, with no reliance on deferred checking.
    columns = [row[1] for row in conn.execute("PRAGMA table_info(support_tickets)")]
    others = [name for name in columns if name != "ticket_id"]
    select_others = ", ".join(others)
    migrated = 0
    for row in rows:
        old = str(row["ticket_id"])
        new = _next_ticket_code(conn)
        conn.execute(
            f"INSERT INTO support_tickets(ticket_id,{select_others}) "
            f"SELECT ?,{select_others} FROM support_tickets WHERE ticket_id=?",
            (new, old),
        )
        conn.execute("UPDATE support_messages SET ticket_id=? WHERE ticket_id=?", (new, old))
        conn.execute("DELETE FROM support_tickets WHERE ticket_id=?", (old,))
        migrated += 1
    return migrated


def create_ticket(
    ctx: Any, account_id: int | None = None, body: str = "", *,
    ticket_type: str = "disorder", attachment_file_id: str | None = None,
    attachment_bot_id: int | None = None, panel_reader=None, now: int | None = None,
    purchase=None,
) -> dict:
    """Create a support ticket even when the panel snapshot is unavailable.

    ``account_id`` may be omitted (or zero) for a general ticket that names no
    account; such a ticket skips the panel snapshot and is routed by the author's
    role alone. A ticket authored by a representative always goes to root.
    """
    actor_id = _actor_id(ctx)
    raw_account = 0 if account_id is None else account_id
    if isinstance(raw_account, bool) or not isinstance(raw_account, int) or raw_account < 0:
        raise SupportError("account_id must be zero or a positive integer")
    exact_id = int(raw_account)
    bot_id = _bot_id(ctx)
    selected_type = str(ticket_type or "").strip().lower()
    if selected_type not in _TICKET_TYPES:
        raise SupportError("unsupported support ticket type")
    sale = isinstance(purchase, Mapping) and purchase.get("sale") is True
    if sale and (exact_id != 0 or purchase.get("receipt_id") is not None):
        raise SupportError("sale tickets cannot link an account or receipt")
    if exact_id == 0:
        if selected_type == "disorder":
            selected_type = "general"
        if not sale and not str(body or "").strip() and not attachment_file_id:
            raise SupportError("a ticket must contain text or an attachment")
    elif not authorize_account(ctx, exact_id, "view_stats"):
        raise PermissionError("actor cannot open a ticket for this account")
    timestamp = _timestamp(now)
    if exact_id:
        snapshot = build_diagnostic_snapshot(
            ctx, exact_id, panel_reader=panel_reader, now=timestamp
        )
        snapshot_cipher = encrypt_secret(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            _LABEL,
        )
    else:
        snapshot = {"account_id": None, "state": "not_applicable", "unavailable": False}
        snapshot_cipher = None
    source_bot = _positive(attachment_bot_id, "attachment_bot_id") if attachment_bot_id is not None else bot_id

    with database.get_db() as conn, _atomic(conn):
        _validate_bot(conn, bot_id)
        if purchase is not None:
            from checkout_ui import purchase_support_context, sale_support_context

            if sale:
                _, subject = sale_support_context(conn, ctx, purchase["order_id"])
            else:
                _, subject = purchase_support_context(conn, ctx, **purchase)
            note = str(body or "").strip()
            body = subject + ("\n\n" + note if note else "")
        ticket_id = _next_ticket_code(conn)
        sender_is_rep = _sender_is_rep(conn, ctx)
        if exact_id:
            # The writer lock now excludes ownership changes between this
            # authorization and the ticket/assignment inserts.
            require_service_context(conn, ctx, exact_id)
            account = conn.execute(
                "SELECT id,rep_id,seller_key,deleted_at FROM accounts WHERE id=?",
                (exact_id,),
            ).fetchone()
            if account is None or account["deleted_at"] is not None:
                raise SupportError("account does not exist or is deleted")
            assigned_key, assigned_rep = _assignment(conn, account, sender_is_rep=sender_is_rep)
            if purchase is None and selected_type == "disorder":
                from account_card_service import owned_purchase
                from purchase_references import find, display
                linked = owned_purchase(conn, bot_id, exact_id, actor_id)
                reference = linked and find(conn, "S", linked["order_id"])
                if reference:
                    body = f"سرویس سفارش {display(reference)}\n{body}"
        else:
            assigned_key, assigned_rep = "root", None
        conn.execute(
            "INSERT INTO support_tickets(ticket_id,sender_tg_id,bot_id,account_id,rep_id,"
            "ticket_type,assigned_key,status,snapshot_cipher,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,'unseen',?,?,?)",
            (ticket_id, actor_id, bot_id, exact_id or None, assigned_rep,
             selected_type, assigned_key, snapshot_cipher, timestamp, timestamp),
        )
        message_id = _insert_message(
            conn, ticket_id=ticket_id, actor_tg_id=actor_id,
            visibility="customer", body=body,
            attachment_file_id=attachment_file_id,
            attachment_bot_id=source_bot if attachment_file_id else None,
            now=timestamp,
        )
        recipient = _root_id()
        if assigned_rep is not None:
            recipient = int(conn.execute("SELECT telegram_id FROM representatives WHERE id=?", (assigned_rep,)).fetchone()[0] or 0)
        if recipient <= 0:
            raise SupportError("responsible support operator has no Telegram identity")
        delivery = enqueue_delivery(
            conn, event_key=f"support-created:{ticket_id}", bot_id=bot_id,
            chat_id=recipient, thread_id=None, purpose="support_ticket_created",
            resource_type="support_ticket", resource_id=ticket_id)
    return {
        "ticket_id": ticket_id,
        "ticket_type": selected_type,
        "assigned_key": assigned_key,
        "status": "unseen",
        "snapshot": snapshot,
        "initial_message_id": message_id,
        "delivery": delivery,
    }


def _visible_ticket(conn: sqlite3.Connection, ctx: Any, ticket) -> bool:
    return (
        _is_root(ctx)
        or int(ticket["sender_tg_id"]) == _actor_id(ctx)
        or _operator_for_ticket(conn, ctx, ticket)
    )


_TICKET_STATUS_GROUPS: dict[str, tuple[str, ...] | None] = {
    "all": None,
    "open": ("unseen", "escalated"),
    "answered": ("answered",),
    "closed": ("closed",),
}


def _catalog_group(group_key: str) -> tuple[str, ...]:
    """Active catalog codes for a queue group, or () when the catalog is absent."""
    try:
        import ticket_status_service
        with database.get_db() as conn:
            return ticket_status_service.group_codes(conn, group_key)
    except Exception:  # noqa: BLE001 - fall back to the historic group
        return ()


def _status_filter(status: str | None, statuses: tuple[str, ...] | None) -> tuple[str, list[Any]]:
    """Build the status predicate; a named group expands, ``all`` matches everything.

    A named group is resolved from the operator catalog first, so a status the
    root added to a group is picked up without a code change; the historic tuple
    is the fallback when the catalog is unavailable.
    """
    if statuses is None and isinstance(status, str) and status in _TICKET_STATUS_GROUPS:
        dynamic = _catalog_group(status)
        statuses = dynamic or _TICKET_STATUS_GROUPS[status]
        status = None
    if statuses:
        return "status IN (" + ",".join("?" for _ in statuses) + ")", list(statuses)
    return "(? IS NULL OR status=?)", [status, status]


def list_tickets(ctx: Any, *, status: str | None = None,
                 statuses: tuple[str, ...] | None = None) -> list[dict]:
    """List generic tickets; abuse reports are excluded from every view, root included.

    Abuse reports live in their own root-only surface (``abuse_service``); keeping
    them out of the support queue is what stops the two flows from colliding.
    """
    actor_id = _actor_id(ctx)
    clause, status_params = _status_filter(status, statuses)
    with database.get_db() as conn:
        if _is_root(ctx):
            rows = conn.execute(
                "SELECT ticket_id,sender_tg_id,bot_id,account_id,rep_id,ticket_type,"
                "assigned_key,status,created_at,updated_at FROM support_tickets "
                "WHERE ticket_type<>'abuse_report' AND " + clause +
                " ORDER BY created_at DESC,ticket_id",
                status_params,
            ).fetchall()
        else:
            reps = _rep_ids_for_actor(conn, actor_id, _value(ctx, "rep_id"))
            keys = sorted(f"rep:{item}" for item in reps)
            clauses = ["sender_tg_id=?"]
            params: list[Any] = [actor_id]
            if keys:
                clauses.append("assigned_key IN (" + ",".join("?" for _ in keys) + ")")
                params.extend(keys)
            params.extend(status_params)
            rows = conn.execute(
                "SELECT ticket_id,sender_tg_id,bot_id,account_id,rep_id,ticket_type,"
                "assigned_key,status,created_at,updated_at FROM support_tickets "
                "WHERE ticket_type<>'abuse_report' AND (" + " OR ".join(clauses) + ") "
                "AND " + clause + " ORDER BY created_at DESC,ticket_id",
                params,
            ).fetchall()
        return [dict(row) for row in rows]


def count_tickets(ctx: Any, *, status: str | None = None,
                  statuses: tuple[str, ...] | None = None) -> int:
    """Count visible generic tickets without leaking abuse-report volume."""
    actor_id = _actor_id(ctx)
    clause, status_params = _status_filter(status, statuses)
    with database.get_db() as conn:
        if _is_root(ctx):
            row = conn.execute(
                "SELECT COUNT(*) FROM support_tickets WHERE ticket_type<>'abuse_report' "
                "AND " + clause,
                status_params,
            ).fetchone()
        else:
            reps = _rep_ids_for_actor(conn, actor_id, _value(ctx, "rep_id"))
            keys = sorted(f"rep:{item}" for item in reps)
            clauses = ["sender_tg_id=?"]
            params: list[Any] = [actor_id]
            if keys:
                clauses.append("assigned_key IN (" + ",".join("?" for _ in keys) + ")")
                params.extend(keys)
            params.extend(status_params)
            row = conn.execute(
                "SELECT COUNT(*) FROM support_tickets WHERE ticket_type<>'abuse_report' "
                "AND (" + " OR ".join(clauses) + ") AND " + clause,
                params,
            ).fetchone()
        return int(row[0])


def search_tickets(ctx: Any, query: str) -> list[dict]:
    """Search only tickets visible to the actor; non-root search never touches abuse rows."""
    needle = str(query or "").strip()
    if not needle:
        return []
    actor_id = _actor_id(ctx)
    with database.get_db() as conn:
        if _is_root(ctx):
            rows = conn.execute(
                "SELECT ticket_id,sender_tg_id,bot_id,account_id,rep_id,ticket_type,"
                "assigned_key,status,created_at,updated_at FROM support_tickets "
                "WHERE ticket_id LIKE ? OR CAST(account_id AS TEXT)=? "
                "ORDER BY created_at DESC",
                (f"%{needle}%", needle),
            ).fetchall()
        else:
            reps = _rep_ids_for_actor(conn, actor_id, _value(ctx, "rep_id"))
            keys = sorted(f"rep:{item}" for item in reps)
            clauses = ["sender_tg_id=?"]
            params: list[Any] = [actor_id]
            if keys:
                clauses.append("assigned_key IN (" + ",".join("?" for _ in keys) + ")")
                params.extend(keys)
            params.extend([f"%{needle}%", needle])
            rows = conn.execute(
                "SELECT ticket_id,sender_tg_id,bot_id,account_id,rep_id,ticket_type,"
                "assigned_key,status,created_at,updated_at FROM support_tickets "
                "WHERE ticket_type<>'abuse_report' AND (" + " OR ".join(clauses) + ") "
                "AND (ticket_id LIKE ? OR CAST(account_id AS TEXT)=?) "
                "ORDER BY created_at DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]


def list_ticket_messages(ctx: Any, ticket_id: str) -> list[dict]:
    exact = str(ticket_id or "").strip()
    with database.get_db() as conn:
        conn.execute("BEGIN")
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (exact,),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        operator = _operator_for_ticket(conn, ctx, ticket)
        sender = int(ticket["sender_tg_id"]) == _actor_id(ctx)
        if not operator and not sender:
            raise PermissionError("actor cannot view this support ticket")
        rows = conn.execute(
            "SELECT * FROM support_messages WHERE ticket_id=? "
            + ("" if _is_root(ctx) else "AND visibility<>'root_only' " if operator else "AND visibility='customer' ")
            + "ORDER BY id",
            (exact,),
        ).fetchall()
        return [_decode_message(row, int(ticket["bot_id"])) for row in rows]


def export_ticket(ctx: Any, ticket_id: str) -> dict:
    exact = str(ticket_id or "").strip()
    with database.get_db() as conn:
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (exact,),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        if not _visible_ticket(conn, ctx, ticket):
            raise PermissionError("actor cannot export this support ticket")
        data = {
            key: ticket[key]
            for key in (
                "ticket_id", "sender_tg_id", "bot_id", "account_id", "rep_id",
                "ticket_type", "assigned_key", "status", "created_at", "updated_at",
            )
        }
    messages = list_ticket_messages(ctx, exact)
    return {"ticket": data, "messages": messages}


def reply_delivery_digest(ticket, message):
    """Bind the authenticated outbox reference to exact persisted content and routing."""
    import hashlib
    fields = [ticket[k] for k in ("ticket_id", "bot_id", "sender_tg_id", "ticket_type")]
    fields.extend(message[k] for k in ("id", "actor_tg_id", "visibility", "body_cipher",
                                        "attachment_file_id", "attachment_bot_id"))
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def customer_reply_message(ctx, message_id):
    """Read a customer-visible message in its original bot and private chat only."""
    from authorization_policy import current
    actor, bot = _actor_id(ctx), _bot_id(ctx)
    if _value(ctx, "chat_type") != "private" or _value(ctx, "chat_id") != actor:
        raise PermissionError("متن پرونده فقط در گفت‌وگوی خصوصی بات مبدأ در دسترس است.")
    with database.get_db() as conn:
        conn.execute("BEGIN")
        _validate_bot(conn, bot)
        current(conn, actor)
        if not conn.execute("SELECT 1 FROM bot_users WHERE telegram_id=?", (actor,)).fetchone():
            raise PermissionError("این پیام در دسترس نیست.")
        message = conn.execute(
            "SELECT m.*,t.ticket_type FROM support_messages m JOIN support_tickets t ON t.ticket_id=m.ticket_id "
            "WHERE m.id=? AND t.bot_id=? AND t.sender_tg_id=? AND m.visibility='customer'",
            (message_id, bot, actor),
        ).fetchone()
        if message is None or (message["ticket_type"] == "abuse_report" and _rep_ids_for_actor(conn, actor)):
            raise PermissionError("این پیام در دسترس نیست.")
        result = _decode_message(message, bot)
        result["ticket_type"] = message["ticket_type"]
        return result


def reply_waits_for_review(ctx, ticket):
    """Tell the current operator about terminal delivery issues without replay."""
    if _value(ctx, "chat_type") != "private" or _value(ctx, "chat_id") != _actor_id(ctx):
        return False
    with database.get_db() as conn:
        conn.execute("BEGIN")
        current = conn.execute("SELECT * FROM support_tickets WHERE ticket_id=?",
                               (ticket["ticket_id"],)).fetchone()
        if current is None or not _operator_for_ticket(conn, ctx, current):
            return False
        return conn.execute(
            "SELECT 1 FROM support_messages m JOIN delivery_outbox d "
            "ON d.event_key='support-reply:'||m.ticket_id||':'||m.id "
            "WHERE m.ticket_id=? AND d.purpose='support_reply' AND d.bot_id=? AND d.chat_id=? "
            "AND d.state IN ('delivery_unknown','delivery_blocked') LIMIT 1",
            (current["ticket_id"], current["bot_id"], current["sender_tg_id"]),
        ).fetchone() is not None


def reply_ticket(
    ctx: Any, ticket_id: str, body: str, *,
    visibility: str = "customer", attachment_file_id: str | None = None,
    attachment_bot_id: int | None = None, now: int | None = None,
) -> dict:
    actor_id = _actor_id(ctx)
    selected_visibility = str(visibility or "").strip().lower()
    if selected_visibility not in _VISIBILITIES:
        raise SupportError("unsupported message visibility")
    timestamp = _timestamp(now)
    with database.get_db() as conn, _atomic(conn):
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (str(ticket_id),),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        root = _is_root(ctx)
        operator = _operator_for_ticket(conn, ctx, ticket)
        sender = int(ticket["sender_tg_id"]) == actor_id
        if not operator and not sender:
            raise PermissionError("actor cannot reply to this support ticket")
        if sender and selected_visibility != "customer":
            raise PermissionError("customers may only add customer-visible messages")
        if selected_visibility == "root_only" and not root:
            raise PermissionError("root-only notes require the configured root")
        message_id = _insert_message(
            conn, ticket_id=str(ticket_id), actor_tg_id=actor_id,
            visibility=selected_visibility, body=body,
            attachment_file_id=attachment_file_id,
            attachment_bot_id=attachment_bot_id or _bot_id(ctx),
            now=timestamp,
        )
        # Lifecycle transitions, in one place:
        #  * the ticket AUTHOR writing again reopens a closed ticket, because the
        #    conversation is demonstrably still live;
        #  * an operator's customer-visible answer moves it to ``answered``;
        #  * an operator replying to a closed ticket does NOT silently reopen it —
        #    that is what the explicit reopen button is for;
        #  * internal notes never move the status.
        current_status = str(ticket["status"])
        next_status = current_status
        if sender and current_status == "closed":
            next_status = "unseen"
        elif operator and selected_visibility == "customer" and current_status != "closed":
            next_status = "answered"
        if next_status != current_status:
            conn.execute(
                "UPDATE support_tickets SET updated_at=?,status=? WHERE ticket_id=?",
                (timestamp, next_status, str(ticket_id)),
            )
        else:
            conn.execute(
                "UPDATE support_tickets SET updated_at=? WHERE ticket_id=?",
                (timestamp, str(ticket_id)),
            )
        queued = None
        if selected_visibility == "customer" and operator:
            from authorization_policy import current
            current(conn, actor_id)
            assigned = "root" if root else ticket["assigned_key"]
            message = conn.execute("SELECT * FROM support_messages WHERE id=?", (message_id,)).fetchone()
            # The reference is encrypted and authenticated by enqueue_delivery.
            reference = json.dumps(["r1", message_id, assigned, reply_delivery_digest(ticket, message)],
                                   separators=(",", ":"))
            queued = enqueue_delivery(
                conn,
                event_key=f"support-reply:{ticket_id}:{message_id}",
                bot_id=int(ticket["bot_id"]),
                chat_id=int(ticket["sender_tg_id"]),
                thread_id=None,
                purpose="support_reply",
                resource_type="support_message",
                resource_id=reference,
            )
        elif selected_visibility == "customer" and sender:
            queued = _queue_operator_update(conn, ticket, f"support-updated:{ticket_id}:{message_id}")
    return {"message_id": message_id, "visibility": selected_visibility, "delivery": queued}



def _queue_operator_update(conn, ticket, event_key):
    recipient = _root_id()
    if str(ticket['assigned_key']).startswith('rep:'):
        rep = conn.execute("SELECT telegram_id FROM representatives WHERE id=? AND is_active=1 AND deleted_at IS NULL",
                           (int(str(ticket['assigned_key'])[4:]),)).fetchone()
        if rep is None or not rep[0]:
            raise SupportError("responsible support operator unavailable")
        recipient = int(rep[0])
    return enqueue_delivery(conn, event_key=event_key, bot_id=int(ticket['bot_id']),
                            chat_id=recipient, thread_id=None, purpose='support_ticket_created',
                            resource_type='support_ticket', resource_id=str(ticket['ticket_id']))


def escalate_ticket(ctx: Any, ticket_id: str, *, now: int | None = None) -> dict:
    timestamp = _timestamp(now)
    exact = str(ticket_id or "").strip()
    with database.get_db() as conn, _atomic(conn):
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (exact,),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        if not (_is_root(ctx) or _operator_for_ticket(conn, ctx, ticket)):
            raise PermissionError("only the assigned seller or root may escalate this ticket")
        changed = conn.execute(
            "UPDATE support_tickets SET assigned_key='root',status='escalated',updated_at=? "
            "WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (timestamp, exact),
        ).rowcount
        if changed != 1:
            raise SupportError("ticket escalation lost a concurrent update")
        current = dict(ticket)
        current['assigned_key'] = 'root'
        _queue_operator_update(conn, current, f"support-escalated:{exact}")
        return {"ticket_id": exact, "assigned_key": "root", "status": "escalated"}


def close_ticket(ctx: Any, ticket_id: str, *, reason: str | None = None,
                 now: int | None = None) -> dict:
    """Close a ticket. Its author, the assigned seller and root may close it."""
    timestamp = _timestamp(now)
    exact = str(ticket_id or "").strip()
    if not exact or len(exact.encode("utf-8")) > 64:
        raise SupportError("ticket_id is invalid")
    with database.get_db() as conn, _atomic(conn):
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (exact,),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        operator = _operator_for_ticket(conn, ctx, ticket)
        sender = int(ticket["sender_tg_id"]) == _actor_id(ctx)
        if not operator and not sender:
            raise PermissionError("actor cannot close this support ticket")
        if str(ticket["status"]) == "closed":
            raise SupportError("support ticket is already closed")
        changed = conn.execute(
            "UPDATE support_tickets SET status='closed',updated_at=? "
            "WHERE ticket_id=? AND ticket_type<>'abuse_report' AND status<>'closed'",
            (timestamp, exact),
        ).rowcount
        if changed != 1:
            raise SupportError("ticket close lost a concurrent update")
        if reason is not None and str(reason).strip():
            _insert_message(
                conn, ticket_id=exact, actor_tg_id=_actor_id(ctx),
                visibility="internal", body="closed: " + str(reason).strip(),
                attachment_file_id=None, attachment_bot_id=None, now=timestamp,
            )
    return {"ticket_id": exact, "status": "closed",
            "assigned_key": str(ticket["assigned_key"])}


def reopen_ticket(ctx: Any, ticket_id: str, *, now: int | None = None) -> dict:
    """Reopen a closed ticket. Its author, the assigned seller and root may do it.

    Reopening an already-open ticket is an idempotent no-op rather than an error,
    so a double click cannot surface a failure to the operator.
    """
    timestamp = _timestamp(now)
    exact = str(ticket_id or "").strip()
    if not exact or len(exact.encode("utf-8")) > 64:
        raise SupportError("ticket_id is invalid")
    with database.get_db() as conn, _atomic(conn):
        ticket = conn.execute(
            "SELECT * FROM support_tickets WHERE ticket_id=? AND ticket_type<>'abuse_report'",
            (exact,),
        ).fetchone()
        if ticket is None:
            raise SupportError("support ticket does not exist")
        operator = _operator_for_ticket(conn, ctx, ticket)
        sender = int(ticket["sender_tg_id"]) == _actor_id(ctx)
        if not operator and not sender:
            raise PermissionError("actor cannot reopen this support ticket")
        current = str(ticket["status"])
        if current != "closed":
            return {"ticket_id": exact, "status": current, "changed": False,
                    "assigned_key": str(ticket["assigned_key"])}
        changed = conn.execute(
            "UPDATE support_tickets SET status='unseen',updated_at=? "
            "WHERE ticket_id=? AND ticket_type<>'abuse_report' AND status='closed'",
            (timestamp, exact),
        ).rowcount
        if changed != 1:
            raise SupportError("ticket reopen lost a concurrent update")
        _insert_message(
            conn, ticket_id=exact, actor_tg_id=_actor_id(ctx),
            visibility="internal", body="reopened", attachment_file_id=None,
            attachment_bot_id=None, now=timestamp,
        )
    return {"ticket_id": exact, "status": "unseen", "changed": True,
            "assigned_key": str(ticket["assigned_key"])}


def ensure_ticket_codes() -> int:
    """Apply the five-digit ticket-code migration once, idempotently.

    Called from the support entry point so an upgraded deployment rewrites its
    legacy random ids without a nineteenth migration file.
    """
    try:
        with database.get_db() as conn, _atomic(conn):
            return migrate_legacy_ticket_codes(conn)
    except Exception:
        logger.debug("Legacy ticket-code migration skipped", exc_info=True)
        return 0


__all__ = [
    "SupportError", "build_diagnostic_snapshot", "create_ticket",
    "list_tickets", "count_tickets", "search_tickets", "list_ticket_messages",
    "export_ticket", "reply_ticket", "escalate_ticket", "close_ticket",
    "reopen_ticket", "migrate_legacy_ticket_codes", "ensure_ticket_codes",
    "ticket_code_label", "ticket_status_label", "TICKET_STATUS_LABELS",
    "TICKET_OPEN_STATUSES", "TICKET_CODE_FLOOR",
    "notify_ticket_created",
]


# --- DM alert for new tickets (opt-in, off by default) ---


def notify_ticket_created(bot, ticket: dict, *, sender_name: str = "") -> dict:
    """Notify the admin about a new ticket.

    Always sends to the support_tickets_topic_id topic.
    Only sends a DM copy if dm_alert_new_ticket is strictly '1'.
    Returns a dict with delivery outcomes.
    """
    import forum_manager
    from config import ADMIN_TELEGRAM_ID

    outcomes: dict[str, str] = {}

    ticket_id = str(ticket.get("ticket_id", ""))
    sender_tg = str(ticket.get("sender_tg_id", ""))
    ticket_type = str(ticket.get("ticket_type", "general"))
    ticket_types_fa = {"general": "عمومی", "finance": "مالی", "disorder": "مشکل", "delete_request": "حذف"}
    type_fa = ticket_types_fa.get(ticket_type, ticket_type)

    text = (
        f"🎫 <b>تیکت جدید</b>\n\n"
        f"• کد تیکت: <code>{html.escape(ticket_id)}</code>\n"
        f"• نوع: {type_fa}\n"
        f"• فرستنده: <code>{html.escape(sender_tg)}</code>"
    )
    if sender_name:
        text += f" ({html.escape(sender_name)})"

    # 1. Always send to the support_tickets_topic_id topic.
    try:
        chat_id, thread_id = forum_manager.resolve_topic_destination("supportreport")
        if chat_id and thread_id:
            bot.send_message(
                chat_id=int(chat_id),
                message_thread_id=int(thread_id),
                text=text,
                parse_mode="HTML",
            )
            outcomes["topic"] = "sent"
        else:
            outcomes["topic"] = "unconfigured"
    except Exception as exc:
        logger.debug("Support-topic notification failed: %s", exc)
        outcomes["topic"] = f"failed:{type(exc).__name__}"

    # 2. Conditionally send to admin DM.
    dm_setting = database.get_setting("dm_alert_new_ticket", default="0", cast_type=str)
    if str(dm_setting or "0").strip() == "1":
        try:
            admin_id = int(ADMIN_TELEGRAM_ID or 0)
            if admin_id > 0:
                bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode="HTML",
                )
                outcomes["dm"] = "sent"
            else:
                outcomes["dm"] = "unconfigured"
        except Exception as exc:
            logger.debug("Ticket DM alert failed: %s", exc)
            outcomes["dm"] = f"failed:{type(exc).__name__}"
    else:
        outcomes["dm"] = "silenced"

    return outcomes
