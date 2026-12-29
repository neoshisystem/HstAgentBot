"""Durable, encrypted preparation of v5.2 panel operations."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import json
import os
from dataclasses import dataclass
import sqlite3
import uuid
from collections.abc import Mapping
from typing import Any, Iterator

from access_service import _actor, _authorize_row
from confirmation_service import consume_confirmation
from crypto_store import decrypt_secret, encrypt_secret
from eligibility_service import can_renew_existing

class OperationError(ValueError):
    """A panel operation cannot be prepared safely."""
class OperationUnauthorized(OperationError):
    """The actor cannot operate on this account through this bot."""
class OperationConflict(OperationError):
    """An order, confirmation or idempotency key conflicts with this operation."""
class OperationBusy(OperationError):
    """The account already has an unresolved panel operation."""

_FORBIDDEN_EXPECTED_PARTS = (
    "secret", "password", "token", "cipher", "authorization",
    "credential", "private_key", "api_key", "sub_id", "session",
)

@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    if conn.in_transaction:
        conn.execute("SAVEPOINT w09_prepare")
        try:
            yield
            conn.execute("RELEASE SAVEPOINT w09_prepare")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT w09_prepare")
            conn.execute("RELEASE SAVEPOINT w09_prepare")
            raise
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

def _positive(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise OperationError(f"{name} must be a positive integer")
    return value

def _now(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise OperationError("now must be a non-negative UTC epoch-seconds integer")
    return value

def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise OperationError("operation payload must be finite JSON data") from exc

def _expected_public(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        raise OperationError("expected_effect nesting is too deep")
    if value is None or isinstance(value, (str, int, bool)):
        if isinstance(value, str) and len(value) > 2048:
            raise OperationError("expected_effect string is too long")
        return value
    if isinstance(value, float):
        raise OperationError("expected_effect must use exact integer values, not floats")
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 100:
                raise OperationError("expected_effect keys must be short strings")
            if any(part in key.casefold() for part in _FORBIDDEN_EXPECTED_PARTS):
                raise OperationError(f"secret-like field is forbidden in expected_effect: {key}")
            result[key] = _expected_public(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        if len(value) > 100:
            raise OperationError("expected_effect list is too large")
        return [_expected_public(item, depth=depth + 1) for item in value]
    raise OperationError("expected_effect must contain only JSON-compatible public values")

def _operation_result(conn: sqlite3.Connection, row: sqlite3.Row, *, replayed: bool) -> dict[str, Any]:
    try:
        request_payload = json.loads(decrypt_secret(str(row["request_cipher"]), "hstagent/columns/v1"))
    except Exception as exc:
        raise OperationError("stored operation request failed authentication") from exc
    return {
        "operation_id": str(row["operation_id"]),
        "order_id": str(row["order_id"]) if row["order_id"] is not None else None,
        "account_id": int(row["account_id"]) if row["account_id"] is not None else None,
        "panel_id": int(row["panel_id"]), "kind": str(row["kind"]),
        "state": str(row["state"]), "generation": int(row["generation"]),
        "lock_key": str(row["lock_key"]),
        "candidate_id": str(request_payload["candidate_id"]),
        "request": request_payload["request"],
        "expected_effect": json.loads(str(row["expected_effect_json"])),
        "replayed": replayed,
    }

def account_operation_busy(conn, account_id, account_code, now):
    """Check both lock formats under the caller's account-write transaction."""
    key = f"account:{account_id}"
    legacy = f"account-renewal:{str(account_code or '').strip().lower()}"
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='operation_locks'").fetchone() and conn.execute(
        "SELECT 1 FROM operation_locks WHERE lock_key IN (?,?) AND expires_at>?", (key, legacy, now),
    ).fetchone():
        return True
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone() is not None and conn.execute(
        "SELECT 1 FROM panel_operations WHERE lock_key=? "
        "AND state IN ('prepared','dispatching','needs_reconciliation')", (key,),
    ).fetchone() is not None


