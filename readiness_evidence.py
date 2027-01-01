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
# Required testcase name fragments per contract module (SVC-44). Empty means
# "at least one unskipped testcase in exactly this module".
CONTRACT_TESTCASES = {module: () for module in CONTRACT_MODULES.values()}
#: Entrypoint readiness is bound to exact passed testcases in a hashed JUnit
#: artifact for the exact manifest commit. Bare booleans never certify.
ENTRYPOINT_TESTCASES = {
    "root_admin_home": ("test_cp0166_entrypoints", "test_entrypoint_root_admin_home"),
    "rep_seller_home": ("test_cp0166_entrypoints", "test_entrypoint_rep_seller_home"),
    "end_user_buy_preview": ("test_v52_bridge_user", "test_scoped_service_catalog_has_no_wallet_intent"),
    "end_user_order_detail": ("test_v52_bridge_user", "test_order_history_from_actual_portal_when_intake_is_closed"),
    "disabled_menu_help": ("test_v52_bridge_user", "test_service_four_states_preserve_draft_until_eligible"),
    "gateway_health": ("test_cp0166_runtime_ui", "test_gateway_health_and_ready_endpoints"),
    "gateway_partial_failure": ("test_cp0166_runtime_ui", "test_gateway_partial_failure_is_retryable_503"),
    "support_photo_root": ("test_cp0166_runtime_ui", "test_support_photo_decision_root_and_document"),
}
_SHA = re.compile(r"[0-9a-f]{64}")
_SENSITIVE_KEY = re.compile(
    r"(secret|token|password|credential|sub_?id|uuid|api_?key|private|cookie|authorization)",
    re.IGNORECASE)
_SECRET_VALUE = re.compile(
    r"(https?://\S+|vless://\S+|vmess://\S+|trojan://\S+|ss://\S+|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"\b[A-Za-z0-9_-]{32,}\b|\b\d{8,}:[A-Za-z0-9_-]{20,}\b)",
    re.IGNORECASE)
# Keys whose plain values are safe evidence facts (never credentials).
_SAFE_EVIDENCE_KEYS = {"host", "bot_id", "rail", "panel_version", "xray_version",
                       "source_sha256", "status", "scope", "commit", "outcome",
                       "state", "attempts", "delivery_id", "order_id"}


def redact_evidence(value, *, _key=""):
    """SVC-21: recursive key+value redaction for persisted evidence.

    Sensitive keys are dropped to a marker; string values under any key are
    scanned for URLs, subscription links, UUIDs and token-shaped strings.
    The operation worker must store evidence only through this function
    (parent wiring); readiness observations are redacted on load as well.
    """
    if _SENSITIVE_KEY.search(str(_key)):
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): redact_evidence(v, _key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_evidence(item, _key=_key) for item in value]
    if isinstance(value, str):
        if _key in _SAFE_EVIDENCE_KEYS and "://" not in value:
            return value
        return _SECRET_VALUE.sub("[redacted]", value)
    return value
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
    if module is None:
        return True
    module_cases = [case for case in tests
                    if case.get("classname", "").split(".")[-1] == module]
    # SVC-44: a contract is proven only by its own testcases, all present and
    # none skipped; one aggregate suite report cannot vouch for every contract.
    if not module_cases:
        return False
    if any(case.find("skipped") is not None for case in module_cases):
        return False
    required = CONTRACT_TESTCASES.get(module, ())
    names = {str(case.get("name") or "") for case in module_cases}
    return all(any(req in name for name in names) for req in required)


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
    result = {"evidence": {}, "contracts": {}, "errors": {}, "entrypoints": {}}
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
                result["evidence"][name] = {"verified": True, "sha256": entry["sha256"],
                                            "observations": redact_evidence(observations)}
            except (OSError, ValueError, AttributeError, ElementTree.ParseError) as exc:
                reason = str(exc)
                allowed = {"artifact_digest_mismatch", "missing_artifact", "pytest_not_passed",
                           "report_build_or_scope_mismatch", "incomplete_observations"}
                errors[name] = reason if reason in allowed else "invalid_artifact"

    entrypoints = manifest.get("entrypoints")
    if entrypoints is not None:
        try:
            if not isinstance(entrypoints, dict) or entrypoints.get("commit") != commit:
                raise ValueError("entrypoint_evidence_unbound")
            data = _read_report(file.parent, entrypoints)
            tree = ElementTree.fromstring(data)
            if tree.tag not in {"testsuite", "testsuites"}:
                raise ValueError("entrypoint_artifact_invalid")
            cases = list(tree.iter("testcase"))
            if any(c.find("failure") is not None or c.find("error") is not None for c in cases):
                raise ValueError("entrypoint_artifact_failed")
            for scenario, (module, testcase) in ENTRYPOINT_TESTCASES.items():
                matches = [c for c in cases
                           if c.get("classname", "").split(".")[-1] == module
                           and (str(c.get("name") or "").split("[")[0] == testcase
                                or str(c.get("name") or "").startswith(testcase + "-"))]
                if matches and all(c.find("skipped") is None for c in matches):
                    result["entrypoints"][scenario] = {
                        "verified": True, "commit": commit,
                        "sha256": entrypoints["sha256"],
                        "testcase": f"{module}::{testcase}"}
            if len(result["entrypoints"]) != len(ENTRYPOINT_TESTCASES):
                errors["entrypoints"] = "entrypoint_testcases_missing"
        except (OSError, ValueError, AttributeError, ElementTree.ParseError) as exc:
            reason = str(exc)
            errors["entrypoints"] = reason if reason.startswith("entrypoint_") or reason in {
                "artifact_digest_mismatch", "missing_artifact"} else "entrypoint_artifact_invalid"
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
