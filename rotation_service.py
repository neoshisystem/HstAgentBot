"""Persistent, order-independent account rotations. Recovery reads never resend."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid

from panel_effects import node_application_unverified
import database
from access_service import _actor, _authorize_row
from confirmation_service import consume_confirmation, create_confirmation
from crypto_store import decrypt_secret, encrypt_secret
from operation_service import _atomic, _canonical, finalize_failure, finalize_success
from operation_worker import claim_prepared, dispatch_claimed
from reconciliation_service import mark_unknown
from v52_models import MutationResult


logger = logging.getLogger(__name__)
KINDS = {"sub": "rotate_subscription_url", "cred": "rotate_connection_credentials"}
_FEATURES = {"sub": "multipanel", "cred": "uuid_disconnect"}
_DOMAIN = "hstagent/columns/v1"
_PANEL_TYPES = {"3x-ui", "3xui", "xui"}


class RotationError(ValueError):
    """A rotation could not be safely prepared or applied."""


def _binding(conn, account_id):
    return conn.execute(
        "SELECT a.*,p.revision AS panel_revision,p.lifecycle,p.panel_type "
        "FROM accounts a JOIN panels p ON p.id=a.panel_id "
        "WHERE a.id=? AND a.deleted_at IS NULL", (account_id,),
    ).fetchone()


def _snapshot(account):
    if account is None:
        raise RotationError("account is not bound to a panel")
    fields = ("panel_id", "panel_revision", "revision", "acl_revision",
              "seller_key", "owner_tg_id", "rep_id")
    result = {key: account[key] for key in fields}
    result["email_hash"] = hashlib.sha256(account["email"].encode()).hexdigest()
    return result


def _require_scope(conn, account, actor_id, bot_id):
    if (account is None or account["lifecycle"] == "maintenance"
            or account["panel_type"].lower().replace("_", "-") not in _PANEL_TYPES):
        raise RotationError("the account panel does not support this rotation")
    user = conn.execute("SELECT is_blocked,rep_id FROM bot_users WHERE telegram_id=?", (actor_id,)).fetchone()
    if user is None or user["is_blocked"]:
        raise RotationError("active actor required")
    actor = _actor({"actor_tg_id": actor_id, "rep_id": user["rep_id"]})
    if not _authorize_row(conn, actor, account, "rotate"):
        raise RotationError("rotation is not authorized")
    bot = conn.execute("SELECT is_primary,rep_id,status FROM bot_registry WHERE bot_id=?", (bot_id,)).fetchone()
    if bot is None or bot["status"] != "active":
        raise RotationError("active bot required")
    merchant = "root" if bot["is_primary"] and bot["rep_id"] is None else f"rep:{bot['rep_id']}"
    if account["seller_key"] != merchant:
        raise RotationError("the account belongs to a different bot scope")


def preview(conn, *, kind, account_id, actor_id, bot_id):
    action = KINDS[kind]
    with _atomic(conn):
        account = _binding(conn, account_id)
        _require_scope(conn, account, actor_id, bot_id)
        return create_confirmation(
            conn, actor_tg_id=actor_id, bot_id=bot_id, action=action,
            target_type=kind, target_id=account_id, expected_revision=account["revision"],
            payload=_snapshot(account), now=int(time.time()),
        )


def prepare(conn, *, nonce, actor_id, bot_id):
    """Bind a nonce and stable encrypted candidate to one operation in one transaction."""
    with _atomic(conn):
        row = conn.execute("SELECT * FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if (row is None or (row["actor_tg_id"], row["bot_id"]) != (actor_id, bot_id)
                or KINDS.get(row["target_type"]) != row["action"]):
            raise RotationError("rotation confirmation does not match")
        kind, account_id = row["target_type"], int(row["target_id"])
        account = _binding(conn, account_id)
        _require_scope(conn, account, actor_id, bot_id)
        existing = row["operation_id"]
        if row["consumed_at"] is not None:
            operation = conn.execute(
                "SELECT operation_id,state FROM panel_operations "
                "WHERE operation_id=? AND idempotency_key=? AND order_id IS NULL "
                "AND actor_tg_id=? AND bot_id=? AND account_id=? AND kind=?",
                (existing, "rotation:" + nonce, actor_id, bot_id, account_id, row["action"]),
            ).fetchone()
            if operation is None:
                raise RotationError("rotation confirmation is cancelled or has no operation")
            return dict(operation)
        if _snapshot(account) != json.loads(row["payload_json"]):
            raise RotationError("account or panel changed after preview")
        db_lock = conn.execute(
            "SELECT 1 FROM panel_operations WHERE account_id=? "
            "AND state IN ('prepared','dispatching','needs_reconciliation') LIMIT 1", (account_id,),
        ).fetchone()
        if db_lock:
            raise RotationError("an operation on this account is unresolved")

        now = int(time.time())
        operation_id, candidate_id = str(uuid.uuid4()), str(uuid.uuid4())
        candidate = secrets.token_hex(12) if kind == "sub" else {"id": str(uuid.uuid4())}
        request = {"candidate": candidate, "email": account["email"], "binding": _snapshot(account)}
        envelope = {"candidate_id": candidate_id, "account_id": account_id, "panel_id": account["panel_id"],
                    "order_id": None, "kind": row["action"], "request": request}
        cipher = encrypt_secret(_canonical(envelope), _DOMAIN)
        consume_confirmation(
            conn, nonce=nonce, actor_tg_id=actor_id, bot_id=bot_id, action=row["action"],
            target_type=kind, target_id=account_id, expected_revision=account["revision"],
            now=now, operation_id=operation_id,
        )
        conn.execute(
            "INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,"
            "request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,'prepared',?,?,?,?,?)",
            (operation_id, actor_id, bot_id, account_id, account["panel_id"], row["action"], cipher,
             _canonical({"target": {"effect_verified": True}}), f"account:{account_id}", uuid.uuid4().hex,
             "rotation:" + nonce, now, now),
        )
        return {"operation_id": operation_id, "state": "prepared"}


def _matches_binding(account, request):
    return (account is not None and _snapshot(account) == request["binding"]
            and account["email"] == request["email"])


def _ref_matches(snapshot, row, request):
    ref = snapshot.get("ref", [])
    return (len(ref) == 3 and ref[:2] == [row["account_id"], row["panel_id"]]
            and ref[2].casefold() == request["email"].casefold())


def _effect_matches(observed, row, request, baseline, kind):
    if observed is None:
        return False
    scope, current = observed
    target = request["candidate"] if kind == "sub" else request["candidate"]["id"]
    return (isinstance(current, str) and _ref_matches(scope, row, request)
            and hmac.compare_digest(current.encode(), target.encode())
            and scope["inbounds"] == baseline["inbounds"]
            and scope["invariants"] == baseline["invariants"])


def _no_write(reason):
    return MutationResult("definite_failure", {"not_applied_proven": True, "proof": reason})


def _dispatch(conn, row, claim, envelope, kind, ready, clock):
    request = envelope["request"]
    operation_id, generation = row["operation_id"], claim["generation"]
    accepted_names = {KINDS[kind], "subscription_id" if kind == "sub" else "connection_credentials"}

    def is_current():
        latest = conn.execute(
            "SELECT state,generation,lease_until FROM panel_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        return (latest is not None and latest["state"] == "dispatching"
                and latest["generation"] == generation and latest["lease_until"] is not None
                and latest["lease_until"] > int(clock()))

    def preflight(selected_id, candidate, name):
        if (selected_id != operation_id or candidate != request["candidate"]
                or name not in accepted_names or not ready(kind) or not is_current()):
            return False
        account = _binding(conn, row["account_id"])
        try:
            _require_scope(conn, account, row["actor_tg_id"], row["bot_id"])
        except RotationError:
            return False
        return _matches_binding(account, request) and is_current()

    if not preflight(operation_id, request["candidate"], KINDS[kind]):
        return _no_write("rotation_scope_or_lease_changed_before_send")

    async def run():
        try:
            adapter = database._get_panel_adapter(row["panel_id"], operation_preflight=preflight)
            read = getattr(adapter, "read_rotation_snapshot", None)
            if not callable(read) or not adapter.capabilities.supports(KINDS[kind]):
                return _no_write("rotation_capability_unavailable")
            observed = await read(request["email"], kind)
        except Exception:
            return _no_write("rotation_pre_read_failed")
        if observed is None or not _ref_matches(observed[0], row, request):
            return _no_write("rotation_pre_read_scope_unverified")

        baseline = {key: observed[0][key] for key in ("inbounds", "invariants")}
        with _atomic(conn):
            if not is_current():
                return _no_write("rotation_lease_expired_before_send")
            conn.execute(
                "UPDATE panel_operations SET expected_effect_json=? WHERE operation_id=?",
                (_canonical({"target": {"effect_verified": True}, "baseline": baseline}), operation_id),
            )
        if not preflight(operation_id, request["candidate"], KINDS[kind]):
            return _no_write("rotation_scope_or_lease_changed_before_send")
        mutate = getattr(adapter, KINDS[kind])
        options = {"require_uuid_inbounds": True} if kind == "cred" else {}
        result = await mutate(request["email"], request["candidate"], operation_id, **options)
        if node_application_unverified(result.evidence):
            return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
        if result.state == "definite_failure" and result.evidence.get("network_call_made") is False:
            return _no_write("adapter_proved_no_rotation_write")
        if result.state == "success" and _effect_matches(
            await read(request["email"], kind), row, request, baseline, kind,
        ):
            return MutationResult("success", {"reason": "rotation_readback_matched"}, {"effect_verified": True})
        return MutationResult("unknown", {"reason": "rotation_effect_unverified"})

    return asyncio.run(run())


def _finalize(conn, row, request, kind, *, clock, recovered=False):
    """Read committed attempt evidence and apply local mapping in the same transaction."""
    op_id = row["operation_id"]
    with _atomic(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
        if current["generation"] != row["generation"]:
            return
        generation, now = current["generation"], int(clock())
        if recovered:
            if current["state"] != "needs_reconciliation":
                return
            evidence = {"outcome": "success", "reconciliation_state": "applied",
                        "expected_effect": {"effect_verified": True}}
        else:
            if current["state"] != "dispatching" or current["lease_until"] is not None:
                return
            record = conn.execute(
                "SELECT outcome,evidence_json FROM operation_attempts "
                "WHERE operation_id=? AND attempt_no=? AND finished_at IS NOT NULL", (op_id, generation),
            ).fetchone()
            if record is None:
                mark_unknown(conn, operation_id=op_id, generation=generation,
                             evidence={"reason": "missing_recorded_dispatch_result"}, now=now)
                return
            evidence = json.loads(record["evidence_json"])
            if evidence.get("generation") != generation or evidence.get("outcome") != record["outcome"]:
                mark_unknown(conn, operation_id=op_id, generation=generation,
                             evidence={"reason": "dispatch_result_identity_mismatch"}, now=now)
                return
            if record["outcome"] == "definite_failure":
                finalize_failure(conn, operation_id=op_id, generation=generation, evidence=evidence, now=now)
                return
            if record["outcome"] != "success":
                return

        account = _binding(conn, row["account_id"])
        if not _matches_binding(account, request):
            mark_unknown(conn, operation_id=op_id, generation=generation,
                         evidence={"reason": "rotation_local_binding_changed"}, now=now)
            return
        mapping = {"sub_id": request["candidate"]} if kind == "sub" else {}
        finalize_success(conn, operation_id=op_id, generation=generation, account_mapping=mapping,
                         evidence=evidence, now=now)
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))


def _process(conn, op_id, *, ready, clock):
    row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    kind = next(key for key, name in KINDS.items() if name == row["kind"])
    if row["state"] == "prepared":
        if not ready(kind):
            return
        claim = claim_prepared(conn, operation_id=op_id, lease_seconds=120, clock=clock)
        if claim is not None and claim["state"] == "claimed":
            dispatch_claimed(
                conn, claim=claim, clock=clock,
                dispatch=lambda payload: _dispatch(conn, row, claim, payload, kind, ready, clock),
            )
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    if row["state"] == "dispatching" and row["lease_until"] is not None:
        claim_prepared(conn, operation_id=op_id, clock=clock)
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    if row["state"] not in {"dispatching", "needs_reconciliation"}:
        return
    request = json.loads(decrypt_secret(row["request_cipher"], _DOMAIN))["request"]
    if row["state"] == "dispatching":
        _finalize(conn, row, request, kind, clock=clock)
    elif row["updated_at"] < int(clock()) - 30:
        # Rate-limit read-only reconciliation independently of write attempts.
        with _atomic(conn):
            touched = conn.execute(
                "UPDATE panel_operations SET updated_at=? WHERE operation_id=? AND state='needs_reconciliation' "
                "AND generation=? AND updated_at=?",
                (int(clock()), op_id, row["generation"], row["updated_at"]),
            ).rowcount
        baseline = json.loads(row["expected_effect_json"]).get("baseline")
        if not touched or not isinstance(baseline, Mapping) or node_application_unverified(row["evidence_json"]):
            return
        if not _matches_binding(_binding(conn, row["account_id"]), request):
            return
        adapter = database._get_panel_adapter(row["panel_id"])
        observed = asyncio.run(adapter.read_rotation_snapshot(request["email"], kind))
        if _effect_matches(observed, row, request, baseline, kind):
            _finalize(conn, row, request, kind, clock=clock, recovered=True)


def process_pending(*, limit=5, clock=time.time):
    ready = lambda kind: database.v52_feature_available(_FEATURES[kind])
    ready_actions = tuple(action for kind, action in KINDS.items() if ready(kind))
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone() is None:
            return
        now = int(clock())
        placeholders = ",".join("?" for _ in ready_actions) or "NULL"
        rows = conn.execute(
            "SELECT operation_id FROM panel_operations WHERE order_id IS NULL AND kind IN (?,?) "
            "AND ((state='dispatching' AND (lease_until IS NULL OR lease_until<=?)) "
            "OR (state='needs_reconciliation' AND updated_at<?) "
            f"OR (state='prepared' AND kind IN ({placeholders}))) ORDER BY updated_at,operation_id LIMIT ?",
            (*KINDS.values(), now, now - 30, *ready_actions, limit),
        ).fetchall()
    for row in rows:
        try:
            with database.get_db() as conn:
                _process(conn, row["operation_id"], ready=ready, clock=clock)
        except Exception as exc:
            logger.warning("Rotation %s remains pending: %s", row["operation_id"], type(exc).__name__)
