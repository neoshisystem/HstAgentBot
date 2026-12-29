"""CP0166 WP-05 synthetic tests: UNKNOWN reconciliation and queues.

No live panel, no money movement: every outcome is proven from stored
evidence, directional read-back, or a recorded operator decision.
"""
import base64
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

import paid_renewal
import rotation_service
from crypto_store import encrypt_secret
from operation_node_scope import node_results_verdict
from operation_service import (
    UnknownPolicy, backoff_seconds, directional_effect_match,
)
from operation_worker import claim_prepared, dispatch_claimed, heartbeat
from reconciliation_service import (
    attempt_classification, operator_decide, record_unknown_probe,
    requeue_unsent, unknown_queue,
)
from v52_models import MutationResult

DOMAIN = "hstagent/columns/v1"
if not os.environ.get("BACKUP_ENCRYPTION_KEY"):
    os.environ["BACKUP_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(
        bytes(range(32))).decode()
BEFORE = {"quota_mode": "finite", "quota_bytes": 100, "used_bytes": 50,
          "time_mode": "dated", "expires_at": 1000, "enabled": True}
TARGET = {**BEFORE, "quota_bytes": 200, "expires_at": 2000}


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE panel_operations (
          operation_id TEXT PRIMARY KEY, order_id TEXT, actor_tg_id INTEGER,
          bot_id INTEGER, account_id INTEGER, panel_id INTEGER, kind TEXT,
          request_cipher TEXT, expected_effect_json TEXT, state TEXT,
          lock_key TEXT, lock_token TEXT, idempotency_key TEXT UNIQUE,
          generation INTEGER DEFAULT 0, lease_until INTEGER,
          evidence_json TEXT, created_at INTEGER, updated_at INTEGER);
        CREATE TABLE operation_attempts (
          id INTEGER PRIMARY KEY, operation_id TEXT, attempt_no INTEGER,
          started_at INTEGER, finished_at INTEGER, outcome TEXT,
          evidence_json TEXT, UNIQUE(operation_id, attempt_no));
        CREATE TABLE delivery_outbox (
          id INTEGER PRIMARY KEY, event_key TEXT, bot_id INTEGER,
          chat_id INTEGER, thread_id INTEGER, purpose TEXT,
          resource_type TEXT, resource_id TEXT, state TEXT,
          next_attempt_at INTEGER,
          UNIQUE(event_key, bot_id, chat_id, purpose));
        CREATE TABLE scheduled_jobs (
          job_key TEXT PRIMARY KEY, kind TEXT, due_at INTEGER, state TEXT,
          lease_token TEXT, lease_until INTEGER, result_json TEXT);
        """)
    return conn


def _op(conn, op_id="op-1", *, state="prepared", kind="vpn_renew",
        created=100, request=None, expected=None, generation=0,
        evidence=None):
    envelope = {"candidate_id": "c1", "account_id": 1, "panel_id": 9,
                "order_id": None, "kind": kind,
                "request": request or {"binding": {"email": "a@x"}}}
    conn.execute(
        "INSERT INTO panel_operations(operation_id,order_id,actor_tg_id,bot_id,"
        "account_id,panel_id,kind,request_cipher,expected_effect_json,state,"
        "lock_key,lock_token,idempotency_key,generation,lease_until,"
        "evidence_json,created_at,updated_at) "
        "VALUES(?,NULL,101,7,1,9,?,?,?,?,'account:1','locktok',?,?,?,?,?,?)",
        (op_id, kind, encrypt_secret(json.dumps(envelope), DOMAIN),
         json.dumps(expected or {"snapshot": {}, "target": {}}), state,
         "idem:" + op_id, generation, None,
         json.dumps(evidence) if evidence else None, created, created))
    conn.commit()
    return op_id


def _row(conn, op_id="op-1"):
    return conn.execute("SELECT * FROM panel_operations WHERE operation_id=?",
                        (op_id,)).fetchone()


# --- directional matching (SVC-16/17/53) -----------------------------------

def test_traffic_increase_never_blocks_proven_effect():
    verdict = directional_effect_match(BEFORE, TARGET, {**TARGET, "used_bytes": 999})
    assert verdict["matched"] and verdict["classification"] == "applied"
    assert "legitimate_traffic_increase" in verdict["notes"]


def test_exact_quota_expiry_required_partial_is_conflict():
    verdict = directional_effect_match(
        BEFORE, TARGET, {**TARGET, "expires_at": BEFORE["expires_at"]})
    assert not verdict["matched"] and verdict["classification"] == "conflict"


def test_before_state_is_not_applied_proof():
    verdict = directional_effect_match(BEFORE, TARGET, {**BEFORE, "used_bytes": 80})
    assert verdict["classification"] == "not_applied"


def test_reset_with_immediate_traffic_requires_bound_reset_evidence():
    target = {**TARGET, "used_bytes": 0}
    observed = {**target, "used_bytes": 70}
    assert not directional_effect_match(BEFORE, target, observed, usage_intent="reset")["matched"]
    verdict = directional_effect_match(BEFORE, target, observed, usage_intent="reset", reset_verified=True)
    assert verdict["matched"]


def test_manual_disable_after_apply_is_preserved():
    verdict = directional_effect_match(BEFORE, TARGET, {**TARGET, "enabled": False})
    assert verdict["matched"]
    assert "manual_disable_preserved" in verdict["notes"]


def test_manual_suspension_reenabled_is_conflict_not_success():
    before = {**BEFORE, "enabled": False, "disable_reason": "manual"}
    target = {**TARGET, "enabled": False, "used_bytes": 0}
    verdict = directional_effect_match(before, target, {**target, "enabled": True},
                                       now=1500)
    assert not verdict["matched"] and verdict["classification"] == "conflict"


def test_depleted_client_reenabled_is_accepted_and_recorded():
    before = {**BEFORE, "enabled": False, "used_bytes": 100}
    target = {**TARGET, "enabled": False, "used_bytes": 0}
    verdict = directional_effect_match(before, target, {**target, "enabled": True},
                                       now=1500)
    assert verdict["matched"]
    assert "reenabled_after_depletion_or_expiry" in verdict["notes"]


def test_policy_env_and_backoff_bounds():
    policy = UnknownPolicy.from_env(
        {"CP0166_UNKNOWN_ESCALATE_AFTER_SECONDS": "7200",
         "CP0166_UNKNOWN_MAX_PROBES": "bogus"})
    assert policy.escalate_after_seconds == 7200
    assert policy.max_probes == UnknownPolicy().max_probes
    delays = [backoff_seconds(i, seed="op") for i in range(8)]
    assert delays[0] == 30 and delays == sorted(delays)
    assert delays[-1] <= policy.probe_max_seconds + 15


# --- per-node verdict (SVC-12) ----------------------------------------------

def test_node_verdict_requires_every_expected_node():
    assert node_results_verdict([7, 8], [
        {"node_id": 7, "status": "applied"},
        {"node_id": 8, "status": "applied"}])["state"] == "applied"
    assert node_results_verdict([7, 8], [
        {"node_id": 7, "status": "applied"}])["state"] == "partial"
    assert node_results_verdict([7], [
        {"node_id": 7, "status": "failed"}])["state"] == "pending"
    assert node_results_verdict([], [])["state"] == "unknown_expected_nodes"
    assert node_results_verdict([7], [
        {"node_id": 7, "status": "not_applied"},
        {"node_id": 9, "status": "applied"}])["state"] == "partial"


# --- lease heartbeat / generation (SVC-18) ----------------------------------

def test_heartbeat_extends_live_lease_but_never_revives_expired():
    conn = _db()
    _op(conn)
    claim = claim_prepared(conn, operation_id="op-1", now=100,
                           lease_seconds=120, clock=lambda: 100)
    assert heartbeat(conn, claim=claim, clock=lambda: 200)
    assert _row(conn)["lease_until"] == 320
    assert not heartbeat(conn, claim=claim, clock=lambda: 400)
    # Expired dispatch becomes UNKNOWN, never resent automatically.
    result = claim_prepared(conn, operation_id="op-1", clock=lambda: 400)
    assert result["state"] == "needs_reconciliation"
    assert attempt_classification(conn, "op-1", 1)["classification"] == "unsent"


def test_slow_dispatch_with_heartbeat_succeeds_once():
    conn = _db()
    _op(conn)
    now = [100.0]
    claim = claim_prepared(conn, operation_id="op-1", lease_seconds=10,
                           clock=lambda: now[0])

    def dispatch(_payload):
        now[0] += 8
        assert heartbeat(conn, claim=claim, clock=lambda: now[0])
        now[0] += 8  # beyond the original lease, inside the heartbeat
        return MutationResult("success", {}, {"effect_verified": True})

    result = dispatch_claimed(conn, claim=claim, dispatch=dispatch,
                              clock=lambda: now[0])
    assert result["dispatch_outcome"] == "success"


# --- unsent / retryable separation (SVC-13/14) ------------------------------

def test_crash_before_ticket_is_unsent_and_requeues_once():
    conn = _db()
    _op(conn)
    claim_prepared(conn, operation_id="op-1", now=100, lease_seconds=10,
                   clock=lambda: 100)
    claim_prepared(conn, operation_id="op-1", clock=lambda: 200)
    assert _row(conn)["state"] == "needs_reconciliation"
    result = requeue_unsent(conn, operation_id="op-1", generation=1,
                            now=200, reason="crash_before_ticket")
    assert result["state"] == "prepared"
    claim = claim_prepared(conn, operation_id="op-1", lease_seconds=10,
                           clock=lambda: 300)
    out = dispatch_claimed(
        conn, claim=claim, clock=lambda: 300,
        dispatch=lambda p: MutationResult("success", {}, {"effect_verified": True}))
    assert out["dispatch_outcome"] == "success"
    assert conn.execute("SELECT COUNT(*) FROM operation_attempts").fetchone()[0] == 2


def test_retryable_pre_dispatch_caps_to_dead_letter():
    conn = _db()
    _op(conn)
    policy = UnknownPolicy(pre_dispatch_max_attempts=2,
                           pre_dispatch_max_age_seconds=10_000)
    now = 100
    for cycle in range(3):
        claim = claim_prepared(conn, operation_id="op-1", lease_seconds=10,
                               clock=lambda n=now: n)
        dispatch_claimed(
            conn, claim=claim, clock=lambda n=now: n,
            dispatch=lambda p: MutationResult("unknown", {
                "reason": "panel_lookup_unavailable",
                "classification": "unsent_retryable",
                "not_applied_proven": True, "wire_write_started": False}))
        result = requeue_unsent(conn, operation_id="op-1",
                                generation=claim["generation"], now=now,
                                reason="lookup_unavailable", policy=policy)
        now += 1000
        if cycle < 2:
            assert result["state"] == "prepared"
    assert result["state"] == "dead_letter"
    assert _row(conn)["state"] == "needs_reconciliation"
    assert unknown_queue(conn, now=now)


def test_unknown_after_write_cannot_requeue():
    conn = _db()
    _op(conn)
    claim = claim_prepared(conn, operation_id="op-1", lease_seconds=10,
                           clock=lambda: 100)
    dispatch_claimed(conn, claim=claim, clock=lambda: 100,
                     dispatch=lambda p: MutationResult(
                         "unknown", {"reason": "timeout_after_write"}))
    with pytest.raises(Exception):
        requeue_unsent(conn, operation_id="op-1", generation=1, now=200,
                       reason="blind_retry")


# --- probe escalation + operator exit (SVC-12/13/16) ------------------------

def _unknown_op(conn, *, created=100):
    _op(conn, state="needs_reconciliation", generation=1, created=created,
        expected={"snapshot": {}, "target": {"effect_verified": True}},
        evidence={"outcome": "unknown", "reason": "node_apply_unverified",
                  "node_apply_unverified": True,
                  "unknown_recovery": {"first_unknown_at": created,
                                       "probes": 0}})
    conn.execute(
        "INSERT INTO operation_attempts(operation_id,attempt_no,started_at,"
        "finished_at,outcome,evidence_json) VALUES('op-1',1,100,110,'unknown',?)",
        (json.dumps({"dispatch_started": True}),))
    conn.commit()


def test_probe_escalates_on_sla_with_notice_and_no_money_move():
    conn = _db()
    _unknown_op(conn)
    policy = UnknownPolicy(escalate_after_seconds=3600, max_probes=12)
    recovery = record_unknown_probe(
        conn, operation_id="op-1", generation=1, now=100 + 3600,
        classification="partial", reason="node_results_partial",
        node_results=[{"node_id": 7, "status": "applied"},
                      {"node_id": 8, "status": "pending"}], policy=policy)
    assert recovery["escalated_at"] == 3700
    assert _row(conn)["state"] == "needs_reconciliation"
    notices = conn.execute(
        "SELECT event_key FROM delivery_outbox").fetchall()
    assert [n[0] for n in notices] == ["panel-operation:op-1:unknown"]
    queue = unknown_queue(conn, now=3700)
    assert queue and queue[0]["age_seconds"] == 3600


def _decision_stamp(conn, decision):
    from reconciliation_service import decision_binding
    scope = {"bot_id": 7, "chat_id": 999, "chat_type": "private"}
    return {**scope, **decision_binding(conn, operation_id="op-1", actor_id=999,
                                       decision=decision, now=5001, **scope)}


def test_operator_compensate_records_intent_only(monkeypatch):
    monkeypatch.setattr("authorization_policy.require_recovery_root", lambda *args, **kwargs: None)
    conn = _db()
    _unknown_op(conn)
    record_unknown_probe(conn, operation_id="op-1", generation=1, now=5000,
                         classification="conflict", reason="diff",
                         policy=UnknownPolicy(escalate_after_seconds=60))
    result = operator_decide(conn, operation_id="op-1", actor_id=999,
                             **_decision_stamp(conn, "compensate"),
                             decision="compensate", reason="panel confirmed loss",
                             now=5001)
    assert result["money_moved"] is False
    assert result["finance_wiring_required"] is False
    assert result["finance_task_key"] == "unknown-compensation:op-1"
    jobs = conn.execute("SELECT kind,state FROM scheduled_jobs").fetchall()
    assert [(j[0], j[1]) for j in jobs] == [("unknown_compensation", "operator_review")]
    replay = operator_decide(conn, operation_id="op-1", actor_id=999,
                             **_decision_stamp(conn, "compensate"),
                             decision="compensate", reason="panel confirmed loss",
                             now=5002)
    assert replay["finance_task_key"] == result["finance_task_key"]
    assert conn.execute("SELECT COUNT(*) FROM scheduled_jobs").fetchone()[0] == 1
    assert _row(conn)["state"] == "needs_reconciliation"


def test_operator_applied_finalizes_once_with_audit(monkeypatch):
    monkeypatch.setattr("authorization_policy.require_recovery_root", lambda *args, **kwargs: None)
    conn = _db()
    _unknown_op(conn)
    record_unknown_probe(conn, operation_id="op-1", generation=1, now=5000,
                         classification="conflict", reason="diff",
                         policy=UnknownPolicy(escalate_after_seconds=60))
    result = operator_decide(conn, operation_id="op-1", actor_id=999,
                             **_decision_stamp(conn, "applied"),
                             decision="applied", reason="node logs verified",
                             now=5001, actual_effect={"effect_verified": True})
    assert result["state"] == "succeeded"
    evidence = json.loads(_row(conn)["evidence_json"])
    assert evidence["operator_actor_id"] == 999


def test_operator_decision_requires_escalation_and_reason(monkeypatch):
    monkeypatch.setattr("authorization_policy.require_recovery_root", lambda *args, **kwargs: None)
    conn = _db()
    _unknown_op(conn, created=int(time.time()))
    with pytest.raises(Exception):
        operator_decide(conn, operation_id="op-1", actor_id=999,
                        decision="applied", reason="too soon",
                        now=int(time.time()), actual_effect={}, bot_id=7, chat_id=999,
                        chat_type="private", generation=1, binding="stale")


# --- job ownership (SVC-22) --------------------------------------------------

def test_stale_job_owner_cannot_transition():
    conn = _db()
    conn.execute("INSERT INTO scheduled_jobs VALUES('fulfill:order:o1',"
                 "'fulfill_order',0,'running','fresh-owner',999,NULL)")
    conn.commit()
    assert paid_renewal._job_state(conn, "o1", "operator_review",
                                   owner="stale-owner") == 0
    assert conn.execute("SELECT state FROM scheduled_jobs").fetchone()[0] == "running"
    assert paid_renewal._job_state(conn, "o1", "operator_review",
                                   owner="fresh-owner") == 1


# --- prepared TTL (SVC-20) ---------------------------------------------------

def test_stale_prepared_rotation_expires_without_dispatch():
    conn = _db()
    _op(conn, kind="rotate_subscription_url", created=100,
        request={"candidate": "new-link", "email": "a@x", "binding": {}})
    row = _row(conn)
    rotation_service._process(conn, "op-1", ready=lambda kind: True,
                              clock=lambda: 100 + 901)
    assert _row(conn)["state"] == "definite_failure"
    evidence = json.loads(_row(conn)["evidence_json"])
    assert evidence["proof"] == "prepared_rotation_expired_unsent"


# --- renewal verdict with concurrent rotation (SVC-16) ----------------------

def test_unverified_concurrent_link_and_credential_change_conflicts():
    client = SimpleNamespace(
        ref=(1, 9, "a@x"), enabled=True, quota_mode="finite",
        quota_bytes=200, used_bytes=90, time_mode="dated", expires_at=2000,
        subscription_id="rotated-link", credential_revision="rev2")
    row = {"account_id": 1, "panel_id": 9, "kind": "vpn_renew"}
    request = {"binding": {"email": "a@x"}, "before": BEFORE, "target": TARGET}
    baseline = {"link": "oldhash", "connection": "rev1"}
    verdict = paid_renewal._effect_verdict(client, row, request, baseline,
                                           now=1500)
    assert not verdict["matched"]
    assert verdict["classification"] == "conflict"
    assert "subscription_link_changed_concurrently" in verdict["notes"]


# --- queue fairness (SVC-15) -------------------------------------------------

def test_poison_recon_rows_cannot_starve_healthy_dispatch(monkeypatch):
    import contextlib
    import database
    import order_service

    conn = _db()
    conn.execute("CREATE TABLE payment_orders(order_id TEXT, purpose TEXT,"
                 " payment_rail TEXT)")
    now = 10_000
    for i in range(5):  # poison: due for probe, oldest first
        oid = f"poison-{i}"
        conn.execute("INSERT INTO payment_orders VALUES(?,'vpn_renew','wallet')",
                     (oid,))
        conn.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,'running',NULL,"
                     "NULL,NULL)", (f"fulfill:order:{oid}", "fulfill_order", 1))
        _op(conn, op_id=f"op-poison-{i}", state="needs_reconciliation",
            generation=1, created=100,
            evidence={"unknown_recovery": {"first_unknown_at": 100,
                                           "probes": 3,
                                           "next_probe_at": now - 10}})
        conn.execute("UPDATE panel_operations SET idempotency_key=?,"
                     "order_id=? WHERE operation_id=?",
                     (f"paid-renewal:{oid}", oid, f"op-poison-{i}"))
    conn.execute("INSERT INTO payment_orders VALUES('healthy','vpn_renew',"
                 "'wallet')")
    conn.execute("INSERT INTO scheduled_jobs VALUES('fulfill:order:healthy',"
                 "'fulfill_order',2,'pending',NULL,NULL,NULL)")
    conn.commit()

    processed = []
    monkeypatch.setattr(order_service, "expire_unpaid_orders",
                        lambda conn, now: None)
    monkeypatch.setattr(database, "get_db",
                        lambda: contextlib.nullcontext(conn))
    monkeypatch.setattr(paid_renewal, "_ready", lambda: True)
    monkeypatch.setattr(paid_renewal, "_process",
                        lambda conn, oid, clock, ready: processed.append(oid))
    paid_renewal.process_pending(limit=5, clock=lambda: now)
    assert "healthy" in processed
    assert len(processed) == 5


def test_zero_noop_requires_changed_target_and_valid_zero_and_enable():
    from operation_service import directional_effect_match

    before = {**BEFORE, "used_bytes": 0}
    target = {**before, "quota_bytes": before["quota_bytes"] + 100}
    assert not directional_effect_match(before, target, target, usage_intent="reset")["matched"]
    assert directional_effect_match(before, target, target, usage_intent="reset", zero_noop=True)["matched"]
    for observed in (before, {**target, "used_bytes": False}, {**target, "used_bytes": None},
                     {**target, "used_bytes": 1}, {**target, "enabled": None},
                     {**target, "enabled": not before["enabled"]}):
        assert not directional_effect_match(before, target, observed, usage_intent="reset",
                                            zero_noop=True)["matched"]


def test_rotation_operator_readback_preserves_generation_and_never_redispatches(monkeypatch):
    import rotation_service

    monkeypatch.setattr("authorization_policy.require_recovery_root", lambda *args, **kwargs: None)
    conn = _db()
    _unknown_op(conn)
    conn.execute("UPDATE panel_operations SET kind='rotate_subscription_url'")
    record_unknown_probe(conn, operation_id="op-1", generation=1, now=5000,
                         classification="conflict", reason="synthetic drift",
                         policy=UnknownPolicy(escalate_after_seconds=60))
    stamp = _decision_stamp(conn, "requeue")
    assert operator_decide(conn, operation_id="op-1", actor_id=999, decision="requeue",
                           reason="synthetic rotation observation", now=5001, **stamp)["requeued"]
    saved = _row(conn)
    assert (saved["state"], saved["generation"]) == ("needs_reconciliation", 1)
    assert not rotation_service._handle_unsent(conn, saved, clock=lambda: 5002)
    assert conn.execute("SELECT COUNT(*) FROM scheduled_jobs").fetchone()[0] == 0
