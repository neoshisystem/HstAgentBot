"""Shared route admission names and feature-specific menu visibility.

Menu visibility is an affordance; callback and service authorization remain
mandatory. Exact workspace navigation is authorized separately by the router.
"""
def route_feature(route, *, persona=None):
    if route == "v52:shop" and persona == "user":
        return "corefinance"
    key = route.removeprefix("v52:").split(":", 1)[0]
    if key in {"ops", "reconcile", "refund", "refunds", "refundstart", "refund_destination",
               "refundorder", "orders", "order", "fulfill", "goods_manual_secret", "no", "ok", "receipt"}:
        return None
    if key.startswith(("shop", "goods", "inventory_digital")) or key in {"inventory", "invok", "invno"}:
        return "digital"
    if key.startswith(("support", "ticket", "abuse")) or key in {"newticket", "close", "reopen", "escalate", "p360tkt"}:
        return "support"
    if key.startswith("domain"):
        return "subgateway"
    if key.startswith("panel") or key in {"poolimport", "poolok", "poolno", "inventory_manual_batch", "root_adjustment"}:
        return "multipanel"
    if key.startswith("bot"):
        return "multibot"
    if key == "forums":
        return "forums"
    if key == "rotate" and "cred" in route.split(":")[2:]:
        return "uuid_disconnect"
    if key == "rotate":
        return "multipanel"
    if key in {"account", "profile", "profiles", "sub", "cfg", "qr", "allcfg", "grants",
               "back", "home", "persona", "expiry", "subreps"}:
        return "preview"
    return "corefinance"



def available_menu_rows(rows, *, persona=None):
    import database
    import sqlite3

    available = {}
    result = []
    for row in rows:
        selected = []
        for button in row:
            route = str(button.callback_data or "")
            if not route.startswith("v52:") or route in {
                "v52:persona:admin", "v52:persona:rep", "v52:persona:user",
            }:
                selected.append(button)
                continue
            feature = route_feature(route, persona=persona)
            if feature is None:
                selected.append(button)
                continue
            if feature not in available:
                available[feature] = database.v52_feature_available(
                    None if feature == "preview" else feature)
            if persona == "user" and route == "v52:shop":
                # Keep the service entry visible, without granting checkout access.
                from telegram import InlineKeyboardButton
                configured = False
                if available[feature]:
                    try:
                        with database.get_db() as conn:
                            configured = conn.execute(
                                "SELECT 1 FROM panels WHERE lifecycle='active' AND is_hidden=0 "
                                "AND for_end_users=1 AND lower(replace(panel_type,'_','-')) "
                                "IN ('3x-ui','3xui','xui') AND length(trim(raw_url))>0 "
                                "AND length(trim(auth_cipher))>0 LIMIT 1"
                            ).fetchone() is not None
                    except (OSError, ValueError, sqlite3.Error):
                        configured = False
                selected.append(button if configured else InlineKeyboardButton(
                    button.text + " (غیرفعال)", callback_data=route))
            elif available[feature]:
                selected.append(button)
        if selected:
            result.append(selected)
    return result
