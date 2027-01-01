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

from panel_effects import mutation_receipt, node_application_unverified
import database
from access_service import _actor, _authorize_row
from confirmation_service import consume_confirmation, create_confirmation
from crypto_store import decrypt_secret, encrypt_secret
from operation_node_scope import expected_nodes_from_row, node_results_verdict
from operation_service import (
    _atomic, _canonical, finalize_failure, finalize_success,
    sanitize_node_results, unknown_policy,
)
from operation_worker import claim_prepared, dispatch_claimed
from reconciliation_service import (
    attempt_classification, mark_unknown, record_unknown_probe,
    recovery_state, requeue_unsent,
)
from v52_models import MutationResult


logger = logging.getLogger(__name__)
KINDS = {"sub": "rotate_subscription_url", "cred": "rotate_connection_credentials"}
_FEATURES = {"sub": "multipanel", "cred": "multipanel"}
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
    from authorization_policy import current
    try:
        current(conn, actor_id, bot_id=bot_id)
    except PermissionError as exc:
        raise RotationError("actor no longer admitted") from exc
    actor = _actor({"actor_tg_id": actor_id, "rep_id": user["rep_id"]})
    if not _authorize_row(conn, actor, account, "rotate"):
        raise RotationError("rotation is not authorized")
    bot = conn.execute("SELECT is_primary,rep_id,status FROM bot_registry WHERE bot_id=?", (bot_id,)).fetchone()
    if bot is None or bot["status"] != "active":
        raise RotationError("active bot required")
    merchant = "root" if bot["is_primary"] and bot["rep_id"] is None else f"rep:{bot['rep_id']}"
    if account["seller_key"] != merchant:
        raise RotationError("the account belongs to a different bot scope")


def require_native(account, kind):
    """Check local capabilities only. The worker verifies the actual wire snapshot."""
    try:
        adapter = database._get_panel_adapter(account["panel_id"])
        action = KINDS[kind]
        if (adapter.capabilities.supports(action) and callable(getattr(adapter, action, None))
                and callable(getattr(adapter, "read_rotation_snapshot", None))):
            return
    except (ValueError, RuntimeError, KeyError, AttributeError):
        pass
    raise RotationError("قابلیت چرخش و بازخوانی این پنل تأیید نشد. تنظیمات پنل را بررسی کنید.")


def preview(conn, *, kind, account_id, actor_id, bot_id):
    action = KINDS[kind]
    with _atomic(conn):
        account = _binding(conn, account_id)
        _require_scope(conn, account, actor_id, bot_id)
        require_native(account, kind)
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
                "SELECT operation_id,state,json_extract(evidence_json,'$.proof') AS proof FROM panel_operations "
                "WHERE operation_id=? AND idempotency_key=? AND order_id IS NULL "
                "AND actor_tg_id=? AND bot_id=? AND account_id=? AND kind=?",
                (existing, "rotation:" + nonce, actor_id, bot_id, account_id, row["action"]),
            ).fetchone()
            if operation is None:
                raise RotationError("rotation confirmation is cancelled or has no operation")
            return dict(operation)
        if _snapshot(account) != json.loads(row["payload_json"]):
            raise RotationError("account or panel changed after preview")
        require_native(account, kind)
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


def verify_rotated_links(conn, account, uris):
    """Reject stale clients/links for the revision sealed by a UUID change."""
    if not uris or "revision" not in account.keys() or int(account["revision"] or 0) < 2:
        return
    rows = conn.execute(
        "SELECT p.request_cipher FROM panel_operations p JOIN action_confirmations c "
        "ON c.operation_id=p.operation_id AND c.action=p.kind AND c.actor_tg_id=p.actor_tg_id "
        "AND c.bot_id=p.bot_id WHERE p.account_id=? AND p.panel_id=? AND p.order_id IS NULL "
        "AND p.kind=? AND p.state='succeeded' AND c.expected_revision=?",
        (account["id"], account["panel_id"], KINDS["cred"], account["revision"] - 1),
    ).fetchall()
    if not rows:
        return
    import base64
    from urllib.parse import urlsplit, unquote

    try:
        (row,) = rows
        envelope = json.loads(decrypt_secret(row[0], _DOMAIN))
        request = envelope["request"]
        if (envelope["account_id"] != account["id"] or envelope["panel_id"] != account["panel_id"]
                or envelope["kind"] != KINDS["cred"] or request["email"] != account["email"]
                or request["binding"]["revision"] != account["revision"] - 1):
            raise ValueError
        expected = uuid.UUID(request["candidate"]["id"])
        for uri in uris:
            parts = urlsplit(uri)
            if parts.scheme not in {"vless", "vmess"}:
                raise ValueError
            if parts.scheme == "vmess" and not parts.username:
                raw = (parts.netloc + parts.path).encode("ascii")
                token = json.loads(base64.b64decode(raw + b"=" * (-len(raw) % 4),
                                                    altchars=b"-_", validate=True))["id"]
            else:
                token = unquote(parts.username or "")
            if uuid.UUID(token) != expected:
                raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError, RuntimeError):
        raise RotationError("rotated configuration could not be verified") from None


