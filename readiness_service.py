"""Independent, evidence-backed v5.2 feature readiness gates.

Read-only by design: never alter flags, financial state, UNKNOWN operations,
reconciliation state, or durable outbox rows.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

FEATURES = (
    "corefinance", "multipanel", "multibot", "subgateway",
    "digital", "support", "forums", "uuid_disconnect",
)

_FEATURE_CONTRACT = {
    "corefinance": {
        "migrations": ("008_orders", "009_finance", "010_payments", "011_operations"),
        "bootstrap": ("financial_edges",),
        "evidence": ("EV-01:suite",),
        "contracts": ("finance_acceptance",),
    },
    "multipanel": {
        "migrations": ("002_panels", "003_accounts"),
        "bootstrap": ("panels",),
        "evidence": ("EV-01:suite",),
        "contracts": ("multipanel_contract",),
    },
    "multibot": {
        "migrations": ("006_bots", "007_access"),
        "bootstrap": ("bots",),
        "evidence": ("EV-05:bot_identity",),
        "contracts": ("multibot_contract",),
    },
    "subgateway": {
        "migrations": ("013_profiles", "014_domains"),
        "bootstrap": ("profiles",),
        "evidence": ("EV-05:gateway",),
        "contracts": ("subgateway_contract",),
    },
    "digital": {
        "migrations": ("012_goods", "016_refunds_promos"),
        "bootstrap": ("digital_catalog",),
        "evidence": ("EV-01:suite",),
        "contracts": ("digital_contract",),
    },
    "support": {
        "migrations": ("015_support",),
        "bootstrap": ("support",),
        "evidence": ("EV-01:suite",),
        "contracts": ("support_contract",),
    },
    "forums": {
        "migrations": (),
        "bootstrap": ("forums",),
        "evidence": ("EV-05:bot_identity",),
        "contracts": ("forums_contract",),
    },
    "uuid_disconnect": {
        "migrations": ("011_operations",),
        "bootstrap": ("uuid_disconnect",),
        "evidence": ("EV-03:uuid_disconnect",),
        "contracts": ("uuid_disconnect_contract",),
    },
}

_SHA256 = re.compile(r"^[0-9a-f]{64}$")

#: Genuine entrypoint scenarios (SVC-26): readiness is not a test count.
#: Each scenario must be exercised through the real update/callback entry
#: with that role; direct handler calls do not satisfy the contract.
ENTRYPOINT_SCENARIOS = (
    {"id": "root_admin_home", "role": "admin", "entry": "command:/start+callback:v52:home:admin"},
    {"id": "rep_seller_home", "role": "rep", "entry": "command:/start+callback:v52:home:rep"},
    {"id": "end_user_buy_preview", "role": "user", "entry": "callback:v52:service"},
    {"id": "end_user_order_detail", "role": "user", "entry": "callback:v52:orders:<page>:<order>"},
    {"id": "disabled_menu_help", "role": "user", "entry": "callback:v52:featurehelp:service"},
    {"id": "gateway_health", "role": "operator", "entry": "http:GET /healthz"},
    {"id": "gateway_partial_failure", "role": "operator", "entry": "http:GET /s/<token> partial source failure -> 503"},
    {"id": "support_photo_root", "role": "admin", "entry": "photo:support_reply"},
)


def governance_status(recorded_head, actual_head):
    """SVC-25: docs/PR-body head must match the product head it describes."""
    recorded, actual = str(recorded_head or ""), str(actual_head or "")
    if not recorded or not actual:
        return {"status": "NOT_ASSESSED", "reason": "missing_head"}
    if recorded == actual:
        return {"status": "PASS", "reason": None}
    return {"status": "STALE", "reason": "recorded_head_differs_from_product_head",
            "recorded_head": recorded, "actual_head": actual}


def _evidence_is_valid(value: Any) -> bool:
    """Require an explicit verification assertion and a content digest."""
    if not isinstance(value, Mapping):
        return False
    digest = str(value.get("sha256") or "").lower()
    return value.get("verified") is True and bool(_SHA256.fullmatch(digest))


def _contract_passed(value: Any) -> bool:
    if value is True:
        return True
    return isinstance(value, Mapping) and value.get("passed") is True


def _normalise_migrations(values: Iterable[str] | Mapping[str, Any]) -> set[str]:
    if isinstance(values, Mapping):
        source = []
        for version, state in values.items():
            applied = state is True
            if isinstance(state, str):
                applied = state.strip().casefold() in {"applied", "complete", "completed"}
            elif isinstance(state, Mapping):
                applied = (
                    state.get("applied") is True
                    or str(state.get("status") or "").casefold()
                    in {"applied", "complete", "completed"}
                )
            if applied:
                source.append(version)
    else:
        source = values
    return {Path(str(value)).stem for value in source}


def check_feature_readiness(
    *,
    migration_versions: Iterable[str] | Mapping[str, Any] = (),
    bootstrap: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    contract_tests: Mapping[str, Any] | None = None,
    flags: Mapping[str, Any] | None = None,
    verifiers: Mapping[str, Any] | None = None,
    live_evidence: Mapping[str, Any] | None = None,
    production_db_path: str | Path | None = None,
    targets: Mapping[str, Any] | None = None,
    evidence_errors: Mapping[str, str] | None = None,
    unknown_payments: int = 0,
    unknown_operations: int = 0,
    pending_outbox: int = 0,
    entrypoint_evidence: Mapping[str, Any] | None = None,
    entrypoint_commit: str | None = None,
) -> dict[str, Any]:
    """Evaluate every feature independently and fail closed without valid evidence.

    A missing production database affects only the separate production migration
    gate. Reconciliation and outbox work remain actionable regardless of flags.
    """
    migrations = _normalise_migrations(migration_versions)
    bootstrap = bootstrap or {}
    evidence = evidence or {}
    contract_tests = contract_tests or {}
    flags = flags or {}
    verifiers = verifiers or {}
    targets = targets or {}
    evidence_errors = evidence_errors or {}
    target_fields = {
        "EV-05:bot_identity": ("bot_id",),
        "EV-05:gateway": ("host",),
        "EV-04:restore": ("source_sha256",),
        "EV-03:uuid_disconnect": ("panel_version", "xray_version"),
    }

    def evidence_reason(name):
        if name in evidence_errors:
            return evidence_errors[name]
        if not _evidence_is_valid(evidence.get(name)):
            return evidence_errors.get("manifest", "missing_evidence")
        for field in target_fields.get(name, ()):
            if not targets.get(field) or evidence[name].get("observations", {}).get(field) != targets[field]:
                return f"{field}_mismatch"
        return None

    feature_results: dict[str, dict[str, Any]] = {}
    for feature in FEATURES:
        requirements = _FEATURE_CONTRACT[feature]
        requested = flags.get(feature) is True
        missing_migrations = sorted(set(requirements["migrations"]) - migrations)
        missing_bootstrap = [
            name for name in requirements["bootstrap"] if bootstrap.get(name) is not True
        ]
        evidence_problems = {
            name: reason for name in requirements["evidence"] if (reason := evidence_reason(name))
        }
        missing_contracts = [
            name for name in requirements["contracts"]
            if not _contract_passed(contract_tests.get(name))
        ]

        if not requested:
            status, reasons = "DISABLED", ["feature_flag_disabled"]
        else:
            reasons = []
            if missing_migrations:
                reasons.append("missing_migrations")
            if missing_bootstrap:
                reasons.append("missing_bootstrap")
            if evidence_problems:
                reasons.append("missing_or_invalid_evidence")
            if missing_contracts:
                reasons.append("contract_tests_not_passed")
            status = "PASS" if not reasons else "BLOCKED"

        feature_results[feature] = {
            "status": status,
            "enabled_requested": requested,
            "enabled_effective": status == "PASS",
            "missing_migrations": missing_migrations,
            "missing_bootstrap": missing_bootstrap,
            "missing_evidence": sorted(evidence_problems),
            "evidence_errors": evidence_problems,
            "missing_contract_tests": missing_contracts,
            "reasons": reasons,
        }

    crypto_requested = flags.get("crypto") is True
    crypto_verified = verifiers.get("crypto") is True
    crypto_status = "PASS" if crypto_requested and crypto_verified else "DISABLED"
    crypto_reasons = [] if crypto_status == "PASS" else [
        "feature_flag_disabled" if not crypto_requested else "verifier_missing"
    ]

    if production_db_path is None:
        production_gate = {"status": "NOT_ASSESSED", "reason": "no_production_db_path"}
    else:
        reason = (evidence_reason("EV-04:restore") if Path(production_db_path).is_file()
                  else "production_database_missing")
        production_gate = {"status": "BLOCKED" if reason else "PASS", "reason": reason}

    # Missing/empty/unbound entrypoint evidence blocks certification. Each
    # scenario must carry verified testcase evidence bound to the exact
    # commit and a hashed artifact; bare booleans are not evidence. This
    # gate never suppresses unrelated menus or accepted-order workers:
    # reconciliation resume_required below stays independent of it.
    def _entrypoint_ok(scenario_id):
        value = (entrypoint_evidence or {}).get(scenario_id)
        return (isinstance(value, Mapping) and value.get("verified") is True
                and bool(entrypoint_commit)
                and value.get("commit") == entrypoint_commit
                and bool(_SHA256.fullmatch(str(value.get("sha256") or "").lower()))
                and bool(str(value.get("testcase") or "").strip()))
    missing = [item["id"] for item in ENTRYPOINT_SCENARIOS
               if not _entrypoint_ok(item["id"])]
    entrypoint_gate = {"status": "PASS" if not missing else "BLOCKED",
                       "reason": None if not missing else (
                           "no_entrypoint_evidence" if not entrypoint_evidence
                           else "entrypoint_evidence_unbound_or_missing"),
                       "scenarios": [item["id"] for item in ENTRYPOINT_SCENARIOS],
                       "missing": missing,
                       "commit": entrypoint_commit}
    payment_count = max(0, int(unknown_payments))
    unknown_count = max(0, int(unknown_operations))
    outbox_count = max(0, int(pending_outbox))
    return {
        "features": feature_results,
        "rails": {
            "crypto": {
                "status": crypto_status,
                "enabled_requested": crypto_requested,
                "enabled_effective": crypto_status == "PASS",
                "reasons": crypto_reasons,
            }
        },
        "production_migration_gate": production_gate,
        "reconciliation": {
            "unknown_payments": payment_count,
            "unknown_operations": unknown_count,
            "pending_outbox": outbox_count,
            "resume_required": bool(payment_count or unknown_count or outbox_count),
            "feature_flags_may_suppress_reconciliation": False,
        },
        "entrypoint_gate": entrypoint_gate,
        "test_count_is_not_acceptance": True,
        "overall_status": (
            "BLOCKED"
            if any(item["status"] == "BLOCKED" for item in feature_results.values())
            or entrypoint_gate["status"] != "PASS"
            else "READY"
        ),
    }


__all__ = ["FEATURES", "check_feature_readiness", "ENTRYPOINT_SCENARIOS",
           "governance_status"]


def deployment_readiness(conn, *, manifest_path, commit, targets=None):
    """Evaluate the deployed build against its migration registry and selected bot."""
    from readiness_evidence import load_readiness_evidence

    reports = load_readiness_evidence(manifest_path, commit, minimum_tests=502)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")] if "schema_migrations" in tables else []
    primary = None
    if "bot_registry" in tables:
        primary = conn.execute("SELECT bot_id FROM bot_registry WHERE is_primary=1 AND status='active'").fetchone()
    primary_id = primary[0] if primary else None
    financial = conn.execute(
        "SELECT 1 FROM system_settings AS cutoff JOIN system_settings AS admission "
        "ON admission.key='v52.bootstrap.financial_admission' "
        "WHERE cutoff.key='v52.bootstrap.financial_cutoff' AND json_valid(cutoff.value) "
        "AND json_extract(cutoff.value,'$.cutoff_id')=admission.value"
    ).fetchone() if "system_settings" in tables else None
    default_panel = conn.execute("SELECT 1 FROM panels WHERE is_default=1").fetchone() if "panels" in tables else None
    return check_feature_readiness(
        migration_versions=versions,
        bootstrap={
            "financial_edges": financial is not None,
            "panels": {"panels", "panel_counters", "panel_rep_assignments"} <= tables,
            "bots": primary is not None,
            "profiles": primary is not None and "subscription_profiles" in tables,
            "digital_catalog": {"digital_products", "digital_inventory"} <= tables,
            "support": "support_tickets" in tables,
            "forums": primary is not None,
            "uuid_disconnect": default_panel is not None,
        },
        evidence=reports["evidence"], evidence_errors=reports["errors"],
        contract_tests=reports["contracts"], flags=dict.fromkeys(FEATURES, True),
        targets={**(targets or {}), "bot_id": primary_id},
        entrypoint_evidence=reports.get("entrypoints") or None,
        entrypoint_commit=commit,
    )
