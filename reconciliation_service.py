"""Evidence-only reconciliation for uncertain panel operations."""
from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from panel_effects import node_application_unverified
from crypto_store import decrypt_secret, encrypt_secret
from operation_service import (
    backoff_seconds, directional_effect_match, finalize_failure,
    finalize_success, sanitize_node_results, unknown_policy,
)
from operation_worker import claim_prepared
from panel_adapters.base import LookupResult as AdapterLookup, ReconcileResult as AdapterReconcile
from panel_adapters.models import CanonicalClient
from panel_effects import account_binding, account_projection, client_effect, exact_effect
from v52_models import LookupResult, ReconcileResult


class ReconciliationError(RuntimeError):
    """An operation cannot be reconciled safely."""


def _atomic(conn: sqlite3.Connection):
    class Atomic:
        def __enter__(self):
            if conn.in_transaction:
                self.savepoint = "w09_reconcile_" + secrets.token_hex(4)
                conn.execute(f"SAVEPOINT {self.savepoint}")
            else:
                self.savepoint = None
                conn.execute("BEGIN IMMEDIATE")
            return self

        def __exit__(self, exc_type, exc, tb):
            if self.savepoint:
                if exc_type:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {self.savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {self.savepoint}")
            elif exc_type:
                conn.rollback()
            else:
                conn.commit()
            return False
    return Atomic()


def _epoch(now: Any) -> int:
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise ReconciliationError("now must be a non-negative UTC epoch integer")
    return now


def _safe_evidence(value: Mapping[str, Any]) -> dict[str, Any]:
    forbidden = ("secret", "password", "token", "cipher", "authorization",
                 "credential", "private_key", "api_key", "sub_id", "session")
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or any(word in key.casefold() for word in forbidden):
            raise ReconciliationError("reconciliation evidence contains a forbidden field")
        if isinstance(item, Mapping):
            result[key] = _safe_evidence(item)
        elif isinstance(item, (list, tuple)):
            result[key] = list(item)
        elif item is None or isinstance(item, (str, int, bool)):
            result[key] = item
        else:
            raise ReconciliationError("reconciliation evidence must be JSON-safe")
    return result


def mark_unknown(
    conn: sqlite3.Connection, *, operation_id: str, generation: int,
    evidence: Mapping[str, Any], now: int,
) -> dict[str, Any]:
    """Record ambiguity while preserving the operation's durable account lock."""
    now = _epoch(now)
    operation_id = str(operation_id or "").strip()
    if not operation_id or isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise ReconciliationError("operation identity and generation are required")
    safe = _safe_evidence(evidence)
    encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with _atomic(conn):
        row = conn.execute(
            "SELECT state,generation FROM panel_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise ReconciliationError("panel operation does not exist")
        state, current_generation = str(row[0]), int(row[1])
        if current_generation != generation:
            raise ReconciliationError("reconciliation generation is stale")
        if state == "needs_reconciliation":
            return {"operation_id": operation_id, "state": state, "replayed": True}
        if state != "dispatching":
            raise ReconciliationError("only a dispatching operation can become unknown")
        changed = conn.execute(
            "UPDATE panel_operations SET state='needs_reconciliation',lease_until=NULL,"
            "evidence_json=?,updated_at=? WHERE operation_id=? AND state='dispatching' "
            "AND generation=?",
            (encoded, now, operation_id, generation),
        )
        if changed.rowcount != 1:
            raise ReconciliationError("operation changed during unknown transition")
        conn.execute(
            "UPDATE operation_attempts SET finished_at=COALESCE(finished_at,?),"
            "outcome=COALESCE(outcome,'unknown'),evidence_json=COALESCE(evidence_json,?) "
            "WHERE operation_id=? AND attempt_no=?",
            (now, encoded, operation_id, generation),
        )
    return {"operation_id": operation_id, "state": "needs_reconciliation", "replayed": False}


def reconcile_operation(
    conn: sqlite3.Connection, *, operation_id: str,
    lookup: Callable[[int, str], LookupResult | ReconcileResult | AdapterLookup | AdapterReconcile],
    now: int,
) -> dict[str, Any]:
    """Compare a read-only lookup against the sealed identity and effect."""
    now = _epoch(now)
    operation_id = str(operation_id or "").strip()
    if not operation_id or not callable(lookup):
        raise ReconciliationError("operation_id and a read-only lookup adapter are required")
    if conn.in_transaction:
        raise ReconciliationError("panel lookup requires an idle connection")
    row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None or row["state"] not in {"dispatching", "needs_reconciliation"}:
        raise ReconciliationError("operation is not awaiting reconciliation")
    if ("idempotency_key" in row.keys() and str(row["idempotency_key"]).startswith("reservation:")
            or "kind" in row.keys() and row["kind"] == "root_account_adjustment"):
        raise ReconciliationError("operation requires its workflow-specific lock and audit finalizer")
    generation = row["generation"]
    if row["state"] == "dispatching" and row["lease_until"] is not None:
        if row["lease_until"] > now:
            raise ReconciliationError("operation still has an active dispatch lease")
        claim_prepared(conn, operation_id=operation_id, clock=lambda: now)

    def unknown(reason):
        return mark_unknown(conn, operation_id=operation_id, generation=generation,
                            evidence={"reason": reason}, now=now)

    if node_application_unverified(row["evidence_json"]):
        return unknown("node_apply_unverified")

    try:
        request = json.loads(decrypt_secret(row["request_cipher"], "hstagent/columns/v1"))
        expected = json.loads(row["expected_effect_json"] or "{}")
        target, snapshot = expected.get("target"), expected.get("snapshot", {})
        body = request.get("request") or {}
        binding = body.get("binding") or {}
        params = body.get("params") or {}
        identifier = binding.get("email") or params.get("candidate_email") or request.get("candidate_id")
        account_id = row["account_id"] if "account_id" in row.keys() else snapshot.get("account_id")
        panel_id = row["panel_id"]
        if (not isinstance(identifier, str) or not identifier or not isinstance(target, Mapping)
                or request.get("account_id", account_id) != account_id
                or request.get("panel_id", panel_id) != panel_id
                or snapshot.get("account_id", account_id) != account_id
                or snapshot.get("panel_id", panel_id) != panel_id):
            return unknown("stored_candidate_unavailable")
    except (ValueError, TypeError, AttributeError):
        return unknown("stored_candidate_unavailable")

    version = account_binding(conn, account_id, panel_id) if "account_id" in row.keys() and account_id else None
    try:
        result = lookup(panel_id, identifier)
    except Exception:
        return unknown("panel_lookup_unavailable")

    proof = None
    if isinstance(result, (ReconcileResult, AdapterReconcile)):
        details = (result.details if isinstance(result, ReconcileResult) else result.evidence) or {}
        if result.state == "not_applied_proven":
            proof = details.get("proof") or details.get("proof_id")
            if not isinstance(proof, str) or not proof.strip():
                return unknown("not_applied_result_without_proof")
            observation = None
        elif result.state == "applied":
            observation = details.get("expected_effect", details.get("client", details))
        else:
            return unknown(result.state)
    elif isinstance(result, (LookupResult, AdapterLookup)):
        if result.state != "found":
            return unknown("client_" + result.state)
        observation = result.client
    else:
        return unknown("invalid_lookup_result")

    kind = row['kind'] if 'kind' in row.keys() else None
    native_observation = observation
    if kind == 'create_client' and proof is None:
        # A matching quota/time alone cannot prove that the sealed candidate
        # credentials were applied to this newly created identity.
        from panel_adapters.xui_openapi import XUIOpenAPIAdapter
        credentials = params.get('credentials')
        if (not isinstance(credentials, Mapping) or not isinstance(observation, CanonicalClient)
                or not observation.subscription_id
                or observation.credential_revision != XUIOpenAPIAdapter._credential_revision(credentials)):
            return unknown('created_candidate_credentials_unverified')
    if isinstance(observation, CanonicalClient):
        if "account_id" in row.keys() and version is None:
            return unknown("client_binding_unavailable")
        observation = client_effect(observation, account_id=account_id, panel_id=panel_id, identifier=identifier)
    matched = exact_effect(target, observation) if proof is None else None
    if proof is None and matched is None and isinstance(observation, Mapping):
        # Directional operation-side matching (SVC-16/53): exact intended
        # quota/expiry with legitimate used_bytes increase is applied.
        before = snapshot if isinstance(snapshot, Mapping) else {}
        verdict = directional_effect_match(before, target, observation, now=now)
        if verdict["matched"]:
            matched = {key: target[key] for key in target}
    if proof is None and matched is None:
        return unknown("client_effect_conflict")
    with _atomic(conn):
        current = conn.execute(
            "SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,),
        ).fetchone()
        if (current is None or current["generation"] != generation or current["lease_until"] is not None
                or current["state"] not in {"dispatching", "needs_reconciliation"}
                or current["panel_id"] != panel_id
                or ("account_id" in row.keys() and current["account_id"] != account_id)
                or current["request_cipher"] != row["request_cipher"]
                or current["expected_effect_json"] != row["expected_effect_json"]):
            raise ReconciliationError("the operation changed during read-back")
        if version is not None and version != account_binding(conn, account_id, panel_id):
            return unknown("client_binding_changed")
        if proof is not None:
            return finalize_failure(
                conn, operation_id=operation_id, generation=generation, now=now,
                evidence={"not_applied_proven": True, "proof": "adapter_attested_nonapplication",
                          "reconciliation_state": "not_applied_proven"},
            )
        mapping = account_projection(matched, observation)
        if kind == 'create_client' and isinstance(native_observation, CanonicalClient):
            mapping['sub_id'] = native_observation.subscription_id
        return finalize_success(
            conn, operation_id=operation_id, generation=generation, now=now,
            evidence={"outcome": "success", "reconciliation_state": "applied", "expected_effect": matched},
            account_mapping=mapping,
        )


__all__ = ["ReconciliationError", "mark_unknown", "reconcile_operation",
           "recovery_state", "record_unknown_probe", "requeue_unsent",
           "operator_decide", "unknown_queue", "attempt_classification"]


# ---------------------------------------------------------------------------
# CP0166 WP-05: durable UNKNOWN recovery state (evidence_json.unknown_recovery)
# ---------------------------------------------------------------------------

def _evidence_dict(raw):
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def recovery_state(evidence):
    """Parse the unknown_recovery sub-object from evidence (dict or JSON)."""
    data = evidence if isinstance(evidence, Mapping) else _evidence_dict(evidence)
    state = data.get("unknown_recovery")
    return dict(state) if isinstance(state, Mapping) else {}


def attempt_classification(conn, operation_id, generation):
    """Classify the latest attempt: unsent / failed / unknown / applied.

    ``unsent`` is provable only when the dispatch ticket was never consumed
    (crash after claim, decryption failure) or the dispatcher proved no
    wire write happened. Everything else after ticket consumption is
    UNKNOWN and must never be blindly resent.
    """
    row = conn.execute(
        "SELECT outcome,evidence_json,finished_at FROM operation_attempts "
        "WHERE operation_id=? AND attempt_no=?", (operation_id, generation),
    ).fetchone()
    if row is None:
        return {"classification": "unsent", "reason": "no_attempt_recorded",
                "dispatch_started": False}
    evidence = _evidence_dict(row["evidence_json"])
    started = evidence.get("dispatch_started") is True
    if evidence.get("classification") == "unsent_operator" or \
            evidence.get("reason") == "request_decryption_failed":
        return {"classification": "unsent_operator", "dispatch_started": False,
                "reason": evidence.get("reason"), "evidence": evidence}
    if not started:
        return {"classification": "unsent", "dispatch_started": False,
                "reason": "dispatch_ticket_never_consumed", "evidence": evidence}
    if evidence.get("wire_write_started") is False and \
            evidence.get("not_applied_proven") is True:
        return {"classification": "unsent_retryable", "dispatch_started": True,
                "reason": evidence.get("reason") or evidence.get("proof"),
                "evidence": evidence}
    outcome = row["outcome"]
    if outcome == "success":
        return {"classification": "applied", "dispatch_started": True,
                "evidence": evidence}
    if outcome == "definite_failure" and evidence.get("not_applied_proven") is True:
        return {"classification": "failed_not_applied", "dispatch_started": True,
                "evidence": evidence}
    return {"classification": "unknown", "dispatch_started": True,
            "reason": evidence.get("reason"), "evidence": evidence}


def _merge_recovery(conn, operation_id, generation, now, mutate):
    with _atomic(conn):
        row = conn.execute(
            "SELECT state,generation,evidence_json,created_at FROM panel_operations "
            "WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None or int(row["generation"]) != generation:
            return None
        evidence = _evidence_dict(row["evidence_json"])
        recovery = recovery_state(evidence)
        recovery.setdefault("first_unknown_at", int(row["created_at"]))
        recovery.setdefault("probes", 0)
        result = mutate(recovery, evidence, row)
        if result is False:
            return recovery
        evidence["unknown_recovery"] = recovery
        if recovery.get("escalated_at") and not recovery.get("notice_enqueued"):
            # Customer-visible "under review" notice, exactly once. No
            # success/failure claim while UNKNOWN (SVC-12).
            recovery["notice_enqueued"] = True
            evidence["unknown_recovery"] = recovery
            if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                            "name='delivery_outbox'").fetchone():
                op = conn.execute(
                    "SELECT bot_id,actor_tg_id FROM panel_operations "
                    "WHERE operation_id=?", (operation_id,)).fetchone()
                if op is not None:
                    conn.execute(
                        "INSERT INTO delivery_outbox(event_key,bot_id,chat_id,"
                        "thread_id,purpose,resource_type,resource_id,state,"
                        "next_attempt_at) VALUES(?,?,?,NULL,"
                        "'panel_operation_result','operation',?,'pending',0) "
                        "ON CONFLICT(event_key,bot_id,chat_id,purpose) DO NOTHING",
                        (f"panel-operation:{operation_id}:unknown",
                         op[0], op[1],
                         encrypt_secret(operation_id, "hstagent/columns/v1")))
        changed = conn.execute(
            "UPDATE panel_operations SET evidence_json=?,updated_at=? "
            "WHERE operation_id=? AND generation=? AND state=?",
            (json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":")), now, operation_id, generation,
             row["state"])).rowcount
        return recovery if changed == 1 else None


