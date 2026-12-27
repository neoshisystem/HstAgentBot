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



# Stable, finite affordance IDs, not arbitrary routable callback data.
# Each map entry declares who may learn about that specific primary capability.
_FEATURE_HELP = {
    "panels": ("v52:panels", "multipanel", ("admin",), "مدیریت پنل‌ها",
        "ابتدا مهاجرت و راه‌اندازی مدیریت پنل را تکمیل و وضعیت آمادگی را تأیید کنید؛ اتصال پنل را مجزا تنظیم کنید."),
    "bots": ("v52:bots", "multibot", ("admin",), "مدیریت بات‌ها",
        "هویت بات اصلی و راه‌اندازی مدیریت بات‌ها باید تأیید شود."),
    "domains": ("v52:domains", "subgateway", ("admin", "rep"), "مدیریت دامنه‌ها",
        "تنظیم درگاه اشتراک و بررسی دامنه، DNS و TLS باید تکمیل شود."),
    "cards": ("v52:cards", "corefinance", ("admin",), "کارت‌های پرداخت",
        "راه‌اندازی و تأیید امور مالی باید تکمیل شود؛ ثبت کارت به‌تنهایی کافی نیست."),
    "plans": ("v52:plans", "corefinance", ("admin",), "مدیریت تعرفه‌ها",
        "راه‌اندازی و تأیید امور مالی را تکمیل و تعرفه‌های قابل ارائه را بررسی کنید."),
    "shop": ("v52:shop", "digital", ("admin", "rep"), "فروشگاه محصولات",
        "راه‌اندازی فروشگاه و کاتالوگ کالا باید تأیید شود."),
    "tickets": ("v52:tickets", "support", ("admin", "rep", "user"), "تیکت‌های پشتیبانی",
        "راه‌اندازی و آمادگی بخش پشتیبانی باید بررسی شود."),
    "ticketsettings": ("v52:ticketsettings", "support", ("admin",), "تنظیمات تیکت",
        "آمادگی بخش پشتیبانی را تأیید و وضعیت‌ها را تنظیم کنید."),
    "abuse_admin": ("v52:abuse:list", "support", ("admin",), "گزارش‌های تخلف",
        "راه‌اندازی و آمادگی بخش پشتیبانی و رسیدگی به گزارش‌ها باید تأیید شود."),
    "tiers": ("v52:tiers", "corefinance", ("admin",), "سطوح کاربری و قیمت‌گذاری",
        "ابتدا راه‌اندازی و تأیید امور مالی را تکمیل کنید."),
    "forums": ("v52:forums:root", "forums", ("admin",), "همگام‌سازی فروم",
        "گروه اصلی، هویت بات، مجوز مدیریت تاپیک و آمادگی فروم باید تأیید شود."),
    "coupons": ("v52:coupons", "corefinance", ("admin",), "کدهای تخفیف و کوپن",
        "ابتدا راه‌اندازی و تأیید امور مالی را تکمیل و بودجهٔ فروشنده را بررسی کنید."),
    "profiles": ("v52:profiles", "preview", ("rep", "user"), "پروفایل‌های اشتراک",
        "آمادگی نمایش حساب و پروفایل باید بررسی شود."),
    "catalog": ("v52:shop:catalog", "digital", ("user",), "فروشگاه کالای دیجیتال",
        "راه‌اندازی فروشگاه و کاتالوگ کالا باید تأیید شود."),
    "abuse_user": ("v52:abuse", "support", ("user",), "گزارش تخلف",
        "راه‌اندازی و آمادگی رسیدگی به گزارش‌ها باید بررسی شود."),
    "service": ("v52:shop", "corefinance", ("user",), "خرید سرویس جدید",
        "امور مالی و حداقل یک پنل فعالِ قابل فروش با اتصال تنظیم‌شده لازم است."),
}


def _help_key(route, persona, feature):
    for key, (action, gate, roles, _, _) in _FEATURE_HELP.items():
        if action == route and gate == feature and (persona is None or persona in roles):
            return key
    return None


def service_panel_configured():
    """Configuration only; never probe panel health during menu rendering."""
    import database
    import sqlite3
    try:
        with database.get_db() as conn:
            return conn.execute(
                "SELECT 1 FROM panels WHERE lifecycle='active' AND is_hidden=0 "
                "AND for_end_users=1 AND lower(replace(panel_type,'_','-')) "
                "IN ('3x-ui','3xui','xui') AND length(trim(raw_url))>0 "
                "AND length(trim(auth_cipher))>0 LIMIT 1"
            ).fetchone() is not None
    except (OSError, ValueError, sqlite3.Error):
        return False


def feature_help(key, persona):
    """Offer only allow-listed, role-appropriate public guidance; no actions."""
    import database
    entry = _FEATURE_HELP.get(key)
    if entry is None or persona not in entry[2]:
        return None
    _, feature, _, label, admin_guidance = entry
    ready = database.v52_feature_available(None if feature == "preview" else feature)
    if key == "service":
        ready = bool(ready and service_panel_configured())
    if ready:
        body = "شرایط نمایش این قابلیت اکنون فراهم است. به خانه برگردید و دوباره وارد آن شوید."
    elif persona == "admin":
        body = "این قابلیت فعلاً غیرفعال است. " + admin_guidance
    else:
        body = ("خرید سرویس جدید فعلاً غیرفعال است؛ هنوز برای فروش آماده نشده است." if key == "service"
                else "این قابلیت فعلاً غیرفعال است.")
        body += " برای فعال‌سازی یا اطلاع از وضعیت، با مدیر سامانه تماس بگیرید."
    return label, body


def available_menu_rows(rows, *, persona=None):
    import database
    from telegram import InlineKeyboardButton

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
            ready = available[feature]
            if persona == "user" and route == "v52:shop":
                ready = bool(ready and service_panel_configured())
            if ready:
                selected.append(button)
                continue
            key = _help_key(route, persona, feature)
            if key is not None:
                selected.append(InlineKeyboardButton(button.text + " (غیرفعال)",
                                                    callback_data="v52:featurehelp:" + key))
            # Unknown or unclassified affordances remain fail-closed.
        if selected:
            result.append(selected)
    return result
