"""Fulfil approved VPN orders through the durable panel ledger."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
import uuid

from panel_adapters.models import UPDATE_CONTRACTS
from panel_effects import node_application_unverified
import database
import paid_purchase
from access_service import _actor, _authorize_row
from confirmation_service import create_confirmation
from crypto_store import decrypt_secret
from eligibility_service import can_renew_existing
from operation_node_scope import expected_nodes_from_row, node_results_verdict
from operation_service import (
    OperationBusy, OperationConflict, OperationUnauthorized, _atomic, _canonical,
    backoff_seconds, directional_effect_match, finalize_failure,
    finalize_success, prepare_operation, sanitize_node_results, unknown_policy,
)
from operation_worker import claim_prepared, dispatch_claimed
from order_payment import RAILS, cancel_unstarted_wallet, valid_payment, wallet_purchase_deadline_passed
from quote_service import QuoteError, load_quote_for_actor
from reconciliation_service import (
    attempt_classification, mark_unknown, record_unknown_probe,
    recovery_state, requeue_unsent,
)
from renewal_calculator import RenewalCalculationError, calculate_addon, calculate_renewal
from v52_models import MutationResult


logger = logging.getLogger(__name__)
_KEY = "fulfill:order:"
_PREFIXES = {"vpn_renew": "paid-renewal:", "vpn_addon": "paid-addon:", "vpn_buy": "paid-purchase:"}
_DOMAIN = "hstagent/columns/v1"
_FIELDS = ("quota_mode", "quota_bytes", "used_bytes", "time_mode", "expires_at", "enabled")
_PANEL_TYPES = {"3x-ui", "3xui", "xui"}


class RenewalReview(ValueError):
    """An approved renewal requires operator review before a panel write."""


def _account(conn, account_id):
    return conn.execute(
        "SELECT a.*,p.revision AS panel_revision,p.panel_type,p.allow_addons FROM accounts a "
        "JOIN panels p ON p.id=a.panel_id WHERE a.id=? AND a.deleted_at IS NULL", (account_id,),
    ).fetchone()


def _binding(account):
    if account is None:
        raise RenewalReview("renewal account has no active panel binding")
    return {name: account[name] for name in (
        "panel_id", "panel_revision", "revision", "acl_revision", "seller_key", "email",
    )}


def _approved_payment(conn, operation, request, *, fundable=False):
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?",
                         (operation["order_id"],)).fetchone()
    if (order is None or order["purpose"] != operation["kind"]
            or (order["actor_tg_id"], order["bot_id"]) != (operation["actor_tg_id"], operation["bot_id"])):
        return None
    return order if valid_payment(
        conn, order, request.get("source", "card_to_card"), request.get("receipt_id"), fundable=fundable,
    ) else None


def _may_send_reason(conn, operation, request):
    """Classify a pre-write block: retryable transient vs permanent (SVC-14)."""
    order = _approved_payment(conn, operation, request, fundable=True)
    if order is None:
        return False, "operator", "approved_payment_unavailable"
    from access_service import connection_block
    if connection_block(conn, operation["account_id"]):
        return False, "operator", "account_connection_blocked"
    account = _account(conn, operation["account_id"])
    if account is None or _binding(account) != request["binding"]:
        return False, "operator", "account_binding_changed"
    bot = conn.execute("SELECT is_primary,rep_id,status FROM bot_registry WHERE bot_id=?",
                       (order["bot_id"],)).fetchone()
    user = conn.execute("SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?",
                        (order["actor_tg_id"],)).fetchone()
    if bot is None or bot["status"] != "active":
        return False, "retryable", "bot_temporarily_inactive"
    if user is None or user["is_blocked"]:
        return False, "retryable", "actor_temporarily_blocked"
    merchant = "root" if bot["is_primary"] and bot["rep_id"] is None else f"rep:{bot['rep_id']}"
    from identity_service import active_rep_membership
    member = active_rep_membership(conn, order["actor_tg_id"])
    scope = request.get("account_checkout")
    rep_desk = bool(member and (scope is None or scope.get("buyer_rep") is not None))
    actor = _actor({"actor_tg_id": order["actor_tg_id"], "rep_id": member["rep_id"] if member else None})
    actor_type = "rep" if rep_desk else "end_user"
    if merchant != order["merchant_key"]:
        return False, "operator", "merchant_scope_changed"
    if scope is not None:
        from checkout_identity import validate_account_checkout
        from quote_service import load_accepted_order_quote
        try:
            quote = load_accepted_order_quote(conn, order)
            if scope != quote["spec"].get("account_checkout"):
                return False, "operator", "renewal_checkout_binding_changed"
            validate_account_checkout(conn, account, quote, rail=order["payment_rail"])
        except (PermissionError, QuoteError):
            return False, "operator", "renewal_authorization_changed"
    elif merchant != account["seller_key"] or not _authorize_row(conn, actor, account, "renew"):
        return False, "operator", "renewal_authorization_changed"
    if operation["kind"] == "vpn_addon" and not account["allow_addons"]:
        return False, "retryable", "addons_temporarily_disabled"
    if not can_renew_existing(conn, panel_id=operation["panel_id"], actor_type=actor_type,
                              rep_id=member["rep_id"] if rep_desk else user["rep_id"],
                              actor_tier=member["tier"] if rep_desk else user["tier"],
                              is_root=actor["root"]):
        return False, "retryable", "panel_lifecycle_or_eligibility_unavailable"
    return True, None, None


def _may_send(conn, operation, request):
    return _may_send_reason(conn, operation, request)[0]


def _job_claim(conn, order_id, now):
    """Take job ownership; a stale worker's later transitions become no-ops."""
    owner = uuid.uuid4().hex
    with _atomic(conn):
        changed = conn.execute(
            "UPDATE scheduled_jobs SET lease_token=?,lease_until=? "
            "WHERE job_key=? AND kind='fulfill_order' "
            "AND state IN ('pending','running')",
            (owner, now + 300, _KEY + order_id)).rowcount
    return owner if changed == 1 else None


