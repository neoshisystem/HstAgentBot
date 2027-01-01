"""Transport-neutral v5.2 panel setup and panel-policy pages.

No credential is rendered, logged or placed in callback data. Network checks are
represented as a separate callback and are never executed while a DB transaction
is open by this UI module.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

import config
from panel_adapters.url_parser import http_panel_warning, parse_panel_url
from ui_v52 import button, render_error, render_page


PANEL_TYPES = ("3x-ui", "manual")
PANEL_LIFECYCLES = ("active", "sold_out", "hidden", "drain", "maintenance")

# The four core families the operator can pick in step 1 of the add/edit wizard.
# The slug is what gets persisted in ``panels.panel_type``; the label is the exact
# inline-button text. ``manual`` stays a valid stored type (legacy rows and the
# pool adapter) but is no longer offered by the wizard.
PANEL_CORE_TYPES = (
    ("3x-ui", "🟢 3X-UI (Sanaei / Alireza)"),
    ("manual", "🗄 دستی / استخر پیش‌تخصیص"),
    ("marzban", "🔵 Marzban"),
    ("hiddify", "🟣 Hiddify"),
    ("rebecca", "🟠 Rebecca / X-UI"),
)
#: Types that can actually be registered and used in this release (SVC-29).
#: The rest stay visible but disabled, with the reason and the way forward,
#: instead of offering test/activate buttons whose handlers refuse them.
PANEL_SELECTABLE_TYPES = frozenset({"3x-ui", "manual"})
PANEL_CORE_TYPE_SLUGS = tuple(slug for slug, _label in PANEL_CORE_TYPES)
PANEL_TYPE_LABELS = dict(PANEL_CORE_TYPES)
_PANEL_WIZARD_HOME = "v52:home:admin"


def panel_transport_warning(panel) -> str | None:
    """Persistent SVC-63 warning derived from the stored URL on every render.

    Derived (never cached in a flag) so restart, URL edit and legacy rows all
    show the current truth. Invalid/unset URLs return None here; connection
    validation owns that error and must not be masked as a transport warning.
    """
    if panel is None:
        return None
    get = panel.get if isinstance(panel, Mapping) else lambda k, d=None: getattr(panel, k, d)
    raw = str(get("raw_url") or get("base_url") or get("url") or "").strip()
    if not raw:
        return None
    try:
        return http_panel_warning(raw).get("warning_fa")
    except Exception:
        return None


def require_admin_read(conn, ctx):
    """Authorize before reading management metadata, in the caller's snapshot."""
    import identity_service
    from telegram_identity import retired

    actor_id = _actor_id(ctx)
    if ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor_id:
        raise PermissionError("panel administration requires the actor's private chat")
    try:
        actor = identity_service.resolve_actor(conn, actor_id)
    except identity_service.UnknownActorError:
        raise PermissionError("current Root identity required") from None
    if not actor.is_root or actor.is_blocked or retired(conn, actor_id):
        raise PermissionError("current unblocked Root identity required")


def _actor_id(ctx) -> int:
    if isinstance(ctx, Mapping):
        value = ctx.get("actor_tg_id", ctx.get("telegram_id"))
    else:
        value = getattr(ctx, "actor_tg_id", getattr(ctx, "telegram_id", None))
    if isinstance(value, bool):
        raise ValueError("actor Telegram ID must be positive")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("actor Telegram ID must be positive") from exc
    if result <= 0:
        raise ValueError("actor Telegram ID must be positive")
    return result


def _is_root(ctx) -> bool:
    try:
        root_id = int(getattr(config, "ADMIN_TELEGRAM_ID", 0) or 0)
        return root_id > 0 and _actor_id(ctx) == root_id
    except (TypeError, ValueError):
        return False


