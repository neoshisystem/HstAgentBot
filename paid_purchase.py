"""Prepare and finish a paid VPN purchase without repeating a panel create."""
from __future__ import annotations

import uuid

from panel_effects import node_application_unverified
from checkout_identity import accepted_purchase_identity, purchase_dispatch_authorized, purchase_identity
import database
from crypto_store import encrypt_secret
from operation_service import (
    OperationConflict, _atomic, _canonical, sanitize_node_results,
)
from panel_provisioning_service import GIB, build_candidate_credentials, build_client_email
from purchase_checkout import XUI_TYPES, eligible_inbounds
from quote_service import QuoteError, _bot_context
from v52_models import MutationResult


DOMAIN = "hstagent/columns/v1"


def _reservation(conn, order_id, panel_id):
    return conn.execute(
        "SELECT reservation_id FROM capacity_reservations WHERE order_id=? AND panel_id=? "
        "AND state='active' AND account_id IS NULL", (order_id, panel_id),
    ).fetchone()


def _panel(conn, panel_id):
    return conn.execute("SELECT * FROM panels WHERE id=?", (panel_id,)).fetchone()


def prepare(conn, order, quote, source, receipt_id, now):
    panel_id, order_id = quote["panel_id"], order["order_id"]
    panel, terms = _panel(conn, panel_id), quote["spec"]
    quota, duration, inbounds = (
        terms.get("quota_bytes"), terms.get("duration_seconds"), terms.get("inbound_ids"),
    )
    if (panel is None or panel_id != terms.get("panel_id") or quote["account_id"] is not None
            or order["merchant_key"] != quote["merchant_key"]
            or panel["panel_type"].lower().replace("_", "-") not in XUI_TYPES
            or _reservation(conn, order_id, panel_id) is None
            or type(quota) is not int or not 0 <= quota <= 2**63 - 1
            or type(duration) is not int or not 0 < duration <= 253402300799 - now
            or type(terms.get("panel_revision")) is not int
            or not isinstance(inbounds, list) or not inbounds
            or any(type(item) is not int or item <= 0 for item in inbounds)
            or len(set(inbounds)) != len(inbounds)):
        raise OperationConflict("purchase has no valid bound panel, terms or capacity reservation")
    op_id = str(uuid.uuid4())
    identity = purchase_identity(order, terms)
    seller_key = identity["seller"]
    email = build_client_email(dict(panel), conn=conn, rep_id=terms.get("buyer_rep_id"))
    account_id = conn.execute(
        "INSERT INTO accounts(account_code,email,enable,panel_id,seller_key) VALUES(?,?,0,?,?)",
        (email, email, panel_id, seller_key),
    ).lastrowid
    request = {
        "source": source, "receipt_id": receipt_id, "panel_revision": terms["panel_revision"],
        "checkout_identity": identity,
        "spec": {"operation_id": op_id, "email": email, "quota_mode": "finite" if quota else "unlimited",
                 "quota_bytes": quota or None, "duration_seconds": duration,
                 "on_first_connect": terms.get("start_policy") == "first_usage", "inbound_ids": inbounds, "comment": "",
                 "candidate_credentials": build_candidate_credentials(), "enable": True},
    }
    expected = {"snapshot": {"account_id": account_id, "panel_id": panel_id},
                "target": {"client_created": True}}
    conn.execute(
        "INSERT INTO panel_operations(operation_id,order_id,actor_tg_id,bot_id,account_id,panel_id,"
        "kind,request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,'vpn_buy',?,?,'prepared',?,?,?,?,?)",
        (op_id, order_id, order["actor_tg_id"], order["bot_id"], account_id, panel_id,
         encrypt_secret(_canonical({"request": request}), DOMAIN), _canonical(expected),
         f"account:{account_id}", uuid.uuid4().hex, f"paid-purchase:{order_id}", now, now),
    )
    return op_id


def _provisional(conn, row, request, merchant):
    return conn.execute(
        "SELECT 1 FROM accounts WHERE id=? AND panel_id=? AND email=? AND seller_key=? "
        "AND deleted_at IS NULL AND owner_tg_id IS NULL AND rep_id IS NULL AND enable=0",
        (row["account_id"], row["panel_id"], request["spec"]["email"], merchant),
    ).fetchone() is not None


def same_panel(conn, row, request):
    panel = _panel(conn, row["panel_id"])
    return (panel is not None and panel["revision"] == request["panel_revision"]
            and panel["panel_type"].lower().replace("_", "-") in XUI_TYPES)


