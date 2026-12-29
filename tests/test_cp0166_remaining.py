"""CP0166 remaining-packages + independent-review regressions (synthetic)."""
import asyncio
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
BEFORE = {"quota_mode": "finite", "quota_bytes": 100, "used_bytes": 50,
          "time_mode": "dated", "expires_at": 1000, "enabled": True}


# --- review 1: reset-only -------------------------------------------------
def test_reset_only_unchanged_increased_missing_not_applied():
    from operation_service import directional_effect_match
    target = {**BEFORE, "used_bytes": 0}
    for observed in ({**BEFORE}, {**BEFORE, "used_bytes": 80},
                     {k: v for k, v in BEFORE.items() if k != "used_bytes"},
                     {**BEFORE, "used_bytes": None}):
        verdict = directional_effect_match(BEFORE, target, observed)
        assert verdict["matched"] is False
        assert verdict["classification"] == "ambiguous"
        assert "reset_unproven" in verdict["notes"]
    # An exact zero from a positive pre-write baseline proves the counter effect.
    assert directional_effect_match(
        BEFORE, target, {**BEFORE, "used_bytes": 0})["matched"] is True
    # Quota alone does not prove the reset.
    combined = {**BEFORE, "quota_bytes": 200, "used_bytes": 0}
    assert directional_effect_match(
        BEFORE, combined, {**combined, "used_bytes": 90})["matched"] is False
    assert directional_effect_match(
        BEFORE, combined, {**combined, "used_bytes": 90}, usage_intent="reset",
        reset_verified=True)["matched"] is True


# --- review 4: delayed write / no redispatch -------------------------------
def _ops_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE panel_operations(operation_id TEXT PRIMARY KEY,order_id TEXT,"
        "actor_tg_id INT,bot_id INT,account_id INT,panel_id INT,kind TEXT,"
        "request_cipher TEXT,expected_effect_json TEXT,state TEXT,lock_key TEXT,"
        "lock_token TEXT,idempotency_key TEXT,generation INT,lease_until INT,"
        "evidence_json TEXT,created_at INT,updated_at INT);"
        "CREATE TABLE operation_attempts(id INTEGER PRIMARY KEY,operation_id TEXT,"
        "attempt_no INT,started_at INT,finished_at INT,outcome TEXT,evidence_json TEXT);"
        "CREATE TABLE scheduled_jobs(job_key TEXT PRIMARY KEY,kind TEXT,due_at INT,"
        "state TEXT,lease_token TEXT,lease_until INT,result_json TEXT);")
    return conn


def test_two_unchanged_readbacks_never_requeue_unknown():
    from reconciliation_service import (
        ReconciliationError, record_unknown_probe, requeue_unsent)
    conn = _ops_db()
    conn.execute(
        "INSERT INTO panel_operations VALUES('op',NULL,1,7,1,9,'vpn_renew','x','{}',"
        "'needs_reconciliation','k','t','i',3,NULL,?,100,100)",
        (json.dumps({"unknown_recovery": {"first_unknown_at": 100, "probes": 0}}),))
    conn.execute(
        "INSERT INTO operation_attempts(operation_id,attempt_no,outcome,evidence_json) "
        "VALUES('op',3,'unknown',?)", (json.dumps({"dispatch_started": True}),))
    conn.commit()
    for now in (200, 300):
        recovery = record_unknown_probe(
            conn, operation_id="op", generation=3, now=now,
            classification="not_applied_candidate", reason="before_state_readback")
    assert recovery["not_applied_probes"] == 2
    with pytest.raises(ReconciliationError):
        requeue_unsent(conn, operation_id="op", generation=3, now=400,
                       reason="not_applied_proven_by_readback")
    # Intervening unknown observation breaks the sequence.
    recovery = record_unknown_probe(
        conn, operation_id="op", generation=3, now=500,
        classification="unknown", reason="panel_lookup_unavailable")
    assert recovery["not_applied_probes"] == 0
    # Stale generation cannot record or requeue.
    assert record_unknown_probe(
        conn, operation_id="op", generation=2, now=600,
        classification="not_applied_candidate") is None
    stale = requeue_unsent(conn, operation_id="op", generation=2, now=600,
                           reason="stale")
    assert stale["state"] == "stale"
    row = conn.execute("SELECT state,generation FROM panel_operations").fetchone()
    assert (row[0], row[1]) == ("needs_reconciliation", 3)


# --- SVC-63 / SVC-58 / SVC-24 ----------------------------------------------
def test_panel_transport_warning_persistent_derived():
    from panel_admin_ui import panel_transport_warning
    assert "HTTP ناامن" in panel_transport_warning({"raw_url": "http://panel.example:2053"})
    assert "loopback" in panel_transport_warning({"raw_url": "http://127.0.0.1:2053"})
    assert panel_transport_warning({"raw_url": "https://panel.example"}) is None
    assert panel_transport_warning({"raw_url": ""}) is None
    assert panel_transport_warning(None) is None