def prepare_operation(
    conn: sqlite3.Connection, *, confirmation_nonce: str, actor_tg_id: int,
    bot_id: int, order_id: str, account_id: int, kind: str,
    request: Mapping[str, Any], expected_effect: Mapping[str, Any],
    idempotency_key: str, now: int,
) -> dict[str, Any]:
    """Re-authorize, lock, consume confirmation and persist an encrypted request atomically.

    This method performs no network I/O. The order remains accepted until W09.4
    supplies evidence-backed finalization; its revision is advanced here as the
    durable preparation boundary.
    """
    actor_tg_id, bot_id, account_id = (
        _positive(actor_tg_id, "actor_tg_id"), _positive(bot_id, "bot_id"),
        _positive(account_id, "account_id"),
    )
    now = _now(now)
    order_id, kind, idempotency_key = (
        str(order_id or "").strip(), str(kind or "").strip().lower(),
        str(idempotency_key or "").strip(),
    )
    if not order_id or len(order_id) > 200 or not kind or len(kind) > 60:
        raise OperationError("order_id and kind are required")
    if not idempotency_key or len(idempotency_key) > 200:
        raise OperationError("idempotency_key is required")
    if not isinstance(confirmation_nonce, str):
        raise OperationError("confirmation_nonce is required")
    if not isinstance(request, Mapping) or not isinstance(expected_effect, Mapping):
        raise OperationError("request and expected_effect must be mappings")
    if not isinstance(expected_effect.get("snapshot"), Mapping):
        raise OperationError("expected_effect.snapshot is required")

    request_value = dict(request)
    snapshot = _expected_public(expected_effect["snapshot"])
    target_effect = _expected_public(expected_effect.get("target", {}))
    snapshot["account_id"] = account_id
    snapshot["panel_id"] = int(expected_effect["snapshot"].get("panel_id", 0) or 0)
    snapshot_revision = expected_effect["snapshot"].get("account_revision")
    if snapshot_revision is not None and (
        isinstance(snapshot_revision, bool) or not isinstance(snapshot_revision, int)
    ):
        raise OperationError("snapshot.account_revision must be an integer")
    with _atomic(conn):
        prior = conn.execute(
            "SELECT * FROM panel_operations WHERE idempotency_key=?", (idempotency_key,)
        ).fetchone()
        if prior is not None:
            if (str(prior["order_id"] or "") != order_id
                or int(prior["actor_tg_id"]) != actor_tg_id
                or int(prior["bot_id"]) != bot_id
                or int(prior["account_id"] or 0) != account_id
                or str(prior["kind"]) != kind):
                raise OperationConflict("idempotency_key is already bound to another operation")
            result = _operation_result(conn, prior, replayed=True)
            supplied_snapshot = dict(snapshot)
            if supplied_snapshot.get("account_revision") is None:
                supplied_snapshot["account_revision"] = result["expected_effect"]["snapshot"].get("account_revision")
            if supplied_snapshot.get("panel_id") == 0:
                supplied_snapshot["panel_id"] = result["panel_id"]
            if result["request"] != request_value:
                raise OperationConflict("idempotency replay changed the encrypted request")
            supplied_hash = hashlib.sha256(_canonical(supplied_snapshot).encode("utf-8")).hexdigest()
            if result["expected_effect"].get("snapshot_sha256") != supplied_hash:
                raise OperationConflict("idempotency replay changed the expected snapshot")
            return result

        account = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account_id,)
        ).fetchone()
        if account is None or account["panel_id"] is None:
            raise OperationUnauthorized("account is missing, deleted or not bound to a panel")
        panel_id = int(account["panel_id"])
        if snapshot["panel_id"] not in {0, panel_id}:
            raise OperationConflict("expected snapshot panel differs from the account panel")
        snapshot["panel_id"] = panel_id
        snapshot["account_revision"] = int(account["revision"])
        snapshot_json = _canonical(snapshot)
        snapshot_hash = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        addon = request_value.get("addon")
        on_hold_volume = (kind == "vpn_addon" and isinstance(addon, Mapping)
                          and type(addon.get("add_bytes")) is int and addon["add_bytes"] > 0
                          and addon.get("add_days") == 0)
        if str(snapshot.get("time_mode", "dated")) == "on_hold" and not on_hold_volume:
            raise OperationUnauthorized("on-hold account cannot be prepared for renewal")

        actor_row = conn.execute(
            "SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?", (actor_tg_id,)
        ).fetchone()
        if actor_row is None:
            raise OperationUnauthorized("active Telegram actor is not registered")
        from identity_service import active_rep_membership
        membership = active_rep_membership(conn, actor_tg_id)
        actor = _actor({
            "actor_tg_id": actor_tg_id,
            "is_blocked": bool(actor_row["is_blocked"]),
            "rep_id": membership["rep_id"] if membership else None,
        })
        if not _authorize_row(conn, actor, account, "renew"):
            raise OperationUnauthorized("actor is not authorized to renew this account")

        bot = conn.execute(
            "SELECT rep_id,is_primary,status FROM bot_registry WHERE bot_id=?", (bot_id,)
        ).fetchone()
        if bot is None or str(bot["status"]) != "active":
            raise OperationUnauthorized("active bot registry identity is unavailable")
        if bool(bot["is_primary"]):
            if bot["rep_id"] is not None:
                raise OperationUnauthorized("primary bot cannot be assigned to a representative")
            merchant_key = "root"
        else:
            if bot["rep_id"] is None:
                raise OperationUnauthorized("dedicated bot has no merchant identity")
            merchant_key = f"rep:{int(bot['rep_id'])}"
        order = conn.execute(
            "SELECT o.order_id,o.actor_tg_id,o.bot_id,o.merchant_key,o.purpose,o.status,"
            "o.revision,q.account_id,q.panel_id "
            "FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id WHERE o.order_id=?",
            (order_id,),
        ).fetchone()
        if (order is None or int(order["actor_tg_id"]) != actor_tg_id
            or int(order["bot_id"]) != bot_id or str(order["merchant_key"]) != merchant_key
            or str(order["status"]) != "accepted"
            or str(order["purpose"]) not in {"vpn_renew", "vpn_addon"}
            or int(order["account_id"] or 0) != account_id
            or int(order["panel_id"] or 0) != panel_id):
            raise OperationConflict("accepted order does not match the actor, bot, merchant and account")
        if request_value.get("account_checkout") is not None:
            from checkout_identity import validate_account_checkout
            from quote_service import load_accepted_order_quote
            payable = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
            quote = load_accepted_order_quote(conn, payable)
            if quote["spec"].get("account_checkout") != request_value["account_checkout"]:
                raise OperationUnauthorized("operation changed the frozen checkout binding")
            validate_account_checkout(conn, account, quote, rail=payable["payment_rail"])
        elif str(account["seller_key"] or "root") != merchant_key:
            raise OperationUnauthorized("account seller does not match the registered bot")

        actor_type = "rep" if str(actor_row["role"]).lower() in {"rep", "representative", "reseller"} else "end_user"
        if not can_renew_existing(
            conn, panel_id=panel_id, actor_type=actor_type,
            rep_id=int(actor_row["rep_id"]) if actor_row["rep_id"] is not None else None,
            actor_tier=actor_row["tier"], is_root=bool(actor["root"]), on_hold=False,
        ):
            raise OperationUnauthorized("panel lifecycle, audience or capability does not allow renewal")

        confirmation = conn.execute(
            "SELECT action,target_type,target_id,expected_revision,expires_at,consumed_at,operation_id "
            "FROM action_confirmations WHERE nonce=?", (confirmation_nonce,)
        ).fetchone()
        if confirmation is None:
            raise OperationConflict("one-use confirmation does not exist")
        if (str(confirmation["action"]) != "panel.operation.prepare"
            or str(confirmation["target_type"]) != "account"
            or str(confirmation["target_id"]) != str(account_id)
            or int(confirmation["expected_revision"]) != int(account["revision"])):
            raise OperationConflict("confirmation action, target or account revision is stale")
        if confirmation["consumed_at"] is not None:
            linked = str(confirmation["operation_id"] or "")
            if not linked:
                raise OperationConflict("consumed confirmation has no operation link")
            linked_row = conn.execute(
                "SELECT * FROM panel_operations WHERE operation_id=?", (linked,)
            ).fetchone()
            if linked_row is None:
                raise OperationConflict("consumed confirmation operation is missing")
            if str(linked_row["idempotency_key"]) != idempotency_key:
                raise OperationConflict("confirmation replay must resolve to its original idempotency key")
            return _operation_result(conn, linked_row, replayed=True)

        lock_key = f"account:{account_id}"
        if account_operation_busy(conn, account_id, account["account_code"], now):
            raise OperationBusy("account has an unresolved operation; reconciliation is required")

        operation_id, candidate_id = str(uuid.uuid4()), str(uuid.uuid4())
        request_payload = {
            "candidate_id": candidate_id, "account_id": account_id,
            "panel_id": panel_id, "order_id": order_id, "kind": kind,
            "request": request_value,
        }
        request_cipher = encrypt_secret(_canonical(request_payload), "hstagent/columns/v1")
        expected_json = _canonical({
            "snapshot": snapshot, "snapshot_sha256": snapshot_hash, "target": target_effect,
        })
        lock_token = uuid.uuid4().hex
        consumed = consume_confirmation(
            conn, nonce=confirmation_nonce, actor_tg_id=actor_tg_id, bot_id=bot_id,
            action="panel.operation.prepare", target_type="account", target_id=account_id,
            expected_revision=int(account["revision"]), now=now, operation_id=operation_id,
        )
        if consumed["operation_id"] != operation_id or consumed["replayed"]:
            raise OperationConflict("confirmation was consumed by another operation")
        changed = conn.execute(
            "UPDATE payment_orders SET revision=revision+1 "
            "WHERE order_id=? AND status='accepted' AND revision=?",
            (order_id, int(order["revision"])),
        )
        if changed.rowcount != 1:
            raise OperationConflict("order changed while the operation was being prepared")
        conn.execute(
            "INSERT INTO panel_operations("
            "operation_id,order_id,actor_tg_id,bot_id,account_id,panel_id,kind,"
            "request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,"
            "generation,lease_until,evidence_json,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,'prepared',?,?,?,0,NULL,NULL,?,?)",
            (operation_id, order_id, actor_tg_id, bot_id, account_id, panel_id,
             kind, request_cipher, expected_json, lock_key, lock_token,
             idempotency_key, now, now),
        )
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        return _operation_result(conn, row, replayed=False)

