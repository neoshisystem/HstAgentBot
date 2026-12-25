"""Evidence-only reconciliation for uncertain panel operations."""
from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from panel_effects import node_application_unverified
from crypto_store import decrypt_secret
from operation_service import finalize_failure, finalize_success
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


__all__ = ["ReconciliationError", "mark_unknown", "reconcile_operation"]
