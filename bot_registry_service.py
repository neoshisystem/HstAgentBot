"""Root-controlled dedicated Telegram bot registry."""
from __future__ import annotations
import hmac
import hashlib
import json
import inspect
import sqlite3
from contextlib import contextmanager
from typing import Any, Callable

import config
from confirmation_service import ConfirmationError, consume_confirmation, create_confirmation
from crypto_store import CryptoStoreError, decrypt_secret, encrypt_secret


class BotRegistryError(RuntimeError):
    """Unsafe or invalid registry operation."""
class BotRegistryPermissionError(BotRegistryError):
    """Only the configured root may manage registrations."""
class BotVerificationError(BotRegistryError):
    """Telegram getMe did not verify the declared identity."""
class BotRegistryConflict(BotRegistryError):
    """A unique bot, token, primary slot or representative assignment conflicts."""


def _positive(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise BotRegistryError(f"{label} must be a positive integer")
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise BotRegistryError(f"{label} must be a positive integer") from None
    if value <= 0:
        raise BotRegistryError(f"{label} must be a positive integer")
    return value


def _now(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BotRegistryError("now must be a non-negative epoch-seconds integer")
    return value


def _root(actor_tg_id: int) -> int:
    actor = _positive(actor_tg_id, "actor_tg_id")
    try:
        root = int(getattr(config, "ADMIN_TELEGRAM_ID", 0))
    except (TypeError, ValueError):
        root = 0
    if isinstance(getattr(config, "ADMIN_TELEGRAM_ID", 0), bool) or root <= 0 or actor != root:
        raise BotRegistryPermissionError("only the configured root may manage bot registrations")
    return actor


@contextmanager
def _atomic(conn: sqlite3.Connection):
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    if conn.in_transaction:
        conn.execute("SAVEPOINT bot_registry_service")
        try:
            yield
            conn.execute("RELEASE SAVEPOINT bot_registry_service")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT bot_registry_service")
            conn.execute("RELEASE SAVEPOINT bot_registry_service")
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


def _get_me(result: Any) -> tuple[int, str]:
    if isinstance(result, dict):
        value = result.get("result", result)
        actual_id = value.get("id") if isinstance(value, dict) else None
        username = value.get("username", "") if isinstance(value, dict) else ""
    else:
        value = getattr(result, "result", result)
        actual_id = getattr(value, "id", None)
        username = getattr(value, "username", "")
    try:
        return _positive(actual_id, "getMe.id"), str(username or "").strip()
    except BotRegistryError:
        raise BotVerificationError("Telegram getMe returned no valid bot ID") from None


def _assert_token_unused(conn: sqlite3.Connection, token: str) -> None:
    for row in conn.execute(
        "SELECT token_cipher FROM bot_registry WHERE token_cipher IS NOT NULL"
    ).fetchall():
        try:
            existing = decrypt_secret(str(row["token_cipher"]), "hstagent/columns/v1")
        except (CryptoStoreError, TypeError, ValueError):
            raise BotRegistryError("an existing bot credential cannot be verified safely") from None
        if hmac.compare_digest(existing, token):
            raise BotRegistryConflict("this Telegram bot token is already registered")


async def verify_bot_registration(
    conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int, token: str,
    get_me: Callable[[str], Any], now: int, rep_id: int | None = None,
    is_primary: bool = False, ttl_seconds: int = 300,
    source_bot_id: int | None = None,
) -> dict[str, Any]:
    """Verify getMe outside SQL transaction; store encrypted pending identity and preview."""
    actor = _root(actor_tg_id)
    declared = _positive(bot_id, "bot_id")
    now = _now(now)
    if not isinstance(token, str) or not token.strip() or not callable(get_me):
        raise BotRegistryError("bot token and get_me callable are required")
    token = token.strip()
    if not isinstance(is_primary, bool):
        raise BotRegistryError("is_primary must be a boolean")
    if is_primary:
        if rep_id is not None:
            raise BotRegistryError("primary bot cannot be assigned to a representative")
        selected_rep = None
    else:
        selected_rep = _positive(rep_id, "rep_id")
    if conn.in_transaction:
        raise BotRegistryError("Telegram getMe must run outside the database transaction")
    try:
        response = get_me(token)
        if inspect.isawaitable(response):
            response = await response
    except Exception:
        raise BotVerificationError("Telegram getMe verification failed") from None
    actual_id, username = _get_me(response)
    if actual_id != declared:
        raise BotVerificationError("declared bot ID does not match Telegram getMe")
    try:
        cipher = encrypt_secret(token, "hstagent/columns/v1")
    except CryptoStoreError:
        raise BotRegistryError("bot credential encryption failed") from None

    try:
        with _atomic(conn):
            _assert_token_unused(conn, token)
            if conn.execute("SELECT 1 FROM bot_registry WHERE bot_id=?", (declared,)).fetchone():
                raise BotRegistryConflict("bot ID is already registered")
            if selected_rep is not None and conn.execute(
                "SELECT 1 FROM representatives WHERE id=? AND is_active=1 AND deleted_at IS NULL",
                (selected_rep,),
            ).fetchone() is None:
                raise BotRegistryConflict("representative is inactive or unavailable")
            conn.execute(
                "INSERT INTO bot_registry(bot_id,rep_id,is_primary,token_cipher,username,status,verified_at,revision) "
                "VALUES(?,?,?,?,?,'pending',NULL,1)",
                (declared, selected_rep, int(is_primary), cipher, username),
            )
            confirmation = create_confirmation(
                conn, actor_tg_id=actor,
                bot_id=declared if source_bot_id is None else source_bot_id,
                action="bot.activate",
                target_type="bot_registry", target_id=declared, expected_revision=1,
                payload={"bot_id": declared, "rep_id": selected_rep,
                         "is_primary": is_primary, "username": username, "revision": 1},
                now=now, ttl_seconds=ttl_seconds,
            )
    except sqlite3.IntegrityError:
        raise BotRegistryConflict("primary slot or representative uniqueness was violated") from None
    except ConfirmationError as exc:
        raise BotRegistryError("activation preview could not be created") from exc
    return {
        "bot_id": declared, "rep_id": selected_rep, "is_primary": is_primary,
        "username": username, "status": "pending", "revision": 1,
        "confirmation": confirmation, "replayed": False,
    }


def _activation_snapshot(row):
    return {"bot_id": int(row["bot_id"]), "rep_id": row["rep_id"],
            "is_primary": bool(row["is_primary"]), "username": row["username"],
            "auth_digest": hashlib.sha256(str(row["token_cipher"]).encode()).hexdigest()}


def _activation_owner(conn, row):
    if row["rep_id"] is not None and conn.execute(
        "SELECT 1 FROM representatives WHERE id=? AND is_active=1 AND deleted_at IS NULL",
        (row["rep_id"],),
    ).fetchone() is None:
        raise BotRegistryConflict("representative is inactive or unavailable")
    _assert_slot_free(conn, int(row["bot_id"]), row["rep_id"], bool(row["is_primary"]))


def prepare_pending_activation(conn, *, actor_tg_id, bot_id, source_bot_id,
                               chat_id, chat_type, now, ttl_seconds=300):
    """Recover a preview from the encrypted, previously verified registry identity.

    No Telegram request is made here. Increment the resource revision even when two
    previews share a timestamp so only the latest preview can activate the bot.
    """
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    if chat_type != "private" or chat_id != actor:
        raise BotRegistryPermissionError("bot activation requires the root private chat")
    with _atomic(conn):
        row = conn.execute("SELECT * FROM bot_registry WHERE bot_id=?", (selected,)).fetchone()
        if row is None or row["status"] != "pending":
            raise BotRegistryConflict("only a pending bot can be recovered")
        _activation_owner(conn, row)
        try:
            stored = decrypt_secret(row["token_cipher"], "hstagent/columns/v1")
            if not stored:
                raise BotRegistryError("stored bot credential is unavailable")
        except (CryptoStoreError, TypeError, ValueError):
            raise BotRegistryError("stored bot credential is unavailable") from None
        revision = int(row["revision"]) + 1
        conn.execute("UPDATE bot_registry SET revision=? WHERE bot_id=?", (revision, selected))
        snapshot = _activation_snapshot(row)
        confirmation = create_confirmation(
            conn, actor_tg_id=actor, bot_id=source_bot_id, action="bot.activate",
            target_type="bot_registry", target_id=selected, expected_revision=revision,
            payload={**snapshot, "private_chat_id": actor, "revision": revision},
            now=now, ttl_seconds=ttl_seconds,
        )
        return {k: snapshot[k] for k in ("bot_id", "rep_id", "is_primary", "username")} | {
            "status": "pending", "revision": revision, "confirmation": confirmation,
        }


def activate_bot(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                 nonce: str, now: int, source_bot_id: int | None = None,
                 chat_id: int | None = None, chat_type: str = "private") -> dict[str, Any]:
    """Consume a current root preview and activate a pending identity exactly once."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    if chat_type != "private" or (chat_id is not None and chat_id != actor):
        raise BotRegistryPermissionError("bot activation requires the root private chat")
    try:
        with _atomic(conn):
            row = conn.execute("SELECT * FROM bot_registry WHERE bot_id=?", (selected,)).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            status, revision = str(row["status"]), int(row["revision"])
            if status == "pending":
                expected = revision
            elif status == "active" and revision > 1:
                expected = revision - 1
            else:
                raise BotRegistryConflict("only a pending bot can be activated")
            consumed = consume_confirmation(
                conn, nonce=nonce, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.activate", target_type="bot_registry", target_id=selected,
                expected_revision=expected, now=now,
            )
            preview = conn.execute("SELECT payload_json FROM action_confirmations WHERE nonce=?",
                                   (nonce,)).fetchone()
            payload = json.loads(preview[0])
            if "private_chat_id" in payload:
                if chat_id != actor or payload["private_chat_id"] != actor:
                    raise BotRegistryPermissionError("activation preview belongs to another private chat")
                if any(payload.get(k) != v for k, v in _activation_snapshot(row).items()):
                    raise BotRegistryConflict("registered identity changed after activation preview")
            if consumed["replayed"]:
                return {"bot_id": selected, "status": status, "revision": revision, "replayed": True}
            _activation_owner(conn, row)
            if status != "pending":
                raise BotRegistryConflict("activation preview is no longer pending")
            updated = conn.execute(
                "UPDATE bot_registry SET status='active',verified_at=?,revision=revision+1 "
                "WHERE bot_id=? AND status='pending' AND revision=?", (now, selected, revision),
            )
            if updated.rowcount != 1:
                raise BotRegistryConflict("bot changed before activation")
            return {"bot_id": selected, "status": "active", "revision": revision + 1, "replayed": False}
    except sqlite3.IntegrityError:
        raise BotRegistryConflict("primary slot or active representative uniqueness was violated") from None
    except ConfirmationError as exc:
        raise BotRegistryError("activation confirmation is invalid, stale or expired") from exc


def prepare_bot_disable(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                        now: int, ttl_seconds: int = 300, source_bot_id: int | None = None) -> dict[str, Any]:
    """Preview a disable operation while preserving orders and bot customer links."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,rep_id,is_primary FROM bot_registry WHERE bot_id=?",
                (selected,),
            ).fetchone()
            if row is None or row["status"] != "active":
                raise BotRegistryConflict("only an active bot can be disabled")
            pending = int(conn.execute(
                "SELECT COUNT(*) FROM payment_orders WHERE bot_id=? "
                "AND status NOT IN ('completed','cancelled','closed_refunded','expired','definite_failure')",
                (selected,),
            ).fetchone()[0])
            customers = int(conn.execute(
                "SELECT COUNT(*) FROM bot_customers WHERE bot_id=?", (selected,)
            ).fetchone()[0])
            revision = int(row["revision"])
            confirmation = create_confirmation(
                conn, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.disable",
                target_type="bot_registry", target_id=selected, expected_revision=revision,
                payload={"bot_id": selected, "rep_id": row["rep_id"],
                         "is_primary": bool(row["is_primary"]),
                         "pending_orders": pending, "linked_customers": customers,
                         "revision": revision},
                now=now, ttl_seconds=ttl_seconds,
            )
    except ConfirmationError as exc:
        raise BotRegistryError("disable preview could not be created") from exc
    return {"bot_id": selected, "status": "active", "revision": revision,
            "pending_orders": pending, "linked_customers": customers,
            "confirmation": confirmation}


def disable_bot(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                nonce: str, now: int, source_bot_id: int | None = None) -> dict[str, Any]:
    """Disable active bot; do not delete, reassign or mutate pending orders."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision FROM bot_registry WHERE bot_id=?", (selected,)
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            status, revision = str(row["status"]), int(row["revision"])
            if status == "active":
                expected = revision
            elif status == "disabled" and revision > 1:
                expected = revision - 1
            else:
                raise BotRegistryConflict("only an active bot can be disabled")
            consumed = consume_confirmation(
                conn, nonce=nonce, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.disable", target_type="bot_registry", target_id=selected,
                expected_revision=expected, now=now,
            )
            if consumed["replayed"]:
                return {"bot_id": selected, "status": status, "revision": revision, "replayed": True}
            if status == "disabled":
                return {"bot_id": selected, "status": "disabled",
                        "revision": revision, "replayed": bool(consumed["replayed"])}
            conn.execute(
                "UPDATE bot_registry SET status='disabled',revision=revision+1 "
                "WHERE bot_id=? AND status='active'", (selected,),
            )
            return {"bot_id": selected, "status": "disabled",
                    "revision": revision + 1, "replayed": False}
    except ConfirmationError as exc:
        raise BotRegistryError("disable confirmation is invalid, stale or expired") from exc


def _assert_slot_free(conn: sqlite3.Connection, bot_id: int, rep_id: Any,
                      is_primary: bool) -> None:
    """Refuse a transition the unique indexes would reject after the operator confirms.

    ``ux_primary_bot`` covers every ``is_primary=1`` row regardless of status, while
    ``ux_active_rep_bot`` only covers ``status='active'``. Checking here turns a raw
    ``IntegrityError`` into an operator-readable reason *before* the confirmation is
    consumed, so a refused enable does not burn the one-time nonce.
    """
    if is_primary:
        clash = conn.execute(
            "SELECT bot_id FROM bot_registry WHERE is_primary=1 AND bot_id<>?",
            (int(bot_id),),
        ).fetchone()
        if clash is not None:
            raise BotRegistryConflict("another primary bot is already registered")
    elif rep_id is not None:
        clash = conn.execute(
            "SELECT bot_id FROM bot_registry WHERE rep_id=? AND status='active' AND bot_id<>?",
            (int(rep_id), int(bot_id)),
        ).fetchone()
        if clash is not None:
            raise BotRegistryConflict(
                "this representative already has an active bot; disable or reassign it first")


def prepare_bot_enable(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                       now: int, ttl_seconds: int = 300, source_bot_id: int | None = None) -> dict[str, Any]:
    """Preview re-activating a disabled bot.

    ``disable_bot`` had no counterpart: once a bot was disabled the only path back to
    ``active`` was ``activate_bot``, which accepts a ``pending`` row — so a disabled
    bot was bricked permanently. This restores the missing half of the lifecycle.
    """
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,rep_id,is_primary,username FROM bot_registry "
                "WHERE bot_id=?", (selected,),
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            if str(row["status"]) != "disabled":
                raise BotRegistryConflict("only a disabled bot can be enabled")
            revision = int(row["revision"])
            _assert_slot_free(conn, selected, row["rep_id"], bool(row["is_primary"]))
            confirmation = create_confirmation(
                conn, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.enable",
                target_type="bot_registry", target_id=selected, expected_revision=revision,
                payload={"bot_id": selected, "rep_id": row["rep_id"],
                         "is_primary": bool(row["is_primary"]),
                         "username": row["username"], "revision": revision},
                now=now, ttl_seconds=ttl_seconds,
            )
    except ConfirmationError as exc:
        raise BotRegistryError("enable preview could not be created") from exc
    return {"bot_id": selected, "status": "disabled", "revision": revision,
            "rep_id": row["rep_id"], "is_primary": bool(row["is_primary"]),
            "username": row["username"], "confirmation": confirmation}


def enable_bot(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
               nonce: str, now: int, source_bot_id: int | None = None) -> dict[str, Any]:
    """Re-activate a disabled bot exactly once; the counterpart of ``disable_bot``."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision FROM bot_registry WHERE bot_id=?", (selected,)
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            status, revision = str(row["status"]), int(row["revision"])
            if status == "disabled":
                expected = revision
            elif status == "active" and revision > 1:
                expected = revision - 1
            else:
                raise BotRegistryConflict("only a disabled bot can be enabled")
            consumed = consume_confirmation(
                conn, nonce=nonce, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.enable", target_type="bot_registry", target_id=selected,
                expected_revision=expected, now=now,
            )
            if consumed["replayed"]:
                return {"bot_id": selected, "status": status, "revision": revision, "replayed": True}
            if status == "active":
                return {"bot_id": selected, "status": "active", "revision": revision,
                        "replayed": bool(consumed["replayed"])}
            conn.execute(
                "UPDATE bot_registry SET status='active',verified_at=?,revision=revision+1 "
                "WHERE bot_id=? AND status='disabled'", (now, selected),
            )
            return {"bot_id": selected, "status": "active", "revision": revision + 1,
                    "replayed": False}
    except sqlite3.IntegrityError:
        raise BotRegistryConflict(
            "primary slot or active representative uniqueness was violated") from None
    except ConfirmationError as exc:
        raise BotRegistryError("enable confirmation is invalid, stale or expired") from exc


def prepare_bot_reassign(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                         new_rep_id: int | None, now: int,
                         ttl_seconds: int = 300, source_bot_id: int | None = None) -> dict[str, Any]:
    """Preview moving a bot to another representative, or confiscating it to root.

    ``new_rep_id=None`` confiscates the bot to root: the offending representative
    loses the bot without the owner having to destroy its registration.
    """
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    target = None if new_rep_id is None else _positive(new_rep_id, "new_rep_id")
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,rep_id,is_primary FROM bot_registry WHERE bot_id=?",
                (selected,),
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            if bool(row["is_primary"]):
                raise BotRegistryConflict("the primary bot cannot be reassigned")
            if target is not None:
                if conn.execute(
                    "SELECT 1 FROM representatives WHERE id=? AND is_active=1 "
                    "AND deleted_at IS NULL", (target,),
                ).fetchone() is None:
                    raise BotRegistryConflict("representative is inactive or unavailable")
                _assert_slot_free(conn, selected, target, False)
            revision = int(row["revision"])
            confirmation = create_confirmation(
                conn, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.reassign",
                target_type="bot_registry", target_id=selected, expected_revision=revision,
                payload={"bot_id": selected, "rep_id": row["rep_id"],
                         "new_rep_id": target, "revision": revision},
                now=now, ttl_seconds=ttl_seconds,
            )
    except ConfirmationError as exc:
        raise BotRegistryError("reassign preview could not be created") from exc
    return {"bot_id": selected, "status": str(row["status"]), "revision": revision,
            "rep_id": row["rep_id"], "new_rep_id": target,
            "confirmation": confirmation}


def reassign_bot(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                 new_rep_id: int | None, nonce: str, now: int, source_bot_id: int | None = None) -> dict[str, Any]:
    """Move a bot to another representative, or confiscate it to root (``None``)."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    target = None if new_rep_id is None else _positive(new_rep_id, "new_rep_id")
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,rep_id,is_primary FROM bot_registry WHERE bot_id=?",
                (selected,),
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            if bool(row["is_primary"]):
                raise BotRegistryConflict("the primary bot cannot be reassigned")
            revision = int(row["revision"])
            consumed = consume_confirmation(
                conn, nonce=nonce, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.reassign", target_type="bot_registry", target_id=selected,
                expected_revision=revision, now=now,
            )
            if consumed["replayed"]:
                return {"bot_id": selected, "rep_id": row["rep_id"], "revision": revision, "replayed": True}
            if row["rep_id"] == target:
                return {"bot_id": selected, "rep_id": target, "revision": revision,
                        "replayed": bool(consumed["replayed"])}
            conn.execute(
                "UPDATE bot_registry SET rep_id=?,revision=revision+1 WHERE bot_id=?",
                (target, selected),
            )
            return {"bot_id": selected, "rep_id": target, "revision": revision + 1,
                    "replayed": False}
    except sqlite3.IntegrityError:
        raise BotRegistryConflict(
            "this representative already has an active bot; disable it first") from None
    except ConfirmationError as exc:
        raise BotRegistryError("reassign confirmation is invalid, stale or expired") from exc


def prepare_bot_delete(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
                       now: int, ttl_seconds: int = 300, source_bot_id: int | None = None) -> dict[str, Any]:
    """Preview a hard delete, so an irreversible removal is always confirmed first."""
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,rep_id,is_primary FROM bot_registry WHERE bot_id=?",
                (selected,),
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            if bool(row["is_primary"]):
                raise BotRegistryConflict("the primary bot cannot be deleted")
            if str(row["status"]) == "active":
                raise BotRegistryConflict("an active bot must be disabled before deletion")
            revision = int(row["revision"])
            confirmation = create_confirmation(
                conn, actor_tg_id=actor,
                bot_id=selected if source_bot_id is None else source_bot_id,
                action="bot.delete",
                target_type="bot_registry", target_id=selected, expected_revision=revision,
                payload={"bot_id": selected, "rep_id": row["rep_id"],
                         "revision": revision},
                now=now, ttl_seconds=ttl_seconds,
            )
    except ConfirmationError as exc:
        raise BotRegistryError("delete preview could not be created") from exc
    return {"bot_id": selected, "status": str(row["status"]), "revision": revision,
            "confirmation": confirmation}


def delete_bot(conn: sqlite3.Connection, *, actor_tg_id: int, bot_id: int,
               now: int, nonce: str | None = None, source_bot_id: int | None = None) -> dict[str, Any]:
    """Remove a bot from the registry when nothing operational depends on it.

    ``PRAGMA foreign_keys`` is ON, so a bot that ever served a customer, order, ticket
    or good cannot be deleted. That refusal is reported as a readable conflict rather
    than a raw ``IntegrityError``, and the operator is told to disable it instead.

    When ``nonce`` is supplied the one-shot confirmation is consumed in the same
    transaction as the delete, so a replayed press cannot delete a second time; the
    UI always passes it.
    """
    actor, selected, now = _root(actor_tg_id), _positive(bot_id, "bot_id"), _now(now)
    try:
        with _atomic(conn):
            row = conn.execute(
                "SELECT status,revision,is_primary FROM bot_registry WHERE bot_id=?",
                (selected,),
            ).fetchone()
            if row is None:
                raise BotRegistryError("bot registration does not exist")
            if str(row["status"]) == "active":
                raise BotRegistryConflict("an active bot must be disabled before deletion")
            if bool(row["is_primary"]):
                raise BotRegistryConflict("the primary bot cannot be deleted")
            revision = int(row["revision"])
            if nonce is not None:
                consumed = consume_confirmation(
                    conn, nonce=nonce, actor_tg_id=actor,
                    bot_id=selected if source_bot_id is None else source_bot_id,
                    action="bot.delete", target_type="bot_registry", target_id=selected,
                    expected_revision=revision, now=now,
                )
                if consumed["replayed"]:
                    return {"bot_id": selected, "status": str(row["status"]),
                            "revision": revision, "replayed": True}
            conn.execute("DELETE FROM bot_registry WHERE bot_id=?", (selected,))
            return {"bot_id": selected, "status": "deleted", "revision": revision}
    except sqlite3.IntegrityError:
        raise BotRegistryConflict(
            "this bot has operational history; disable it instead of deleting it") from None
    except ConfirmationError as exc:
        raise BotRegistryError("delete confirmation is invalid, stale or expired") from exc


def disable_bots_for_rep(conn: sqlite3.Connection, *, rep_id: int, now: int) -> int:
    """Disable every active dedicated bot of one representative.

    The same statement ``database._disable_rep_bots`` runs inside the suspension
    transaction; this entry point serves callers that already hold a connection.
    """
    selected, now = _positive(rep_id, "rep_id"), _now(now)
    with _atomic(conn):
        cur = conn.execute(
            "UPDATE bot_registry SET status='disabled', revision=revision+1 "
            "WHERE rep_id=? AND status='active'", (selected,))
        return cur.rowcount or 0


__all__ = [
    "BotRegistryError", "BotRegistryPermissionError", "BotVerificationError",
    "BotRegistryConflict", "verify_bot_registration", "activate_bot", "prepare_pending_activation",
    "prepare_bot_disable", "disable_bot", "prepare_bot_enable", "enable_bot",
    "prepare_bot_reassign", "reassign_bot", "prepare_bot_delete", "delete_bot",
    "disable_bots_for_rep",
]
