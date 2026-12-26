"""Observe the compatibility bridge and native lookup with a real SQLite ledger."""
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

import database
import internal_panel_compat as compat
import panel_compat_recovery
from crypto_store import encrypt_secret
from panel_adapters.base import LookupResult, MutationResult, ReconcileResult
from panel_adapters.models import CanonicalClient
from reconciliation_service import ReconciliationError, reconcile_operation
from test_account_rotation_worker import ProcessInterrupted
from test_callback_confirmations import BOT, OWNER, _select, db
from test_paid_renewal_worker import panel


OPERATION = "offline-compat-operation"
EMAIL = "v52-account-303@example.invalid"
BINDING = {"id": 303, "panel_id": 9, "email": EMAIL}


def _prepare(target):
    start = int(time.time())
    request = {"account_id": 303, "panel_id": 9, "candidate_id": EMAIL, "request": {}}
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,"
            "expected_effect_json,state,lock_key,lock_token,idempotency_key,generation,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'suspend',?,?,'prepared','account:303','owned','compat-once',0,?,?)",
            (OPERATION, OWNER, BOT, 303, 9, encrypt_secret(json.dumps(request), "hstagent/columns/v1"),
             json.dumps({"target": target, "snapshot": {"account_id": 303, "panel_id": 9}}), start, start),
        )


def _state():
    return _select("SELECT state FROM panel_operations")[0]


def _dispatch(result):
    return compat._dispatch_operation(BINDING, OPERATION, lambda *_: result)


def _client(**fields):
    client = CanonicalClient(
        ref=(303, 9, EMAIL), enabled=False, quota_mode="finite", quota_bytes=2048, used_bytes=0,
        time_mode="dated", expires_at=1_800_000_000, first_connected_at=None, last_connected_at=None,
        client_app=None, subscription_id="offline-subscription-secret", credential_revision="offline-credential",
    )
    return replace(client, **fields)


def test_legacy_disable_uses_native_adapter_result_and_replays_without_write(panel, monkeypatch):
    _prepare({"enabled": False})
    original = panel.request
    sends = []

    async def request(method, url, **kwargs):
        if method == "POST" and url.endswith("/clients/bulkDisable"):
            sends.append(kwargs["json"])
            panel.client["enable"] = False
            return panel._response(None)
        return await original(method, url, **kwargs)

    monkeypatch.setattr(panel, "request", request)
    fixture = SimpleNamespace(resolve_account_adapter=database.get_panel_adapter_for_account)
    monkeypatch.setattr(compat, "_factory", lambda: fixture)
    for _ in range(2):
        result = compat.set_client_enable(EMAIL, False, account_ref=BINDING, operation_id=OPERATION)
        assert result["operation_state"] == "succeeded"
    assert sends == [{"emails": [EMAIL]}]
    assert _select("SELECT enable FROM accounts WHERE id=303")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1


@pytest.mark.parametrize("proven", [True, False])
def test_compat_requires_explicit_nonapplication_proof(panel, proven):
    _prepare({"enabled": False})
    proof = {"network_call_made": False} if proven else {"reason": "unclassified_error"}
    result = _dispatch(MutationResult("definite_failure", proof))
    assert _state() == ("definite_failure" if proven else "needs_reconciliation")
    assert result["dispatch_outcome"] == ("definite_failure" if proven else "unknown")
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == int(proven)


def test_recovery_worker_finishes_committed_result_after_db_failure(panel):
    _prepare({"enabled": False})
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_notice BEFORE INSERT ON delivery_outbox "
                     "BEGIN SELECT RAISE(ABORT,'fixture notice failure'); END")
    calls = []

    def mutate(*_):
        calls.append("write")
        return MutationResult("success", {"diagnostic": "offline-sensitive-detail"},
                              {"enabled": False, "subscription_id": "offline-secret"})

    assert compat._dispatch_operation(BINDING, OPERATION, mutate)["dispatch_outcome"] == "unknown"
    assert tuple(_select("SELECT state,lease_until FROM panel_operations")) == ("dispatching", None)
    assert _select("SELECT enable FROM accounts WHERE id=303")[0] == 1
    assert "offline-" not in _select("SELECT evidence_json FROM operation_attempts")[0]
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_notice")
    panel_compat_recovery.process_pending()
    panel_compat_recovery.process_pending()
    assert _state() == "succeeded" and calls == ["write"]
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1
    assert _select("SELECT enable FROM accounts WHERE id=303")[0] == 0