def _matches_binding(account, request):
    return (account is not None and _snapshot(account) == request["binding"]
            and account["email"] == request["email"])


def _ref_matches(snapshot, row, request):
    ref = snapshot.get("ref", [])
    return (len(ref) == 3 and ref[:2] == [row["account_id"], row["panel_id"]]
            and ref[2].casefold() == request["email"].casefold())


def _effect_verdict(observed, row, request, baseline, kind):
    """Do not deliver access when another credential or the bound scope drifted."""
    if observed is None:
        return {"matched": False, "classification": "unknown", "diff": {}}
    scope, current = observed
    target = request["candidate"] if kind == "sub" else request["candidate"]["id"]
    if not _ref_matches(scope, row, request):
        return {"matched": False, "classification": "conflict",
                "diff": {"identity": {"observed": "mismatch"}}}
    diff = {}
    if baseline:
        if scope["inbounds"] != baseline.get("inbounds"):
            diff["inbounds"] = {"observed": "changed"}
        if scope["invariants"] != baseline.get("invariants"):
            diff["invariants"] = {"observed": "changed"}
    target_seen = isinstance(current, str) and hmac.compare_digest(current.encode(), target.encode())
    access_ok = bool(baseline) and "inbounds" not in diff and (
        "invariants" not in diff or (bool(baseline.get("access_digest"))
                                    and baseline["access_digest"] == scope.get("access_digest")))
    matched = target_seen and access_ok
    return {"matched": matched, "target_seen": target_seen,
            "classification": "applied" if matched else "conflict",
            "diff": diff}


def _no_write(reason):
    return MutationResult("definite_failure", {
        "not_applied_proven": True, "proof": reason,
        "classification": "failed_not_applied", "wire_write_started": False})


