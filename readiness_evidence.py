"""Read release evidence supplied by the operator or CI for one exact build."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from xml.etree import ElementTree


EVIDENCE_SCOPES = {
    "EV-01": ("suite",),
    "EV-02": ("smart_rollover",),
    "EV-03": ("uuid_disconnect",),
    "EV-04": ("restore",),
    "EV-05": ("bot_identity", "gateway", "payment_verifier"),
}

CONTRACT_MODULES = {
    "finance_acceptance": "test_v52_acceptance_finance",
    "multipanel_contract": "test_v52_panel_policy_ui",
    "multibot_contract": "test_v52_bot_context",
    "subgateway_contract": "test_v52_gateway_http",
    "digital_contract": "test_v52_goods_delivery",
    "support_contract": "test_v52_support",
    "forums_contract": "test_v52_forum",
    "uuid_disconnect_contract": "test_v52_dispatch",
}
_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _read_report(directory, entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
        raise ValueError("missing_artifact")
    path = (directory / entry["file"]).resolve()
    if not path.is_relative_to(directory) or not path.is_file():
        raise ValueError("missing_artifact")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != entry.get("sha256"):
        raise ValueError("artifact_digest_mismatch")
    return data


def _pytest_passed(data, module=None, *, minimum=1):
    tree = ElementTree.fromstring(data)
    if tree.tag not in {"testsuite", "testsuites"}:
        return False
    tests = list(tree.iter("testcase"))
    if any(case.find("failure") is not None or case.find("error") is not None for case in tests):
        return False
    passed = [case for case in tests if case.find("skipped") is None]
    if len(passed) < minimum:
        return False
    return module is None or any(case.get("classname", "").split(".")[-1] == module for case in passed)


def _observations_valid(scope, observed):
    if not isinstance(observed, dict):
        return False
    checks = {
        "smart_rollover": ("renew_client", "parse", "pool"),
        "uuid_disconnect": ("credential_rotated", "existing_session_ended"),
        "restore": ("encrypted_restore", "balances_matched", "relationships_matched"),
        "bot_identity": ("get_me",),
        "gateway": ("dns", "tls"),
        "payment_verifier": ("verified_transaction",),
    }
    if not all(observed.get(name) is True for name in checks[scope]):
        return False
    if scope == "restore":
        return bool(_SHA.fullmatch(str(observed.get("source_sha256", ""))))
    if scope == "bot_identity":
        return type(observed.get("bot_id")) is int and observed["bot_id"] > 0
    if scope == "gateway":
        return bool(observed.get("host"))
    if scope == "payment_verifier":
        return bool(observed.get("rail"))
    if scope == "uuid_disconnect":
        return bool(observed.get("panel_version") and observed.get("xray_version"))
    return True


def load_readiness_evidence(path, commit, *, minimum_tests=1):
    """Hash referenced artifacts and inspect their contents before accepting a claim."""
    result = {"evidence": {}, "contracts": {}, "errors": {}}
    errors = result["errors"]
    if not path:
        errors["manifest"] = "missing_manifest"
        return result
    try:
        file = Path(path).resolve()
        manifest = json.loads(file.read_bytes())
        if not _COMMIT.fullmatch(str(commit or "")) or manifest.get("commit") != commit:
            raise ValueError("manifest_build_mismatch")
        evidence = manifest.get("evidence", {})
        contracts = manifest.get("contracts", {})
        if not isinstance(evidence, dict) or not isinstance(contracts, dict):
            raise ValueError("invalid_manifest")
    except (OSError, ValueError, AttributeError) as exc:
        errors["manifest"] = str(exc) if str(exc) == "manifest_build_mismatch" else "unreadable_or_invalid_manifest"
        return result

    for ev_id, scopes in EVIDENCE_SCOPES.items():
        for scope in scopes:
            name = f"{ev_id}:{scope}"
            entry = evidence.get(name)
            if entry is None:
                continue
            try:
                data = _read_report(file.parent, entry)
                if scope == "suite":
                    if not _pytest_passed(data, minimum=minimum_tests):
                        raise ValueError("pytest_not_passed")
                    observations = {}
                else:
                    report = json.loads(data)
                    observations = report.get("observations")
                    if report.get("commit") != commit or report.get("scope") != scope:
                        raise ValueError("report_build_or_scope_mismatch")
                    if report.get("status") != "PASS" or not _observations_valid(scope, observations):
                        raise ValueError("incomplete_observations")
                result["evidence"][name] = {"verified": True, "sha256": entry["sha256"], "observations": observations}
            except (OSError, ValueError, AttributeError, ElementTree.ParseError) as exc:
                reason = str(exc)
                allowed = {"artifact_digest_mismatch", "missing_artifact", "pytest_not_passed",
                           "report_build_or_scope_mismatch", "incomplete_observations"}
                errors[name] = reason if reason in allowed else "invalid_artifact"

    for name, module in CONTRACT_MODULES.items():
        entry = contracts.get(name)
        if entry is None:
            continue
        try:
            if not _pytest_passed(_read_report(file.parent, entry), module):
                raise ValueError("contract_not_passed")
            result["contracts"][name] = True
        except (OSError, ValueError, ElementTree.ParseError):
            errors[name] = "invalid_or_failed_pytest_contract"
    return result
