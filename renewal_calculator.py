"""Canonical W06.4 renewal-calculator import surface.

The implementation is shared with the XUI adapter under services.
"""
from services.renewal_calculator import (
    RenewalCalculationError,
    calculate_addon,
    calculate_renewal,
)

__all__ = ["RenewalCalculationError", "calculate_renewal", "calculate_addon"]


def apply_start_policy(target, policy, days):
    if policy == "immediate":
        return
    if (policy != "first_usage" or target.get("method") != "reset_volume_time"
            or type(days) is not int or not 1 <= days <= 3650):
        raise RenewalCalculationError("invalid plan start policy")
    target.update(time_mode="on_hold", expires_at=None, on_hold_expiry_ms=-days * 86400000)