def _job_state(conn, order_id, state, *, owner=None, due_at=None):
    """Transition a job only for its current owner (SVC-22)."""
    if owner is None:
        return 0
    changed = conn.execute(
        "UPDATE scheduled_jobs SET state=?,due_at=COALESCE(?,due_at),"
        "lease_token=NULL,lease_until=NULL "
        "WHERE job_key=? AND kind='fulfill_order' "
        "AND state IN ('pending','running') AND lease_token=?",
        (state, due_at, _KEY + order_id, owner),
    ).rowcount
    if changed == 0 and state == "complete":
        # A competing worker may have stolen ownership while this worker
        # finalized; completing is safe only when the operation itself is
        # terminal, never on a stale worker's say-so alone.
        changed = conn.execute(
            "UPDATE scheduled_jobs SET state='complete',lease_token=NULL,"
            "lease_until=NULL WHERE job_key=? AND kind='fulfill_order' "
            "AND state IN ('pending','running') AND EXISTS ("
            "SELECT 1 FROM panel_operations WHERE order_id=? "
            "AND state IN ('succeeded','definite_failure'))",
            (_KEY + order_id, order_id)).rowcount
    return changed


def _terms(spec, kind, quoted_at):
    if not all(isinstance(spec.get(key), dict) for key in ("before", "after")):
        raise RenewalReview("the paid quote contains no approved target")
    fields = _FIELDS
    if kind == "vpn_addon" and spec["before"].get("time_mode") == "on_hold":
        fields += ("on_hold_expiry_ms",)
    before = {key: spec["before"].get(key) for key in fields}
    addon = None
    if kind == "vpn_addon":
        addon = {"add_bytes": spec.get("add_bytes"), "add_days": spec.get("add_days")}
        calculated = calculate_addon(before, now=quoted_at, **addon)
        calculated["on_hold_expiry_ms"] = before.get("on_hold_expiry_ms")
        if (addon["add_bytes"] and before["quota_mode"] != "finite"
                or addon["add_days"] and before["time_mode"] != "dated"
                or "on_hold_expiry_ms" in fields and (
                    type(before["on_hold_expiry_ms"]) is not int or before["on_hold_expiry_ms"] >= 0
                )):
            raise RenewalReview("the paid add-on is not applicable to the quoted account")
    else:
        calculated = calculate_renewal(
            before, {"quota_bytes": spec.get("plan_quota_bytes"), "days": spec.get("days")},
            spec.get("renewal_method", ""), quoted_at,
        )
        from renewal_calculator import apply_start_policy
        apply_start_policy(calculated, spec.get("start_policy", "immediate"), spec.get("days"))
        if calculated["time_mode"] == "on_hold":
            fields += ("on_hold_expiry_ms",)
    target = {key: spec["after"].get(key) for key in fields}
    if type(before["enabled"]) is not bool or target != {key: calculated[key] for key in fields} or before == target:
        raise RenewalReview("the approved target is inconsistent")
    method = calculated.get("method") if addon is None else None
    return before, target, addon, method


def _target_still_current(target, addon, now):
    if addon is not None:
        return not addon["add_days"] or target["expires_at"] - addon["add_days"] * 86400 > now
    return target["time_mode"] != "dated" or target["expires_at"] > now


def _prepare(conn, order_id, *, clock, owner=None):
    with _atomic(conn):
        job = conn.execute("SELECT * FROM scheduled_jobs WHERE job_key=? AND kind='fulfill_order'",
                           (_KEY + order_id,)).fetchone()
        if not job or job["state"] not in {"pending", "running"}:
            return None
        order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None or order["purpose"] not in _PREFIXES or order["payment_rail"] not in RAILS:
            raise RenewalReview("a paid VPN order is required")
        kind = order["purpose"]
        operation_key = _PREFIXES[kind] + order_id
        op = conn.execute(
            "SELECT operation_id FROM panel_operations WHERE idempotency_key=? AND "
            "kind=? AND order_id=?", (operation_key, kind, order_id),
        ).fetchone()
        if op:
            return op["operation_id"]
        if conn.execute("SELECT 1 FROM panel_operations WHERE order_id=?", (order_id,)).fetchone():
            raise RenewalReview("this order already has a different panel operation")
        if wallet_purchase_deadline_passed(conn, order_id, int(clock())):
            raise RenewalReview("wallet authorization expired before provisioning began")
        payload = json.loads(job["result_json"])
        source, receipt_id = payload.get("source"), payload.get("receipt_id")
        if payload.get("order_id") != order_id or not valid_payment(conn, order, source, receipt_id):
            raise RenewalReview("the approved payment does not match the order")
        # The immutable quote was accepted before expiry. A delayed worker may
        # verify and use the paid snapshot after expiry without repricing it.
        quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"], order["bot_id"],
                                     now=order["created_at"])
        if quote["purpose"] != kind or quote["amount_toman"] != order["amount_toman"]:
            raise RenewalReview("the paid quote does not match the order")
        if kind == "vpn_buy":
            op_id = paid_purchase.prepare(conn, order, quote, source, receipt_id, int(clock()))
            _job_state(conn, order_id, "running", owner=owner)
            return op_id
        spec = quote["spec"]
        if kind == "vpn_renew" and spec.get("mode") == "reserve":
            raise RenewalReview("reserved package belongs to watchdog")
        before, target, addon, method = _terms(spec, kind, quote["created_at"])
        now = int(clock())
        if not _target_still_current(target, addon, now):
            raise RenewalReview("the approved target has already expired")
        account = _account(conn, quote["account_id"])
        binding = _binding(account)
        if (quote["panel_id"] != account["panel_id"]
                or account["panel_type"].lower().replace("_", "-") not in _PANEL_TYPES
                or kind == "vpn_addon" and not account["allow_addons"]
                or spec.get("account_revision", account["revision"]) != account["revision"]
                or spec.get("acl_revision", account["acl_revision"]) != account["acl_revision"]
                or spec.get("panel_revision", account["panel_revision"]) != account["panel_revision"]):
            raise RenewalReview("the approved account or panel binding changed")
        confirmation = create_confirmation(
            conn, actor_tg_id=order["actor_tg_id"], bot_id=order["bot_id"],
            action="panel.operation.prepare", target_type="account", target_id=account["id"],
            expected_revision=account["revision"], payload={"order_id": order_id}, now=now,
        )
        request = {"source": source, "receipt_id": receipt_id, "binding": binding, "before": before, "target": target,
                   "renewal_method": method, "usage_intent": "preserve" if method in (None, "add_both") else "reset"}
        if spec.get("account_checkout") is not None:
            request["account_checkout"] = spec["account_checkout"]
        if addon is not None:
            request["addon"] = addon
        operation = prepare_operation(
            conn, confirmation_nonce=confirmation["nonce"], actor_tg_id=order["actor_tg_id"],
            bot_id=order["bot_id"], order_id=order_id, account_id=account["id"], kind=kind,
            request=request, expected_effect={"snapshot": before, "target": {"effect_verified": True}},
            idempotency_key=operation_key, now=now,
        )
        _job_state(conn, order_id, "running", owner=owner)
        return operation["operation_id"]


