"""Offline eligibility rules for v5.2 panel and plan sales."""

from __future__ import annotations

import sqlite3

_ALLOWED_ACTOR_TYPES = {"end_user", "rep"}

#: Protocols a newly sold UUID client can actually be delivered on.  This is
#: the single sellable-protocol contract shared by catalogue, picker and
#: provisioning; other enabled inbounds may exist for existing clients but a
#: new v5.2 sale must never silently land on one.
SELLABLE_PROTOCOLS = frozenset({"vless", "vmess"})
XUI_PANEL_TYPES = frozenset({"3x-ui", "3xui", "xui"})
MANUAL_PANEL_TYPES = frozenset({"manual", "manual-pool", "pool"})
#: Username strategies that cannot mint a fresh client at sale time.  Pool
#: panels are served by the pre-allocated/manual flow, custom names need an
#: operator-supplied name; neither is a v5.2 catalogue sale.
NON_MINTING_STRATEGIES = frozenset({"pool_preallocated", "custom_username"})

_LIFECYCLE_ALIASES = {"capacity": "sold_out"}


def lifecycle_policy(lifecycle, *, is_hidden=False) -> dict:
    """Canonical panel lifecycle policy (SVC-30).

    Stored values are ``active|capacity|drain|maintenance`` plus the separate
    ``is_hidden`` flag; display values are
    ``active|sold_out|hidden|drain|maintenance``.  ``capacity`` is the stored
    spelling of ``sold_out``.  Sold-out and hidden close *new* sales only:
    renewing an existing service stays open.  Drain/maintenance close both,
    including when the panel is also hidden.  Unknown values fail closed.
    """
    raw = str(lifecycle or "").strip().lower()
    underlying = _LIFECYCLE_ALIASES.get(raw, raw)
    hidden = bool(is_hidden) or raw == "hidden"
    if raw == "hidden":
        # A directly stored "hidden" carries no underlying state; treat the
        # underlying service state as active so existing clients can renew.
        underlying = "active"
    known = underlying in {"active", "sold_out", "drain", "maintenance"}
    state = "hidden" if hidden and known else (underlying if known else "unknown")
    return {
        "state": state,
        "underlying": underlying if known else "unknown",
        "is_hidden": hidden,
        "known": known,
        "new_sales": known and underlying == "active" and not hidden,
        "renewals": known and underlying in {"active", "sold_out"},
        "visible_in_catalogue": known and underlying == "active" and not hidden,
        "draining": underlying == "drain",
        "maintenance": underlying == "maintenance",
    }


def panel_type_support(panel_type, username_strategy=None) -> dict:
    """Whether a panel type can serve a new sale, and if not, why/how (SVC-29).

    Unsupported types stay visible-but-disabled with a reason and the way to
    proceed instead of dead-end buttons.  Manual/pool keeps its existing
    pre-allocated flow; it is simply not a mint-at-sale catalogue panel.
    """
    kind = str(panel_type or "").strip().lower().replace("_", "-")
    strategy = str(username_strategy or "").strip().lower()
    if kind in XUI_PANEL_TYPES:
        if strategy in NON_MINTING_STRATEGIES:
            return {"panel_type": kind, "supported": False, "mode": "pool_or_custom_name",
                    "reason_fa": "این پنل با استخر پیش‌تخصیص یا نام دلخواه کار می‌کند و فروش کاتالوگی تازه روی آن ساخته نمی‌شود.",
                    "how_fa": "از جریان موجود استخر/تخصیص دستی استفاده کنید، یا الگوی نام‌گذاری خودکار را انتخاب کنید."}
        return {"panel_type": kind, "supported": True, "mode": "xui_mint",
                "reason_fa": "", "how_fa": ""}
    if kind in MANUAL_PANEL_TYPES:
        return {"panel_type": kind, "supported": False, "mode": "manual_pool",
                "reason_fa": "پنل دستی از استخر حساب‌های ازپیش‌ساخته تخصیص می‌دهد و در خرید کاتالوگی تازه ساخته نمی‌شود.",
                "how_fa": "حساب‌ها را در استخر دستی وارد کنید تا از جریان موجود تخصیص داده شوند، یا پنل 3X-UI نسخهٔ 3.13.0 اضافه کنید."}
    return {"panel_type": kind or "unknown", "supported": False, "mode": "unsupported",
            "reason_fa": "درایور این نوع پنل در این نسخه آمادهٔ فروش نیست و فعال‌سازی آن ممکن نیست.",
            "how_fa": "پنل 3X-UI نسخهٔ 3.13.0 یا پنل دستی/استخر اضافه کنید؛ این رکورد برای مراجعه نگه داشته می‌شود."}