def test_addon_unavailable_redirects_to_renewal():
    from checkout_ui import addon_unavailable
    page = addon_unavailable({}, 42)
    text = page.text if hasattr(page, "text") else str(page)
    assert "تمدید" in text
    callbacks = [b.callback_data for row in page.reply_markup.inline_keyboard
                 for b in row] if getattr(page, "reply_markup", None) else []
    assert "v52:renew:42" in callbacks


def test_exact_locks_and_installer_ci_use_them():
    import re
    from packaging.requirements import Requirement

    pins = {}
    for name in ("requirements.lock", "requirements-test.lock"):
        logical = (ROOT / name).read_text().replace("\\\n", " ")
        rows = [line for line in logical.splitlines() if line.strip() and not line.startswith("#")]
        assert rows, name
        for row in rows:
            spec, *hashes = row.split("--hash=sha256:")
            requirement = Requirement(spec.strip())
            (pin,) = requirement.specifier
            assert pin.operator == "==" and "*" not in pin.version
            assert hashes and all(re.fullmatch("[0-9a-f]{64}", h.strip()) for h in hashes)
            assert requirement.name not in pins
            pins[requirement.name] = requirement
    assert "pytest" in pins
    for minor in (11, 12, 13, 14):
        assert pins["typing_extensions"].marker.evaluate({"python_version": f"3.{minor}"})
    for path in ("scripts/hstagentbot-installer.sh", ".github/workflows/tests.yml"):
        source = (ROOT / path).read_text()
        command = next(line for line in source.splitlines() if "-m pip install" in line)
        assert all(token in command for token in (
            "--require-hashes", "--no-deps", "requirements.lock", "requirements-test.lock"))
        assert "-m pip check" in source


# --- SVC-53 probe never claims applied from master read ---------------------
def test_probe_node_application_pending_or_unknown_never_applied():
    from panel_adapters.xui_openapi import XUIOpenAPIAdapter
    adapter = object.__new__(XUIOpenAPIAdapter)

    async def wire(email):
        return "found", {"email": email, "inboundIds": [1, 2]}, None

    async def inbounds():
        return [{"id": 1, "node_id": 7}, {"id": 2, "node_id": 8}]

    async def request(method, path):
        assert (method, path) == ("GET", "nodes/list")
        return SimpleNamespace(status_code=200, payload={"success": True, "obj": [
            {"id": 7, "enable": True, "status": "online", "configDirty": False},
            {"id": 8, "enable": True, "status": "offline", "configDirty": True}]})

    adapter._get_wire_client = wire
    adapter.list_inbounds = inbounds
    adapter._request = request
    result = asyncio.run(adapter.probe_node_application("a@x"))
    statuses = {r["node_id"]: r["status"] for r in result["node_results"]}
    assert statuses == {7: "pending", 8: "unknown"}


# --- SVC-51 pending referral reversal cumulative/replay ---------------------
def test_referral_pending_reversal_cumulative_replay():
    import referral_reward_pipeline as referral
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    referral.ensure_schema(conn)
    conn.execute(
        "INSERT INTO referral_reward_intents(referred_user_id,reward_type,"
        "referrer_user_id,amount_toman,order_id,actor_id,state) "
        "VALUES(2,'first_purchase',1,100,'o1',2,'pending')")
    first = referral.reverse_for_order(
        conn, order_id="o1", actor_id=9, now=100,
        refunded_cumulative_toman=250, order_amount_toman=1000,
        source_key="refund:1")
    assert first["reversed_toman"] == 25 and first["state"] == "pending"
    replay = referral.reverse_for_order(
        conn, order_id="o1", actor_id=9, now=101,
        refunded_cumulative_toman=250, order_amount_toman=1000,
        source_key="refund:1")
    assert replay["status"] == "replayed" and replay["reversed_toman"] == 25
    full = referral.reverse_for_order(
        conn, order_id="o1", actor_id=9, now=102,
        refunded_cumulative_toman=1000, order_amount_toman=1000,
        source_key="refund:2")
    assert full["reversed_toman"] == 100 and full["state"] == "disabled"
    assert referral._budget_spent(conn) == 0


# --- SVC-05/08 custom plan fail-closed without chosen amount ----------------
def test_custom_plan_terms_require_chosen_amount():
    from eligibility_service import plan_terms_decision
    decision = plan_terms_decision(
        {"plan_kind": "custom", "gb": 0, "days": 30, "sale_status": "active"})
    assert decision["needs_chosen_amount"] is True


@pytest.mark.parametrize("invalid", [None, True, -1, 4])
def test_preserve_needs_complete_monotonic_usage_and_enablement(invalid):
    from operation_service import directional_effect_match
    target = {**BEFORE, "quota_bytes": 200}
    assert not directional_effect_match(BEFORE, target, {**target, "used_bytes": invalid},
                                        usage_intent="preserve")["matched"]
    assert not directional_effect_match(BEFORE, target, {**target, "enabled": None},
                                        usage_intent="preserve")["matched"]
    assert directional_effect_match(BEFORE, target, {**target, "used_bytes": 57},
                                    usage_intent="preserve")["matched"]