def _fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) and value else None


def _identity(client, row, request):
    return (client.ref[:2] == (row["account_id"], row["panel_id"])
            and client.ref[2].casefold() == request["binding"]["email"].casefold())


_PHASES = frozenset({"before", "reset_dispatch", "reset_ack", "after_reset",
                     "update_dispatch", "update_ack", "adapter_readback", "worker_readback"})


def _lifecycle(row):
    record = json.loads(row["expected_effect_json"]).get("lifecycle")
    if (not isinstance(record, dict) or record.get("version") != 1
            or record.get("operation") != row["operation_id"]
            or record.get("generation") != row["generation"]
            or record.get("request_sha256") != _fingerprint(row["request_cipher"])
            or not isinstance(record.get("stages"), dict)):
        return None
    return record


def _phase_recorder(conn, row, generation, request, baseline, clock):
    def record_phase(stage, *, client=None, inbounds=None, status=None, accepted=None, node_pending=None,
                     update_contract=None, ack_kind=None):
        if stage not in _PHASES:
            raise OperationConflict("invalid lifecycle evidence phase")
        now = int(clock())
        event = {"at": now}
        if client is not None:
            if stage in {"before", "after_reset"} and (
                not _identity(client, row, request)
                or _fingerprint(client.subscription_id) != baseline["link"]
                or client.credential_revision != baseline["connection"]
                or not inbounds or inbounds != baseline["inbounds"]
            ):
                raise OperationConflict("lifecycle client identity or topology changed")
            event["same_identity"] = _identity(client, row, request)
            event["same_credentials"] = bool(_fingerprint(client.subscription_id) == baseline["link"]
                                             and client.credential_revision == baseline["connection"])
            event["same_inbounds"] = bool(inbounds and inbounds == baseline["inbounds"])
            for key in ("used_bytes", "quota_bytes", "expires_at"):
                value = getattr(client, key, None)
                event[key] = value if type(value) is int and 0 <= value < 2**63 else None
            event["enabled"] = client.enabled if type(client.enabled) is bool else None
        if type(status) is int and 100 <= status <= 599:
            event["http_status"] = status
        if type(accepted) is bool and type(node_pending) is bool:
            event.update(accepted=accepted, node_pending=node_pending)
        if update_contract in UPDATE_CONTRACTS:
            event["update_contract"] = update_contract
        if ack_kind in {"accepted", "bad_envelope", "bad_success_flag", "http_rejected",
                        "rejected_without_reason", "inbound_rejected", "rejected_unspecified"}:
            event["ack_kind"] = ack_kind
        with _atomic(conn):
            current = _load_operation(conn, row["operation_id"])
            if (current is None or current["generation"] != generation
                    or current["state"] != "dispatching" or (current["lease_until"] or 0) <= now
                    or current["request_cipher"] != row["request_cipher"]):
                raise OperationConflict("stale lifecycle evidence lease")
            details = json.loads(current["expected_effect_json"])
            trace = _lifecycle(current)
            if trace is None or stage in trace["stages"]:
                raise OperationConflict("missing or duplicate lifecycle evidence phase")
            trace["stages"][stage] = event
            details["lifecycle"] = trace
            conn.execute("UPDATE panel_operations SET expected_effect_json=? WHERE operation_id=?",
                         (_canonical(details), row["operation_id"]))
    return record_phase


def _durable_reset(stages):
    pre, ack, after = (stages.get(k, {}) for k in ("before", "reset_ack", "after_reset"))
    return ("reset_dispatch" in stages and type(pre.get("used_bytes")) is int and pre["used_bytes"] > 0
            and ack.get("accepted") is True and ack.get("node_pending") is False
            and type(after.get("used_bytes")) is int and after["used_bytes"] == 0
            and all(after.get(name) is True for name in ("same_identity", "same_credentials", "same_inbounds")))