def test_interrupted_dispatch_expires_before_read_only_reconciliation(panel):
    _prepare({"enabled": False})
    calls = []

    def mutate(*_):
        calls.append("write")
        raise ProcessInterrupted

    with pytest.raises(ProcessInterrupted):
        compat._dispatch_operation(BINDING, OPERATION, mutate)
    lease = _select("SELECT lease_until FROM panel_operations")[0]
    with database.get_db() as conn:
        with pytest.raises(ReconciliationError, match="active dispatch lease"):
            reconcile_operation(conn, operation_id=OPERATION, now=lease - 1,
                                lookup=lambda *_: pytest.fail("read while dispatch is active"))
    panel_compat_recovery.process_pending(clock=lambda: lease)
    assert _state() == "needs_reconciliation"
    with database.get_db() as conn:
        result = reconcile_operation(conn, operation_id=OPERATION, now=lease + 1,
                                     lookup=lambda *_: LookupResult("found", _client()))
    assert result["state"] == "succeeded" and calls == ["write"]


@pytest.mark.parametrize("difference", ["account", "panel", "identifier", "quota", "empty", None])
def test_native_lookup_requires_exact_identity_and_target(panel, difference):
    target = {} if difference == "empty" else {"quota_bytes": 2048, "expires_at": 1_800_000_000}
    _prepare(target)
    _dispatch(MutationResult("unknown"))
    client = _client()
    if difference == "account":
        client = replace(client, ref=(304, 9, EMAIL))
    elif difference == "panel":
        client = replace(client, ref=(303, 8, EMAIL))
    elif difference == "identifier":
        client = replace(client, ref=(303, 9, "elsewhere@example.invalid"))
    elif difference == "quota":
        client = replace(client, quota_bytes=1024)

    def lookup(panel_id, candidate):
        assert (panel_id, candidate) == (9, EMAIL)
        return LookupResult("found", client)

    with database.get_db() as conn:
        result = reconcile_operation(conn, operation_id=OPERATION, now=int(time.time()), lookup=lookup)
    if difference is not None:
        assert result["state"] == "needs_reconciliation"
        assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    else:
        assert result["state"] == "succeeded"
        assert tuple(_select("SELECT total_gb,expiry_time FROM accounts WHERE id=303")) == (
            2048 / 1024**3, 1_800_000_000_000,
        )
        evidence = _select("SELECT evidence_json FROM panel_operations")[0]
        assert "offline-subscription" not in evidence and "offline-credential" not in evidence


def test_native_nonapplication_uses_native_evidence_and_sealed_candidate(panel):
    _prepare({"enabled": False})
    _dispatch(MutationResult("unknown"))
    with database.get_db() as conn:
        result = reconcile_operation(
            conn, operation_id=OPERATION, now=int(time.time()),
            lookup=lambda *_: ReconcileResult("not_applied_proven", {"proof_id": "synthetic-audit"}),
        )
    assert result["state"] == "definite_failure"
    assert _select("SELECT enable FROM accounts WHERE id=303")[0] == 1


def test_native_readback_rejects_a_binding_changed_during_the_read(panel):
    _prepare({"enabled": False})
    _dispatch(MutationResult("unknown"))
    panel.client["enable"] = False

    def lookup(panel_id, candidate):
        adapter = database._get_panel_adapter(panel_id)
        result = compat._run(adapter.get_client(candidate))
        assert result.state == "found" and result.client.enabled is False
        with database.get_db() as writer:
            writer.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
        return result

    with database.get_db() as conn:
        result = reconcile_operation(conn, operation_id=OPERATION, now=int(time.time()), lookup=lookup)
    assert result["state"] == "needs_reconciliation"
    assert _select("SELECT enable FROM accounts WHERE id=303")[0] == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0


def test_legacy_dispatch_preserves_explicit_node_pending_marker():
    from panel_compat_recovery import normalize_result
    result=normalize_result(MutationResult("unknown",{"node_apply_unverified":True,"reason":"node_apply_unverified","raw":"do not persist"}),
                            {"quota_bytes":123},"binding")
    assert result.state=="unknown"
    assert result.evidence["node_apply_unverified"] is True
    assert "raw" not in result.evidence