def record_unknown_probe(conn, *, operation_id, generation, now,
                         classification="unknown", reason=None, diff=None,
                         node_results=None, policy=None):
    """Record one read-only probe; schedule next with backoff; escalate on SLA.

    Escalation only moves the operation to the operator queue. It never
    captures, refunds, compensates or resends a mutation.
    """
    policy = policy or unknown_policy()
    now = _epoch(now)

    def mutate(recovery, evidence, row):
        recovery["probes"] = int(recovery.get("probes") or 0) + 1
        recovery["last_probe_at"] = now
        recovery["classification"] = classification
        if classification == "not_applied_candidate":
            recovery["not_applied_probes"] = int(
                recovery.get("not_applied_probes") or 0) + 1
        else:
            # Any intervening non-candidate observation (including unknown)
            # breaks a consecutive before-state sequence.
            recovery["not_applied_probes"] = 0
        if reason:
            recovery["reason"] = str(reason)[:200]
        if diff:
            recovery["diff"] = _safe_evidence(
                {k: (v if not isinstance(v, Mapping) else
                     {kk: vv for kk, vv in v.items() if vv is not None})
                 for k, v in diff.items()})
        if node_results is not None:
            evidence["node_results"] = sanitize_node_results(node_results)
        age = now - int(recovery["first_unknown_at"])
        if not recovery.get("escalated_at") and (
                age >= policy.escalate_after_seconds
                or recovery["probes"] >= policy.max_probes):
            recovery["escalated_at"] = now
            recovery["escalation_reason"] = (
                "unknown_sla_exceeded" if age >= policy.escalate_after_seconds
                else "unknown_probe_budget_exhausted")
        recovery["next_probe_at"] = now + backoff_seconds(
            recovery["probes"] - 1, policy, seed=operation_id)
        return True

    return _merge_recovery(conn, operation_id, generation, now, mutate)


