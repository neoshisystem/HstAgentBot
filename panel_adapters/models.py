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


#: The 3x-ui version this adapter's contract is bound to (SVC-41).  Older
#: versions are never claimed universally compatible: 3.11.x is demonstrably
#: compatible only for independent (non-node) panels, where the missing
#: node-ack fields are compensated by exact read-back.
SUPPORTED_PANEL_VERSION = "3.13.0"
LEGACY_LIMITED_PANEL_VERSIONS = frozenset({"3.11.0"})


def panel_version_support(version, *, multi_node: bool = False) -> dict:
    """Classify a reported panel version against the bound contract."""
    import re as _re
    text = str(version or "").strip().lstrip("vV")
    match = _re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", text)
    if not match:
        return {"version": text or None, "support": "unknown_needs_review",
                "mutations_allowed": False,
                "reason": "panel version is unknown or unparseable"}
    normalized = ".".join(match.groups())
    if normalized == SUPPORTED_PANEL_VERSION:
        return {"version": normalized, "support": "supported",
                "mutations_allowed": True, "reason": ""}
    if normalized in LEGACY_LIMITED_PANEL_VERSIONS and not multi_node:
        return {"version": normalized, "support": "legacy_limited_independent_only",
                "mutations_allowed": True,
                "reason": "3.11.0 has no node ack; independent panels only, exact read-back required"}
    if normalized in LEGACY_LIMITED_PANEL_VERSIONS:
        return {"version": normalized, "support": "unsupported_multi_node",
                "mutations_allowed": False,
                "reason": "3.11.0 cannot acknowledge node application; upgrade to 3.13.0"}
    return {"version": normalized, "support": "unsupported_needs_review",
            "mutations_allowed": False,
            "reason": f"only {SUPPORTED_PANEL_VERSION} is bound; this version is not verified"}
