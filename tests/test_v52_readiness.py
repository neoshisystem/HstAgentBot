"""Contract test for independent v5.2 feature gates."""
from __future__ import annotations

import hashlib

from readiness_service import check_feature_readiness


def _witness(label: str) -> dict[str, object]:
    return {
        "verified": True,
        "sha256": hashlib.sha256(label.encode("utf-8")).hexdigest(),
        "observations": {"host": "gateway.example.invalid"},
    }


def test_independent_feature_gates(tmp_path):
    result = check_feature_readiness(
        migration_versions=("013_profiles", "014_domains"),
        bootstrap={"profiles": True},
        evidence={"EV-05:gateway": _witness("subgateway-contract")},
        targets={"host": "gateway.example.invalid"},
        contract_tests={"subgateway_contract": {"passed": True}},
        flags={
            "subgateway": True,
            "uuid_disconnect": False,
            "crypto": True,
        },
        verifiers={"crypto": False},
        live_evidence={},
        production_db_path=tmp_path / "missing-production.sqlite3",
        unknown_payments=1,
        unknown_operations=1,
        pending_outbox=2,
    )

    # EV-03 is a multi-panel witness, not a subgateway prerequisite.
    assert result["features"]["subgateway"]["status"] == "PASS"
    assert "EV-03" not in result["features"]["subgateway"]["missing_evidence"]

    # A dormant capability remains dormant without live UUID evidence.
    assert result["features"]["uuid_disconnect"]["status"] == "DISABLED"
    assert result["features"]["uuid_disconnect"]["enabled_effective"] is False

    # Crypto cannot be enabled by a configuration flag without a verifier.
    assert result["rails"]["crypto"]["status"] == "DISABLED"
    assert result["rails"]["crypto"]["enabled_effective"] is False
    assert result["rails"]["crypto"]["reasons"] == ["verifier_missing"]

    # The absent binary production DB blocks only the production migration gate.
    assert result["production_migration_gate"]["status"] == "BLOCKED"
    assert result["features"]["subgateway"]["enabled_effective"] is True

    # Mapping inputs are interpreted as migration states, not just version names.
    pending_migration = check_feature_readiness(
        migration_versions={
            "013_profiles": "pending",
            "014_domains": {"status": "applied"},
        },
        bootstrap={"profiles": True},
        evidence={"EV-05:gateway": _witness("subgateway-contract")},
        targets={"host": "gateway.example.invalid"},
        contract_tests={"subgateway_contract": {"passed": True}},
        flags={"subgateway": True},
    )
    assert pending_migration["features"]["subgateway"]["status"] == "BLOCKED"
    assert pending_migration["features"]["subgateway"]["missing_migrations"] == ["013_profiles"]

    # Feature flags do not erase or pause reconciliation/outbox work.
    assert result["reconciliation"] == {
        "unknown_payments": 1,
        "unknown_operations": 1,
        "pending_outbox": 2,
        "resume_required": True,
        "feature_flags_may_suppress_reconciliation": False,
    }


def test_reports_are_bound_to_build_scope_and_passed_test(tmp_path):
    import json
    from readiness_evidence import load_readiness_evidence

    commit = "a" * 40
    manifest = tmp_path / "manifest.json"

    def artifact(name, text):
        path = tmp_path / name
        data = text.encode()
        path.write_bytes(data)
        return {"file": name, "sha256": hashlib.sha256(data).hexdigest()}

    suite = artifact("suite.xml", '<testsuite><testcase classname="test_v52_bot_context"/></testsuite>')
    failed = artifact("failed.xml", "<testsuite><testcase><failure/></testcase></testsuite>")
    gateway = artifact("gateway.json", json.dumps({
        "commit": commit, "scope": "gateway", "status": "PASS",
        "observations": {"dns": True, "tls": True, "host": "example.invalid"},
    }))
    manifest.write_text(json.dumps({
        "commit": commit,
        "evidence": {"EV-01:suite": suite, "EV-05:gateway": gateway, "EV-05:bot_identity": gateway},
        "contracts": {"multibot_contract": suite, "subgateway_contract": failed},
    }))
    report = load_readiness_evidence(manifest, commit)
    assert set(report["evidence"]) == {"EV-01:suite", "EV-05:gateway"}
    assert report["contracts"] == {"multibot_contract": True}
    assert report["errors"] == {
        "EV-05:bot_identity": "report_build_or_scope_mismatch",
        "subgateway_contract": "invalid_or_failed_pytest_contract",
    }
    assert load_readiness_evidence(manifest, "b" * 40)["errors"] == {"manifest": "manifest_build_mismatch"}
    (tmp_path / "suite.xml").write_text("<testsuite/>")
    assert load_readiness_evidence(manifest, commit)["errors"]["EV-01:suite"] == "artifact_digest_mismatch"


def test_restore_and_bot_witnesses_require_the_selected_subject(tmp_path):
    path = tmp_path / "database-copy.sqlite"
    path.touch()
    evidence = {
        "EV-04:restore": {**_witness("restore"), "observations": {"source_sha256": "a" * 64}},
        "EV-05:bot_identity": {**_witness("getme"), "observations": {"bot_id": 9}},
    }
    common = dict(migration_versions=("006_bots", "007_access"), evidence=evidence,
                  bootstrap={"bots": True}, contract_tests={"multibot_contract": True},
                  flags={"multibot": True}, production_db_path=path)
    wrong = check_feature_readiness(**common, targets={"source_sha256": "b" * 64, "bot_id": 7})
    assert wrong["features"]["multibot"]["evidence_errors"] == {"EV-05:bot_identity": "bot_id_mismatch"}
    assert wrong["production_migration_gate"] == {"status": "BLOCKED", "reason": "source_sha256_mismatch"}
    right = check_feature_readiness(**common, targets={"source_sha256": "a" * 64, "bot_id": 9})
    assert right["features"]["multibot"]["status"] == "PASS"
    assert right["production_migration_gate"]["status"] == "PASS"