def _effect_verdict(client, row, request, baseline, *, now=None, inbounds=None, node_confirmed=False):
    """Directional applied/not-applied/conflict verdict (SVC-16/17/53)."""
    if not _identity(client, row, request):
        return {"matched": False, "classification": "conflict",
                "diff": {"identity": {"observed": "mismatch"}}, "notes": []}
    observed = {key: getattr(client, key, None)
                for key in set(request["before"]) | set(request["target"])}
    usage_intent = request.get("usage_intent")
    before = dict(request["before"])
    if baseline and type(baseline.get("observed_used_bytes")) is int:
        before["used_bytes"] = baseline["observed_used_bytes"]
    if usage_intent is None and request["before"].get("used_bytes") == request["target"].get("used_bytes") == 0:
        return {"matched": False, "classification": "ambiguous",
                "diff": {}, "notes": ["legacy_usage_intent_unverified"]}
    trace = _lifecycle(row) if "expected_effect_json" in row.keys() else None
    stages = trace["stages"] if trace else {}
    if trace and (not baseline or not baseline.get("inbounds") or inbounds != baseline["inbounds"]
                  or "update_dispatch" not in stages
                  or (not node_confirmed and any(stage.get("node_pending") is True for stage in stages.values()))):
        return {"matched": False, "classification": "ambiguous",
                "diff": {}, "notes": ["lifecycle_scope_or_dispatch_unverified"]}
    if trace:
        before["used_bytes"] = stages.get("before", {}).get("used_bytes")
    zero_noop = (trace is not None and "reset_dispatch" not in stages
                 and type(before["used_bytes"]) is int and before["used_bytes"] == 0)
    verdict = directional_effect_match(before, request["target"], observed, now=now,
                                       usage_intent=usage_intent, reset_verified=_durable_reset(stages),
                                       zero_noop=zero_noop, require_reset_evidence=trace is not None)
    if baseline:
        if _fingerprint(client.subscription_id) != baseline.get("link"):
            verdict["notes"].append("subscription_link_changed_concurrently")
            verdict["diff"]["link"] = {"observed": "changed"}
        if client.credential_revision != baseline.get("connection"):
            verdict["notes"].append("credential_changed_concurrently")
            verdict["diff"]["connection"] = {"observed": "changed"}
        if "link" in verdict["diff"] or "connection" in verdict["diff"]:
            verdict.update(matched=False, classification="conflict")
    return verdict


def _no_write(reason):
    """Proven not applied AND permanent: finalizes with compensation."""
    return MutationResult("definite_failure", {
        "not_applied_proven": True, "proof": reason,
        "classification": "failed_not_applied", "wire_write_started": False})


def _retryable(reason):
    """Provably unsent but transient (SVC-14): requeue, never refund/capture."""
    return MutationResult("unknown", {
        "reason": reason, "classification": "unsent_retryable",
        "not_applied_proven": True, "wire_write_started": False})


def _operator_unsent(reason):
    """Provably unsent but needs a human decision; bounded dead-letter."""
    return MutationResult("unknown", {
        "reason": reason, "classification": "unsent_retryable",
        "operator_required": True,
        "not_applied_proven": True, "wire_write_started": False})


def _mutate(conn, row, claim, envelope, *, clock, ready):
    request = envelope["request"]
    if row["kind"] == "vpn_buy":
        if wallet_purchase_deadline_passed(conn, row["order_id"], int(clock())):
            return _operator_unsent("wallet_authorization_expired")
        return asyncio.run(paid_purchase.dispatch(
            conn, row, claim, request, clock=clock, ready=ready, approved_payment=_approved_payment,
        ))
    op_id, generation = row["operation_id"], claim["generation"]

    def block_reason():
        if not ready():
            return "retryable", "feature_temporarily_unavailable"
        ok, kind, reason = _may_send_reason(conn, row, request)
        if not ok:
            return kind, reason
        state = conn.execute(
            "SELECT 1 FROM panel_operations WHERE operation_id=? AND state='dispatching' "
            "AND generation=? AND lease_until>?", (op_id, generation, int(clock())),
        ).fetchone()
        if state is None:
            return "lease", "renewal_lease_lost_before_write"
        if not _target_still_current(request["target"], request.get("addon"), int(clock())):
            return "operator", "approved_target_no_longer_current"
        return None, None

    def before_write():
        return block_reason()[0] is None

    def blocked():
        kind, reason = block_reason()
        if kind is None:
            return None
        if kind == "retryable":
            return _retryable(reason)
        if kind == "lease":
            # Another generation owns the outcome; never claim definite failure.
            return MutationResult("unknown", {
                "reason": reason, "classification": "unknown",
                "wire_write_started": False})
        return _operator_unsent(reason)

    async def run():
        if (result := blocked()) is not None:
            return result
        adapter = database._get_panel_adapter(row["panel_id"])
        capability = "add_traffic_and_days" if row["kind"] == "vpn_addon" else "extend_client"
        if not adapter.capabilities.supports(capability):
            return _retryable("renewal_capability_unavailable")
        lookup = await adapter.get_client(request["binding"]["email"])
        client = lookup.client
        if lookup.state == "unavailable":
            return _retryable("panel_lookup_unavailable_before_write")
        if lookup.state != "found":
            return _retryable("approved_client_not_found_before_write")
        if not _identity(client, row, request):
            return _operator_unsent("approved_client_identity_mismatch")
        before = request["before"]
        # Directional pre-write snapshot (SVC-16/53): legitimate traffic
        # increase is fine; quota/expiry/modes must still equal the quote,
        # and a manual disable must be preserved, never written over.
        drift = [key for key, value in before.items()
                 if key != "used_bytes" and getattr(client, key) != value]
        if drift == ["enabled"] and before["enabled"] and not client.enabled:
            return _operator_unsent("client_manually_disabled_before_write")
        if drift:
            return _no_write("approved_snapshot_changed_before_write")
        if type(client.used_bytes) is not int or client.used_bytes < 0:
            return _retryable("usage_unavailable_before_write")
        if client.used_bytes < before["used_bytes"]:
            return _operator_unsent("used_bytes_decreased_before_write")
        method = request.get("renewal_method")
        if row["kind"] == "vpn_renew" and request.get("usage_intent") not in {"reset", "preserve"}:
            return _operator_unsent("legacy_usage_intent_unverified")
        if method in {"add_both", "reset_time_add_volume"}:
            basis = max if method == "add_both" else min
            if basis(before["quota_bytes"], before["used_bytes"]) != basis(before["quota_bytes"], client.used_bytes):
                return _no_write("approved_renewal_volume_changed_before_write")
        baseline = {"link": _fingerprint(client.subscription_id),
                    "connection": client.credential_revision,
                    "observed_used_bytes": client.used_bytes,
                    "inbounds": lookup.evidence.get("inbound_ids")}
        if baseline["link"] is None or baseline["connection"] is None or not baseline["inbounds"]:
            return _retryable("unrelated_client_fields_could_not_be_verified")
        with _atomic(conn):
            if (result := blocked()) is not None:
                return result
            record = json.loads(row["expected_effect_json"])
            record["baseline"] = baseline
            record["lifecycle"] = {"version": 1, "operation": op_id, "generation": generation,
                                   "request_sha256": _fingerprint(row["request_cipher"]), "stages": {}}
            conn.execute("UPDATE panel_operations SET expected_effect_json=? "
                         "WHERE operation_id=? AND generation=?",
                         (_canonical(record), op_id, generation))
        observe = _phase_recorder(conn, row, generation, request, baseline, clock)
        email = request["binding"]["email"]
        approved_before = {**before, "used_bytes": client.used_bytes,
                           "subscription_id": client.subscription_id,
                           "credential_revision": client.credential_revision}
        if row["kind"] == "vpn_addon":
            effect = await adapter.add_traffic_and_days(
                email, **request["addon"], expected_before=approved_before,
                # Add-on preserves usage: intended used is the observed
                # counter at dispatch, quota/expiry remain exact (SVC-53).
                expected_target={**request["target"],
                                 "used_bytes": client.used_bytes},
                before_write=before_write, observe=observe,
            )
        else:
            effect = await adapter.extend_client(
                email, {**request["target"], "usage_intent": request.get("usage_intent"),
                        "renewal_method": method}, op_id,
                expected_before=approved_before, before_write=before_write, observe=observe,
            )
        if node_application_unverified(effect.evidence):
            evidence = {"reason": "node_apply_unverified",
                        "node_apply_unverified": True,
                        "classification": "unknown"}
            nodes = sanitize_node_results(effect.evidence.get("node_results")
                                          or effect.evidence.get("nodeResults"))
            if nodes:
                evidence["node_results"] = nodes
                evidence["expected_nodes"] = [n["node_id"] for n in nodes]
            return MutationResult("unknown", evidence)
        if effect.state == "definite_failure" and effect.evidence.get("network_call_made") is False:
            if effect.evidence.get("reason") == "unsupported_panel_version":
                return _no_write("unsupported_panel_version")
            if effect.evidence.get("retryable") is True or \
                    effect.evidence.get("transient") is True:
                return _retryable("adapter_proved_no_renewal_write")
            return _no_write("adapter_proved_no_renewal_write")
        if effect.state == "success":
            readback = await adapter.get_client(request["binding"]["email"])
            if readback.state == "found":
                observe("worker_readback", client=readback.client, inbounds=readback.evidence.get("inbound_ids"))
                current = _load_operation(conn, op_id)
                verdict = _effect_verdict(readback.client, current, request, baseline,
                                          now=int(clock()), inbounds=readback.evidence.get("inbound_ids"))
                if verdict["matched"]:
                    return MutationResult(
                        "success",
                        {"enabled_after": readback.client.enabled,
                         "effect_notes": verdict["notes"],
                         "reset_zero_observed": effect.evidence.get("reset_zero_observed") is True},
                        {"effect_verified": True})
                return MutationResult("unknown", {
                    "reason": "paid_renewal_effect_unverified",
                    "classification": verdict["classification"]})
        return MutationResult("unknown", {"reason": "paid_renewal_effect_unverified"})

    return asyncio.run(run())


