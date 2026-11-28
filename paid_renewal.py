"""Fulfil one approved 3X-UI card renewal through the durable panel ledger."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

import database
from access_service import _actor, _authorize_row
from confirmation_service import create_confirmation
from crypto_store import decrypt_secret
from eligibility_service import can_renew_existing
from operation_service import (
    OperationBusy, OperationConflict, OperationUnauthorized, _atomic, _canonical,
    finalize_success, prepare_operation,
)
from operation_worker import claim_prepared, dispatch_claimed
from quote_service import QuoteError, load_quote_for_actor
from reconciliation_service import mark_unknown
from renewal_calculator import RenewalCalculationError, calculate_renewal
from v52_models import MutationResult


logger = logging.getLogger(__name__)
_KEY = "fulfill:order:"
_KIND = "vpn_renew"
_DOMAIN = "hstagent/columns/v1"
_FIELDS = ("quota_mode", "quota_bytes", "used_bytes", "time_mode", "expires_at", "enabled")
_PANEL_TYPES = {"3x-ui", "3xui", "xui"}


class RenewalReview(ValueError):
    """An approved renewal requires operator review before a panel write."""


def _receipt_matches(conn, order, receipt_id):
    return conn.execute(
        "SELECT 1 FROM payment_receipts r JOIN payment_attempts a ON a.attempt_id=r.payment_attempt_id "
        "WHERE r.id=? AND r.order_id=? AND a.order_id=r.order_id "
        "AND r.user_id=? AND r.bot_id=? AND r.merchant_key=? AND a.merchant_key=r.merchant_key "
        "AND r.status='approved' AND a.state='succeeded' AND a.rail='card_to_card' "
        "AND r.amount_toman=? AND a.amount_toman=r.amount_toman "
        "AND a.verified_at>=? AND a.verified_at<?",
        (receipt_id, order["order_id"], order["actor_tg_id"], order["bot_id"], order["merchant_key"],
         order["amount_toman"], order["created_at"], order["expires_at"]),
    ).fetchone() is not None


def _has_wallet_holds(conn, order_id):
    return conn.execute(
        "SELECT 1 FROM financial_holds WHERE order_id=? AND state IN ('active','captured') LIMIT 1",
        (order_id,),
    ).fetchone() is not None


def _account(conn, account_id):
    return conn.execute(
        "SELECT a.*,p.revision AS panel_revision,p.panel_type FROM accounts a "
        "JOIN panels p ON p.id=a.panel_id WHERE a.id=? AND a.deleted_at IS NULL", (account_id,),
    ).fetchone()


def _binding(account):
    if account is None:
        raise RenewalReview("renewal account has no active panel binding")
    return {name: account[name] for name in (
        "panel_id", "panel_revision", "revision", "acl_revision", "seller_key", "email",
    )}


def _approved_card(conn, operation, receipt_id):
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?",
                         (operation["order_id"],)).fetchone()
    if (order is None or order["status"] != "accepted" or order["purpose"] != _KIND
            or order["payment_rail"] != "card_to_card"
            or order["received_toman"] != order["amount_toman"] or order["amount_toman"] <= 0
            or (order["actor_tg_id"], order["bot_id"]) != (operation["actor_tg_id"], operation["bot_id"])
            or _has_wallet_holds(conn, order["order_id"])
            or not _receipt_matches(conn, order, receipt_id)):
        return None
    return order


def _may_send(conn, operation, request):
    order = _approved_card(conn, operation, request["receipt_id"])
    if order is None:
        return False
    account = _account(conn, operation["account_id"])
    if account is None or _binding(account) != request["binding"]:
        return False
    bot = conn.execute("SELECT is_primary,rep_id,status FROM bot_registry WHERE bot_id=?",
                       (order["bot_id"],)).fetchone()
    user = conn.execute("SELECT role,rep_id,is_blocked FROM bot_users WHERE telegram_id=?",
                        (order["actor_tg_id"],)).fetchone()
    if bot is None or bot["status"] != "active" or user is None or user["is_blocked"]:
        return False
    merchant = "root" if bot["is_primary"] and bot["rep_id"] is None else f"rep:{bot['rep_id']}"
    actor = _actor({"actor_tg_id": order["actor_tg_id"], "rep_id": user["rep_id"]})
    actor_type = "rep" if user["role"] in {"rep", "representative", "reseller"} else "end_user"
    return (merchant == account["seller_key"] == order["merchant_key"]
            and _authorize_row(conn, actor, account, "renew")
            and can_renew_existing(conn, panel_id=operation["panel_id"], actor_type=actor_type,
                                   rep_id=user["rep_id"], is_root=actor["root"]))


def _job_state(conn, order_id, state):
    conn.execute(
        "UPDATE scheduled_jobs SET state=?,lease_token=NULL,lease_until=NULL "
        "WHERE job_key=? AND kind='fulfill_order' AND state IN ('pending','running')",
        (state, _KEY + order_id),
    )


def _prepare(conn, order_id, *, clock):
    with _atomic(conn):
        job = conn.execute("SELECT * FROM scheduled_jobs WHERE job_key=? AND kind='fulfill_order'",
                           (_KEY + order_id,)).fetchone()
        if not job or job["state"] not in {"pending", "running"}:
            return None
        op = conn.execute(
            "SELECT operation_id FROM panel_operations WHERE idempotency_key=? AND "
            "kind=? AND order_id=?", ("paid-renewal:" + order_id, _KIND, order_id),
        ).fetchone()
        if op:
            return op["operation_id"]
        if conn.execute("SELECT 1 FROM panel_operations WHERE order_id=?", (order_id,)).fetchone():
            raise RenewalReview("this order already has a different panel operation")
        order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None or order["status"] != "accepted" or order["payment_rail"] != "card_to_card":
            raise RenewalReview("a paid renewal order is required")
        if _has_wallet_holds(conn, order_id):
            raise RenewalReview("card renewal has conflicting wallet holds")
        payload = json.loads(job["result_json"])
        receipt_id = payload.get("receipt_id")
        if (payload.get("order_id") != order_id or payload.get("source") != "card_to_card"
                or type(receipt_id) is not int or not _receipt_matches(conn, order, receipt_id)
                or order["received_toman"] != order["amount_toman"]):
            raise RenewalReview("the approved receipt does not match the order")
        # The immutable quote was accepted before expiry. A delayed worker may
        # verify and use the paid snapshot after expiry without repricing it.
        quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"], order["bot_id"],
                                     now=order["created_at"])
        if quote["purpose"] != _KIND or quote["amount_toman"] != order["amount_toman"]:
            raise RenewalReview("the paid quote does not match the order")
        spec = quote["spec"]
        if not all(isinstance(spec.get(key), dict) for key in ("before", "after")):
            raise RenewalReview("the paid quote contains no approved renewal target")
        before = {key: spec["before"].get(key) for key in _FIELDS}
        calculated = calculate_renewal(
            before, {"quota_bytes": spec.get("plan_quota_bytes"), "days": spec.get("days")},
            spec.get("renewal_method", ""), quote["created_at"],
        )
        target = {key: spec["after"].get(key) for key in _FIELDS}
        now = int(clock())
        if (type(before["enabled"]) is not bool or target != {key: calculated[key] for key in _FIELDS}
                or before == target or target["expires_at"] <= now):
            raise RenewalReview("the approved renewal target is stale or inconsistent")
        account = _account(conn, quote["account_id"])
        binding = _binding(account)
        if (quote["panel_id"] != account["panel_id"]
                or account["panel_type"].lower().replace("_", "-") not in _PANEL_TYPES
                or spec.get("account_revision", account["revision"]) != account["revision"]
                or spec.get("acl_revision", account["acl_revision"]) != account["acl_revision"]
                or spec.get("panel_revision", account["panel_revision"]) != account["panel_revision"]):
            raise RenewalReview("the approved account or panel binding changed")
        confirmation = create_confirmation(
            conn, actor_tg_id=order["actor_tg_id"], bot_id=order["bot_id"],
            action="panel.operation.prepare", target_type="account", target_id=account["id"],
            expected_revision=account["revision"], payload={"order_id": order_id}, now=now,
        )
        request = {"receipt_id": receipt_id, "binding": binding, "before": before, "target": target}
        operation = prepare_operation(
            conn, confirmation_nonce=confirmation["nonce"], actor_tg_id=order["actor_tg_id"],
            bot_id=order["bot_id"], order_id=order_id, account_id=account["id"], kind=_KIND,
            request=request, expected_effect={"snapshot": before, "target": {"effect_verified": True}},
            idempotency_key="paid-renewal:" + order_id, now=now,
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
    if dispatched and target["used_bytes"] == 0 and type(client.enabled) is bool:
        # The XUI adapter verifies the enable state after a reset, which may
        # legitimately re-enable a depleted client.
        enabled_matches = True
    return (_identity(client, row, request) and enabled_matches
            and all(getattr(client, key) == target[key] for key in _FIELDS if key != "enabled")
            and _fingerprint(client.subscription_id) == baseline["link"]
            and client.credential_revision == baseline["connection"])


def _no_write(reason):
    return MutationResult("definite_failure", {"not_applied_proven": True, "proof": reason})


def _mutate(conn, row, claim, envelope, *, clock, ready):
    request = envelope["request"]
    op_id, generation = row["operation_id"], claim["generation"]

    def before_write():
        if not ready() or not _may_send(conn, row, request):
            return False
        state = conn.execute(
            "SELECT 1 FROM panel_operations WHERE operation_id=? AND state='dispatching' "
            "AND generation=? AND lease_until>?", (op_id, generation, int(clock())),
        ).fetchone()
        return state is not None and request["target"]["expires_at"] > int(clock())

    async def run():
        if not before_write():
            return _no_write("renewal_scope_changed_before_write")
        adapter = database._get_panel_adapter(row["panel_id"])
        if not adapter.capabilities.supports("extend_client"):
            return _no_write("renewal_capability_unavailable")
        lookup = await adapter.get_client(request["binding"]["email"])
        client = lookup.client
        if lookup.state != "found" or not _identity(client, row, request):
            return _no_write("approved_client_could_not_be_verified")
        before = request["before"]
        if any(getattr(client, key) != before[key] for key in _FIELDS):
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
        effect = await adapter.extend_client(
            request["binding"]["email"], request["target"], op_id,
            expected_before={**before, "subscription_id": client.subscription_id,
                             "credential_revision": client.credential_revision},
            before_write=before_write,
        )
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


def _finish(conn, row, request, *, clock, recovered=None):
    op_id, generation = row["operation_id"], row["generation"]
    with _atomic(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()
        if current["generation"] != generation:
            return
        now = int(clock())
        if recovered is not None:
            if current["state"] != "needs_reconciliation":
                return
            evidence = {"outcome": "success", "reconciliation_state": "applied",
                        "expected_effect": {"effect_verified": True}, "enabled_after": recovered.enabled}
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
                # A paid card receipt requires an explicit compensation decision.
                conn.execute(
                    "UPDATE panel_operations SET state='needs_reconciliation',updated_at=? "
                    "WHERE operation_id=? AND generation=? AND state='dispatching' AND lease_until IS NULL",
                    (now, op_id, generation),
                )
                _job_state(conn, row["order_id"], "operator_review")
                return
            if attempt["outcome"] != "success":
                return
        account = _account(conn, row["account_id"])
        if (account is None or _binding(account) != request["binding"]
                or _approved_card(conn, row, request["receipt_id"]) is None):
            mark_unknown(conn, operation_id=op_id, generation=generation,
                         evidence={"reason": "renewal_local_binding_or_payment_changed"}, now=now)
            _job_state(conn, row["order_id"], "operator_review")
            return
        mapping = {"total_gb": request["target"]["quota_bytes"] / 1024**3,
                   "expiry_time": request["target"]["expires_at"] * 1000,
                   "enable": evidence["enabled_after"]}
        finalize_success(conn, operation_id=op_id, generation=generation, evidence=evidence,
                         account_mapping=mapping, now=now)
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (row["account_id"],))
        _job_state(conn, row["order_id"], "complete")


def _load_operation(conn, op_id):
    return conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (op_id,)).fetchone()


def _reconcile(conn, row, request, *, clock):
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
            _job_state(conn, order_id, "operator_review")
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
    if row["state"] not in {"dispatching", "needs_reconciliation"}:
        return
    request = json.loads(decrypt_secret(row["request_cipher"], _DOMAIN))["request"]
    if row["state"] == "dispatching":
        _finish(conn, row, request, clock=clock)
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
        rows = conn.execute(
            "SELECT o.order_id FROM scheduled_jobs j JOIN payment_orders o "
            "ON o.order_id=substr(j.job_key,?) LEFT JOIN panel_operations p "
            "ON p.idempotency_key='paid-renewal:'||o.order_id "
            "WHERE j.kind='fulfill_order' AND j.job_key=?||o.order_id "
            "AND o.purpose='vpn_renew' AND o.payment_rail='card_to_card' "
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