def _retryable(reason):
    """Provably unsent, transient (SVC-14); bounded by prepared TTL."""
    return MutationResult("unknown", {
        "reason": reason, "classification": "unsent_retryable",
        "not_applied_proven": True, "wire_write_started": False})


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

    if not ready(kind) or not is_current():
        return _retryable("rotation_scope_or_lease_changed_before_send")
    if not preflight(operation_id, request["candidate"], KINDS[kind]):
        # Authority/binding is bound to this prepared intent: revocation
        # before send is a proven permanent failure, never a blind retry
        # that could execute after authority is restored without a fresh
        # preview/confirmation.
        return _no_write("rotation_scope_changed_before_send")

    async def run():
        try:
            adapter = database._get_panel_adapter(row["panel_id"], operation_preflight=preflight)
            read = getattr(adapter, "read_rotation_snapshot", None)
            if not callable(read) or not adapter.capabilities.supports(KINDS[kind]):
                return _no_write("rotation_capability_unavailable")
            observed = await read(request["email"], kind)
        except Exception:
            return _retryable("rotation_pre_read_failed")
        if observed is None or not _ref_matches(observed[0], row, request):
            # The read itself succeeded (exceptions above stay retryable);
            # an unverifiable/unsupported credential scope or identity
            # mismatch is permanent for this bound intent.
            return _no_write("rotation_pre_read_scope_unverified")

        baseline = {key: observed[0][key] for key in ("inbounds", "invariants", "access_digest")
                    if key in observed[0]}
        with _atomic(conn):
            if not is_current():
                return _retryable("rotation_lease_expired_before_send")
            conn.execute(
                "UPDATE panel_operations SET expected_effect_json=? WHERE operation_id=?",
                (_canonical({"target": {"effect_verified": True}, "baseline": baseline}), operation_id),
            )
        if not ready(kind) or not is_current():
            return _retryable("rotation_scope_or_lease_changed_before_send")
        if not preflight(operation_id, request["candidate"], KINDS[kind]):
            return _no_write("rotation_scope_changed_before_send")
        mutate = getattr(adapter, KINDS[kind])
        options = {"require_uuid_inbounds": True} if kind == "cred" else {}
        # Never persist the prior credential. Check it again inside the adapter.
        options["expected_scope"] = {**baseline, "prior": observed[1]}
        result = await mutate(request["email"], request["candidate"], operation_id, **options)
        receipt = mutation_receipt(result.evidence)
        if node_application_unverified(result.evidence):
            evidence = {**receipt, "reason": "node_apply_unverified",
                        "node_apply_unverified": True,
                        "classification": "unknown"}
            if receipt.get("node_results") and not receipt.get("nodes_truncated"):
                evidence["expected_nodes"] = [n["node_id"] for n in receipt["node_results"]]
            return MutationResult("unknown", evidence)
        if result.state == "definite_failure" and result.evidence.get("network_call_made") is False:
            # Adapter definite_failure with no network call is already the
            # permanent classification (e.g. unsupported credential scope);
            # only an explicit transient marker makes it retryable.
            unsent = (_retryable if result.evidence.get("retryable") is True
                      or result.evidence.get("transient") is True else _no_write)
            reason = result.evidence.get("reason")
            failure = unsent(reason if reason in ("unsupported_panel_version", "panel_version_unavailable",
                                                  "legacy_scope_unverified") else "adapter_proved_no_rotation_write")
            return MutationResult(failure.state, {**receipt, **failure.evidence})
        if result.state == "success":
            try:
                final = await read(request["email"], kind)
            except Exception:
                final = None
            verdict = _effect_verdict(final, row, request, baseline, kind)
            receipt["target_seen"] = verdict.get("target_seen", False)
            receipt["collateral_changed"] = bool(verdict["diff"])
            if verdict["matched"]:
                return MutationResult("success", {**receipt, "reason": "rotation_readback_matched"},
                                      {"effect_verified": True})
            receipt["stage"] = "final_readback"
        return MutationResult("unknown", {**receipt, "reason": "rotation_effect_unverified"})

    return asyncio.run(run())


def _finalize(conn, row, request, kind, *, clock, recovered=False, collateral_changed=False):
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
                        "target_seen": True, "collateral_changed": collateral_changed,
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
        owner = account["owner_tg_id"]
        if owner and owner != current["actor_tg_id"]:
            from operation_service import _insert_operation_notice
            _insert_operation_notice(conn, operation_id=op_id, bot_id=current["bot_id"],
                                     recipient_tg_id=owner, outcome="rotation_owner")