def requeue_unsent(conn, *, operation_id, generation, now, reason,
                   policy=None, authoritative_proof=None):
    """Return a provably-unsent operation to prepared.

    This is the only path that may dispatch the same intent again, and only
    with authoritative nonapplication/idempotency proof: ticket never
    consumed, wire write proven absent, or the sealed purchase anchor
    absent for this exact generation (persisted before any panel I/O).
    Unchanged read-backs never prove nonapplication: a delayed write may
    still land, so they keep the operation UNKNOWN. Bounded by attempt cap
    and age; beyond that the operation dead-letters to the operator queue.
    """
    policy = policy or unknown_policy()
    now = _epoch(now)
    verdict = attempt_classification(conn, operation_id, generation)
    recovery_probe = conn.execute(
        "SELECT evidence_json,created_at,state FROM panel_operations "
        "WHERE operation_id=?", (operation_id,)).fetchone()
    if recovery_probe is None:
        raise ReconciliationError("panel operation does not exist")
    recovery = recovery_state(recovery_probe["evidence_json"])
    proven = verdict["classification"] in ("unsent", "unsent_retryable")
    if not proven and authoritative_proof == "purchase_anchor_absent":
        proof_row = conn.execute(
            "SELECT kind,generation,state,request_cipher FROM panel_operations "
            "WHERE operation_id=?", (operation_id,)).fetchone()
        try:
            request = json.loads(decrypt_secret(
                proof_row["request_cipher"], "hstagent/columns/v1"))["request"]
            proven = (proof_row["kind"] == "vpn_buy"
                      and int(proof_row["generation"]) == generation
                      and proof_row["state"] in ("needs_reconciliation", "dispatching")
                      and "expires_at" not in request.get("spec", {}))
        except Exception:
            proven = False
    if not proven:
        raise ReconciliationError(
            "requeue requires proof the mutation was not applied")
    attempts = int(recovery.get("pre_dispatch_attempts") or 0) + 1
    first = int(recovery.get("first_unknown_at")
                or recovery_probe["created_at"])
    dead = attempts > policy.pre_dispatch_max_attempts or \
        now - first > policy.pre_dispatch_max_age_seconds
    with _atomic(conn):
        row = conn.execute(
            "SELECT state,generation,evidence_json FROM panel_operations "
            "WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None or int(row["generation"]) != generation or \
                row["state"] not in ("needs_reconciliation", "dispatching"):
            return {"state": "stale", "operation_id": operation_id}
        evidence = _evidence_dict(row["evidence_json"])
        rec = recovery_state(evidence)
        rec.update({"pre_dispatch_attempts": attempts,
                    "classification": "unsent_dead_letter" if dead
                    else "unsent_requeued",
                    "reason": str(reason)[:200],
                    "next_attempt_at": now + backoff_seconds(
                        attempts - 1, policy, seed=operation_id)})
        if dead:
            rec["dead_letter_at"] = now
            rec.setdefault("escalated_at", now)
            rec["escalation_reason"] = "pre_dispatch_budget_exhausted"
        evidence["unknown_recovery"] = rec
        evidence["classification"] = rec["classification"]
        new_state = "needs_reconciliation" if dead else "prepared"
        changed = conn.execute(
            "UPDATE panel_operations SET state=?,lease_until=NULL,"
            "evidence_json=?,updated_at=? WHERE operation_id=? AND generation=? "
            "AND state IN ('needs_reconciliation','dispatching')",
            (new_state, json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")),
             now, operation_id, generation)).rowcount
        if changed != 1:
            return {"state": "stale", "operation_id": operation_id}
    return {"state": "dead_letter" if dead else "prepared",
            "operation_id": operation_id, "attempts": attempts,
            "next_attempt_at": rec["next_attempt_at"]}


_PAID_RECOVERY = {"vpn_buy", "vpn_renew", "vpn_addon"}


def supports_operator_readback(conn, row):
    if not row["order_id"]:
        return row["kind"] in {"rotate_subscription_url", "rotate_connection_credentials"}
    if row["kind"] not in _PAID_RECOVERY:
        return False
    return conn.execute(
        "SELECT 1 FROM scheduled_jobs j JOIN payment_orders o ON o.order_id=? "
        "WHERE j.job_key=? AND j.kind='fulfill_order' AND j.state='operator_review' "
        "AND o.status='accepted' AND o.bot_id=? AND o.purpose=?",
        (row["order_id"], f"fulfill:order:{row['order_id']}", row["bot_id"], row["kind"]),
    ).fetchone() is not None


def decision_binding(conn, *, operation_id, actor_id, bot_id, chat_id, chat_type, decision, now):
    from authorization_policy import require_recovery_root
    import hashlib

    require_recovery_root(conn, actor_id=actor_id, bot_id=bot_id, chat_id=chat_id, chat_type=chat_type)
    row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None or row["bot_id"] != bot_id or row["state"] != "needs_reconciliation":
        raise ReconciliationError("عملیات در بات صادرکننده منتظر بررسی نیست.")
    if (row["kind"] == "root_account_adjustment"
            and _evidence_dict(row["expected_effect_json"]).get("snapshot", {}).get("connection")):
        raise ReconciliationError("وضعیت اتصال نیازمند بازخوانی معتبر است؛ تصمیم دستی مجاز نیست.")
    rec = recovery_state(row["evidence_json"])
    if not (rec.get("escalated_at") or rec.get("dead_letter_at")
            or now - int(rec.get("first_unknown_at") or row["created_at"]) >= unknown_policy().escalate_after_seconds):
        raise ReconciliationError("عملیات هنوز در چرخهٔ بررسی خودکار است.")
    if decision not in {"requeue", "applied", "not_applied", "compensate"}:
        raise ReconciliationError("تصمیم معتبر نیست.")
    if decision == "requeue" and not supports_operator_readback(conn, row):
        raise ReconciliationError("بازخوانی صف برای این نوع یا وضعیت عملیات در دسترس نیست.")
    if decision == "not_applied" and row["order_id"] and row["kind"] not in _PAID_RECOVERY:
        raise ReconciliationError("این نوع سفارش مسیر گواهی مالی ندارد.")
    if decision == "applied" and row["order_id"]:
        raise ReconciliationError("ثبت موفقیت سفارش نیازمند بازخوانی معتبر همان عملیات است.")
    binding = hashlib.sha256(json.dumps([row["bot_id"], row["generation"], row["order_id"],
        row["account_id"], row["panel_id"], row["lock_token"], row["expected_effect_json"],
        row["request_cipher"]], separators=(",", ":")).encode()).hexdigest()
    return {"generation": row["generation"], "binding": binding}


def operator_decide(conn, *, operation_id, actor_id, decision, reason, now,
                    bot_id, chat_id, chat_type, generation, binding, actual_effect=None):
    """Recorded operator exit from escalated UNKNOWN (SVC-12/13/16).

    ``applied``/``not_applied`` finalize through the existing evidence-bound
    finalizers (capture/refund happen there, once). ``compensate`` records
    intent and creates one idempotent finance task for the refund workflow;
    it never moves money by itself. A reason and actor are mandatory.
    """
    now = _epoch(now)
    reason = str(reason or "").strip()
    if not 12 <= len(reason) <= 500:
        raise ReconciliationError("شناسه یا شرح معتبر شاهد را در ۱۲ تا ۵۰۰ نویسه ثبت کنید.")
    with _atomic(conn):
        expected = decision_binding(conn, operation_id=operation_id, actor_id=actor_id, bot_id=bot_id,
                                    chat_id=chat_id, chat_type=chat_type, decision=decision, now=now)
        if type(generation) is not int or expected != {"generation": generation, "binding": binding}:
            raise ReconciliationError("نسل یا هدف عملیات تغییر کرده است. فرم را دوباره باز کنید.")
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        return _operator_apply(conn, row, actor_id, decision, reason, now, actual_effect)


def _operator_apply(conn, row, actor_id, decision, reason, now, actual_effect):
    operation_id, generation = row["operation_id"], row["generation"]
    audit = {"operator_actor_id": actor_id, "operator_decision": decision,
             "operator_reason": reason, "operator_decided_at": now,
             "evidence_source": "operator_attestation"}
    if decision == "compensate":
        existing = conn.execute("SELECT 1 FROM scheduled_jobs WHERE job_key=?",
                                (f"unknown-compensation:{operation_id}",)).fetchone()
        def mutate(rec, evidence, _row):
            if existing:
                return False
            rec.update(audit)
            rec["classification"] = "compensation_requested"
            return True
        _merge_recovery(conn, operation_id, generation, now, mutate)
        order_id = row["order_id"]
        amount = None
        if order_id:
            order = conn.execute("SELECT amount_toman,actor_tg_id,merchant_key,status FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
            amount = int(order[0]) if order else None
        task_key = f"unknown-compensation:{operation_id}"
        payload = {"operation_id": operation_id, "order_id": order_id,
                   "amount_toman": amount, "actor_id": actor_id,
                   "reason": str(reason)[:500], "requested_at": now,
                   "requires_operator_review": True}
        conn.execute(
            "INSERT OR IGNORE INTO scheduled_jobs(job_key,kind,due_at,state,result_json) VALUES(?,?,?,?,?)",
            (task_key, "unknown_compensation", now, "operator_review",
             json.dumps(payload, sort_keys=True, separators=(",", ":"))))
        return {"state": "compensation_requested", "operation_id": operation_id,
                "finance_wiring_required": False, "finance_task_key": task_key,
                "money_moved": False}
    if decision == "requeue":
        if row["order_id"]:
            changed = conn.execute(
                "UPDATE scheduled_jobs SET state='pending',due_at=?,lease_token=NULL,lease_until=NULL "
                "WHERE kind='fulfill_order' AND job_key=? AND state='operator_review'",
                (now, f"fulfill:order:{row['order_id']}"),
            ).rowcount
            if changed != 1:
                raise ReconciliationError("وظیفهٔ بازخوانی هم‌زمان تغییر کرد.")

        def mutate(rec, evidence, _row):
            rec.update(audit)
            rec.pop("escalated_at", None)
            rec.pop("dead_letter_at", None)
            rec["probes"] = 0
            rec["first_unknown_at"] = now
            rec["next_probe_at"] = now
            rec["classification"] = "operator_requeued"
            rec["operator_readback_only"] = True
            return True
        _merge_recovery(conn, operation_id, generation, now, mutate)
        return {"state": "needs_reconciliation", "operation_id": operation_id,
                "requeued": True}
    if decision == "applied":
        if not isinstance(actual_effect, dict):
            raise ReconciliationError("نتیجهٔ مشاهده‌شده باید به صورت دادهٔ ساختاریافته ثبت شود.")
        allowed = {"enable", "total_gb", "expiry_time", "enabled", "expires_at", "quota_bytes",
                   "used_bytes", "quota_mode", "time_mode", "on_hold_expiry_ms", "effect_verified"}
        if set(actual_effect) - allowed:
            raise ReconciliationError("شاهد شامل فیلد پشتیبانی‌نشده است.")
        target = _evidence_dict(row["expected_effect_json"]).get("target") or {}
        if set(actual_effect) != set(target) or any(type(actual_effect[key]) is not type(target[key])
                                                   for key in target):
            raise ReconciliationError("فیلدهای شاهد و نوع آن‌ها باید با اثر مصوب منطبق باشند.")
        mapping = account_projection(actual_effect)
        return finalize_success(conn, operation_id=operation_id, generation=generation, now=now,
                                evidence={"outcome": "success", "actual_effect": actual_effect, **audit},
                                account_mapping=mapping)
    paid = bool(row["order_id"] and row["kind"] in _PAID_RECOVERY)
    if paid:
        import paid_renewal
        try:
            request = json.loads(decrypt_secret(row["request_cipher"], "hstagent/columns/v1"))["request"]
            order = paid_renewal._approved_payment(conn, row, request)
        except (ValueError, KeyError, TypeError):
            raise ReconciliationError("درخواست یا پرداخت سفارش قابل احراز نیست.") from None
        account = paid_renewal._account(conn, row["account_id"])
        if order is None or account is None:
            raise ReconciliationError("پرداخت یا هویت حساب قابل احراز نیست.")
        if row["kind"] == "vpn_buy":
            identity = paid_renewal.paid_purchase.accepted_purchase_identity(conn, order)
            if not paid_renewal.paid_purchase._provisional(conn, row, request, identity["seller"]):
                raise ReconciliationError("حساب موقت خرید با درخواست مهرشده منطبق نیست.")
        elif paid_renewal._binding(account) != request.get("binding"):
            raise ReconciliationError("هویت حساب یا نسخهٔ پنل تغییر کرده است.")
    result = finalize_failure(conn, operation_id=operation_id, generation=generation, now=now,
                              evidence={"not_applied_proven": True, "proof": "operator_attested_not_applied",
                                        "reconciliation_state": "not_applied_proven", **audit})
    if paid:
        if row["kind"] == "vpn_buy":
            paid_renewal.paid_purchase.retire_account(conn, row, now)
        conn.execute("UPDATE scheduled_jobs SET state='complete',lease_token=NULL,lease_until=NULL "
                     "WHERE kind='fulfill_order' AND job_key=?", (f"fulfill:order:{row['order_id']}",))
    return result


def unknown_queue(conn, *, now, limit=50):
    """Escalated / dead-letter UNKNOWN operations for the operator queue."""
    now = _epoch(now)
    rows = conn.execute(
        "SELECT operation_id,order_id,account_id,panel_id,kind,state,generation,"
        "created_at,updated_at,evidence_json FROM panel_operations "
        "WHERE state='needs_reconciliation' ORDER BY updated_at,operation_id "
        "LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
    queue = []
    for row in rows:
        recovery = recovery_state(row["evidence_json"])
        if not (recovery.get("escalated_at") or recovery.get("dead_letter_at")):
            continue
        queue.append({
            "operation_id": row["operation_id"], "order_id": row["order_id"],
            "account_id": row["account_id"], "panel_id": row["panel_id"],
            "kind": row["kind"], "generation": row["generation"],
            "age_seconds": now - int(recovery.get("first_unknown_at")
                                     or row["created_at"]),
            "probes": recovery.get("probes", 0),
            "classification": recovery.get("classification"),
            "reason": recovery.get("reason"),
            "escalation_reason": recovery.get("escalation_reason"),
            "diff": recovery.get("diff"),
        })
    return queue