_CREATE_STAGES = {"collision_pre_read", "create_write", "create_readback"}
_CREATE_REASONS = {
    "create_collision_lookup_unavailable", "create_transport_unknown", "create_record_absent",
    "create_lookup_unavailable", "create_record_malformed", "create_record_mismatch",
    "create_inbound_proof_unavailable", "create_scope_changed",
}
_CREATE_FLAGS = (
    "identity_mismatch", "enable_mismatch", "volume_mismatch", "expiry_mismatch",
    "comment_mismatch", "inbounds_mismatch", "connection_mismatch", "subscription_invalid",
)


def _safe_create_evidence(evidence):
    safe = {key: evidence[key] for key in _CREATE_FLAGS if type(evidence.get(key)) is bool}
    stage, reason, status = (evidence.get(key) for key in ("stage", "reason", "http_status"))
    if isinstance(stage, str) and stage in _CREATE_STAGES:
        safe["stage"] = stage
    if isinstance(reason, str) and reason in _CREATE_REASONS:
        safe["reason"] = reason
    if type(status) is int and 100 <= status <= 599:
        safe["http_status"] = status
    return safe


async def dispatch(conn, row, claim, request, *, clock, ready, approved_payment):
    from order_payment import wallet_purchase_deadline_passed

    spec = request["spec"]

    def may_write():
        if not ready() or wallet_purchase_deadline_passed(conn, row["order_id"], int(clock())):
            return False
        order = approved_payment(conn, row, request, fundable=True)
        try:
            bot = _bot_context(conn, row["bot_id"])
            identity = _bound_identity(conn, order, request) if order is not None else None
        except QuoteError:
            return False
        panel = _panel(conn, row["panel_id"])
        return (identity is not None and order["merchant_key"] == bot["merchant_key"]
                and purchase_dispatch_authorized(conn, order, identity)
                and panel is not None and panel["lifecycle"] == "active"
                and panel["revision"] == request["panel_revision"]
                and panel["panel_type"].lower().replace("_", "-") in XUI_TYPES
                and _reservation(conn, row["order_id"], row["panel_id"]) is not None
                and _provisional(conn, row, request, identity["seller"])
                and conn.execute(
                    "SELECT 1 FROM panel_operations WHERE operation_id=? AND state='dispatching' "
                    "AND generation=? AND lease_until>?", (row["operation_id"], claim["generation"], int(clock())),
                ).fetchone() is not None)

    def preflight(operation_id, candidate, kind):
        expected = {key: spec[key] for key in ("email", "inbound_ids", "quota_mode", "duration_seconds",
                                               "expires_at", "comment")}
        expected.update(quota_bytes=spec["quota_bytes"] or 0, credentials=spec["candidate_credentials"])
        return kind == "client_create" and operation_id == row["operation_id"] and candidate == expected and may_write()

    def definite(reason):
        # Proven not applied and permanent for the bound terms (inbound set
        # / capability / adapter definite failure): finalize + refund +
        # capacity release instead of blindly retrying a paid purchase.
        return MutationResult("definite_failure", {
            "not_applied_proven": True, "proof": reason,
            "classification": "failed_not_applied", "wire_write_started": False})

    def not_written(reason):
        # Provably unsent but transient/operator-bound (SVC-14): requeue
        # with backoff and cap instead of auto-refunding a paid purchase.
        return MutationResult("unknown", {
            "reason": reason, "classification": "unsent_retryable",
            "not_applied_proven": True, "wire_write_started": False})

    # Anchor the purchased duration to the first dispatch, even if a prepared
    # operation spent time offline. Persist the exact expiry before panel I/O.
    with _atomic(conn):
        if not may_write():
            return not_written("purchase_scope_changed_before_write")
        spec["expires_at"] = (-spec["duration_seconds"] if spec.get("on_first_connect")
                              else int(clock()) + spec["duration_seconds"])
        changed = conn.execute(
            "UPDATE panel_operations SET request_cipher=? WHERE operation_id=? "
            "AND state='dispatching' AND generation=?",
            (encrypt_secret(_canonical({"request": request}), DOMAIN),
             row["operation_id"], claim["generation"])).rowcount
        if changed != 1:
            return not_written("purchase_generation_changed_before_write")
    adapter = database._get_panel_adapter(row["panel_id"], operation_preflight=preflight)
    if not adapter.capabilities.supports("create_client"):
        return definite("purchase_capability_unavailable")
    if not set(spec["inbound_ids"]) <= eligible_inbounds(await adapter.list_inbounds()):
        return definite("purchase_inbound_changed_before_write")
    effect = await adapter.create_client(spec)
    if node_application_unverified(effect.evidence):
        evidence = {"reason": "node_apply_unverified",
                    "node_apply_unverified": True, "classification": "unknown"}
        nodes = sanitize_node_results(effect.evidence.get("node_results")
                                      or effect.evidence.get("nodeResults"))
        if nodes:
            evidence["node_results"] = nodes
            evidence["expected_nodes"] = [n["node_id"] for n in nodes]
        return MutationResult("unknown", evidence)
    diagnostic = _safe_create_evidence(effect.evidence)
    if (effect.state == "unknown" and diagnostic.get("stage") == "collision_pre_read"
            and effect.evidence.get("network_call_made") is False):
        result = not_written("purchase_collision_lookup_unavailable")
        return MutationResult("unknown", {**result.evidence, **diagnostic})
    if effect.state == "definite_failure" and \
            effect.evidence.get("network_call_made") is False:
        if effect.evidence.get("retryable") is True or \
                effect.evidence.get("transient") is True:
            return not_written("adapter_proved_no_purchase_write")
        return definite("adapter_proved_no_purchase_write")
    if effect.state == "success" and effect.expected_effect.get("client_created") is True:
        return MutationResult("success", diagnostic, {"client_created": True})
    return MutationResult("unknown", {"reason": "purchase_effect_unverified", **diagnostic})


