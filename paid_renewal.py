"""Fulfil approved VPN orders through the durable panel ledger."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

from panel_effects import node_application_unverified
import database
import paid_purchase
from access_service import _actor, _authorize_row
from confirmation_service import create_confirmation
from crypto_store import decrypt_secret
from eligibility_service import can_renew_existing
from operation_service import (
    OperationBusy, OperationConflict, OperationUnauthorized, _atomic, _canonical,
    finalize_failure, finalize_success, prepare_operation,
)
from operation_worker import claim_prepared, dispatch_claimed
from order_payment import RAILS, cancel_unstarted_wallet, valid_payment
from quote_service import QuoteError, load_quote_for_actor
from reconciliation_service import mark_unknown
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


def _may_send(conn, operation, request):
    order = _approved_payment(conn, operation, request, fundable=True)
    if order is None:
        return False
    account = _account(conn, operation["account_id"])
    if account is None or _binding(account) != request["binding"]:
        return False
    bot = conn.execute("SELECT is_primary,rep_id,status FROM bot_registry WHERE bot_id=?",
                       (order["bot_id"],)).fetchone()
    user = conn.execute("SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?",
                        (order["actor_tg_id"],)).fetchone()
    if bot is None or bot["status"] != "active" or user is None or user["is_blocked"]:
        return False
    merchant = "root" if bot["is_primary"] and bot["rep_id"] is None else f"rep:{bot['rep_id']}"
    actor = _actor({"actor_tg_id": order["actor_tg_id"], "rep_id": user["rep_id"]})
    actor_type = "rep" if user["role"] in {"rep", "representative", "reseller"} else "end_user"
    return (merchant == account["seller_key"] == order["merchant_key"]
            and _authorize_row(conn, actor, account, "renew")
            and (operation["kind"] != "vpn_addon" or bool(account["allow_addons"]))
            and can_renew_existing(conn, panel_id=operation["panel_id"], actor_type=actor_type,
                                   rep_id=user["rep_id"], actor_tier=user["tier"], is_root=actor["root"]))


def _job_state(conn, order_id, state):
    conn.execute(
        "UPDATE scheduled_jobs SET state=?,lease_token=NULL,lease_until=NULL "
        "WHERE job_key=? AND kind='fulfill_order' AND state IN ('pending','running')",
        (state, _KEY + order_id),
    )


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
    target = {key: spec["after"].get(key) for key in fields}
    if type(before["enabled"]) is not bool or target != {key: calculated[key] for key in fields} or before == target:
        raise RenewalReview("the approved target is inconsistent")
    return before, target, addon


def _target_still_current(target, addon, now):
    if addon is not None:
        return not addon["add_days"] or target["expires_at"] - addon["add_days"] * 86400 > now
    return target["time_mode"] != "dated" or target["expires_at"] > now


def _prepare(conn, order_id, *, clock):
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
            _job_state(conn, order_id, "running")
            return op_id
        spec = quote["spec"]
        before, target, addon = _terms(spec, kind, quote["created_at"])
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
        request = {"source": source, "receipt_id": receipt_id, "binding": binding, "before": before, "target": target}
        if addon is not None:
            request["addon"] = addon
        operation = prepare_operation(
            conn, confirmation_nonce=confirmation["nonce"], actor_tg_id=order["actor_tg_id"],
            bot_id=order["bot_id"], order_id=order_id, account_id=account["id"], kind=kind,
            request=request, expected_effect={"snapshot": before, "target": {"effect_verified": True}},
            idempotency_key=operation_key, now=now,
        )
        _job_state(conn, order_id, "running")
        return operation["operation_id"]


def _fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) and value else None


def _identity(client, row, request):
    return (client.ref[:2] == (row["account_id"], row["panel_id"])
            and client.ref[2].casefold() == request["binding"]["email"].casefold())


def _matches_effect(client, row, request, baseline, *, dispatched):
    target = request["target"]
    enabled_matches = client.enabled == target["enabled"]
    if dispatched and row["kind"] == "vpn_renew" and target["used_bytes"] == 0 and type(client.enabled) is bool:
        # The XUI adapter verifies the enable state after a reset, which may
        # legitimately re-enable a depleted client.
        enabled_matches = True
    return (_identity(client, row, request) and enabled_matches
            and all(getattr(client, key) == value for key, value in target.items() if key != "enabled")
            and _fingerprint(client.subscription_id) == baseline["link"]
            and client.credential_revision == baseline["connection"])


def _no_write(reason):
    return MutationResult("definite_failure", {"not_applied_proven": True, "proof": reason})


def _mutate(conn, row, claim, envelope, *, clock, ready):
    request = envelope["request"]
    if row["kind"] == "vpn_buy":
        return asyncio.run(paid_purchase.dispatch(
            conn, row, claim, request, clock=clock, ready=ready, approved_payment=_approved_payment,
        ))
    op_id, generation = row["operation_id"], claim["generation"]

    def before_write():
        if not ready() or not _may_send(conn, row, request):
            return False
        state = conn.execute(
            "SELECT 1 FROM panel_operations WHERE operation_id=? AND state='dispatching' "
            "AND generation=? AND lease_until>?", (op_id, generation, int(clock())),
        ).fetchone()
        return state is not None and _target_still_current(request["target"], request.get("addon"), int(clock()))

    async def run():
        if not before_write():
            return _no_write("renewal_scope_changed_before_write")
        adapter = database._get_panel_adapter(row["panel_id"])
        capability = "add_traffic_and_days" if row["kind"] == "vpn_addon" else "extend_client"
        if not adapter.capabilities.supports(capability):
            return _no_write("renewal_capability_unavailable")
        lookup = await adapter.get_client(request["binding"]["email"])
        client = lookup.client
        if lookup.state != "found" or not _identity(client, row, request):
            return _no_write("approved_client_could_not_be_verified")
        before = request["before"]
        if any(getattr(client, key) != value for key, value in before.items()):
            return _no_write("approved_snapshot_changed_before_write")
        baseline = {"link": _fingerprint(client.subscription_id), "connection": client.credential_revision}
        if baseline["link"] is None or baseline["connection"] is None:
            return _no_write("unrelated_client_fields_could_not_be_verified")
        with _atomic(conn):
            if not before_write():
                return _no_write("renewal_lease_changed_before_write")
            record = json.loads(row["expected_effect_json"])
            record["baseline"] = baseline
            conn.execute("UPDATE panel_operations SET expected_effect_json=? WHERE operation_id=?",
                         (_canonical(record), op_id))
        email = request["binding"]["email"]
        approved_before = {**before, "subscription_id": client.subscription_id,
                           "credential_revision": client.credential_revision}
        if row["kind"] == "vpn_addon":
            effect = await adapter.add_traffic_and_days(
                email, **request["addon"], expected_before=approved_before,
                expected_target=request["target"], before_write=before_write,
            )
        else:
            effect = await adapter.extend_client(
                email, request["target"], op_id,
                expected_before=approved_before, before_write=before_write,
            )
        if node_application_unverified(effect.evidence):
            return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
        if effect.state == "definite_failure" and effect.evidence.get("network_call_made") is False:
            return _no_write("adapter_proved_no_renewal_write")
        if effect.state == "success":
            readback = await adapter.get_client(request["binding"]["email"])
            if readback.state == "found" and _matches_effect(
                readback.client, row, request, baseline, dispatched=True,
            ):
                return MutationResult("success", {"enabled_after": readback.client.enabled},
                                      {"effect_verified": True})
        return MutationResult("unknown", {"reason": "paid_renewal_effect_unverified"})

    return asyncio.run(run())


def _finish(conn, row, request, *, clock, recovered=None, purchase_client=None):
    op_id, generation = row["operation_id"], row["generation"]
    purchase = row["kind"] == "vpn_buy"
    with _atomic(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
        if current["generation"] != generation:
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
                _job_state(conn, row["order_id"], "complete")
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
            finalize_success(conn, operation_id=op_id, generation=generation, evidence=evidence,
                             account_mapping=mapping, now=now)
            paid_purchase.assign_account(conn, row, order)
            conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))
            _job_state(conn, row["order_id"], "complete")
            return
        account = _account(conn, row["account_id"])
        if account is None or _binding(account) != request["binding"] or order is None:
            mark_unknown(conn, operation_id=op_id, generation=generation,
                         evidence={"reason": "renewal_local_binding_or_payment_changed"}, now=now)
            _job_state(conn, row["order_id"], "operator_review")
            return
        target = request["target"]
        mapping = {"total_gb": (target["quota_bytes"] or 0) / 1024**3,
                   "enable": evidence["enabled_after"]}
        mapping["expiry_time"] = (target["on_hold_expiry_ms"] if target["time_mode"] == "on_hold"
                                  else (target["expires_at"] or 0) * 1000)
        finalize_success(conn, operation_id=op_id, generation=generation, evidence=evidence,
                         account_mapping=mapping, now=now)
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))
        _job_state(conn, row["order_id"], "complete")


def _load_operation(conn, op_id):
    return conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()


def _reconcile(conn, row, request, *, clock):
    if node_application_unverified(row["evidence_json"]):
        return  # A master-only GET cannot prove the unresolved node effect.
    if row["kind"] == "vpn_buy":
        recovered = asyncio.run(paid_purchase.verify(conn, row, request))
        if recovered is not None:
            _finish(conn, row, request, clock=clock, recovered=recovered)
        return
    baseline = json.loads(row["expected_effect_json"]).get("baseline")
    if baseline is None:
        return
    account = _account(conn, row["account_id"])
    if account is None or _binding(account) != request["binding"]:
        return
    adapter = database._get_panel_adapter(row["panel_id"])
    lookup = asyncio.run(adapter.get_client(request["binding"]["email"]))
    if lookup.state == "found" and _matches_effect(
        lookup.client, row, request, baseline, dispatched=False,
    ):
        _finish(conn, row, request, clock=clock, recovered=lookup.client)


def _process(conn, order_id, *, clock, ready):
    try:
        op_id = _prepare(conn, order_id, clock=clock)
    except OperationBusy:
        return
    except (RenewalReview, RenewalCalculationError, OperationConflict, OperationUnauthorized, QuoteError) as exc:
        with _atomic(conn):
            cancelled = cancel_unstarted_wallet(conn, order_id, int(clock()))
            _job_state(conn, order_id, "complete" if cancelled else "operator_review")
        logger.info("Paid renewal %s requires review: %s", order_id, type(exc).__name__)
        return
    if op_id is None:
        return
    row = _load_operation(conn, op_id)
    if row["state"] == "prepared":
        claim = claim_prepared(conn, operation_id=op_id, lease_seconds=120, clock=clock)
        if claim is not None and claim["state"] == "claimed":
            dispatch_claimed(
                conn, claim=claim, clock=clock,
                dispatch=lambda payload: _mutate(conn, row, claim, payload, clock=clock, ready=ready),
            )
        row = _load_operation(conn, op_id)
    if row["state"] == "dispatching" and row["lease_until"] is not None:
        claim_prepared(conn, operation_id=op_id, clock=clock)
        row = _load_operation(conn, op_id)
        # An observer's leased snapshot is not a finalization snapshot. The
        # dispatch owner can finish before _finish acquires its write lock;
        # using this stale request would then turn a proven success UNKNOWN.
        if row["state"] == "dispatching" and row["lease_until"] is not None:
            return
    if row["state"] not in {"dispatching", "needs_reconciliation"}:
        return
    request = json.loads(decrypt_secret(row["request_cipher"], _DOMAIN))["request"]
    if row["state"] == "dispatching":
        client = None
        if row["kind"] == "vpn_buy":
            attempt = conn.execute(
                "SELECT outcome FROM operation_attempts WHERE operation_id=? AND attempt_no=? "
                "AND finished_at IS NOT NULL", (row["operation_id"], row["generation"]),
            ).fetchone()
            if attempt is not None and attempt["outcome"] == "success":
                client = asyncio.run(paid_purchase.verify(conn, row, request))
        _finish(conn, row, request, clock=clock, purchase_client=client)
    elif row["updated_at"] <= int(clock()) - 30:
        with _atomic(conn):
            touched = conn.execute(
                "UPDATE panel_operations SET updated_at=? WHERE operation_id=? AND state='needs_reconciliation' "
                "AND generation=? AND updated_at=?",
                (int(clock()), op_id, row["generation"], row["updated_at"]),
            ).rowcount
        if touched:
            _reconcile(conn, row, request, clock=clock)


def _ready():
    return database.v52_feature_available("corefinance") and database.v52_feature_available("multipanel")


def process_pending(*, limit=5, clock=time.time):
    with database.get_db() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_jobs'").fetchone() is None:
            return
        now = int(clock())
        from order_service import expire_unpaid_orders
        expire_unpaid_orders(conn, now=now)
        rows = conn.execute(
            "SELECT o.order_id FROM scheduled_jobs j JOIN payment_orders o "
            "ON o.order_id=substr(j.job_key,?) LEFT JOIN panel_operations p "
            "ON p.idempotency_key=(CASE o.purpose WHEN 'vpn_addon' THEN 'paid-addon:' "
            "WHEN 'vpn_buy' THEN 'paid-purchase:' "
            "ELSE 'paid-renewal:' END)||o.order_id "
            "WHERE j.kind='fulfill_order' AND j.job_key=?||o.order_id "
            "AND o.purpose IN ('vpn_renew','vpn_addon','vpn_buy') AND o.payment_rail IN ('card_to_card','wallet') "
            "AND j.state IN ('pending','running') AND j.due_at<=? "
            "AND ((? AND (p.operation_id IS NULL OR p.state='prepared')) "
            "OR (p.state='dispatching' AND (p.lease_until IS NULL OR p.lease_until<=?)) "
            "OR (p.state='needs_reconciliation' AND p.updated_at<=?)) "
            "ORDER BY j.due_at,j.job_key LIMIT ?", (len(_KEY) + 1, _KEY, now, _ready(), now, now - 30, limit),
        ).fetchall()
    for row in rows:
        try:
            with database.get_db() as conn:
                _process(conn, row["order_id"], clock=clock, ready=_ready)
        except Exception as exc:
            logger.warning("Paid renewal %s remains pending: %s", row["order_id"], type(exc).__name__)