def _columns(conn, table: str) -> set:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return set()


def _row_value(row, key, default=None):
    if row is None:
        return default
    try:
        keys = row.keys()
    except Exception:
        return default
    return row[key] if key in keys else default


def _actor_type(value: str) -> str:
    value = str(value or "").strip().lower()
    if value in {"representative", "reseller"}:
        value = "rep"
    if value not in _ALLOWED_ACTOR_TYPES:
        raise ValueError("actor_type must be end_user or rep")
    return value


def _panel(conn: sqlite3.Connection, panel_id: int):
    if isinstance(panel_id, bool) or not isinstance(panel_id, int) or panel_id <= 0:
        raise ValueError("panel_id must be a positive integer")
    return conn.execute("SELECT * FROM panels WHERE id=?", (panel_id,)).fetchone()


def _tier_rank(conn, actor_type, *, rep_id, actor_tier, tier_rank):
    if tier_rank is not None:
        if isinstance(tier_rank, bool) or not isinstance(tier_rank, int) or tier_rank < 0:
            raise ValueError("tier_rank must be a non-negative integer")
        return tier_rank
    tier = actor_tier
    if tier is None and actor_type == "rep" and rep_id is not None:
        row = conn.execute("SELECT tier FROM representatives WHERE id=?", (rep_id,)).fetchone()
        if row is None:
            return -1
        tier = row["tier"]
    if tier is None:
        return 0
    row = conn.execute(
        "SELECT rank FROM tier_policies WHERE actor_type=? AND tier_code=?",
        (actor_type, str(tier)),
    ).fetchone()
    return int(row["rank"]) if row is not None else -1


def _rep_assignment(conn, panel_id: int, rep_id: int | None) -> tuple[bool, bool]:
    """Return (denied, allowed) after applying ancestor assignments."""
    if rep_id is None:
        return False, False
    chain: list[tuple[int, bool]] = []
    seen: set[int] = set()
    current: int | None = rep_id
    direct = True
    while current is not None:
        if current in seen:
            return True, False
        seen.add(current)
        row = conn.execute(
            "SELECT id,parent_rep_id FROM representatives WHERE id=?", (current,)
        ).fetchone()
        if row is None:
            return True, False
        chain.append((current, direct))
        parent = row["parent_rep_id"]
        current = int(parent) if parent is not None else None
        direct = False
    denied = False
    allowed = False
    for ancestor_id, is_direct in chain:
        assignment = conn.execute(
            "SELECT effect,include_sub_reps FROM panel_rep_assignments "
            "WHERE panel_id=? AND rep_id=?",
            (panel_id, ancestor_id),
        ).fetchone()
        if assignment is None:
            continue
        if not (is_direct or bool(assignment["include_sub_reps"])):
            continue
        if str(assignment["effect"]) == "deny":
            denied = True
        elif str(assignment["effect"]) == "allow":
            allowed = True
    return denied, allowed