__all__ = [
    "OperationError", "OperationUnauthorized", "OperationConflict", "OperationBusy",
    "prepare_operation",
]


def _finalization_evidence(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise OperationError("finalization evidence must be a mapping")
    result: dict[str, Any] = {}
    forbidden = ("secret", "password", "token", "cipher", "authorization",
                 "credential", "private_key", "api_key", "sub_id", "session")
    for key, item in value.items():
        if not isinstance(key, str) or not key or any(part in key.casefold() for part in forbidden):
            raise OperationError("finalization evidence contains a forbidden field")
        if isinstance(item, Mapping):
            result[key] = _finalization_evidence(item)
        elif isinstance(item, (list, tuple)):
            result[key] = list(item)
        elif item is None or isinstance(item, (str, int, bool)):
            result[key] = item
        else:
            raise OperationError("finalization evidence must contain JSON-safe values")
    return result


def _same_effect(expected: Mapping[str, Any], observed: Mapping[str, Any]) -> bool:
    """Compare every expected target field; extra live fields are harmless."""
    return all(key in observed and observed[key] == value for key, value in expected.items())


def _insert_operation_notice(
    conn: sqlite3.Connection, *, operation_id: str, bot_id: int,
    recipient_tg_id: int, outcome: str,
) -> None:
    event_key = f"panel-operation:{operation_id}:{outcome}"
    resource_cipher = encrypt_secret(operation_id, "hstagent/columns/v1")
    conn.execute(
        "INSERT INTO delivery_outbox(event_key,bot_id,chat_id,thread_id,purpose,"
        "resource_type,resource_id,state,next_attempt_at) "
        "VALUES(?,?,?,NULL,'panel_operation_result','operation',?,'pending',0) "
        "ON CONFLICT(event_key,bot_id,chat_id,purpose) DO NOTHING",
        (event_key, bot_id, recipient_tg_id, resource_cipher),
    )
    row = conn.execute(
        "SELECT resource_type,resource_id,chat_id,thread_id FROM delivery_outbox "
        "WHERE event_key=? AND bot_id=? AND purpose='panel_operation_result'",
        (event_key, bot_id),
    ).fetchone()
    try:
        stored_resource = decrypt_secret(str(row[1]), "hstagent/columns/v1") if row is not None else ""
    except Exception as exc:
        raise OperationConflict("stored operation notification reference failed authentication") from exc
    if row is None or (str(row[0]), stored_resource, int(row[2]), row[3]) != (
        "operation", operation_id, recipient_tg_id, None
    ):
        raise OperationConflict("operation notification idempotency key conflicts")


def finalize_success(
    conn: sqlite3.Connection, *, operation_id: str, generation: int,
    evidence: Mapping[str, Any], now: int,
    account_mapping: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically map the account, capture holds, complete the order and enqueue delivery.

    The caller must supply evidence from the same dispatch generation or a
    reconciliation that positively matched the stored expected effect.  This
    function performs no network I/O.
    """
    now = _now(now)
    operation_id = str(operation_id or "").strip()
    if not operation_id or len(operation_id) > 200:
        raise OperationError("operation_id is required")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise OperationError("generation must be a positive integer")
    safe_evidence = _finalization_evidence(evidence)
    replay_state = None
    with _atomic(conn):
        row = conn.execute(
            "SELECT operation_id,order_id,actor_tg_id,bot_id,account_id,panel_id,state,"
            "generation,lock_token,expected_effect_json,evidence_json "
            "FROM panel_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise OperationError("panel operation does not exist")
        state, current_generation = str(row["state"]), int(row["generation"])
        if state == "succeeded":
            if current_generation != generation:
                raise OperationConflict("success replay belongs to another generation")
            prior = json.loads(str(row["evidence_json"] or "{}"))
            return {"operation_id": operation_id, "state": "succeeded", "replayed": True,
                    "evidence": prior}
        if state not in {"dispatching", "needs_reconciliation"} or current_generation != generation:
            raise OperationConflict("operation state or generation is not finalizable")
        if not str(row["lock_token"] or ""):
            raise OperationConflict("operation lock ownership token is missing")
        outcome = str(safe_evidence.get("outcome", ""))
        reconciled = safe_evidence.get("reconciliation_state") == "applied"
        if outcome != "success" and not reconciled:
            raise OperationConflict("success requires positive applied evidence")
        expected = json.loads(str(row["expected_effect_json"] or "{}"))
        expected_target = expected.get("target", {}) if isinstance(expected, dict) else {}
        observed = safe_evidence.get("expected_effect", safe_evidence.get("actual_effect", {}))
        if not isinstance(observed, Mapping):
            raise OperationConflict("observed expected_effect must be an object")
        if isinstance(observed.get("target"), Mapping):
            observed = observed["target"]
        if expected_target and not _same_effect(expected_target, observed):
            raise OperationConflict("observed panel effect does not match the stored target")

        allowed = {"email", "customer_name", "enable", "total_gb", "expiry_time", "sub_id"}
        mapping = account_mapping if account_mapping is not None else {
            key: value for key, value in observed.items() if key in allowed
        }
        if mapping is not None:
            if not isinstance(mapping, Mapping):
                raise OperationError("account_mapping must be a mapping")
            allowed = {"email", "customer_name", "enable", "total_gb", "expiry_time", "sub_id"}
            unknown = set(mapping) - allowed
            if unknown:
                raise OperationError("account_mapping contains unsupported fields")
            assignments: list[str] = []
            values: list[Any] = []
            for key in ("email", "customer_name", "enable", "total_gb", "expiry_time"):
                if key in mapping:
                    value = mapping[key]
                    if key == "enable" and value not in (0, 1, False, True):
                        raise OperationError("account enable must be boolean")
                    if key in {"total_gb", "expiry_time"} and (
                        isinstance(value, bool) or not isinstance(value, (int, float))
                    ):
                        raise OperationError(f"account {key} must be numeric")
                    if key in {"email", "customer_name"} and not isinstance(value, str):
                        raise OperationError(f"account {key} must be text")
                    assignments.append(f"{key}=?")
                    values.append(int(value) if key == "enable" else value)
            if "sub_id" in mapping:
                raw_sub_id = mapping["sub_id"]
                if not isinstance(raw_sub_id, str) or not raw_sub_id:
                    raise OperationError("sub_id must be non-empty text")
                assignments.extend(["sub_id=NULL", "sub_id_cipher=?"])
                values.append(encrypt_secret(raw_sub_id, "hstagent/columns/v1"))
            if assignments:
                values.extend([int(row["account_id"]), int(row["panel_id"])])
                changed = conn.execute(
                    "UPDATE accounts SET " + ",".join(assignments) +
                    " WHERE id=? AND panel_id=? AND deleted_at IS NULL",
                    tuple(values),
                )
                if changed.rowcount != 1:
                    raise OperationConflict("account mapping target is missing or moved to another panel")

        order_id = str(row["order_id"] or "")
        purchase = False
        if order_id:
            order = conn.execute(
                "SELECT status,purpose,payment_rail FROM payment_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                raise OperationConflict("operation payment order is missing")
            order_state = str(order[0])
            purchase = order["purpose"] == "vpn_buy"
            if order_state == "accepted":
                holds = conn.execute(
                    "SELECT source_key,state FROM financial_holds WHERE order_id=? "
                    "AND state IN ('active','captured')", (order_id,)
                ).fetchall()
                hold_count = len(holds)
                if order["payment_rail"] == "wallet" and not hold_count:
                    raise OperationConflict("wallet success requires its financial reservations")
                if order["payment_rail"] == "card_to_card" and any(
                        not str(h["source_key"]).startswith("edge:") for h in holds):
                    # CP0166/SVC-01: card orders legitimately carry captured
                    # upstream edge holds; a wallet hold on a card order is
                    # still a rail conflict.
                    raise OperationConflict("card success conflicts with wallet reservations")
                if hold_count:
                    from financial_service import capture_holds
                    capture_holds(conn, order_id=order_id, actor_id=int(row["actor_tg_id"]), now=now)
                else:
                    conn.execute(
                        "UPDATE payment_orders SET status='completed',revision=revision+1 "
                        "WHERE order_id=? AND status='accepted'", (order_id,)
                    )
            elif order_state != "completed":
                raise OperationConflict("payment order is not capturable")
            from checkout_promotions import complete_promotions
            complete_promotions(conn, order_id, now=now)
        _insert_operation_notice(
            conn, operation_id=operation_id, bot_id=int(row["bot_id"]),
            recipient_tg_id=int(row["actor_tg_id"]), outcome="succeeded",
        )
        if order_id:
            from checkout_ui import enqueue_order_audience_notices
            enqueue_order_audience_notices(conn, order_id, "completed")
        evidence_json = _canonical(safe_evidence)
        changed = conn.execute(
            "UPDATE panel_operations SET state='succeeded',evidence_json=?,lease_until=NULL,"
            "updated_at=? WHERE operation_id=? AND generation=? "
            "AND lock_token=? AND state IN ('dispatching','needs_reconciliation')",
            (evidence_json, now, operation_id, generation, str(row["lock_token"])),
        )
        if changed.rowcount != 1:
            raise OperationConflict("operation generation or lock ownership changed")
        if purchase:
            _allocate_purchase_capacity(conn, order_id, int(row["panel_id"]), int(row["account_id"]))
        replay_state = {"operation_id": operation_id, "state": "succeeded",
                        "replayed": False, "evidence": safe_evidence}
    return replay_state


def _allocate_purchase_capacity(conn, order_id, panel_id, account_id):
    from capacity_service import release_capacity

    reservation = conn.execute(
        "SELECT reservation_id,state,account_id FROM capacity_reservations WHERE order_id=? AND panel_id=?",
        (order_id, panel_id),
    ).fetchone()
    if reservation is not None and reservation["state"] == "allocated" and reservation["account_id"] == account_id:
        return
    if (reservation is None or reservation["account_id"] not in (None, account_id)
            or not release_capacity(conn, reservation["reservation_id"], outcome="allocated", account_id=account_id)):
        raise OperationConflict("purchase capacity could not be allocated to the verified account")


def finalize_failure(
    conn: sqlite3.Connection, *, operation_id: str, generation: int,
    evidence: Mapping[str, Any], now: int,
) -> dict[str, Any]:
    """Finalize only a proven non-application; UNKNOWN never releases funds or locks."""
    now = _now(now)
    operation_id = str(operation_id or "").strip()
    if not operation_id or isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise OperationError("operation identity and generation are required")
    safe_evidence = _finalization_evidence(evidence)
    if safe_evidence.get("not_applied_proven") is not True or not str(safe_evidence.get("proof") or "").strip():
        raise OperationConflict("definite failure requires explicit not_applied_proven evidence")
    result: dict[str, Any]
    with _atomic(conn):
        row = conn.execute(
            "SELECT order_id,actor_tg_id,bot_id,state,generation,lock_token,lease_until "
            "FROM panel_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            raise OperationError("panel operation does not exist")
        state = str(row["state"])
        if state == "definite_failure":
            if int(row["generation"]) != generation:
                raise OperationConflict("failure replay belongs to another generation")
            return {"operation_id": operation_id, "state": state, "replayed": True}
        if state not in {"dispatching", "needs_reconciliation"} or int(row["generation"]) != generation:
            raise OperationConflict("operation state or generation is not finalizable")
        if not str(row["lock_token"] or ""):
            raise OperationConflict("operation lock ownership token is missing")
        # Record the proven outcome in this same transaction before reversal.
        # reverse_order independently rejects every still-unresolved operation.
        evidence_json = _canonical(safe_evidence)
        changed = conn.execute(
            "UPDATE panel_operations SET state='definite_failure',evidence_json=?,lease_until=NULL,"
            "updated_at=? WHERE operation_id=? AND generation=? AND lock_token=? "
            "AND state IN ('dispatching','needs_reconciliation')",
            (evidence_json, now, operation_id, generation, str(row["lock_token"])),
        )
        if changed.rowcount != 1:
            raise OperationConflict("operation generation or lock ownership changed")
        order_id = str(row["order_id"] or "")
        release_resources = False
        if order_id:
            order = conn.execute(
                "SELECT * FROM payment_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                raise OperationConflict("operation payment order is missing")
            order_state = str(order["status"])
            if order_state == "accepted":
                rail = order["payment_rail"]
                if rail in {"wallet", "card_to_card"} and state == "dispatching":
                    attempt = conn.execute(
                        "SELECT evidence_json FROM operation_attempts WHERE operation_id=? AND attempt_no=? "
                        "AND outcome='definite_failure' AND finished_at IS NOT NULL", (operation_id, generation),
                    ).fetchone()
                    if (row["lease_until"] is not None or attempt is None
                            or _finalization_evidence(json.loads(attempt[0])) != safe_evidence):
                        raise OperationConflict("payment compensation requires the bound failure result")
                if rail == "card_to_card":
                    from payment_service import compensate_card_order
                    compensate_card_order(
                        conn, order=order, operation_id=operation_id,
                        actor_id=int(row["actor_tg_id"]), bot_id=int(row["bot_id"]),
                    )
                elif rail in {"wallet", "exempt"}:
                    if rail == "wallet" and conn.execute(
                        "SELECT 1 FROM financial_holds WHERE order_id=? AND state='captured'", (order_id,),
                    ).fetchone():
                        raise OperationConflict("captured wallet orders require a ledger reversal")
                    conn.execute(
                        "UPDATE payment_orders SET status='cancelled',revision=revision+1 "
                        "WHERE order_id=? AND status='accepted'", (order_id,),
                    )
                else:
                    raise OperationConflict("payment rail requires an explicit compensation decision")
                release_resources = True
            elif order_state == "completed":
                from financial_service import reverse_order
                reversed_result = reverse_order(
                    conn, order_id=order_id, actor_id=int(row["actor_tg_id"]), now=now
                )
                if reversed_result.get("status") not in {"refunded", "operator_exception", "replayed"}:
                    raise OperationConflict("completed payment order could not be reversed")
            elif order_state not in {"cancelled", "closed_refunded", "exception"}:
                raise OperationConflict("payment order is not eligible for definite failure")
        _insert_operation_notice(
            conn, operation_id=operation_id, bot_id=int(row["bot_id"]),
            recipient_tg_id=int(row["actor_tg_id"]), outcome="failed",
        )
        if order_id:
            from checkout_ui import enqueue_order_audience_notices
            enqueue_order_audience_notices(conn, order_id, "failed")
        if release_resources:
            from order_service import release_order_resources
            release_order_resources(conn, order_id=order_id, now=now)
        result = {"operation_id": operation_id, "state": "definite_failure", "replayed": False}
    return result


__all__ = list(__all__) + ["finalize_success", "finalize_failure"]


# ---------------------------------------------------------------------------
# CP0166 WP-05: UNKNOWN recovery policy + directional effect matching.
# Shared by operation_worker / paid_renewal / rotation / reconciliation.
# No schema change: recovery state is persisted inside evidence_json under
# the "unknown_recovery" key (see reconciliation_service).
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UnknownPolicy:
    """Bounded, configurable UNKNOWN handling. Escalation never compensates.

    Defaults: first read-only probe after 30s, exponential backoff capped at
    15min, operator escalation after 1h or 12 probes (whichever first),
    pre-dispatch (provably unsent) retries capped at 8 attempts / 24h before
    dead-letter, prepared rotation intent TTL 15min.
    """
    probe_initial_seconds: int = 30
    probe_max_seconds: int = 900
    escalate_after_seconds: int = 3600
    max_probes: int = 12
    pre_dispatch_max_attempts: int = 8
    pre_dispatch_max_age_seconds: int = 86400
    prepared_ttl_seconds: int = 900

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        bounds = {
            "probe_initial_seconds": ("CP0166_UNKNOWN_PROBE_INITIAL_SECONDS", 5, 3600),
            "probe_max_seconds": ("CP0166_UNKNOWN_PROBE_MAX_SECONDS", 30, 86400),
            "escalate_after_seconds": ("CP0166_UNKNOWN_ESCALATE_AFTER_SECONDS", 60, 604800),
            "max_probes": ("CP0166_UNKNOWN_MAX_PROBES", 1, 100),
            "pre_dispatch_max_attempts": ("CP0166_PRE_DISPATCH_MAX_ATTEMPTS", 1, 50),
            "pre_dispatch_max_age_seconds": ("CP0166_PRE_DISPATCH_MAX_AGE_SECONDS", 60, 2592000),
            "prepared_ttl_seconds": ("CP0166_PREPARED_TTL_SECONDS", 60, 86400),
        }
        values = {}
        for field, (name, low, high) in bounds.items():
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                continue
            try:
                values[field] = max(low, min(high, int(str(raw).strip())))
            except (TypeError, ValueError):
                continue  # malformed config falls back to the safe default
        policy = cls(**values)
        if policy.probe_max_seconds < policy.probe_initial_seconds:
            policy = cls(**{**policy.__dict__,
                            "probe_max_seconds": policy.probe_initial_seconds})
        return policy


def unknown_policy():
    return UnknownPolicy.from_env()


def backoff_seconds(attempt, policy=None, *, seed=""):
    """Exponential backoff with deterministic jitter (stable per operation)."""
    policy = policy or unknown_policy()
    attempt = max(0, int(attempt))
    base = min(policy.probe_max_seconds,
               policy.probe_initial_seconds * (2 ** min(attempt, 20)))
    if seed and attempt >= 2:
        jitter = int(hashlib.sha256(f"{seed}:{attempt}".encode()).hexdigest()[:8], 16)
        base += jitter % max(1, policy.probe_initial_seconds // 2)
    return min(base, policy.probe_max_seconds)


_EXACT_EFFECT_FIELDS = ("quota_mode", "quota_bytes", "time_mode",
                        "expires_at", "on_hold_expiry_ms")
_MANUAL_DISABLE_REASONS = {"manual", "suspended", "admin", "operator", "abuse", "debt"}
_AUTO_DISABLE_REASONS = {"depleted", "expired", "quota_exhausted"}


def _effect_value(source, key):
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def directional_effect_match(before, target, observed, *, now=None, usage_intent=None, reset_verified=False,
                             zero_noop=False, require_reset_evidence=False):
    """Authoritative directional match of an intended panel effect (SVC-16/53/17).

    Preserve requires a nondecreasing counter; reset requires an independent
    exact zero observation from a positive baseline or a verified reset
    from this dispatch. Quota and expiry never substitute for counter proof.
    Unknown usage or enablement makes the effect ambiguous.

    Returns dict(matched, classification, diff, notes) where classification
    is applied | not_applied | conflict | ambiguous. ``not_applied`` is only
    returned when the observed state still equals ``before`` on every
    proving field that the target was supposed to change.
    """
    diff, notes = {}, []
    def val(src, key):
        return _effect_value(src, key)
    proving = [k for k in _EXACT_EFFECT_FIELDS
               if k in (target if isinstance(target, Mapping) else {})
               and val(before, k) != val(target, k)]
    reset = usage_intent == "reset" or (usage_intent is None and type(val(target, "used_bytes")) is int
             and type(val(before, "used_bytes")) is int
             and val(target, "used_bytes") < val(before, "used_bytes"))
    if reset:
        proving.append("used_bytes")
    target_exact = True
    for key in _EXACT_EFFECT_FIELDS:
        if isinstance(target, Mapping) and key not in target:
            continue
        if val(observed, key) != val(target, key):
            target_exact = False
            diff[key] = {"before": val(before, key), "target": val(target, key),
                         "observed": val(observed, key)}
    before_exact = all(val(observed, k) == val(before, k) for k in proving
                       if k != "used_bytes")
    obs_used, before_used = val(observed, "used_bytes"), val(before, "used_bytes")
    usage_valid = (type(obs_used) is int and obs_used >= 0
                   and type(before_used) is int and before_used >= 0)
    if usage_valid:
        if reset and (reset_verified is True or obs_used == 0 < before_used):
            notes.append("used_reset_proven")
        elif obs_used > before_used:
            notes.append("legitimate_traffic_increase")
        elif obs_used < before_used:
            notes.append("used_decreased_concurrently")
        if obs_used != val(target, "used_bytes"):
            diff["used_bytes"] = {"before": before_used,
                                  "target": val(target, "used_bytes"),
                                  "observed": obs_used}
    # Enablement (SVC-17).
    enabled_ok, enabled_conflict = True, False
    t_en, o_en, b_en = val(target, "enabled"), val(observed, "enabled"), val(before, "enabled")
    if type(t_en) is not bool or type(o_en) is not bool or type(b_en) is not bool:
        return {"matched": False, "classification": "ambiguous",
                "diff": diff, "notes": notes + ["enablement_unverified"]}
    if o_en != t_en:
        diff["enabled"] = {"before": b_en, "target": t_en, "observed": o_en}
        if t_en and not o_en:
            # Applied then manually disabled: preserve the disable.
            notes.append("manual_disable_preserved")
        else:
            reason = str(val(before, "disable_reason")
                         or val(target, "disable_reason") or "").casefold()
            depleted = (type(before_used) is int
                        and type(val(before, "quota_bytes")) is int
                        and before_used >= val(before, "quota_bytes"))
            expired = (type(val(before, "expires_at")) is int and type(now) is int
                       and val(before, "expires_at") <= now)
            if reason in _MANUAL_DISABLE_REASONS:
                enabled_ok, enabled_conflict = False, True
                notes.append("manual_suspension_reenabled")
            elif reason in _AUTO_DISABLE_REASONS or depleted or expired:
                notes.append("reenabled_after_depletion_or_expiry")
            else:
                enabled_ok, enabled_conflict = False, True
                notes.append("reenabled_without_depletion_evidence")
    verified_noop = (zero_noop and usage_valid and before_used == obs_used == 0
                     and type(val(target, "used_bytes")) is int and val(target, "used_bytes") == 0
                     and any(key != "used_bytes" for key in proving)
                     and t_en is o_en is b_en)
    reset_proven = usage_valid and (reset_verified is True or verified_noop
                                   or (not require_reset_evidence and obs_used == 0 < before_used))
    if reset and verified_noop:
        notes.append("fresh_zero_noop")
    if reset and not reset_proven:
        diff.setdefault("used_bytes", {"before": before_used,
                                       "target": val(target, "used_bytes"),
                                       "observed": obs_used})
        return {"matched": False, "classification": "ambiguous",
                "diff": diff, "notes": notes + ["reset_unproven"]}
    if not usage_valid or (not reset and obs_used < before_used):
        return {"matched": False, "classification": "ambiguous",
                "diff": diff, "notes": notes + ["usage_preservation_unverified"]}
    if target_exact and proving and enabled_ok:
        return {"matched": True, "classification": "applied",
                "diff": diff, "notes": notes}
    if enabled_conflict and target_exact:
        return {"matched": False, "classification": "conflict",
                "diff": diff, "notes": notes}
    if proving and before_exact and not (reset and type(obs_used) is int
                                         and type(before_used) is int
                                         and obs_used < before_used):
        if type(o_en) is bool and type(b_en) is bool and o_en != b_en:
            return {"matched": False, "classification": "ambiguous",
                    "diff": diff, "notes": notes + ["enablement_changed_without_effect"]}
        return {"matched": False, "classification": "not_applied",
                "diff": diff, "notes": notes}
    if not proving:
        return {"matched": False, "classification": "ambiguous",
                "diff": diff, "notes": notes + ["no_proving_field_changed"]}
    return {"matched": False, "classification": "conflict",
            "diff": diff, "notes": notes}


def sanitize_node_results(value):
    """Keep only authoritative per-node id/status pairs from adapter evidence."""
    if not isinstance(value, (list, tuple)) or len(value) > 256:
        return []
    result, seen = [], set()
    for item in value:
        if not isinstance(item, Mapping):
            continue
        node_id = item.get("nodeId", item.get("node_id"))
        status = item.get("status")
        if type(node_id) is not int or node_id <= 0 or node_id in seen:
            continue
        if status not in ("applied", "pending", "failed", "not_applied",
                          "verified_absent", "unknown"):
            status = "unknown"
        seen.add(node_id)
        result.append({"node_id": node_id, "status": status})
    return sorted(result, key=lambda row: row["node_id"])


__all__ = list(__all__) + [
    "UnknownPolicy", "unknown_policy", "backoff_seconds",
    "directional_effect_match", "sanitize_node_results",
]
