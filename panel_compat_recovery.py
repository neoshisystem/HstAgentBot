"""Finish the legacy bridge's committed dispatch evidence without a panel write."""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping

from operation_service import _atomic, finalize_failure, finalize_success
from operation_worker import _public_evidence, claim_prepared
from order_payment import valid_payment
from panel_effects import account_binding, account_projection, exact_effect, node_application_unverified
from payment_service import approved_card_receipts
from reconciliation_service import mark_unknown
from v52_models import MutationResult


STAGE = "canonical_adapter_dispatch"
logger = logging.getLogger(__name__)


def payment_bound(conn, operation, *, before_send=False):
    if operation["order_id"] is None:
        return True
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (operation["order_id"],)).fetchone()
    if order is None or (order["actor_tg_id"], order["bot_id"]) != (operation["actor_tg_id"], operation["bot_id"]):
        return False
    if order["status"] == "completed" and not before_send:
        return True
    rail = order["payment_rail"]
    if rail == "exempt":
        return order["status"] == "accepted" and order["amount_toman"] == 0
    receipts = approved_card_receipts(conn, order) if rail == "card_to_card" else []
    receipt_id = receipts[0][0] if len(receipts) == 1 else None
    return valid_payment(conn, order, rail, receipt_id, fundable=before_send)


def normalize_result(result, expected, binding):
    """Preserve only vetted evidence whose effect matches the prepared target."""
    evidence = {"stage": STAGE, "account_binding": binding}
    if node_application_unverified(result.evidence):
        return MutationResult("unknown", {**evidence, "reason": "node_apply_unverified", "node_apply_unverified": True})
    if result.state == "success":
        effect = exact_effect(expected, result.expected_effect)
        if effect is not None:
            return MutationResult("success", evidence, _public_evidence(effect))
    elif result.state == "definite_failure":
        observed = result.evidence if isinstance(result.evidence, Mapping) else {}
        proof = observed.get("proof")
        if observed.get("network_call_made") is False or (
            observed.get("not_applied_proven") is True and isinstance(proof, str) and proof.strip()
        ):
            evidence.update(not_applied_proven=True, proof="adapter_proved_nonapplication")
            return MutationResult("definite_failure", evidence)
    return MutationResult("unknown", {**evidence, "reason": "adapter_effect_unverified"})


def _result(operation_id, state, evidence=None):
    return {"operation_id": operation_id, "operation_state": state, "evidence": evidence or {},
            "dispatch_outcome": {"succeeded": "success", "definite_failure": "definite_failure"}.get(state, "unknown")}


def recover_recorded(conn, operation_id, *, now):
    """Use one finished generation or expire its active claim before reconciliation."""
    with _atomic(conn):
        row = conn.execute(
            "SELECT p.*,a.outcome AS attempt_outcome,a.evidence_json AS attempt_evidence,a.finished_at "
            "FROM panel_operations p LEFT JOIN operation_attempts a ON a.operation_id=p.operation_id "
            "AND a.attempt_no=p.generation WHERE p.operation_id=?", (operation_id,),
        ).fetchone()
        if row is None:
            return _result(operation_id, "not_claimed")
        state, generation = row["state"], row["generation"]
        if state != "dispatching":
            return _result(operation_id, state)
        evidence = json.loads(row["attempt_evidence"] or "{}")
        if not isinstance(evidence, dict) or evidence.get("stage") != STAGE:
            return _result(operation_id, state)
        if row["lease_until"] is not None:
            if row["lease_until"] <= now:
                claim_prepared(conn, operation_id=operation_id, clock=lambda: now)
                return _result(operation_id, "needs_reconciliation")
            return _result(operation_id, state)
        outcome = row["attempt_outcome"]
        expected = json.loads(row["expected_effect_json"] or "{}").get("target")
        effect = exact_effect(expected, evidence.get("expected_effect")) if outcome == "success" else None
        bound = (row["finished_at"] is not None and row["attempt_evidence"] == row["evidence_json"]
                 and evidence.get("generation") == generation and evidence.get("outcome") == outcome
                 and evidence.get("account_binding") is not None
                 and evidence["account_binding"] == account_binding(conn, row["account_id"], row["panel_id"])
                 and payment_bound(conn, row))
        if bound and outcome == "success" and effect is not None:
            terminal = finalize_success(conn, operation_id=operation_id, generation=generation, evidence=evidence,
                                        account_mapping=account_projection(effect), now=now)
        elif bound and outcome == "definite_failure" and evidence.get("not_applied_proven") is True:
            terminal = finalize_failure(conn, operation_id=operation_id, generation=generation, evidence=evidence, now=now)
        else:
            terminal = mark_unknown(conn, operation_id=operation_id, generation=generation,
                                    evidence={"reason": "legacy_dispatch_result_unverified"}, now=now)
        return _result(operation_id, terminal["state"], evidence)


def process_pending(*, clock=time.time, limit=10):
    """Retry only local bookkeeping for attempts that belong to the compatibility bridge."""
    import database

    now = int(clock())
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operation_attempts'").fetchone() is None:
            return False
        rows = conn.execute(
            "SELECT p.operation_id FROM panel_operations p JOIN operation_attempts a "
            "ON a.operation_id=p.operation_id AND a.attempt_no=p.generation "
            "WHERE p.state='dispatching' AND (p.lease_until IS NULL OR p.lease_until<=?) "
            "AND CASE WHEN json_valid(a.evidence_json) THEN json_extract(a.evidence_json,'$.stage') END=? "
            "ORDER BY p.updated_at,p.operation_id LIMIT ?", (now, STAGE, limit),
        ).fetchall()
    ok = True
    for row in rows:
        try:
            with database.get_db() as conn:
                recover_recorded(conn, row["operation_id"], now=int(clock()))
        except Exception as exc:
            ok = False
            logger.warning("Compatibility finalization remains pending: %s", type(exc).__name__)
    return ok