async def verify(conn, row, request, *, diagnostics=None):
    if "expires_at" not in request["spec"] or not same_panel(conn, row, request):
        if diagnostics is not None:
            diagnostics["reason"] = "create_scope_changed"
        return None
    panel_id = row["panel_id"]
    adapter = database._get_panel_adapter(panel_id)
    read_with_evidence = getattr(adapter, "read_created_client_with_evidence", None)
    if read_with_evidence is None:
        client = await adapter.read_created_client(request["spec"])
    else:
        client, evidence = await read_with_evidence(request["spec"])
        if diagnostics is not None:
            diagnostics.update(_safe_create_evidence(evidence))
    if not client or client.ref != (row["account_id"], panel_id,
                                    request["spec"]["email"]) \
            or not client.subscription_id:
        return None
    spec = request["spec"]
    # Exact intended quota/expiry/enablement; used_bytes may already have
    # legitimate traffic on a freshly created client (SVC-53).
    if client.quota_mode != spec["quota_mode"] \
            or (spec["quota_bytes"] is not None
                and client.quota_bytes != spec["quota_bytes"]) \
            or (not (client.time_mode == "on_hold" and client.on_hold_expiry_ms == spec["expires_at"] * 1000)
                if spec.get("on_first_connect") else client.expires_at != spec["expires_at"]) \
            or client.enabled is not True:
        return None
    return client


def _bound_identity(conn, order, request):
    identity = accepted_purchase_identity(conn, order)
    if "checkout_identity" in request and request["checkout_identity"] != identity:
        raise QuoteError("sealed operation identity does not match the frozen purchase")
    return identity


def success_mapping(conn, row, request, order, client):
    identity = _bound_identity(conn, order, request)
    if not _provisional(conn, row, request, identity["seller"]):
        raise OperationConflict("provisional purchase account is no longer available")
    return {"enable": True, "total_gb": (client.quota_bytes or 0) / GIB,
            "expiry_time": client.on_hold_expiry_ms if client.time_mode == "on_hold" else client.expires_at * 1000, "sub_id": client.subscription_id}


def assign_account(conn, row, order, request):
    from operation_service import _insert_operation_notice

    identity = _bound_identity(conn, order, request)
    updated = conn.execute(
        "UPDATE accounts SET owner_tg_id=?,rep_id=? WHERE id=? AND panel_id=? "
        "AND seller_key=? AND owner_tg_id IS NULL AND rep_id IS NULL AND deleted_at IS NULL",
        (identity["owner"], identity["rep"], row["account_id"], row["panel_id"], identity["seller"]),
    ).rowcount
    if updated != 1:
        raise OperationConflict("purchase account binding changed before ownership was recorded")
    if identity["owner"] != identity["payer"]:
        _insert_operation_notice(conn, operation_id=row["operation_id"], bot_id=row["bot_id"],
                                 recipient_tg_id=identity["owner"], outcome="beneficiary")


def retire_account(conn, row, now):
    reservation = conn.execute("SELECT state FROM capacity_reservations WHERE order_id=?",
                               (row["order_id"],)).fetchone()
    if reservation is None or reservation[0] != "released":
        raise OperationConflict("failed purchase capacity could not be released")
    changed = conn.execute(
        "UPDATE accounts SET deleted_at=?,enable=0,revision=revision+1 WHERE id=? AND panel_id=? "
        "AND owner_tg_id IS NULL AND rep_id IS NULL AND deleted_at IS NULL",
        (now, row["account_id"], row["panel_id"]),
    )
    if changed.rowcount != 1:
        raise OperationConflict("provisional purchase account changed before retirement")