def _finish(conn, row, request, *, clock, recovered=None, purchase_client=None, owner=None):
    op_id, generation = row["operation_id"], row["generation"]
    purchase = row["kind"] == "vpn_buy"
    with _atomic(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
        if (current["generation"] != generation
                or current["request_cipher"] != row["request_cipher"]):
            return
        now = int(clock())
        if recovered is not None:
            if current["state"] != "needs_reconciliation":
                return
            evidence = {"outcome": "success", "reconciliation_state": "applied",
                        "expected_effect": {"client_created" if purchase else "effect_verified": True},
                        "enabled_after": recovered.enabled}
        else:
            if current["state"] != "dispatching" or current["lease_until"] is not None:
                return
            attempt = conn.execute(
                "SELECT outcome,evidence_json FROM operation_attempts WHERE operation_id=? "
                "AND attempt_no=? AND finished_at IS NOT NULL", (op_id, generation),
            ).fetchone()
            evidence = json.loads(attempt["evidence_json"]) if attempt else {}
            if (attempt is None or evidence.get("generation") != generation
                    or evidence.get("outcome") != attempt["outcome"]):
                mark_unknown(conn, operation_id=op_id, generation=generation,
                             evidence={"reason": "missing_bound_renewal_result"}, now=now)
                return
            if attempt["outcome"] == "definite_failure":
                finalize_failure(conn, operation_id=op_id, generation=generation,
                                 evidence=evidence, now=now)
                if purchase:
                    paid_purchase.retire_account(conn, row, now)
                _job_state(conn, row["order_id"], "complete", owner=owner)
                return
            if attempt["outcome"] != "success":
                return
        order = _approved_payment(conn, row, request)
        if purchase:
            client = recovered if recovered is not None else purchase_client
            if client is None or order is None or not paid_purchase.same_panel(conn, row, request):
                mark_unknown(conn, operation_id=op_id, generation=generation,
                             evidence={"reason": "purchase_effect_could_not_be_matched"}, now=now)
                return
            mapping = paid_purchase.success_mapping(conn, row, request, order, client)
            used = getattr(client, "used_bytes", None)
            if type(used) is int and used >= 0:
                evidence["initial_used_bytes"] = used
            finalize_success(conn, operation_id=op_id, generation=generation, evidence=evidence,
                             account_mapping=mapping, now=now)
            paid_purchase.assign_account(conn, row, order, request)
            conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))
            _job_state(conn, row["order_id"], "complete", owner=owner)
            return
        account = _account(conn, row["account_id"])
        if account is None or _binding(account) != request["binding"] or order is None:
            mark_unknown(conn, operation_id=op_id, generation=generation,
                         evidence={"reason": "renewal_local_binding_or_payment_changed"}, now=now)
            _job_state(conn, row["order_id"], "operator_review", owner=owner)
            return
        target = request["target"]
        mapping = {"total_gb": (target["quota_bytes"] or 0) / 1024**3,
                   "enable": evidence["enabled_after"]}
        mapping["expiry_time"] = (target["on_hold_expiry_ms"] if target["time_mode"] == "on_hold"
                                  else (target["expires_at"] or 0) * 1000)
        finalize_success(conn, operation_id=op_id, generation=generation, evidence=evidence,
                         account_mapping=mapping, now=now)
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))
        _job_state(conn, row["order_id"], "complete", owner=owner)