def _capability_allowed(
    conn, panel, actor_type, *, rep_id, actor_tier, tier_rank
) -> bool:
    if panel is None:
        return False
    capability = "for_reps" if actor_type == "rep" else "for_end_users"
    if not bool(panel[capability]):
        return False
    access_type = str(panel["access_type"] or "public")
    if access_type == "tier_restricted":
        rank = _tier_rank(
            conn, actor_type, rep_id=rep_id, actor_tier=actor_tier, tier_rank=tier_rank
        )
        minimum = int(panel["min_rep_rank"] if actor_type == "rep" else panel["min_user_rank"])
        if rank < minimum:
            return False
    elif access_type not in {"public", "private"}:
        return False
    return True


def sale_decision(
    conn: sqlite3.Connection,
    *,
    panel_id: int,
    plan_code: str,
    actor_type: str,
    rep_id: int | None = None,
    actor_tier: str | None = None,
    tier_rank: int | None = None,
    is_root: bool = False,
    chosen_amount: bool = False,
) -> dict:
    """New-sale eligibility with machine-readable denial reasons.

    This is the one decision catalogue, rep legacy issuance and provisioning
    must share (SVC-05/SVC-08/SVC-35): plan audience/active/sale_status,
    panel lifecycle+hidden, panel type/strategy, actor capability, rep
    assignment and plan/panel scope.  ``reasons`` is empty iff sellable.
    Optional columns are honoured when present so older schemas keep working.
    """
    actor_type = _actor_type(actor_type)
    reasons: list[str] = []
    panel = _panel(conn, panel_id)
    if panel is None:
        return {"sellable": False, "reasons": ["panel_missing"], "lifecycle": None}
    policy = lifecycle_policy(_row_value(panel, "lifecycle"),
                              is_hidden=bool(_row_value(panel, "is_hidden", 0)))
    if not policy["new_sales"]:
        reasons.append(f"panel_lifecycle_{policy['state']}")
    support = None
    if _row_value(panel, "panel_type") is not None:
        support = panel_type_support(_row_value(panel, "panel_type"),
                                     _row_value(panel, "username_strategy"))
        # Manual/pool panels legitimately *sell* from pre-allocated stock, so
        # type/strategy does not block eligibility; it only decides whether a
        # fresh client can be minted at sale time (``mintable`` below), which
        # catalogue checkout must require.  Unsupported driver types can do
        # neither and are blocked here.
        if support["mode"] == "unsupported":
            reasons.append("panel_type_unsupported")
    if not _capability_allowed(
        conn, panel, actor_type, rep_id=rep_id, actor_tier=actor_tier, tier_rank=tier_rank
    ):
        reasons.append("actor_not_eligible_for_panel")
    plan = conn.execute(
        "SELECT * FROM pricing_plans WHERE plan_code=?", (str(plan_code),)
    ).fetchone()
    if plan is None:
        reasons.append("plan_missing")
        return {"sellable": False, "reasons": reasons, "lifecycle": policy,
                "panel_support": support}
    if _row_value(plan, "is_active") is not None and not bool(_row_value(plan, "is_active")):
        reasons.append("plan_inactive")
    audience = "for_reps" if actor_type == "rep" else "for_end_users"
    if _row_value(plan, audience) is not None and not bool(_row_value(plan, audience)):
        reasons.append("plan_audience_mismatch")
    sale_status = str(_row_value(plan, "sale_status") or "active").strip().lower()
    if sale_status != "active":
        reasons.append(f"plan_sale_status_{sale_status or 'unknown'}")
    terms = plan_terms_decision(plan)
    reasons.extend(terms["reasons"])
    if terms["needs_chosen_amount"] and not chosen_amount:
        reasons.append("plan_custom_amount_required")
    assignment_denied, assignment_allowed = _rep_assignment(conn, panel_id, rep_id)
    if not is_root and assignment_denied:
        reasons.append("rep_assignment_denied")
    if not is_root and str(panel["access_type"] or "public") == "private" and not assignment_allowed:
        reasons.append("panel_private_not_assigned")
    mapping = conn.execute(
        "SELECT allowed FROM plan_panels WHERE plan_code=? AND panel_id=?",
        (str(plan_code), panel_id),
    ).fetchone()
    scope = str(_row_value(plan, "panel_scope") or "selected").strip().lower()
    if mapping is not None:
        if not bool(mapping["allowed"]):
            reasons.append("plan_panel_not_allowed")
    elif scope not in {"all", "all_explicit"}:
        reasons.append("plan_panel_not_mapped")
    return {"sellable": not reasons, "reasons": reasons, "lifecycle": policy,
            "panel_support": support, "sale_status": sale_status,
            "mintable": bool(support and support["supported"])}