def _expire_prepared(conn, row, kind, *, clock):
    """Expire only contiguous generations with durable proof of no wire write."""
    op_id = row["operation_id"]
    with _atomic(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
        if (current["state"] != "prepared" or current["generation"] != row["generation"]
                or current["order_id"] is not None or current["lease_until"] is not None):
            return
        prior = conn.execute("SELECT attempt_no,finished_at,outcome,evidence_json FROM operation_attempts "
                             "WHERE operation_id=? ORDER BY attempt_no", (op_id,)).fetchall()
        if len(prior) != current["generation"]:
            raise RotationError("rotation_history_gap")
        for number, attempt in enumerate(prior, 1):
            proof = json.loads(attempt["evidence_json"] or "{}")
            unsent = (proof.get("classification") == "unsent" and proof.get("dispatch_started") is False)
            retry = (proof.get("classification") == "unsent_retryable"
                     and proof.get("wire_write_started") is False and proof.get("not_applied_proven") is True)
            if (attempt["attempt_no"] != number or not attempt["finished_at"] or attempt["outcome"] != "unknown"
                    or proof.get("generation") != number or not (unsent or retry)):
                raise RotationError("rotation_prior_effect_not_excluded")
        claim = claim_prepared(conn, operation_id=op_id, lease_seconds=120, clock=clock)
        if not claim or claim["state"] != "claimed":
            return
        now, generation = int(clock()), claim["generation"]
        evidence = dict(_no_write("prepared_rotation_expired_unsent").evidence,
                        dispatch_started=False, generation=generation, outcome="definite_failure")
        if conn.execute("UPDATE operation_attempts SET finished_at=?,outcome=?,evidence_json=? "
                        "WHERE operation_id=? AND attempt_no=? AND finished_at IS NULL",
                        (now, evidence["outcome"], _canonical(evidence), op_id, generation)).rowcount != 1:
            raise RotationError("rotation_expiry_conflict")
        finalize_failure(conn, operation_id=op_id, generation=generation, evidence=evidence, now=now)


def _handle_unsent(conn, row, *, clock):
    if recovery_state(row["evidence_json"]).get("operator_readback_only") is True:
        return False
    now, op_id, generation = int(clock()), row["operation_id"], row["generation"]
    verdict = attempt_classification(conn, op_id, generation)
    if verdict["classification"] in ("unsent", "unsent_retryable"):
        requeue_unsent(conn, operation_id=op_id, generation=generation,
                       now=now, reason=verdict.get("reason") or "unsent")
        return True
    if verdict["classification"] == "unsent_operator":
        policy = unknown_policy()
        record_unknown_probe(
            conn, operation_id=op_id, generation=generation, now=now,
            classification="unsent_operator", reason=verdict.get("reason"),
            policy=type(policy)(**{**policy.__dict__,
                                   "escalate_after_seconds": 0,
                                   "max_probes": 1}))
        return True
    return False


def _reconcile(conn, row, request, kind, *, clock):
    now, op_id, generation = int(clock()), row["operation_id"], row["generation"]
    baseline = json.loads(row["expected_effect_json"]).get("baseline")
    if not _matches_binding(_binding(conn, row["account_id"]), request):
        record_unknown_probe(conn, operation_id=op_id, generation=generation,
                             now=now, classification="conflict",
                             reason="account_binding_changed")
        return
    adapter = database._get_panel_adapter(row["panel_id"])
    if node_application_unverified(row["evidence_json"]):
        if json.loads(row["evidence_json"]).get("nodes_truncated"):
            record_unknown_probe(conn, operation_id=op_id, generation=generation, now=now,
                                 classification="unknown", reason="incomplete_node_scope")
            return
        probe = getattr(adapter, "probe_node_application", None)
        results = None
        if callable(probe):
            try:
                raw = probe(request["email"])
                if asyncio.iscoroutine(raw):
                    raw = asyncio.run(raw)
                results = sanitize_node_results(
                    raw.get("node_results") if isinstance(raw, dict) else raw)
            except Exception:
                results = None
        if results is None:
            record_unknown_probe(conn, operation_id=op_id,
                                 generation=generation, now=now,
                                 classification="unknown",
                                 reason="node_probe_unavailable")
            return
        verdict = node_results_verdict(expected_nodes_from_row(row), results)
        if verdict["state"] != "applied":
            record_unknown_probe(conn, operation_id=op_id,
                                 generation=generation, now=now,
                                 classification=verdict["state"],
                                 reason="node_results_" + verdict["state"],
                                 node_results=results)
            return
        # Node proof does not replace identity, target and inbound readback.
    try:
        observed = asyncio.run(adapter.read_rotation_snapshot(request["email"], kind))
    except Exception:
        observed = None
    verdict = _effect_verdict(observed, row, request, baseline, kind)
    if verdict["matched"] and kind == "sub":
        # A failed fan-out can update only some inbounds. Never close that
        # incident on a central match alone. This check is read-only.
        attempt = attempt_classification(conn, op_id, generation).get("evidence", {})
        if attempt.get("ack") == "inbound_rejected":
            try:
                applied = asyncio.run(adapter._verify_inbound_credentials(
                    request["email"], baseline["inbounds"], {"subId": request["candidate"]}))
            except Exception:
                applied = False
            if not applied:
                record_unknown_probe(conn, operation_id=op_id, generation=generation, now=now,
                                     classification="conflict", reason="rotation_inbound_unverified")
                return
    if verdict["matched"]:
        _finalize(conn, row, request, kind, clock=clock, recovered=True,
                  collateral_changed=bool(verdict["diff"]))
        return
    # No baseline (crash before pre-read persisted) is not a dead end:
    # candidate absence + unsent proof requeues, otherwise bounded probes
    # escalate to the operator (SVC-13). Never resend on ambiguity.
    record_unknown_probe(conn, operation_id=op_id, generation=generation,
                         now=now, classification=verdict["classification"],
                         reason="rotation_effect_" + verdict["classification"],
                         diff=verdict["diff"] or None)


def _process(conn, op_id, *, ready, clock):
    row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    kind = next(key for key, name in KINDS.items() if name == row["kind"])
    now = int(clock())
    if row["state"] == "prepared":
        if now - int(row["created_at"]) > unknown_policy().prepared_ttl_seconds:
            _expire_prepared(conn, row, kind, clock=clock)
            return
        recovery = recovery_state(row["evidence_json"])
        if int(recovery.get("next_attempt_at") or 0) > now or not ready(kind):
            return
        claim = claim_prepared(conn, operation_id=op_id, lease_seconds=120, clock=clock)
        if claim is not None and claim["state"] == "claimed":
            dispatch_claimed(
                conn, claim=claim, clock=clock,
                heartbeat_factory=lambda: database.get_db(),
                dispatch=lambda payload: _dispatch(conn, row, claim, payload, kind, ready, clock),
            )
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    if row["state"] == "dispatching" and row["lease_until"] is not None:
        claim_prepared(conn, operation_id=op_id, clock=clock)
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
    if row["state"] not in {"dispatching", "needs_reconciliation"}:
        return
    try:
        request = json.loads(decrypt_secret(row["request_cipher"], _DOMAIN))["request"]
    except Exception:
        _handle_unsent(conn, row, clock=clock)
        return
    if row["state"] == "dispatching":
        _finalize(conn, row, request, kind, clock=clock)
    elif _handle_unsent(conn, row, clock=clock):
        return
    else:
        recovery = recovery_state(row["evidence_json"])
        if recovery.get("escalated_at") or recovery.get("dead_letter_at"):
            return
        if int(recovery.get("next_probe_at")
               or (row["updated_at"] + 30)) <= int(clock()):
            _reconcile(conn, row, request, kind, clock=clock)


def process_pending(*, limit=5, clock=time.time):
    """Fair prepared/reconciliation queues with backoff + escalation."""
    limit = max(1, int(limit))
    ready = lambda kind: database.v52_feature_available(_FEATURES[kind])
    ready_actions = tuple(action for kind, action in KINDS.items() if ready(kind))
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone() is None:
            return False
        now = int(clock())
        placeholders = ",".join("?" for _ in ready_actions) or "NULL"
        dispatch_rows = conn.execute(
            "SELECT operation_id FROM panel_operations WHERE order_id IS NULL "
            "AND kind IN (?,?) AND ((state='dispatching' AND "
            "(lease_until IS NULL OR lease_until<=?)) OR (state='prepared' "
            f"AND (created_at<? OR (kind IN ({placeholders}) "
            "AND COALESCE(json_extract(evidence_json,"
            "'$.unknown_recovery.next_attempt_at'),0)<=?)))) "
            "ORDER BY updated_at,operation_id LIMIT ?",
            (*KINDS.values(), now, now - unknown_policy().prepared_ttl_seconds,
             *ready_actions, now, limit)).fetchall()
        recon_rows = conn.execute(
            "SELECT operation_id FROM panel_operations WHERE order_id IS NULL "
            "AND kind IN (?,?) AND state='needs_reconciliation' "
            "AND json_extract(evidence_json,"
            "'$.unknown_recovery.escalated_at') IS NULL "
            "AND json_extract(evidence_json,"
            "'$.unknown_recovery.dead_letter_at') IS NULL "
            "AND COALESCE(json_extract(evidence_json,"
            "'$.unknown_recovery.next_probe_at'),updated_at+30)<=? "
            "ORDER BY COALESCE(json_extract(evidence_json,"
            "'$.unknown_recovery.next_probe_at'),updated_at),operation_id LIMIT ?",
            (*KINDS.values(), now, limit)).fetchall()
    ordered, seen = [], set()
    queues = [[r["operation_id"] for r in dispatch_rows],
              [r["operation_id"] for r in recon_rows]]
    while len(ordered) < limit and any(queues):
        for queue in queues:
            if queue and len(ordered) < limit:
                op_id = queue.pop(0)
                if op_id not in seen:
                    seen.add(op_id)
                    ordered.append(op_id)
    failures = 0
    for op_id in ordered:
        try:
            with database.get_db() as conn:
                _process(conn, op_id, ready=ready, clock=clock)
        except Exception as exc:
            failures += 1
            logger.warning("Rotation remains pending: %s", type(exc).__name__)
    return failures == 0
