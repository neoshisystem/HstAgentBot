"""Exact, public effect fields shared by the panel bridge and reconciliation."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from panel_adapters.models import CanonicalClient, UPDATE_CONTRACTS


_GIB = 1024**3


def version_guidance(reason, *, admin=False):
    if reason == "panel_version_unavailable":
        return "تغییری ارسال نشد. خواندن نسخه یا ساختار پنل ممکن نبود. کمی بعد دوباره بررسی کنید."
    if reason in ("unsupported_panel_version", "legacy_scope_unverified"):
        return ("تغییری ارسال نشد. نسخه یا ساختار پنل برای این عملیات پشتیبانی نمی‌شود. "
                + ("نسخه و اتصال نودهای پنل را بررسی کنید." if admin else
                   "با پشتیبانی تماس بگیرید و تا بررسی مدیر دوباره اقدام نکنید."))
    return None


def mutation_receipt(evidence):
    """Persist only bounded transport facts, independently of effect proof."""
    allowed = {
        "contract": UPDATE_CONTRACTS,
        "ack": {"accepted", "bad_envelope", "bad_success_flag", "http_rejected",
                "inbound_rejected", "rejected_without_reason", "rejected_unspecified",
                "transport_error", "bulk_incomplete", "invalid_sub", "duplicate_sub", "invalid_json_type"},
        "stage": {"version", "scope", "pre_read", "update", "readback", "readback_malformed",
                  "client_readback", "client_readback_malformed", "inbound_readback",
                  "enable_pre_read", "enable_write", "enable_readback", "enable_readback_mapping"},
    }
    receipt = {k: evidence[k] for k, choices in allowed.items()
               if isinstance(evidence.get(k), str) and evidence[k] in choices}
    for key in ("http_status", "read_status"):
        if type(evidence.get(key)) is int and 100 <= evidence[key] <= 599:
            receipt[key] = evidence[key]
    if evidence.get("node_results"):
        from operation_service import sanitize_node_results
        nodes = sanitize_node_results(evidence["node_results"])
        if nodes:
            receipt["node_results"] = nodes[:100]
        if evidence.get("nodes_truncated") is True or len(nodes) > 100:
            receipt["nodes_truncated"] = True
    return receipt


def node_application_unverified(evidence):
    """Recognize the explicit, sanitized adapter marker even after persistence."""
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except (ValueError, TypeError):
            return False
    return isinstance(evidence, Mapping) and evidence.get("node_apply_unverified") is True


def account_binding(conn, account_id, panel_id):
    row = conn.execute("SELECT * FROM accounts WHERE id=? AND panel_id=? AND deleted_at IS NULL",
                       (account_id, panel_id)).fetchone()
    panel = conn.execute("SELECT * FROM panels WHERE id=?", (panel_id,)).fetchone()
    if row is None or panel is None:
        return None
    values = [row[key] for key in ("id", "panel_id", "email", "revision", "acl_revision") if key in row.keys()]
    values.extend(panel[key] for key in ("revision", "panel_type", "lifecycle") if key in panel.keys())
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def exact_effect(target, observed):
    """Return only sealed target fields that are verified by the observation."""
    if not isinstance(target, Mapping) or not target or not isinstance(observed, Mapping):
        return None
    for key, expected in target.items():
        if key not in observed or type(observed[key]) is not type(expected) or observed[key] != expected:
            return None
    return {key: observed[key] for key in target}


def client_effect(client, *, account_id, panel_id, identifier):
    """Project a native lookup only after matching the exact account identity."""
    if not isinstance(client, CanonicalClient) or type(account_id) is not int or account_id <= 0:
        return None
    ref = client.ref
    if (not isinstance(ref, tuple) or len(ref) != 3 or any(type(value) is not int for value in ref[:2])
            or ref[:2] != (account_id, panel_id)
            or not isinstance(ref[2], str) or ref[2].casefold() != identifier.casefold()):
        return None
    actual = {}
    if type(client.enabled) is bool:
        actual.update(enabled=client.enabled, enable=int(client.enabled))
    if type(client.used_bytes) is int and client.used_bytes >= 0:
        actual["used_bytes"] = client.used_bytes
    if client.quota_mode == "unlimited" and client.quota_bytes is None:
        actual.update(quota_mode="unlimited", quota_bytes=None, total_gb=0)
    elif client.quota_mode == "finite" and type(client.quota_bytes) is int and client.quota_bytes > 0:
        actual.update(quota_mode="finite", quota_bytes=client.quota_bytes)
        if client.quota_bytes % _GIB == 0:
            actual["total_gb"] = client.quota_bytes // _GIB
    if client.time_mode == "unlimited" and client.expires_at is None:
        actual.update(time_mode="unlimited", expires_at=None, expiry_time=0)
    elif client.time_mode == "dated" and type(client.expires_at) is int and client.expires_at > 0:
        actual.update(time_mode="dated", expires_at=client.expires_at, expiry_time=client.expires_at * 1000)
    elif client.time_mode == "on_hold" and client.expires_at is None:
        actual.update(time_mode="on_hold", expires_at=None)
        if type(client.on_hold_expiry_ms) is int and client.on_hold_expiry_ms < 0:
            actual.update(on_hold_expiry_ms=client.on_hold_expiry_ms, expiry_time=client.on_hold_expiry_ms)
    return actual


def account_projection(effect, observation=None):
    """Map only verified target values into the local account representation."""
    mapping = {key: effect[key] for key in ("total_gb", "expiry_time", "enable") if key in effect}
    quota = effect.get("quota_bytes")
    if "quota_bytes" in effect and (quota is None or type(quota) is int and quota > 0):
        mapping.setdefault("total_gb", (quota or 0) / _GIB)
    expires = effect.get("expires_at")
    if type(expires) is int and expires > 0:
        mapping.setdefault("expiry_time", expires * 1000)
    elif expires is None and effect.get("time_mode") in {"unlimited", "on_hold"}:
        # A null timestamp has different meanings for unlimited and on hold.
        expiry = (observation or effect).get("expiry_time")
        if effect["time_mode"] == "unlimited":
            mapping.setdefault("expiry_time", 0)
        elif type(expiry) is int and expiry < 0:
            mapping.setdefault("expiry_time", expiry)
    if type(effect.get("on_hold_expiry_ms")) is int and effect["on_hold_expiry_ms"] < 0:
        mapping.setdefault("expiry_time", effect["on_hold_expiry_ms"])
    if type(effect.get("enabled")) is bool:
        mapping.setdefault("enable", effect["enabled"])
    return mapping