def can_sell_new(conn: sqlite3.Connection, **kwargs) -> bool:
    """Check new-sale eligibility; deny assignments override descendant allows."""
    return bool(sale_decision(conn, **kwargs)["sellable"])


MAX_PLAN_DAYS = 3650


def valid_plan_days(raw) -> int | None:
    """Exact issuable duration: a true int in 1..3650, never truncated."""
    if type(raw) is not int or not 1 <= raw <= MAX_PLAN_DAYS:
        return None
    return raw


def plan_terms_decision(plan) -> dict:
    """Whether plan terms can be issued at all (SVC-05 unlimited/custom).

    ``gb == 0`` is the stored spelling of an unlimited quota and must not be
    rejected as a non-positive amount; a zero *price* for a tier is likewise
    a legitimate free/settled edge.  Custom/stepped plans need an explicit
    chosen amount, which the caller must supply through its quote flow.
    """
    def value(key, default=None):
        if isinstance(plan, dict):
            return plan.get(key, default)
        return _row_value(plan, key, default)
    reasons = []
    raw_gb, raw_days = value("gb"), value("days")
    try:
        gb = float(raw_gb or 0)
    except (TypeError, ValueError):
        gb, reasons = -1.0, ["plan_gb_invalid"]
    valid_days = valid_plan_days(raw_days)
    days = valid_days or 0
    if raw_days is not None and valid_days is None:
        reasons = reasons + ["plan_days_invalid"]
    if gb < 0:
        reasons.append("plan_gb_negative")
    # Missing columns (pre-migration schema) mean unknown terms, not a
    # zero-day plan; an explicit non-positive days value still fails closed.
    if raw_days is not None and valid_days is None and "plan_days_invalid" not in reasons:
        reasons.append("plan_days_not_positive")
    kind = str(value("plan_kind") or "fixed").strip().lower()
    return {"issuable": not reasons, "reasons": reasons, "unlimited": gb == 0,
            "gb": gb, "days": days, "plan_kind": kind,
            "needs_chosen_amount": kind in {"custom", "stepped", "variable"}}


def can_renew_existing(
    conn: sqlite3.Connection,
    *,
    panel_id: int,
    actor_type: str,
    rep_id: int | None = None,
    actor_tier: str | None = None,
    tier_rank: int | None = None,
    is_root: bool = False,
    on_hold: bool = False,
) -> bool:
    """Check renewal independent of current sale visibility and assignments.

    Sold-out (stored ``capacity``) and hidden panels keep renewing existing
    services; drain/maintenance do not (SVC-30).
    """
    actor_type = _actor_type(actor_type)
    panel = _panel(conn, panel_id)
    if panel is None or on_hold:
        return False
    policy = lifecycle_policy(_row_value(panel, "lifecycle"),
                              is_hidden=bool(_row_value(panel, "is_hidden", 0)))
    if not policy["renewals"]:
        return False
    # Existing ownership is not revoked by sale deny or hidden/sold-out state.
    # Audience and tier capability plus lifecycle guards still apply to root.
    return _capability_allowed(
        conn, panel, actor_type, rep_id=rep_id, actor_tier=actor_tier, tier_rank=tier_rank
    )


__all__ = [
    "can_sell_new", "can_renew_existing", "sale_decision", "plan_terms_decision",
    "lifecycle_policy", "panel_type_support",
    "SELLABLE_PROTOCOLS", "XUI_PANEL_TYPES", "MANUAL_PANEL_TYPES",
    "NON_MINTING_STRATEGIES",
]