def _positive(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer")
    try:
        exact = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a positive integer") from exc
    if exact <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return exact


def _non_negative(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        exact = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if exact < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return exact


def _parse_inbounds(value) -> tuple[int, ...]:
    if value in (None, ""):
        return ()
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError) as exc:
        raise ValueError("inbound JSON is invalid") from exc
    if isinstance(parsed, Mapping):
        parsed = parsed.get("inbound_ids", parsed.get("inbounds", []))
    if not isinstance(parsed, Sequence) or isinstance(parsed, (str, bytes)):
        raise ValueError("inbound JSON must be a list or an object containing inbound_ids")
    identifiers = []
    for item in parsed:
        candidate = item.get("id") if isinstance(item, Mapping) else item
        identifiers.append(_positive(candidate, "inbound id"))
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("inbound ids must be unique")
    return tuple(identifiers)


def _wizard_nav(back_callback: str, card_callback: str | None = None) -> list[list]:
    """The mandatory navigation rows every wizard step carries.

    ``🔙 بازگشت به مرحله قبل`` returns to the previous step and
    ``🏠 بازگشت به منوی اصلی`` returns to the admin home, so no step is a dead end.
    An optional panel-card row keeps the operator one tap from the panel detail.
    """
    rows: list[list] = []
    if card_callback:
        rows.append([button("🖥 مشاهده کارت پنل", card_callback)])
    rows.append([button("🔙 بازگشت به مرحله قبل", back_callback)])
    rows.append([button("🏠 بازگشت به منوی اصلی", _PANEL_WIZARD_HOME)])
    return rows


def _core_type_label(slug: str) -> str:
    return PANEL_TYPE_LABELS.get(str(slug or "").strip().lower(), str(slug or ""))


def render_panel_type_step(ctx, *, panel_id=None, parent_callback: str = "v52:panels"):
    """Step 1 of 4 — pick the panel core type.

    In add mode (``panel_id is None``) the choice creates the draft row; in edit
    mode it updates the existing row. Both modes share this single builder so the
    add and edit flows cannot diverge.
    """
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    from eligibility_service import panel_type_support
    rows = []
    unsupported_lines = []
    for slug, label in PANEL_CORE_TYPES:
        if slug in PANEL_SELECTABLE_TYPES:
            if panel_id is None:
                callback = f"v52:panelnew:type:{slug}"
            else:
                callback = f"v52:panelsettype:{int(panel_id)}:{slug}"
            rows.append([button(label, callback)])
        else:
            support = panel_type_support(slug)
            unsupported_lines.append(
                f"⛔ {label}: {support['reason_fa']} {support['how_fa']}")
            # Visible but disabled: tapping only re-renders this step, it can
            # never create or convert a panel of an unsupported type.
            rows.append([button(f"⛔ {label} — پشتیبانی نمی‌شود",
                                "v52:panelnew" if panel_id is None
                                else f"v52:panel:{int(panel_id)}")])
    back = f"v52:panel:{int(panel_id)}" if panel_id is not None else "v52:panels"
    rows.extend(_wizard_nav(back))
    body = (
        "نوع هستهٔ پنل را انتخاب کنید. پنل 3X-UI باید نسخهٔ 3.13.0 باشد؛ "
        "پنل دستی از استخر حساب‌های ازپیش‌ساخته تخصیص می‌دهد. پنل جدید "
        "به‌صورت پیش‌فرض فروشی نیست و به هیچ تعرفه‌ای متصل نمی‌شود.\n"
        + ("\n".join(unsupported_lines) + "\n" if unsupported_lines else "")
        + "مرحله ۱ از ۴: نوع هسته"
    )
    return render_page("افزودن/ویرایش پنل", body, persona="admin", page_kind="wizard",
                       root=True, rows=rows)


def render_panel_name_step(ctx, panel_id, *, error: str | None = None,
                           parent_callback: str = "v52:panels"):
    """Step 2 of 4 — the human-readable display name."""
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    pid = int(panel_id)
    rows = _wizard_nav(f"v52:panelconfig:{pid}", f"v52:panel:{pid}")
    body = "نام نمایشی پنل را ارسال کنید (مثلاً «سرور آلمان ۱»). بین ۱ تا ۱۰۰ نویسه."
    if error:
        body = f"❌ {error}\n\n{body}"
    body += "\nمرحله ۲ از ۴: نام نمایشی"
    return render_page("افزودن/ویرایش پنل", body, persona="admin", page_kind="form",
                       root=True, rows=rows)


def render_panel_url_step(ctx, panel_id, *, error: str | None = None,
                          parent_callback: str = "v52:panels"):
    """Step 3 of 4 — the panel URL, validated as an http(s) origin."""
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    pid = int(panel_id)
    rows = _wizard_nav(f"v52:panelname:{pid}", f"v52:panel:{pid}")
    body = ("نشانی کامل پنل را بدون نام کاربری/رمز، query یا fragment ارسال کنید. "
            "فقط نشانی معتبر http یا https پذیرفته می‌شود.")
    if error:
        body = f"❌ {error}\n\n{body}"
    body += "\nمرحله ۳ از ۴: نشانی پنل"
    return render_page("افزودن/ویرایش پنل", body, persona="admin", page_kind="form",
                       root=True, rows=rows)


def render_panel_credential_step(ctx, panel_id, *, error: str | None = None,
                                 parent_callback: str = "v52:panels"):
    """Step 4 of 5 — the credential, then the live login probe."""
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    from panel_adapters.credentials import credential_help_text
    pid = int(panel_id)
    rows = _wizard_nav(f"v52:panelurl:{pid}", f"v52:panel:{pid}")
    body = credential_help_text()
    if error:
        body = f"❌ {error}\n\n{body}"
    body += "\nمرحله ۴ از ۵: اعتبارنامه"
    return render_page("افزودن/ویرایش پنل", body, persona="admin", page_kind="form",
                       root=True, rows=rows)


def render_panel_suburl_step(ctx, panel_id, *, error: str | None = None,
                             parent_callback: str = "v52:panels"):
    """Step 5 of 5 — the subscription domain (optional)."""
    if not _is_root(ctx):
        return render_error("ثبت دامنهٔ اشتراک فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    pid = int(panel_id)
    rows = _wizard_nav(f"v52:panelcred:{pid}", f"v52:panel:{pid}")
    body = (
        "دامنه مستقیم سابسکریپشن این پنل را وارد کنید.\n\n"
        "مثال:\n"
        "https://sub.example.com:2096\n\n"
        "اگر ندارد /skip را بزنید."
    )
    if error:
        body = f"❌ {error}\n\n{body}"
    body += "\nمرحله ۵ از ۵: دامنهٔ سابسکریپشن (اختیاری)"
    return render_page("افزودن/ویرایش پنل", body, persona="admin", page_kind="form",
                       root=True, rows=rows)


def render_panel_connection_result(ctx, panel_id, *, panel_type: str, reachable: bool,
                                   reason: str | None = None):
    """Render the outcome of the step-4 live login probe with the next action.

    On success the operator can pick the default inbound from the panel's real
    inbound list (``v52:panelinbound``); on failure every retry path is offered so
    the message is never a dead end.
    """
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback="v52:panels")
    pid = int(panel_id)
    if str(panel_type or "").strip().lower() not in {"3x-ui", "3xui", "xui"}:
        return render_panel_connection_saved(ctx, panel_id, panel_type=panel_type)
    if reachable:
        body = (f"✅ اتصال پنل {pid} ذخیره شد و آزمون ورود موفق بود. "
                "اکنون inbound پیش‌فرض ساخت اکانت را از فهرست واقعی پنل انتخاب کنید.")
        rows = [
            [button("🧩 انتخاب Inbound پیش‌فرض ساخت اکانت", f"v52:panelinbound:{pid}")],
            [button("⚡ تست اتصال و فعال‌سازی خودکار", f"v52:panelauto:{pid}")],
            [button("🧪 آزمایش اتصال پنل", f"v52:paneltest:{pid}")],
            [button("🟢 فعال‌سازی پس از آزمایش", f"v52:life:{pid}:active")],
            [button("🖥 مشاهده کارت پنل", f"v52:panel:{pid}")],
            [button("🔙 بازگشت به مرحله قبل", f"v52:panelcred:{pid}")],
            [button("🏠 بازگشت به منوی اصلی", _PANEL_WIZARD_HOME)],
        ]
        return render_page("نتیجهٔ اتصال پنل", body, persona="admin", page_kind="result",
                           root=True, rows=rows)
    detail = str(reason or "").strip() or "پاسخ قابل‌اتکا از پنل دریافت نشد"
    body = (f"✅ اتصال پنل {pid} ذخیره شد، اما آزمون ورود ناموفق بود: {detail}\n"
            "وضعیت پنل تغییر نکرد. اعتبارنامه را اصلاح کنید یا دوباره آزمایش کنید.")
    rows = [
        [button("✏️ اصلاح اعتبارنامه", f"v52:panelcred:{pid}")],
        [button("✏️ ویرایش اتصال", f"v52:panelconfig:{pid}")],
        [button("🔁 آزمایش مجدد اتصال", f"v52:paneltest:{pid}")],
        [button("⚡ تست اتصال و فعال‌سازی خودکار", f"v52:panelauto:{pid}")],
        [button("🟢 فعال‌سازی پس از آزمایش", f"v52:life:{pid}:active")],
        [button("🖥 مشاهده کارت پنل", f"v52:panel:{pid}")],
        [button("🏠 بازگشت به منوی اصلی", _PANEL_WIZARD_HOME)],
    ]
    return render_page("نتیجهٔ اتصال پنل", body, persona="admin", page_kind="result",
                       root=True, rows=rows)


def render_panel_connection_saved(ctx, panel_id, *, panel_type: str,
                                  parent_callback: str = "v52:panels"):
    """Credential saved for a non-3X-UI type: the live probe is not wired yet."""
    if not _is_root(ctx):
        return render_error("افزودن/ویرایش پنل فقط در اختیار root است.", persona="admin",
                            parent_callback=parent_callback)
    pid = int(panel_id)
    label = _core_type_label(panel_type)
    from eligibility_service import panel_type_support
    support = panel_type_support(panel_type)
    if support["mode"] == "manual_pool":
        body = (f"✅ پنل دستی {pid} ({label}) ذخیره شد. {support['reason_fa']} "
                f"{support['how_fa']}")
    else:
        body = (f"⛔ پنل {pid} ({label}) ذخیره شد اما قابل فعال‌سازی نیست. "
                f"{support['reason_fa']} {support['how_fa']}")
    # No test/auto-activate/activate buttons: their handlers would refuse
    # this type, so offering them would be a dead end (SVC-29).
    rows = [
        [button("🖥 مشاهده کارت پنل", f"v52:panel:{pid}")],
        [button("🔙 بازگشت به مرحله قبل", f"v52:panelcred:{pid}")],
        [button("🏠 بازگشت به منوی اصلی", _PANEL_WIZARD_HOME)],
    ]
    return render_page("اتصال پنل ذخیره شد", body, persona="admin", page_kind="result",
                       root=True, rows=rows)


def begin_add_panel(ctx, *, parent_callback: str = "v52:panels"):
    """Start the root-only add-panel wizard at step 1 (core type)."""
    return render_panel_type_step(ctx, panel_id=None, parent_callback=parent_callback)


def preview_panel_config(
    ctx,
    panel_type: str,
    url: str,
    *,
    name: str = "",
    inbound_json=None,
    auth_secret: str | None = None,
    parent_callback: str = "v52:panelnew",
):
    """Validate a proposed endpoint/inbound set and render a redacted preview."""
    if not _is_root(ctx):
        return render_error("پیش‌نمایش پیکربندی پنل فقط در اختیار root است.",
                            persona="admin", parent_callback=parent_callback)
    selected_type = str(panel_type or "").strip().lower().replace("_", "-")
    if selected_type in {"3x-ui", "3xui", "xui"}:
        selected_type = "3x-ui"
    elif selected_type in {"manual", "manual-pool", "pool"}:
        selected_type = "manual"
    elif selected_type in PANEL_CORE_TYPE_SLUGS:
        from eligibility_service import panel_type_support
        support = panel_type_support(selected_type)
        return render_page(
            "پیش‌نمایش پیکربندی پنل",
            f"⛔ نوع {_core_type_label(selected_type)} در این نسخه پشتیبانی نمی‌شود.\n"
            f"{support['reason_fa']}\n{support['how_fa']}",
            persona="admin", page_kind="preview", parent_callback=parent_callback,
            rows=[[button("بازگشت به انتخاب نوع پنل", "v52:panelnew")]],
        )
    else:
        return render_error("نوع پنل شناخته‌شده نیست.",
                            persona="admin", parent_callback=parent_callback)
    title = str(name or "").strip()
    if not title or len(title) > 100:
        return render_error("نام پنل باید بین ۱ تا ۱۰۰ نویسه باشد.",
                            persona="admin", parent_callback=parent_callback)
    try:
        endpoint = parse_panel_url(url)
        inbounds = _parse_inbounds(inbound_json) if selected_type == "3x-ui" else ()
    except ValueError as exc:
        # Do not echo the raw URL, inbound payload or credentials in error pages.
        return render_error(str(exc), persona="admin", parent_callback=parent_callback)
    lines = [
        f"نام: {title}",
        f"نوع: {selected_type}",
        f"نشانی نرمال‌شده: {endpoint.normalized_url}",
        f"مسیر API: {endpoint.api_base_url}",
        f"ورودی‌ها: {', '.join(map(str, inbounds)) if inbounds else 'تعریف نشده'}",
        f"اعتبارنامه: {'تنظیم شده (محرمانه)' if auth_secret else 'ثبت نشده'}",
        "پنل پیش‌فرض: خیر",
        "اتصال به پلن‌ها: هیچ‌کدام",
        "آزمون اتصال باید جدا از تراکنش DB اجرا شود؛ این پیش‌نمایش شبکه را لمس نمی‌کند.",
        f"transport_security: {endpoint.transport_security}",
    ]
    warning = http_panel_warning(url)
    if warning.get("requires_confirmation"):
        # SVC-63: the confirm button below is the explicit confirmation;
        # the warning stays visible on the preview and panel card.
        lines.append("⚠️ " + str(warning["warning_fa"]))
        lines.append("با زدن «ذخیره با تأیید» ارسال plaintext اعتبارنامه و کانفیگ را صریحاً می‌پذیرید.")
    return render_page(
        "پیش‌نمایش پیکربندی پنل",
        "\n".join(lines),
        persona="admin", page_kind="preview", parent_callback=parent_callback,
        rows=[[button("آزمون اتصال", "v52:panelnew:test"),
               button("ذخیره با تأیید", "v52:panelnew:confirm")]],
    )


def lifecycle_flags(lifecycle: str, *, stored_lifecycle: str | None = None,
                    is_hidden: bool = False) -> dict[str, bool]:
    """Derive every display flag from the canonical lifecycle policy.

    Accepts stored (``capacity``) and display (``sold_out``/``hidden``)
    spellings; sold-out/hidden keep renewals open, drain/maintenance close
    them (SVC-30).  ``stored_lifecycle`` is the underlying state when the
    display state is ``hidden``.
    """
    from eligibility_service import lifecycle_policy
    state = str(lifecycle or "").strip().lower()
    if state == "hidden" and stored_lifecycle:
        policy = lifecycle_policy(stored_lifecycle, is_hidden=True)
    else:
        policy = lifecycle_policy(state, is_hidden=is_hidden)
    if not policy["known"]:
        raise ValueError("unknown panel lifecycle")
    return {
        "new_sales": policy["new_sales"],
        "renewals": policy["renewals"],
        "draining": policy["draining"],
        "maintenance": policy["maintenance"],
        "sellable": policy["new_sales"],
        "visible_in_catalogue": policy["visible_in_catalogue"],
        "state": policy["state"],
    }


def preview_lifecycle(
    ctx,
    panel_id,
    lifecycle: str | None = None,
    *,
    panel: Mapping | None = None,
    persona: str = "admin",
    parent_callback: str = "v52:panel",
):
    """Show lifecycle and flags derived from it; stale booleans are ignored."""
    if not _is_root(ctx):
        return render_error("تغییر چرخهٔ عمر پنل فقط در اختیار root است.",
                            persona=persona, parent_callback=parent_callback)
    selected_panel = panel
    if isinstance(panel_id, Mapping):
        selected_panel = panel_id
        try:
            exact_id = _positive(selected_panel.get("id", selected_panel.get("panel_id")), "panel_id")
        except ValueError as exc:
            return render_error(str(exc), persona=persona, parent_callback=parent_callback)
        if lifecycle is None:
            lifecycle = selected_panel.get("lifecycle")
    else:
        try:
            exact_id = _positive(panel_id, "panel_id")
        except ValueError as exc:
            return render_error(str(exc), persona=persona, parent_callback=parent_callback)
    if selected_panel is None:
        import database
        with database.get_db() as conn:
            row = conn.execute('SELECT * FROM panels WHERE id=?', (exact_id,)).fetchone()
        selected_panel = dict(row) if row is not None else None
    if lifecycle is None and selected_panel is not None:
        lifecycle = selected_panel.get("lifecycle")
    try:
        state = str(lifecycle or "").strip().lower()
        flags = lifecycle_flags(state, stored_lifecycle=selected_panel.get("lifecycle") if selected_panel else None)
    except ValueError as exc:
        return render_error(str(exc), persona=persona, parent_callback=parent_callback)
    body = (
        f"پنل: {exact_id}\nLifecycle (منبع حقیقت): {state}\n"
        f"فروش جدید: {'مجاز' if flags['new_sales'] else 'مسدود'}\n"
        f"تمدید: {'مجاز' if flags['renewals'] else 'مسدود'}\n"
        f"Drain: {'بله' if flags['draining'] else 'خیر'}\n"
        f"Maintenance: {'بله' if flags['maintenance'] else 'خیر'}\n"
        "پرچم‌های نمایشی از lifecycle محاسبه شده‌اند؛ مقدار boolean مستقل ذخیره نمی‌شود."
    )
    rows = [[button(label, f"v52:life:{exact_id}:{value}")]
            for label, value in (("فعال", "active"), ("فروش‌متوقف", "sold_out"),
                                 ("پنهان", "hidden"), ("Drain", "drain"),
                                 ("تعمیرات", "maintenance"))]
    rows.append([button("تأیید تغییر وضعیت", f"v52:life-confirm:{exact_id}:{state}")])
    return render_page("پیش‌نمایش چرخهٔ عمر پنل", body, persona=persona,
                       page_kind="preview", parent_callback=parent_callback, rows=rows)


def _integer_price(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite non-negative integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite non-negative integer") from exc
    if result < 0 or str(value).strip() not in {str(result), f"{result}.0"}:
        raise ValueError(f"{label} must be a finite non-negative integer")
    return result


# --------------------------------------------------------------------------- #
# Advanced panel settings
#
# ``panels`` already carries capacity, naming, subscription-domain, test-account
# and add-on columns, but the panel card exposed none of them: an operator could
# create a panel and then had no way to set its capacity, its username strategy,
# its subscription host, its test account or its add-on prices from the bot. This
# page is that missing surface. Every field is written with a compare-and-swap on
# ``revision`` so a concurrent editor cannot be silently overwritten.
# --------------------------------------------------------------------------- #

ADVANCED_FIELDS: tuple[str, ...] = ("capacity", "naming", "suburl", "test", "addons")

ADVANCED_FIELD_FA: dict[str, str] = {
    "capacity": "🔢 سقف ظرفیت پنل",
    "naming": "🏷 پیشوند و الگوی نام‌گذاری",
    "suburl": "🌐 دامنهٔ لینک اشتراک",
    "test": "🧪 اکانت تست",
    "addons": "➕ تعرفهٔ حجم و روز اضافه",
}

#: Persian names for the six approved naming strategies in :mod:`naming_service`.
STRATEGY_FA: dict[str, str] = {
    "pool_preallocated": "استخر پیش‌تخصیص",
    "rep_prefix_sequential": "پیشوند نماینده + شماره ترتیبی",
    "rep_prefix_random": "پیشوند نماینده + رشته تصادفی",
    "custom_text_sequential": "متن دلخواه + شماره ترتیبی",
    "numeric_id_random": "شناسه عددی تصادفی",
    "custom_username": "نام کاربری دلخواه",
}

ADVANCED_FORMATS: dict[str, str] = {
    "capacity": (
        "سقف تعداد کاربر این پنل را ارسال کنید.\n"
        "مثال:\n"
        "500\n\n"
        "• عدد ۰ یعنی بدون محدودیت ظرفیت."
    ),
    "naming": (
        "قالب:\n"
        "پیشوند | الگوی نام‌گذاری\n"
        "مثال:\n"
        "hst | rep_prefix_sequential\n\n"
        "• پیشوند حداکثر ۱۲ نویسه و فقط شامل حروف لاتین، رقم، خط تیره و زیرخط.\n"
        "• الگوهای مجاز:\n"
        + "\n".join(f"   ◦ {code} = {title}" for code, title in STRATEGY_FA.items())
    ),
    "suburl": (
        "نشانی پایهٔ لینک اشتراک این پنل را ارسال کنید.\n"
        "مثال:\n"
        "https://sub.example.com/hsubx\n\n"
        "• باید با https شروع شود و نام میزبان داشته باشد.\n"
        "• پرس‌وجو (query) و بخش (#) در این نشانی پذیرفته نمی‌شود.\n"
        "• دامنهٔ فعال و اصلی هر پنل، این مقدار را خودکار به‌روز می‌کند."
    ),
    "test": (
        "قالب:\n"
        "اجازه اکانت تست (۰/۱) | مدت (ساعت) | حجم (مگابایت)\n"
        "مثال:\n"
        "1 | 24 | 1024\n\n"
        "• هر بخش را می‌توانید خالی بگذارید تا تغییر نکند."
    ),
    "addons": (
        "قالب:\n"
        "اجازه افزودن حجم/روز (۰/۱) | قیمت هر گیگ برای کاربر | قیمت هر روز برای کاربر | "
        "قیمت هر گیگ برای نماینده | قیمت هر روز برای نماینده (تومان)\n"
        "مثال:\n"
        "1 | 18000 | 8000 | 12000 | 5000\n\n"
        "• هر بخش را می‌توانید خالی بگذارید تا تغییر نکند."
    ),
}


def _advanced_int(chunk: str, label: str, *, minimum: int = 0, maximum: int | None = None):
    """Parse one optional integer field; an empty chunk means «leave unchanged»."""
    if not str(chunk).strip():
        return None
    try:
        number = int(str(chunk).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} باید یک عدد صحیح باشد.") from exc
    if number < minimum or (maximum is not None and number > maximum):
        bound = f"بین {minimum} و {maximum}" if maximum is not None else f"حداقل {minimum}"
        raise ValueError(f"{label} باید {bound} باشد.")
    return number


def _clean_strategy(value: Any) -> str:
    import naming_service
    selected = str(value or "").strip().lower()
    if selected not in naming_service.STRATEGIES:
        raise ValueError(
            "الگوی نام‌گذاری نامعتبر است. الگوهای مجاز: "
            + ", ".join(sorted(naming_service.STRATEGIES))
        )
    return selected


def _clean_prefix(value: Any) -> str:
    prefix = "".join(
        ch for ch in str(value or "").strip() if ch.isalnum() or ch in "-_")
    if len(prefix) > 12:
        raise ValueError("پیشوند نام‌گذاری حداکثر ۱۲ نویسه است.")
    return prefix


def _clean_sub_base_url(value: Any) -> str:
    from urllib.parse import urlsplit
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("نشانی لینک اشتراک معتبر نیست.") from exc
    if (parsed.scheme.lower() != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in parsed.netloc)):
        raise ValueError(
            "نشانی لینک اشتراک باید یک نشانی https با نام میزبان و بدون پرس‌وجو یا بخش باشد."
        )
    return raw


def _panel_row(conn, panel_id: int):
    row = conn.execute("SELECT * FROM panels WHERE id=?", (int(panel_id),)).fetchone()
    return None if row is None else dict(row)


def panel_advanced_settings(ctx, panel_id, *, parent_callback: str | None = None):
    """Show every advanced panel column with a control for each group."""
    try:
        if not _is_root(ctx):
            raise PermissionError("تنظیمات پیشرفتهٔ پنل فقط در اختیار root است.")
        import naming_service
        pid = _positive(panel_id, "panel_id")
        import database
        with database.get_db() as conn:
            panel = _panel_row(conn, pid)
        if panel is None:
            raise ValueError("پنل موردنظر وجود ندارد.")
        strategy = str(panel.get("username_strategy") or "")
        lines = [
            f"پنل: {panel.get('name')} ({panel.get('panel_code')})",
            f"وضعیت: {panel.get('lifecycle')}",
            *([panel_transport_warning(panel)] if panel_transport_warning(panel) else []),
            "",
            f"• سقف ظرفیت: "
            f"{'بدون محدودیت' if not int(panel.get('max_clients') or 0) else int(panel['max_clients'])}",
            f"• پیشوند نام‌گذاری: {panel.get('custom_prefix') or '—'}",
            f"• الگوی نام‌گذاری: {STRATEGY_FA.get(strategy, strategy or '—')}",
            f"• دامنهٔ لینک اشتراک: {panel.get('sub_base_url') or 'تنظیم نشده'}",
            f"• اکانت تست: "
            f"{'مجاز' if int(panel.get('allow_test_account') or 0) else 'غیرمجاز'} · "
            f"{int(panel.get('test_duration_hours') or 0)} ساعت · "
            f"{int(panel.get('test_volume_mib') or 0)} مگابایت",
            f"• افزودن حجم/روز: "
            f"{'مجاز' if int(panel.get('allow_addons') or 0) else 'غیرمجاز'} · "
            f"کاربر: هر گیگ {int(panel.get('extra_gib_user_price') or 0):,} · "
            f"هر روز {int(panel.get('extra_day_user_price') or 0):,} تومان · "
            f"نماینده: هر گیگ {int(panel.get('extra_gib_rep_price') or 0):,} · "
            f"هر روز {int(panel.get('extra_day_rep_price') or 0):,} تومان",
            "",
            "برای تغییر هر گروه روی همان دکمه بزنید. هر تغییر با کنترل هم‌زمانی روی شمارهٔ "
            "نسخهٔ پنل ثبت می‌شود، بنابراین ویرایش هم‌زمان دو اپراتور مقدار یکی را پاک نمی‌کند.",
        ]
        rows = [[button(ADVANCED_FIELD_FA[field], f"v52:paneladvset:{pid}:{field}")]
                for field in ADVANCED_FIELDS]
        rows.append([button("بازگشت به جزئیات پنل", f"v52:panel:{pid}")])
        return render_page(
            "⚙️ تنظیمات پیشرفتهٔ پنل", "\n".join(lines),
            persona="admin", rows=rows, parent_callback=parent_callback or f"v52:panel:{pid}",
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(str(exc), persona="admin", parent_callback=parent_callback)


def begin_panel_advanced(ctx, panel_id, field, *, parent_callback: str | None = None):
    """Arm the text input for one advanced panel field group."""
    try:
        if not _is_root(ctx):
            raise PermissionError("تنظیمات پیشرفتهٔ پنل فقط در اختیار root است.")
        chat_type = (
            ctx.get("chat_type", "private") if isinstance(ctx, Mapping)
            else getattr(ctx, "chat_type", "private")
        )
        if str(chat_type).lower() != "private":
            raise PermissionError("تنظیمات پیشرفتهٔ پنل فقط در پیوی مدیریت انجام می‌شود.")
        selected = str(field or "").strip().lower()
        if selected not in ADVANCED_FIELDS:
            raise ValueError("گروه تنظیمات درخواستی معتبر نیست.")
        pid = _positive(panel_id, "panel_id")
        import database
        with database.get_db() as conn:
            panel = _panel_row(conn, pid)
        if panel is None:
            raise ValueError("پنل موردنظر وجود ندارد.")
        import time
        import v52_router
        page_callback = f"v52:paneladv:{pid}"
        v52_router.DEFAULT_FSM.set(
            ctx, "panel_advanced", payload={"panel_id": pid, "field": selected},
            parent_callback=page_callback, now=int(time.time()))
        return render_page(
            ADVANCED_FIELD_FA[selected], ADVANCED_FORMATS[selected],
            persona="admin", page_kind="form",
            rows=[[button("بازگشت به تنظیمات پیشرفته", page_callback)]],
            parent_callback=page_callback,
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(str(exc), persona="admin", parent_callback=parent_callback)


def apply_panel_advanced(ctx, payload, value, *, parent_callback: str | None = None):
    """Persist one advanced panel field group under a revision compare-and-swap."""
    try:
        if not _is_root(ctx):
            raise PermissionError("تنظیمات پیشرفتهٔ پنل فقط در اختیار root است.")
        state = dict(payload or {})
        pid = _positive(state.get("panel_id"), "panel_id")
        field = str(state.get("field") or "").strip().lower()
        if field not in ADVANCED_FIELDS:
            raise ValueError("گروه تنظیمات درخواستی معتبر نیست.")
        parts = [chunk.strip() for chunk in str(value or "").split("|")]
        assignments: list[str] = []
        params: list = []
        if field == "capacity":
            maximum = _advanced_int(parts[0] if parts else "", "سقف ظرفیت")
            if maximum is None:
                raise ValueError("سقف ظرفیت نمی‌تواند خالی باشد.")
            assignments.append("max_clients=?")
            params.append(maximum)
        elif field == "naming":
            while len(parts) < 2:
                parts.append("")
            prefix, strategy = parts[0], parts[1]
            if not prefix and not strategy:
                raise ValueError("هیچ تغییری ارسال نشد.")
            if prefix:
                assignments.append("custom_prefix=?")
                params.append(_clean_prefix(prefix))
            if strategy:
                assignments.append("username_strategy=?")
                params.append(_clean_strategy(strategy))
        elif field == "suburl":
            assignments.append("sub_base_url=?")
            params.append(_clean_sub_base_url(parts[0] if parts else ""))
        elif field == "test":
            while len(parts) < 3:
                parts.append("")
            allow, hours, volume = parts[:3]
            if allow:
                parsed = _advanced_int(allow, "اجازهٔ اکانت تست", maximum=1)
                assignments.append("allow_test_account=?")
                params.append(parsed)
            hours_value = _advanced_int(hours, "مدت اکانت تست", minimum=1, maximum=720)
            if hours_value is not None:
                assignments.append("test_duration_hours=?")
                params.append(hours_value)
            volume_value = _advanced_int(volume, "حجم اکانت تست", minimum=1, maximum=1048576)
            if volume_value is not None:
                assignments.append("test_volume_mib=?")
                params.append(volume_value)
        else:
            while len(parts) < 5:
                parts.append("")
            allow, gib_price, day_price, gib_rep_price, day_rep_price = parts[:5]
            if allow:
                parsed = _advanced_int(allow, "اجازهٔ افزودن حجم/روز", maximum=1)
                assignments.append("allow_addons=?")
                params.append(parsed)
            gib_value = _advanced_int(gib_price, "قیمت هر گیگ اضافه")
            if gib_value is not None:
                assignments.append("extra_gib_user_price=?")
                params.append(gib_value)
            day_value = _advanced_int(day_price, "قیمت هر روز اضافه")
            if day_value is not None:
                assignments.append("extra_day_user_price=?")
                params.append(day_value)
            gib_rep_value = _advanced_int(gib_rep_price, "قیمت هر گیگ اضافه برای نماینده")
            if gib_rep_value is not None:
                assignments.append("extra_gib_rep_price=?")
                params.append(gib_rep_value)
            day_rep_value = _advanced_int(day_rep_price, "قیمت هر روز اضافه برای نماینده")
            if day_rep_value is not None:
                assignments.append("extra_day_rep_price=?")
                params.append(day_rep_value)
        if not assignments:
            raise ValueError("هیچ تغییری ارسال نشد.")
        import database
        with database.get_db() as conn:
            current = _panel_row(conn, pid)
            if current is None:
                raise ValueError("پنل موردنظر وجود ندارد.")
            revision = int(current.get("revision") or 1)
            cursor = conn.execute(
                "UPDATE panels SET " + ",".join(assignments) + ",revision=revision+1 "
                "WHERE id=? AND revision=?",
                (*params, pid, revision),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    "این پنل هم‌زمان توسط اپراتور دیگری تغییر کرده است؛ صفحه را دوباره باز کنید."
                )
            conn.commit()
        return panel_advanced_settings(ctx, pid, parent_callback=parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(str(exc), persona="admin", parent_callback=parent_callback)


def edit_panel_policy(
    ctx,
    panel_id: int,
    policy: Mapping,
    *,
    current_revision: int,
    allowed_strategies: Sequence[str] = (),
    allowed_renew_methods: Sequence[str] = (),
    confirmed: bool = False,
    save=None,
    parent_callback: str = "v52:panel",
):
    """Validate policy changes and optionally hand a confirmed CAS write to a DB service.

    The injected save callback owns the transaction, revision CAS and unique-safe
    default-plan transition (unset current default, then set the new one).
    """
    if not _is_root(ctx):
        return render_error("ویرایش سیاست پنل فقط در اختیار root است.",
                            persona="admin", parent_callback=parent_callback)
    try:
        pid = _positive(panel_id, "panel_id")
        revision = _positive(current_revision, "current_revision")
        if not isinstance(policy, Mapping):
            raise ValueError("policy must be a mapping")
        maximum = _non_negative(policy.get("max_clients", 0), "max_clients")
        quota = _non_negative(policy.get("daily_test_quota", 0), "daily_test_quota")
        addon_gb = _integer_price(policy.get("addon_rate_gb", 0), "addon_rate_gb")
        addon_days = _non_negative(policy.get("addon_rate_days", 0), "addon_rate_days")
        finite_prices = policy.get("finite_prices", {})
        if not isinstance(finite_prices, Mapping):
            raise ValueError("finite_prices must be a mapping")
        prices = {str(key): _integer_price(value, f"finite_prices.{key}")
                  for key, value in finite_prices.items()}
        if not isinstance(policy.get("renew_guard", False), bool):
            raise ValueError("renew_guard must be boolean")
        strategy = str(policy.get("strategy") or "").strip()
        renew_method = str(policy.get("renew_method") or "").strip()
        if allowed_strategies:
            if len(set(allowed_strategies)) != 6 or len(allowed_strategies) != 6:
                raise ValueError("the approved strategy registry must contain exactly six unique names")
            if strategy not in allowed_strategies:
                raise ValueError("strategy is not in the approved six-name registry")
        elif not strategy:
            raise ValueError("strategy is required")
        if allowed_renew_methods:
            if len(set(allowed_renew_methods)) != 5 or len(allowed_renew_methods) != 5:
                raise ValueError("the approved renewal registry must contain exactly five unique methods")
            if renew_method not in allowed_renew_methods:
                raise ValueError("renew_method is not in the approved five-method registry")
        elif not renew_method:
            raise ValueError("renew_method is required")
        default_plan = policy.get("default_plan")
        normalized = {
            "max_clients": maximum,
            "capacity_unlimited": maximum == 0,
            "daily_test_quota": quota,
            "addon_rate_gb": addon_gb,
            "addon_rate_days": addon_days,
            "renew_guard": bool(policy.get("renew_guard", False)),
            "strategy": strategy,
            "renew_method": renew_method,
            "finite_prices": prices,
            "default_plan": default_plan,
        }
        next_revision = revision + 1
        if confirmed:
            if not callable(save):
                raise ValueError("confirmed policy requires a transactional save callback")
            outcome = save(
                panel_id=pid, expected_revision=revision, next_revision=next_revision,
                policy=normalized, switch_default=default_plan is not None,
            )
            return render_page(
                "سیاست پنل ثبت شد",
                f"پنل: {pid}\nRevision: {next_revision}\nظرفیت: "
                f"{'نامحدود' if maximum == 0 else maximum}\nنتیجهٔ ثبت: {outcome}",
                persona="admin", page_kind="result", parent_callback=parent_callback,
            )
        summary = (
            f"پنل: {pid}\nRevision فعلی: {revision} → پس از تأیید: {next_revision}\n"
            f"ظرفیت: {'نامحدود' if maximum == 0 else maximum}\n"
            f"استراتژی: {strategy}\nمتد تمدید: {renew_method}\n"
            f"Guard تمدید: {'روشن' if normalized['renew_guard'] else 'خاموش'}\n"
            f"نرخ افزونه: {addon_gb} GB / {addon_days} روز\n"
            f"سهمیهٔ تست روزانه: {quota}\n"
            f"تعداد قیمت‌های finite: {len(prices)}\n"
            f"پلن پیش‌فرض پیشنهادی: {default_plan if default_plan is not None else 'بدون تغییر'}\n"
            "قیمت‌های finite باید نامنفی باشند. تغییر پلن پیش‌فرض فقط در تراکنش یکتا-ایمن انجام می‌شود."
        )
        return render_page(
            "پیش‌نمایش سیاست پنل",
            summary, persona="admin", page_kind="preview", parent_callback=parent_callback,
            rows=[[button("تأیید سیاست", f"v52:panelpolicy:{pid}")]],
        )
    except (TypeError, ValueError) as exc:
        return render_error(str(exc), persona="admin", parent_callback=parent_callback)


__all__ = ["ADVANCED_FIELDS", "ADVANCED_FIELD_FA", "ADVANCED_FORMATS",
           "PANEL_TYPES", "PANEL_LIFECYCLES", "PANEL_CORE_TYPES", "PANEL_CORE_TYPE_SLUGS",
           "PANEL_SELECTABLE_TYPES",
           "PANEL_TYPE_LABELS", "STRATEGY_FA", "apply_panel_advanced", "panel_transport_warning",
           "begin_add_panel", "begin_panel_advanced", "render_panel_type_step",
           "render_panel_name_step", "render_panel_url_step", "render_panel_credential_step",
           "render_panel_connection_result", "render_panel_connection_saved",
           "panel_advanced_settings",
           "preview_panel_config", "lifecycle_flags", "preview_lifecycle", "edit_panel_policy"]
