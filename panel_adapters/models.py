"""Canonical, immutable panel data models and explicit unit conversion."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

QuotaMode = Literal["finite", "unlimited", "unknown"]
TimeMode = Literal["dated", "unlimited", "on_hold", "unknown"]


@dataclass(frozen=True, slots=True)
class CanonicalClient:
    ref: tuple[int, int, str]
    enabled: bool | None
    quota_mode: QuotaMode
    quota_bytes: int | None
    used_bytes: int | None
    time_mode: TimeMode
    expires_at: int | None
    first_connected_at: int | None
    last_connected_at: int | None
    client_app: str | None
    subscription_id: str | None = field(repr=False)
    credential_revision: str | None = field(repr=False)
    observed_at: int = 0
    adapter_revision: str = ""
    on_hold_expiry_ms: int | None = None


@dataclass(frozen=True, slots=True)
class NodeConfig:
    node_key: str
    label: str
    protocol: str
    uri: str = field(repr=False)


class ClientCreateSpec(TypedDict):
    operation_id: str
    email: str
    quota_mode: Literal["finite", "unlimited"]
    quota_bytes: int | None
    duration_seconds: int
    on_first_connect: bool
    inbound_ids: tuple[int, ...]
    comment: str
    candidate_credentials: dict[str, Any]
    expires_at: NotRequired[int]


def normalize_volume(value: Any, *, zero_is_unlimited: bool = False) -> tuple[QuotaMode, int | None]:
    """Normalize a byte-valued 3X-UI totalGB wire field without guessing."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return "unknown", None
    if value == 0:
        return ("unlimited", None) if zero_is_unlimited else ("unknown", None)
    return "finite", value


def normalize_expiry(expiry_ms: Any, *, zero_is_unlimited: bool = False) -> tuple[TimeMode, int | None]:
    """Convert legacy panel milliseconds to UTC epoch seconds explicitly."""
    if isinstance(expiry_ms, bool) or not isinstance(expiry_ms, int):
        return "unknown", None
    if expiry_ms < 0:
        return "on_hold", None
    if expiry_ms == 0:
        return ("unlimited", None) if zero_is_unlimited else ("unknown", None)
    return "dated", expiry_ms // 1000


def expiry_seconds_to_panel_ms(expires_at: int | None) -> int:
    """Convert UTC epoch seconds to the panel's millisecond integer field."""
    if expires_at is None:
        return 0
    if isinstance(expires_at, bool) or not isinstance(expires_at, int) or expires_at <= 0:
        raise ValueError("expires_at must be a positive UTC epoch-second integer or None")
    return expires_at * 1000


# Exact reviewed tags only. The contract value is also a bounded journal field.
SUPPORTED_PANEL_VERSION = "3.13.5"
PARTIAL_UPDATES = {"3.13.0": "partial_3_13_0", SUPPORTED_PANEL_VERSION: "partial_3_13_5"}
LEGACY_LIMITED_PANEL_VERSIONS = frozenset({"3.11.0"})
LEGACY_UPDATE = "legacy_3_11_0"
UPDATE_CONTRACTS = frozenset((*PARTIAL_UPDATES.values(), LEGACY_UPDATE))


def panel_version_support(version, *, multi_node: bool | None = False) -> dict:
    """Resolve authenticated panelVersion, never Xray, a range or a suffix match."""
    import re
    text = version.strip() if isinstance(version, str) else ""
    match = re.fullmatch(r"[vV]?([0-9]+[.][0-9]+[.][0-9]+)([-+].+)?", text)
    normalized = match[1] if match and not match[2] else None
    contract = PARTIAL_UPDATES.get(normalized)
    if contract:
        support, reason = "supported", ""
    elif normalized in LEGACY_LIMITED_PANEL_VERSIONS:
        if multi_node is False:
            contract = LEGACY_UPDATE
            support, reason = "legacy_limited_independent_only", "independent only; exact read-back required"
        elif multi_node is True:
            support, reason = "unsupported_multi_node", "legacy updates cannot acknowledge node application"
        else:
            support, reason = "unknown_needs_review", "legacy topology not verified"
    elif match:
        support, reason = "unsupported_needs_review", "panel release has no reviewed update contract"
    else:
        support, reason = "unknown_needs_review", "panel version unavailable or malformed"
    return {"version": normalized, "support": support, "contract": contract,
            "mutations_allowed": contract is not None, "reason": reason}


def supports_first_usage(status):
    # Reviewed delayedExpiry and inbound_traffic.adjustTraffics, not a version range.
    version = panel_version_support(getattr(status, "panel_version", None))["version"]
    return (getattr(status, "reachable", False) is True
            and version in {"3.13.0", "3.13.5"}
            and getattr(status, "update_contract", None) == PARTIAL_UPDATES[version])


async def check_plan_start(adapter, plan):
    policy = dict(plan).get("start_policy", "immediate")
    if policy == "immediate":
        return policy
    try:
        status = await adapter.verify_connection()
    except (OSError, RuntimeError) as exc:
        raise ValueError("نسخهٔ پنل برای آغاز از اولین مصرف تأیید نشد.") from exc
    if policy != "first_usage" or not supports_first_usage(status):
        raise ValueError("آغاز از اولین مصرف فقط روی پنل تأییدشدهٔ 3.13.0 یا 3.13.5 امکان دارد.")
    return policy