def _load_operation(conn, op_id):
    return conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()


def _probe_due(row, now):
    recovery = recovery_state(row["evidence_json"])
    if recovery.get("escalated_at") or recovery.get("dead_letter_at"):
        return False
    return int(recovery.get("next_probe_at") or (row["updated_at"] + 30)) <= now


def _schedule_job(conn, row, owner, now):
    """Park the job until the next probe/retry; escalated jobs dead-letter."""
    fresh = _load_operation(conn, row["operation_id"])
    recovery = recovery_state(fresh["evidence_json"]) if fresh else {}
    if recovery.get("escalated_at") or recovery.get("dead_letter_at"):
        _job_state(conn, row["order_id"], "operator_review", owner=owner)
    elif fresh is not None and fresh["state"] in ("prepared", "needs_reconciliation"):
        due = int(recovery.get("next_attempt_at")
                  or recovery.get("next_probe_at") or (now + 30))
        _job_state(conn, row["order_id"], "running", owner=owner, due_at=due)


def _handle_unsent(conn, row, *, clock, owner):
    """Requeue provably-unsent work with backoff/cap; operator cases escalate."""
    if recovery_state(row["evidence_json"]).get("operator_readback_only") is True:
        return False
    now, op_id, generation = int(clock()), row["operation_id"], row["generation"]
    verdict = attempt_classification(conn, op_id, generation)
    evidence = verdict.get("evidence") or {}
    if verdict["classification"] == "unsent_operator" or evidence.get("operator_required"):
        record_unknown_probe(conn, operation_id=op_id, generation=generation,
                             now=now, classification="unsent_operator",
                             reason=verdict.get("reason"),
                             policy=_escalating_policy())
        _schedule_job(conn, row, owner, now)
        return True
    if verdict["classification"] in ("unsent", "unsent_retryable"):
        result = requeue_unsent(conn, operation_id=op_id, generation=generation,
                                now=now, reason=verdict.get("reason") or "unsent")
        _schedule_job(conn, row, owner, now)
        return True
    return False


def _escalating_policy():
    policy = unknown_policy()
    return type(policy)(**{**policy.__dict__, "escalate_after_seconds": 0,
                           "max_probes": 1})


def _node_probe(conn, row, request, *, clock, owner):
    """Per-node authoritative probe for node-unverified UNKNOWN (SVC-12).

    Uses an adapter probe hook when the adapter worker provides one
    (``probe_node_application(email)`` -> node results); otherwise records
    bounded probes and escalates on SLA. A master-only read never resolves
    node application, and no mutation is resent.
    """
    now, op_id, generation = int(clock()), row["operation_id"], row["generation"]
    adapter = database._get_panel_adapter(row["panel_id"])
    probe = getattr(adapter, "probe_node_application", None)
    email = (request.get("binding") or {}).get("email") or \
        (request.get("spec") or {}).get("email")
    results = None
    if callable(probe) and email:
        try:
            raw = probe(email)
            if asyncio.iscoroutine(raw):
                raw = asyncio.run(raw)
            results = sanitize_node_results(
                raw.get("node_results") if isinstance(raw, dict) else raw)
        except Exception:
            results = None
    if results is None:
        record_unknown_probe(conn, operation_id=op_id, generation=generation,
                             now=now, classification="unknown",
                             reason="node_probe_unavailable")
        _schedule_job(conn, row, owner, now)
        return
    verdict = node_results_verdict(expected_nodes_from_row(row), results)
    if verdict["state"] == "applied":
        # Nodes applied; master effect still must match directionally.
        if row["kind"] == "vpn_buy":
            recovered = asyncio.run(paid_purchase.verify(conn, row, request))
            if recovered is not None:
                _finish(conn, row, request, clock=clock, recovered=recovered,
                        owner=owner)
                return
        else:
            lookup = asyncio.run(adapter.get_client(email))
            baseline = json.loads(row["expected_effect_json"]).get("baseline")
            if lookup.state == "found" and _effect_verdict(
                    lookup.client, row, request, baseline, now=now,
                    inbounds=lookup.evidence.get("inbound_ids"), node_confirmed=True)["matched"]:
                _finish(conn, row, request, clock=clock,
                        recovered=lookup.client, owner=owner)
                return
    record_unknown_probe(conn, operation_id=op_id, generation=generation,
                         now=now, classification=verdict["state"],
                         reason="node_results_" + verdict["state"],
                         node_results=results)
    _schedule_job(conn, row, owner, now)


def _reconcile(conn, row, request, *, clock, owner=None):
    now, op_id, generation = int(clock()), row["operation_id"], row["generation"]
    readback_only = recovery_state(row["evidence_json"]).get("operator_readback_only") is True
    if _handle_unsent(conn, row, clock=clock, owner=owner):
        return
    lifecycle = _lifecycle(row)
    if node_application_unverified(row["evidence_json"]) or (lifecycle and any(
            phase.get("node_pending") is True for phase in lifecycle["stages"].values())):
        _node_probe(conn, row, request, clock=clock, owner=owner)
        return
    if row["kind"] == "vpn_buy":
        if not readback_only and "expires_at" not in request.get("spec", {}):
            # Expiry anchor is persisted before any panel I/O; its absence
            # proves the create was never sent (SVC-13).
            record_unknown_probe(conn, operation_id=op_id, generation=generation,
                                 now=now, classification="not_applied_candidate",
                                 reason="purchase_anchor_absent")
            requeue_unsent(conn, operation_id=op_id, generation=generation,
                           now=now, reason="purchase_anchor_absent_unsent",
                           authoritative_proof="purchase_anchor_absent")
            _schedule_job(conn, row, owner, now)
            return
        diagnostics = {}
        recovered = asyncio.run(paid_purchase.verify(conn, row, request, diagnostics=diagnostics))
        if recovered is not None:
            _finish(conn, row, request, clock=clock, recovered=recovered,
                    owner=owner)
        else:
            record_unknown_probe(conn, operation_id=op_id, generation=generation,
                                 now=now, classification="unknown",
                                 reason="purchase_effect_unverified", diff=diagnostics)
            if diagnostics:
                from radar_incidents import record_purchase_readback

                try:
                    with _atomic(conn):
                        record_purchase_readback(conn, row, diagnostics, now)
                except (sqlite3.Error, ValueError) as exc:
                    logger.warning("Purchase Radar observation unavailable: %s", type(exc).__name__)
            _schedule_job(conn, row, owner, now)
        return
    baseline = json.loads(row["expected_effect_json"]).get("baseline")
    account = _account(conn, row["account_id"])
    if account is None or _binding(account) != request["binding"]:
        record_unknown_probe(conn, operation_id=op_id, generation=generation,
                             now=now, classification="conflict",
                             reason="account_binding_changed")
        _schedule_job(conn, row, owner, now)
        return
    adapter = database._get_panel_adapter(row["panel_id"])
    lookup = asyncio.run(adapter.get_client(request["binding"]["email"]))
    if lookup.state != "found":
        record_unknown_probe(conn, operation_id=op_id, generation=generation,
                             now=now, classification="unknown",
                             reason="panel_lookup_" + lookup.state)
        _schedule_job(conn, row, owner, now)
        return
    verdict = _effect_verdict(lookup.client, row, request, baseline, now=now,
                              inbounds=lookup.evidence.get("inbound_ids"))
    if verdict["matched"]:
        _finish(conn, row, request, clock=clock, recovered=lookup.client,
                owner=owner)
        return
    if verdict["classification"] == "not_applied":
        # Before-state read-backs do NOT exclude an outstanding delayed
        # write. Record the observation and stay UNKNOWN/escalated; never
        # redispatch, capture or refund without authoritative
        # nonapplication or idempotency proof.
        record_unknown_probe(
            conn, operation_id=op_id, generation=generation, now=now,
            classification="not_applied_candidate",
            reason="before_state_readback_delayed_write_possible",
            diff=verdict["diff"])
        _schedule_job(conn, row, owner, now)
        return
    record_unknown_probe(conn, operation_id=op_id, generation=generation,
                         now=now, classification=verdict["classification"],
                         reason="effect_" + verdict["classification"],
                         diff=verdict["diff"])
    _schedule_job(conn, row, owner, now)


def _process(conn, order_id, *, clock, ready):
    owner = _job_claim(conn, order_id, int(clock()))
    if owner is None:
        return
    try:
        op_id = _prepare(conn, order_id, clock=clock, owner=owner)
    except OperationBusy:
        return
    except (RenewalReview, RenewalCalculationError, OperationConflict, OperationUnauthorized, QuoteError) as exc:
        with _atomic(conn):
            cancelled = cancel_unstarted_wallet(conn, order_id, int(clock()))
            _job_state(conn, order_id, "complete" if cancelled else "operator_review",
                       owner=owner)
        logger.info("Paid renewal %s requires review: %s", order_id, type(exc).__name__)
        return
    if op_id is None:
        return
    row = _load_operation(conn, op_id)
    if row["state"] == "prepared":
        recovery = recovery_state(row["evidence_json"])
        if int(recovery.get("next_attempt_at") or 0) > int(clock()):
            _schedule_job(conn, row, owner, int(clock()))
            return
        claim = claim_prepared(conn, operation_id=op_id, lease_seconds=120, clock=clock)
        if claim is not None and claim["state"] == "claimed":
            dispatch_claimed(
                conn, claim=claim, clock=clock,
                heartbeat_factory=lambda: database.get_db(),
                dispatch=lambda payload: _mutate(conn, row, claim, payload, clock=clock, ready=ready),
            )
        row = _load_operation(conn, op_id)
    if row["state"] == "dispatching" and row["lease_until"] is not None:
        claim_prepared(conn, operation_id=op_id, clock=clock)
        row = _load_operation(conn, op_id)
        if row["state"] == "dispatching" and row["lease_until"] is not None:
            return
    if row["state"] not in {"dispatching", "needs_reconciliation"}:
        return
    try:
        request = json.loads(decrypt_secret(row["request_cipher"], _DOMAIN))["request"]
    except Exception:
        # Unreadable intent: provably unsent only if ticket never consumed;
        # either way it dead-letters to the operator, never loops (SVC-13).
        if not _handle_unsent(conn, row, clock=clock, owner=owner):
            record_unknown_probe(conn, operation_id=op_id,
                                 generation=row["generation"], now=int(clock()),
                                 classification="unsent_operator",
                                 reason="request_decryption_failed",
                                 policy=_escalating_policy())
            _schedule_job(conn, row, owner, int(clock()))
        return
    if row["state"] == "dispatching":
        client = None
        if row["kind"] == "vpn_buy":
            attempt = conn.execute(
                "SELECT outcome FROM operation_attempts WHERE operation_id=? AND attempt_no=? "
                "AND finished_at IS NOT NULL", (row["operation_id"], row["generation"]),
            ).fetchone()
            if attempt is not None and attempt["outcome"] == "success":
                client = asyncio.run(paid_purchase.verify(conn, row, request))
        _finish(conn, row, request, clock=clock, purchase_client=client, owner=owner)
    elif _handle_unsent(conn, row, clock=clock, owner=owner):
        return
    elif _probe_due(row, int(clock())):
        _reconcile(conn, row, request, clock=clock, owner=owner)
    else:
        _schedule_job(conn, row, owner, int(clock()))


def _ready():
    return database.v52_feature_available("corefinance") and database.v52_feature_available("multipanel")


def process_pending(*, limit=5, clock=time.time):
    """Fair dispatch/reconciliation queues (SVC-15).

    Poison reconciliation rows back off via next_probe_at and escalate to
    the operator queue; they can never occupy every slot. Dispatch and
    reconciliation candidates are fetched separately and interleaved.
    """
    limit = max(1, int(limit))
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_jobs'").fetchone() is None:
            return
        now = int(clock())
        from order_service import expire_unpaid_orders
        expire_unpaid_orders(conn, now=now)
        base = (
            "SELECT o.order_id FROM scheduled_jobs j JOIN payment_orders o "
            "ON o.order_id=substr(j.job_key,?) LEFT JOIN panel_operations p "
            "ON p.idempotency_key=(CASE o.purpose WHEN 'vpn_addon' THEN 'paid-addon:' "
            "WHEN 'vpn_buy' THEN 'paid-purchase:' "
            "ELSE 'paid-renewal:' END)||o.order_id "
            "WHERE j.kind='fulfill_order' AND j.job_key=?||o.order_id "
            "AND o.purpose IN ('vpn_renew','vpn_addon','vpn_buy') "
            "AND o.payment_rail IN ('card_to_card','wallet') "
            "AND j.state IN ('pending','running') AND j.due_at<=? ")
        deadline = (
            "OR (p.operation_id IS NULL AND o.purpose='vpn_buy' AND o.payment_rail='wallet' "
            "AND EXISTS (SELECT 1 FROM financial_holds h WHERE h.order_id=o.order_id "
            "AND h.state='active' AND h.expires_at<=?)) "
        ) if conn.execute("SELECT 1 FROM sqlite_master WHERE name='financial_holds'").fetchone() else ""
        deadline_args = (now,) if deadline else ()
        dispatch_rows = conn.execute(
            base + "AND ((? AND (p.operation_id IS NULL OR (p.state='prepared' "
            "AND COALESCE(json_extract(p.evidence_json,"
            "'$.unknown_recovery.next_attempt_at'),0)<=?))) "
            "OR (p.state='dispatching' AND (p.lease_until IS NULL OR p.lease_until<=?)) "
            + deadline + ") "
            "ORDER BY j.due_at,j.job_key LIMIT ?",
            (len(_KEY) + 1, _KEY, now, _ready(), now, now, *deadline_args, limit)).fetchall()
        recon_rows = conn.execute(
            base + "AND p.state='needs_reconciliation' "
            "AND json_extract(p.evidence_json,"
            "'$.unknown_recovery.escalated_at') IS NULL "
            "AND json_extract(p.evidence_json,"
            "'$.unknown_recovery.dead_letter_at') IS NULL "
            "AND COALESCE(json_extract(p.evidence_json,"
            "'$.unknown_recovery.next_probe_at'),p.updated_at+30)<=? "
            "ORDER BY COALESCE(json_extract(p.evidence_json,"
            "'$.unknown_recovery.next_probe_at'),p.updated_at),j.job_key LIMIT ?",
            (len(_KEY) + 1, _KEY, now, now, limit)).fetchall()
    # Interleave so neither queue starves; total work stays bounded by limit
    # when both are full, and a single queue may use the whole budget.
    ordered, seen = [], set()
    queues = [[r["order_id"] for r in dispatch_rows],
              [r["order_id"] for r in recon_rows]]
    while len(ordered) < limit and any(queues):
        for queue in queues:
            if queue and len(ordered) < limit:
                order_id = queue.pop(0)
                if order_id not in seen:
                    seen.add(order_id)
                    ordered.append(order_id)
    for order_id in ordered:
        try:
            with database.get_db() as conn:
                _process(conn, order_id, clock=clock, ready=_ready)
        except Exception as exc:
            logger.warning("Paid renewal %s remains pending: %s", order_id, type(exc).__name__)


def operator_requeue(conn, *, order_id, actor_id, reason, now):
    """Operator exit for a dead-lettered paid job; recorded, never automatic."""
    if not str(reason or "").strip() or not isinstance(actor_id, int) or actor_id <= 0:
        raise RenewalReview("operator requeue requires actor and reason")
    with _atomic(conn):
        changed = conn.execute(
            "UPDATE scheduled_jobs SET state='pending',due_at=?,lease_token=NULL,"
            "lease_until=NULL WHERE job_key=? AND kind='fulfill_order' "
            "AND state='operator_review'", (now, _KEY + order_id)).rowcount
        if changed != 1:
            raise RenewalReview("job is not in operator review")
        conn.execute(
            "UPDATE panel_operations SET evidence_json=json_set("
            "COALESCE(evidence_json,'{}'),"
            "'$.unknown_recovery.escalated_at',NULL,"
            "'$.unknown_recovery.dead_letter_at',NULL,"
            "'$.unknown_recovery.probes',0,"
            "'$.unknown_recovery.first_unknown_at',?,"
            "'$.unknown_recovery.next_probe_at',?,"
            "'$.unknown_recovery.next_attempt_at',?,"
            "'$.unknown_recovery.pre_dispatch_attempts',0,"
            "'$.unknown_recovery.operator_requeue_reason',?) "
            "WHERE order_id=? AND state IN ('prepared','needs_reconciliation')",
            (now, now, now, str(reason)[:500], order_id))
    return {"state": "pending", "order_id": order_id}
