"""Transport-neutral checkout, receipt and order status pages for v5.2.

This module never performs network I/O or financial mutations. The approved
quote/order/payment services remain the only sources of executable state.
"""
from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Collection, Mapping
from uuid import UUID
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import service_errors_fa
from ui_v52 import button, render_error, render_page

#: Every timestamp on a checkout page is shown in Tehran wall time; the epoch
#: second is what the services store, never what the operator reads.
_TEHRAN = ZoneInfo("Asia/Tehran")

#: Internal state tokens -> the words the operator reads. A token that is not in
#: the map is reported as «نامشخص» rather than echoed: ARCH-UX-002 forbids showing
#: a raw English identifier, and an unknown token is exactly the case where the
#: operator must fall back to the support route.
_PAYMENT_STATES_FA = {
    "exempt": "مصرف شخصی مدیر · بدون برداشت",
    "awaiting_payment": "در انتظار پرداخت",
    "pending": "در انتظار پرداخت",
    "paid": "پرداخت‌شده",
    "confirmed": "تأییدشده",
    "rejected": "رد شده",
    "late": "پرداخت با تأخیر",
    "reserved": "مبلغ در کیف پول محفوظ است",
    "released": "وجه محفوظ آزاد شده",
    "review": "رسید در انتظار بررسی",
    "refunded": "بازگشت‌خورده",
    "cancelled": "لغو شده",
    "canceled": "لغو شده",
    "failed": "ناموفق",
    "unknown": "نامشخص",
}
_OPERATION_STATES_FA = {
    "prepared": "آمادهٔ پردازش", "dispatching": "در حال انجام",
    "awaiting_manual": "در صف تحویل دستی", "preparing": "در حال آماده‌سازی",
    "ready": "آمادهٔ تحویل", "delivered": "انجام شده", "complete": "انجام شده",
    "definite_failure": "ناموفق", "needs_reconciliation": "نیازمند بررسی",
    "operator_review": "نیازمند بررسی", "exception": "نیازمند بررسی",
    "not_started": "شروع نشده",
    "pending": "در انتظار",
    "running": "در حال انجام",
    "in_progress": "در حال انجام",
    "succeeded": "موفق",
    "success": "موفق",
    "failed": "ناموفق",
    "cancelled": "لغو شده",
    "unknown": "نامشخص",
}
_DELIVERY_STATES_FA = {
    "notice_sent": "اعلان نتیجه ارسال شده",
    "sending": "در حال ارسال", "delivery_unknown": "ارسال نامشخص",
    "delivery_blocked": "ارسال متوقف شده",
    "not_started": "شروع نشده",
    "pending": "در انتظار",
    "in_progress": "در حال انجام",
    "delivered": "تحویل شده",
    "failed": "ناموفق",
    "cancelled": "لغو شده",
    "unknown": "نامشخص",
}
_RAILS_FA = {"wallet": "کیف پول", "card": "کارت‌به‌کارت", "exempt": "معاف از پرداخت"}
_ADDONS_FA = {"gib": "افزایش حجم (GiB)", "day": "افزایش زمان (روز)"}

_UNKNOWN_FA = "نامشخص"
_UNLIMITED_FA = "نامحدود"


def _get(value: Any, key: str, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _label_fa(value: Any, labels: Mapping[str, str]) -> str:
    """The Persian label of an internal token; never the token itself."""
    return labels.get(str(value or "").strip().lower(), _UNKNOWN_FA)


def _digits(value: Any) -> str | None:
    """The plain digits of a byte/second count, or ``None`` when it is not a number."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return None


def _gib_fa(quota_bytes: int) -> str:
    """A byte count as a readable GiB amount, trimmed of trailing zeros."""
    gib = f"{quota_bytes / (1024 ** 3):.2f}".rstrip("0").rstrip(".")
    return f"{gib} گیگابایت"


def _volume_fa(snapshot: Mapping[str, Any]) -> str:
    """The Persian volume of one side of a renewal; never a mapping or a raw key."""
    if str(snapshot.get("quota_mode") or "").strip().lower() == "unlimited":
        return _UNLIMITED_FA
    quota = _digits(snapshot.get("quota_bytes"))
    if quota is None:
        return _UNKNOWN_FA
    return f"{quota} بایت ({_gib_fa(int(quota))})"


def _expiry_fa(snapshot: Mapping[str, Any]) -> str:
    """The Persian expiry of one side of a renewal, in Tehran wall time."""
    mode = str(snapshot.get("time_mode") or "").strip().lower()
    if mode == "unlimited":
        return _UNLIMITED_FA
    if mode == "on_hold":
        return "در انتظار اولین مصرف"
    epoch = _digits(snapshot.get("expires_at"))
    if epoch is None:
        return _UNKNOWN_FA
    local = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(_TEHRAN)
    return f"{local.strftime('%Y-%m-%d %H:%M')} به وقت تهران"


def _renewal_side_fa(label: str, snapshot: Mapping[str, Any]) -> list[str]:
    """The labelled volume/time block for one side of a frozen renewal snapshot.

    ``services.renewal_calculator`` speaks in ``quota_mode``/``quota_bytes``/
    ``used_bytes``/``time_mode``/``expires_at`` (and ``days`` on the target side).
    Those keys are internal: the operator gets labelled Persian values, and every
    value passes through a formatter, so no mapping can reach the page.
    """
    lines = [f"{label}:", f"• حجم: {_volume_fa(snapshot)}"]
    used = _digits(snapshot.get("used_bytes"))
    if used is not None:
        lines.append(f"• مصرف‌شده: {used} بایت")
    lines.append(f"• انقضا: {_expiry_fa(snapshot)}")
    remaining = _digits(snapshot.get("remaining_days"))
    if remaining is not None:
        lines.append(f"• روزهای باقی‌مانده: {remaining} روز")
    added = _digits(snapshot.get("days"))
    if added is not None:
        lines.append(f"• زمان افزوده‌شدهٔ این تمدید: {added} روز")
    return lines


def _positive(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a positive integer") from exc
    if result <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return result


def _money(value: Any, label: str = "amount_toman") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer toman amount")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer toman amount") from exc
    if result < 0:
        raise ValueError(f"{label} must be a non-negative integer toman amount")
    return result


def _actor(ctx: Any) -> int:
    return _positive(_get(ctx, "actor_tg_id", _get(ctx, "telegram_id")), "actor_tg_id")


def _persona(ctx: Any, fallback: str = "user") -> str:
    value = str(_get(ctx, "persona", fallback) or fallback).lower()
    return "admin" if value in {"admin", "root"} else "rep" if value in {"rep", "representative"} else "user"


def _quote_values(quote: Mapping[str, Any]) -> tuple[int, str, list, Mapping]:
    amount = _money(quote.get("amount_toman"))
    purpose = str(quote.get("purpose") or "")
    edges = quote.get("price_edges") or []
    snapshot = quote.get("snapshot") or {}
    if not isinstance(edges, list) or not isinstance(snapshot, Mapping):
        raise ValueError("quote snapshot is malformed")
    for edge in edges:
        if not isinstance(edge, Mapping):
            raise ValueError("quote price edge is malformed")
        if "price_toman" in edge:
            _money(edge["price_toman"], "price edge")
    if edges and _money(edges[-1].get("price_toman")) != amount:
        raise ValueError("quote final price edge does not match the frozen amount")
    return amount, purpose, edges, snapshot


def _clean_spec_text(value: Any) -> str:
    text = " ".join(str(value or "").split())[:80]
    return text or _UNKNOWN_FA


def service_spec_lines(spec: Mapping[str, Any]) -> list[str]:
    """Buyer-visible service facts from the frozen spec; never internal pricing.

    Missing facts are shown as unknown rather than silently omitted, so a
    buyer can tell an incomplete catalog snapshot from a complete one.
    """
    if not isinstance(spec, Mapping):
        spec = {}
    duration = _UNKNOWN_FA
    if "duration_seconds" in spec:
        seconds = spec["duration_seconds"]
        if type(seconds) is int and 0 < seconds < 2**63:
            for unit, size in (("روز", 86400), ("ساعت", 3600), ("دقیقه", 60), ("ثانیه", 1)):
                if seconds % size == 0:
                    duration = f"{seconds // size} {unit}"
                    break
    else:
        days = _digits(spec.get("days", spec.get("duration_days")))
        if days and int(days) > 0:
            duration = f"{days} روز"
    volume = _UNKNOWN_FA
    if str(spec.get("quota_mode") or "").lower() == "unlimited":
        volume = _UNLIMITED_FA
    elif _digits(spec.get("quota_bytes")) is not None:
        volume = _gib_fa(int(spec["quota_bytes"]))
    elif spec.get("gb") is not None:
        volume = f"{_clean_spec_text(spec.get('gb'))} گیگابایت"
    inbound = spec.get("inbound_name") or spec.get("inbound") or spec.get("protocol")
    if "inbound_ids" in spec:
        inbound = None
        ids = spec["inbound_ids"]
        protocols = spec.get("inbound_protocols")
        labels = spec.get("inbound_labels")
        if isinstance(ids, (tuple, list)) and ids and all(type(i) is int and i > 0 for i in ids):
            selected = []
            for inbound_id in ids:
                protocol = protocols.get(str(inbound_id)) if isinstance(protocols, Mapping) else None
                details = labels.get(str(inbound_id)) if isinstance(labels, Mapping) else None
                details = details if isinstance(details, Mapping) else {}
                label = _clean_spec_text(details["name"]) if details.get("name") else f"شناسه {inbound_id}"
                port = details.get("port")
                if type(port) is int and 0 < port <= 65535:
                    label += f" · پورت {port}"
                if protocol in ("vless", "vmess"):
                    label += f" ({protocol.upper()})"
                selected.append(label)
            inbound = "، ".join(selected)
    location = spec.get("location") or spec.get("node_name") or spec.get("node")
    delivery = spec.get("delivery_method") or spec.get("delivery") or "لینک اشتراک و کانفیگ پس از تحویل موفق"
    expiry_basis = ("از اولین مصرف" if spec.get("start_policy") == "first_usage" else
                    spec.get("expiry_basis") or "از زمان تحویل موفق سرویس")
    return [
        f"مدت سرویس: {duration}",
        f"حجم سرویس: {volume}",
        f"این‌باند/پروتکل: {_clean_spec_text(inbound)}",
        f"لوکیشن/نود: {_clean_spec_text(location)}",
        f"مبنای انقضا: {_clean_spec_text(expiry_basis)}",
        f"روش تحویل: {_clean_spec_text(delivery)}",
    ]


def _quote_lines(amount: int, quote: Mapping[str, Any], edges: list) -> list[str]:
    # CP0166 SVC-34: the internal price chain (upstream edges, seller/buyer
    # keys, margins) is never rendered to the buyer. Only the frozen final
    # amount and the buyer's own coupon are buyer-visible.
    lines = [f"مبلغ نهایی: {amount:,} تومان"]
    lines.append(f"شناسهٔ پیش‌فاکتور: {display_reference('Q', quote.get('quote_id')) or 'شناسه در جریان تسویه'}")
    spec = quote.get("spec") or (quote.get("snapshot") or {}).get("spec", {})
    coupon = quote.get("coupon") or spec.get("coupon")
    if isinstance(coupon, Mapping):
        percent = coupon.get("discount_percent") or coupon.get("percent")
        cap = coupon.get("cap_toman")
        applied = coupon.get("applied_discount_toman", coupon.get("discount_toman", 0))
        if percent:
            cap_text = f"؛ سقف تخفیف: {_money(cap):,} تومان" if cap is not None else ""
            lines.append(f"کد تخفیف: {coupon.get('code', '—')}؛ {percent}٪{cap_text}؛ "
                         f"تخفیف اعمال‌شده: {_money(applied):,} تومان")
        else:
            lines.append(f"کد تخفیف: {coupon.get('code', '—')}؛ تخفیف: {_money(applied):,} تومان")
    if spec.get("cashback"):
        lines.append(f"پاداش پس از تکمیل خرید: {spec['cashback']['amount_toman']:,} تومان")
    return lines


def coupon_option(quote):
    quote_id = quote.get("quote_id", "")
    spec = quote.get("spec") or (quote.get("snapshot") or {}).get("spec", {})
    if (isinstance(quote_id, str) and len(quote_id) == 32 and all(c in "0123456789abcdef" for c in quote_id)
            and not spec.get("coupon") and quote.get("amount_toman", 0) > 0):
        return [button("ورود کد تخفیف", f"v52:coupon:{quote_id}")]
    return []


def wallet_option(ctx, quote):
    quote_id = quote.get("quote_id", "")
    spec = (quote.get("snapshot") or {}).get("spec", {})
    if (isinstance(quote_id, str) and len(quote_id) == 32 and all(c in "0123456789abcdef" for c in quote_id)
            and spec.get("payer_tg_id") == _actor(ctx) and quote.get("price_edges")
            and quote.get("amount_toman", 0) > 0):
        label = "پرداخت از اعتبار نماینده" if spec.get("buyer_rep_id") is not None or (spec.get("account_checkout") or {}).get("buyer_rep") is not None else "پرداخت از کیف پول"
        return [button(label, f"v52:wallet:{quote_id}")]
    return []


def preview_wallet_checkout(ctx, result):
    available = result["available"]
    balance = "اعتبار نامحدود" if available is None else f"{available:,} تومان"
    body = f"مبلغ کامل سفارش: {result['amount_toman']:,} تومان\nماندهٔ قابل‌مصرف: {balance}"
    if result.get("recipient"):
        body += f"\nگیرنده: {result['recipient']}"
    confirmation = result.get("confirmation")
    if confirmation is None:
        body += "\nمانده یا اعتبار لازم برای همهٔ بخش‌های پرداخت کافی نیست."
    return render_page(
        "تأیید پرداخت از اعتبار" if result.get("parent_callback") else "تأیید پرداخت کیف‌پولی",
        body, persona=_persona(ctx), page_kind="preview",
        parent_callback=result.get("parent_callback", "v52:orders"),
        rows=[[button("تأیید پرداخت", confirmation["callback_ok"]), button("لغو", confirmation["callback_no"])]]
        if confirmation else [],
    )


def preview_buy(
    ctx: Any,
    plan_code: str,
    *,
    quote: Mapping[str, Any],
    parent_callback: str | None = None,
    persona: str | None = None,
    recipient: str | None = None,
):
    """Render the exact amount in an immutable quote; do not reprice or subtract coupons."""
    try:
        if not isinstance(quote, Mapping):
            raise ValueError("an immutable price quote is required")
        code = str(plan_code or "").strip()
        if not code:
            raise ValueError("plan_code is required")
        amount, purpose, edges, snapshot = _quote_values(quote)
        if purpose and purpose not in {"vpn_buy", "sale", "personal_use"}:
            raise ValueError("quote purpose is not a purchase")
        if amount <= 0 and purpose != "personal_use":
            raise ValueError("paid purchase quote must be positive")
        spec = snapshot.get("spec", {})
        lines = [f"پلن: {_clean_spec_text(spec.get('plan_name') or code)}", *service_spec_lines(spec), *_quote_lines(amount, quote, edges)]
        if spec.get("panel_name"):
            lines.insert(1, f"پنل: {_clean_spec_text(spec['panel_name'])}")
        from purchase_checkout import customer_issuance
        issued = customer_issuance(quote)
        rows = [] if issued else [[button("روش پرداخت", f"v52:order:{quote.get('order_id', quote.get('quote_id', code))}")]]
        if issued:
            if recipient:
                lines.insert(1, f"گیرنده: {recipient}")
            lines.append("هزینه از اعتبار نماینده تأمین می‌شود و سرویس برای مشتری منتخب است.")
        if wallet := wallet_option(ctx, quote):
            rows.append(wallet)
        if coupon := coupon_option(quote):
            rows.append(coupon)
        if copy := reference_copy_row("کپی پیش‌فاکتور", public_reference("Q", quote.get("quote_id"))):
            rows.append(copy)
        return render_page("پیش‌نمایش خرید", "\n".join(lines),
                           persona=persona or _persona(ctx), page_kind="preview",
                           parent_callback=parent_callback, rows=rows)
    except (TypeError, ValueError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


def preview_renew(
    ctx: Any,
    account_id: int,
    plan_code: str,
    *,
    quote: Mapping[str, Any],
    wallet_balance: int | None = None,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    redirect_callback: str | None = None,
    parent_callback: str | None = None,
    persona: str | None = None,
):
    """Show the before/after renewal values from the same frozen quote used by execution.

    When *wallet_balance* is provided the page appends a line comparing the
    quote amount against the wallet balance and replaces the default ``ادامه``
    button with a conditional deduction or top-up button.
    """
    try:
        aid = _positive(account_id, "account_id")
        code = str(plan_code or "").strip()
        if not code or not isinstance(quote, Mapping):
            raise ValueError("plan_code and immutable renewal quote are required")
        amount, purpose, edges, snapshot = _quote_values(quote)
        if purpose and purpose not in {"vpn_renew", "renewal"}:
            raise ValueError("quote purpose is not a renewal")
        spec = quote.get("spec")
        if not isinstance(spec, Mapping):
            spec = snapshot.get("spec", {})
        frozen = snapshot.get("before_after_renewal", {})
        if not isinstance(frozen, Mapping):
            frozen = {}
        selected_before = before if before is not None else frozen.get("before")
        selected_after = after if after is not None else frozen.get("after", frozen.get("renewal"))
        if not isinstance(selected_before, Mapping) or not isinstance(selected_after, Mapping):
            raise ValueError("renewal quote must contain before and after snapshots")
        if before is not None and frozen.get("before") is not None and dict(before) != dict(frozen["before"]):
            raise ValueError("before snapshot differs from the frozen quote")
        if after is not None and frozen.get("after") is not None and dict(after) != dict(frozen["after"]):
            raise ValueError("after snapshot differs from the frozen quote")
        lines = [f"تعرفه: {_clean_spec_text(spec.get('plan_name') or 'تمدید سرویس')}", *_quote_lines(amount, quote, edges),
                 *_renewal_side_fa("وضعیت پیش از تمدید", selected_before)]
        start = "اولین مصرف" if spec.get("start_policy") == "first_usage" else "فعال‌سازی"
        if spec.get("mode") == "reserve":
            lines.extend(["📦 رزرو اجباری · اکنون سرویس تغییر نمی‌کند.",
                          f"پس از تمدید: {spec['plan_quota_bytes']/1024**3:g} گیگ، {spec['days']} روز از {start}",
                          "با رسیدن حجم یا زمان به آستانه، بسته جایگزین و مصرف صفر می‌شود. مانده منتقل نمی‌شود."])
        else:
            lines.extend(_renewal_side_fa("وضعیت پس از تمدید", selected_after))
            if spec.get("start_policy") == "first_usage":
                lines.append(f"{spec['days']} روز از اولین مصرف")
        callback = redirect_callback or f"v52:renew:{aid}:{code}"
        if wallet_balance is not None:
            balance = _money(wallet_balance, "wallet_balance")
            lines.append(f"مبلغ پلن: {amount:,} تومان | موجودی شما: {balance:,} تومان")
            if balance >= amount:
                rows = [[button("✅ کسر از کیف پول", callback)]]
            else:
                rows = [[button("💳 شارژ سریع کیف پول", callback)]]
        else:
            rep_funded = (spec.get("account_checkout") or {}).get("buyer_rep") is not None
            rows = [] if rep_funded else [[button("ادامه", callback)]]
            if spec.get("personal_use") is True and amount == 0:
                rows = [[button("تأیید رزرو شخصی مدیر · رایگان", callback)]]
            if wallet := wallet_option(ctx, quote):
                rows.append(wallet)
        if coupon := coupon_option(quote):
            rows.append(coupon)
        if copy := reference_copy_row("کپی پیش‌فاکتور", public_reference("Q", quote.get("quote_id"))):
            rows.append(copy)
        return render_page("پیش‌نمایش تمدید", "\n".join(lines),
                           persona=persona or _persona(ctx), page_kind="preview",
                           parent_callback=parent_callback,
                           rows=rows)
    except (TypeError, ValueError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


def preview_addon(ctx, account_id: int, *, quote: Mapping[str, Any]):
    amount, purpose, edges, snapshot = _quote_values(quote)
    if purpose != "vpn_addon":
        raise ValueError("پیش‌نمایش قیمت برای خرید افزونه صادر نشده است.")
    spec = snapshot["spec"]
    unit = f"{spec['add_bytes'] // 1024**3} گیگابایت" if spec["add_bytes"] else f"{spec['add_days']} روز"
    card = [] if (spec.get("account_checkout") or {}).get("buyer_rep") is not None else [
        button("ادامه به پرداخت", f"v52:order:{quote['quote_id']}")]
    body = [f"افزونه: {unit}", *_quote_lines(amount, quote, edges),
            *_renewal_side_fa("پیش از افزونه", spec["before"]),
            *_renewal_side_fa("پس از افزونه", spec["after"])]
    return render_page(
        "پیش‌نمایش افزونه", "\n".join(body), persona=_persona(ctx), page_kind="preview",
        parent_callback=f"v52:addon:{account_id}",
        rows=[card, wallet_option(ctx, quote),
              reference_copy_row("کپی پیش‌فاکتور", public_reference("Q", quote.get("quote_id")))],
    )


def begin_addon(
    ctx: Any,
    account_id: int,
    addon_type: str = "gib",
    value: int | float | None = None,
    *,
    on_hold: bool = False,
    available_kinds: Collection[str] = ("gib", "day"),
    parent_callback: str | None = None,
    persona: str | None = None,
):
    """Open an add-on draft; on-hold accounts may add quota but not days."""
    try:
        aid = _positive(account_id, "account_id")
        kind = str(addon_type or "").strip().lower()
        if kind not in {"gib", "day"}:
            raise ValueError("addon_type must be gib or day")
        if on_hold and kind == "day":
            raise ValueError("افزودن روز برای حساب معلق مجاز نیست؛ فقط افزایش حجم امکان‌پذیر است.")
        if value is None:
            rows = []
            if "gib" in available_kinds:
                rows.append([button("افزایش حجم (GiB)", f"v52:addon:{aid}:gib")])
            if "day" in available_kinds and not on_hold:
                rows.append([button("افزایش زمان (روز)", f"v52:addon:{aid}:day")])
            return render_page(
                "افزونهٔ حساب",
                f"حساب: {aid}\nنوع افزونه را انتخاب کنید."
                + ("\nاین حساب معلق است؛ گزینهٔ زمان مسدود است." if on_hold else ""),
                persona=persona or _persona(ctx), page_kind="form",
                parent_callback=parent_callback, rows=rows,
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError("مقدار افزونه باید مثبت باشد")
        if kind == "gib":
            if float(value) != int(value):
                raise ValueError("حجم افزونه باید تعداد صحیح GiB باشد")
            display = f"{int(value)} GiB"
        else:
            if float(value) != int(value):
                raise ValueError("زمان افزونه باید تعداد صحیح روز باشد")
            display = f"{int(value)} روز"
        return render_page(
            "پیش‌نمایش افزونه",
            f"حساب: {aid}\nنوع: {_label_fa(kind, _ADDONS_FA)}\nمقدار: {display}\n"
            "قیمت فقط از برآورد نهایی سرویس قیمت‌گذاری خوانده می‌شود.",
            persona=persona or _persona(ctx), page_kind="preview",
            parent_callback=parent_callback,
            rows=[[button("بازگشت به حساب", f"v52:account:{aid}")]],
        )
    except (TypeError, ValueError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


def addon_unavailable(ctx, account_id, *, parent_callback=None, persona=None):
    """SVC-58: one-dimensional addon cannot revive an exhausted account.

    Combined volume+days pricing basis (who pays for the dead period) is an
    owner policy decision, so this stays fail-closed and routes to plan
    renewal, which already restarts both dimensions from max(expiry, now).
    """
    aid=_positive(account_id,"account_id")
    return render_page(
        "افزونهٔ حساب",
        f"حساب: {aid}\n"
        "افزونهٔ یک‌بعدی (فقط حجم یا فقط روز) این حساب را قابل استفاده نمی‌کند، "
        "چون بُعد دیگر هم تمام شده یا منقضی است. برای فعال‌سازی دوباره از "
        "«تمدید سرویس» استفاده کنید؛ اگر تعرفهٔ تمدید فعالی نیست، ابتدا مدیر "
        "باید تعرفهٔ تمدید را فعال کند.",
        persona=persona or _persona(ctx), page_kind="form",
        parent_callback=parent_callback,
        rows=[[button("تمدید سرویس", f"v52:renew:{aid}")]],
    )

def choose_rail(
    ctx: Any,
    order: Mapping[str, Any],
    rail: str,
    *,
    wallet_balance: int | None = None,
    parent_callback: str | None = None,
    persona: str | None = None,
):
    """Select exactly one supported rail; wallet requires full available coverage."""
    try:
        if not isinstance(order, Mapping):
            raise ValueError("order snapshot is required")
        actor = _actor(ctx)
        if int(order.get("actor_tg_id", actor)) != actor:
            raise PermissionError("order belongs to another actor")
        order_id = str(order.get("order_id") or "").strip()
        if not order_id:
            raise ValueError("order_id is required")
        amount = _money(order.get("amount_toman"))
        selected = str(rail or "").strip().lower()
        if selected in {"mixed", "split", "wallet+card", "wallet_card"}:
            raise ValueError("پرداخت ترکیبی مجاز نیست؛ یک روش پرداخت برای کل مبلغ انتخاب کنید.")
        if selected not in {"wallet", "card", "card_to_card", "exempt"}:
            raise ValueError("روش پرداخت پشتیبانی نمی‌شود")
        if selected == "wallet":
            if amount <= 0:
                raise ValueError("پرداخت کیف‌پولی فقط برای سفارش مبلغ‌دار معتبر است")
            if wallet_balance is None:
                raise ValueError("ماندهٔ قابل‌مصرف کیف‌پول باید از سرویس مالی خوانده شود؛ این صفحه خودش موجودی نمی‌سازد.")
            balance = _money(wallet_balance, "wallet_balance")
            if balance < amount:
                return render_page(
                    "موجودی ناکافی",
                    f"مبلغ سفارش: {amount:,} تومان\nماندهٔ قابل‌مصرف: {balance:,} تومان\n"
                    "برداشت جزئی یا ترکیب روش‌ها انجام نمی‌شود.",
                    persona=persona or _persona(ctx), page_kind="error",
                    parent_callback=parent_callback,
                    rows=[[button("انتخاب کارت‌به‌کارت", f"v52:pay:{order_id}:card")]],
                )
        if selected == "exempt" and amount != 0:
            raise ValueError("روش معاف فقط برای سفارش صفرمبلغ مجاز است")
        if selected in {"card", "card_to_card"} and amount <= 0:
            raise ValueError("پرداخت کارت‌به‌کارت به مبلغ مثبت نیاز دارد")
        normalized = "card" if selected == "card_to_card" else selected
        return render_page(
            "تأیید روش پرداخت",
            f"سفارش: {display_reference('S', order_id)}\nروش: {_label_fa(normalized, _RAILS_FA)}\nمبلغ کامل: {amount:,} تومان\n"
            "انتخاب روش به‌تنهایی پرداخت یا تحویل را انجام نمی‌دهد.",
            persona=persona or _persona(ctx), page_kind="preview",
            parent_callback=parent_callback,
            rows=[[button("ادامه", f"v52:pay:{order_id}:{'card' if normalized == 'card' else normalized}")]],
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


def preview_receipt(
    ctx: Any,
    attempt: Mapping[str, Any],
    *,
    order: Mapping[str, Any],
    bank_card: Mapping[str, Any] | None = None,
    parent_callback: str | None = None,
    persona: str | None = None,
):
    """Show full card instructions only to the payer; never treat a photo as proof by itself."""
    try:
        if not isinstance(attempt, Mapping) or not isinstance(order, Mapping):
            raise ValueError("payment attempt and order snapshots are required")
        actor = _actor(ctx)
        if int(order.get("actor_tg_id", actor)) != actor:
            raise PermissionError("payment instructions are private to the payer")
        if str(order.get("status") or "awaiting_payment") != "awaiting_payment":
            raise ValueError("order is not awaiting payment")
        amount = _money(order.get("amount_toman"))
        attempt_amount = _money(attempt.get("amount_toman", amount))
        if attempt_amount != amount:
            raise ValueError("partial or mixed receipt amounts are not accepted")
        card = bank_card or attempt.get("card") or {}
        if not isinstance(card, Mapping):
            raise ValueError("assigned bank card snapshot is unavailable")
        number = str(card.get("card_number") or card.get("number") or "").strip()
        holder = str(card.get("card_holder") or card.get("holder") or "").strip()
        if not number or not holder:
            raise ValueError("payer card details are incomplete")
        bank = str(card.get("bank_name") or card.get("bank") or "—")
        lines = [
            f"سفارش: {display_reference('S', order.get('order_id'))}",
            f"مبلغ کامل: {amount:,} تومان",
            f"بانک: {bank}",
            f"شماره کارت مقصد: {number}",
            f"دارنده کارت: {holder}",
            "پس از انتقال، فقط یک تصویر رسید ارسال کنید؛ تصویر به‌تنهایی تأیید پرداخت یا تحویل نیست.",
        ]
        return render_page(
            "اطلاعات پرداخت کارت‌به‌کارت", "\n".join(lines),
            persona=persona or _persona(ctx), page_kind="payment",
            parent_callback=parent_callback,
            rows=[[button("ارسال رسید", f"v52:receipt:{attempt.get('attempt_id', '')}")],
                  reference_copy_row("کپی کد خرید", public_reference("S", order.get("order_id")))],
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


_ORDER_STATES_FA = {
    "awaiting_payment": "در انتظار پرداخت", "pending_review": "در انتظار بررسی",
    "accepted": "پذیرفته شده", "completed": "تکمیل شده", "exception": "نیازمند پیگیری",
    "expired": "منقضی شده", "cancelled": "لغو شده", "closed_refunded": "بسته شده",
}
_ORDER_PURPOSES_FA = {
    "vpn_buy": "خرید سرویس", "vpn_renew": "تمدید سرویس", "vpn_addon": "افزونه سرویس",
    "wallet_topup": "شارژ کیف پول", "rep_settlement": "تسویه نمایندگی",
    "digital_product_buy": "خرید کالای دیجیتال",
}


def order_scope(conn, ctx):
    from authorization_policy import current
    from quote_service import _bot_context
    from telegram_identity import family

    actor = _actor(ctx)
    bot = _positive(_get(ctx, "bot_id"), "bot_id")
    if _get(ctx, "chat_type") != "private" or _get(ctx, "chat_id") != actor:
        raise PermissionError("سفارش‌ها فقط در گفت‌وگوی خصوصی همان حساب قابل مشاهده‌اند.")
    current(conn, actor, bot_id=bot)
    return bot, _bot_context(conn, bot)["merchant_key"], family(conn, actor)


def _legacy_reference(kind, value):
    """Losslessly encode canonical order/quote identifiers; keep legacy IDs readable."""
    raw = str(value or "")
    try:
        identity = UUID(raw)
    except ValueError:
        return raw
    canonical = str(identity) if kind == "S" else identity.hex
    if raw != canonical:
        return raw
    return kind + "-" + urlsafe_b64encode(identity.bytes).decode("ascii").rstrip("=")


def public_reference(kind, value, *, conn=None):
    from purchase_references import find

    fallback = _legacy_reference(kind, value)
    if not fallback or not fallback.startswith(kind + "-") or len(fallback) != 24:
        return fallback
    if conn is not None:
        return find(conn, kind, value) or fallback
    import database

    with database.get_db() as read:
        return find(read, kind, value) or fallback


def display_reference(kind, value, *, conn=None):
    from purchase_references import display

    return display(public_reference(kind, value, conn=conn))


def resolve_order_reference(conn, value, bot, merchant):
    from purchase_references import resolve_order

    return resolve_order(conn, _decode_public_order(value), bot=bot, merchant=merchant)


def receipt_reference(receipt, *, conn=None):
    if receipt.get("order_id"):
        return public_reference("S", receipt["order_id"], conn=conn)
    return str(receipt.get("tracking_code") or "")


def reference_copy_row(label, reference):
    """Native Telegram copy when available. The same value remains in the body."""
    import telegram

    copy_button = getattr(telegram, "CopyTextButton", None)
    if copy_button is None or not reference or len(reference) > 256:
        return []
    return [telegram.InlineKeyboardButton(label, copy_text=copy_button(text=reference))]


def _decode_public_order(value):
    raw = str(value or "")
    if len(raw) == 24 and raw.startswith("S-"):
        try:
            canonical = str(UUID(bytes=urlsafe_b64decode(raw[2:] + "==")))
        except ValueError:
            return raw
        if _legacy_reference("S", canonical) == raw:
            return canonical
    return raw


def purchase_support_context(conn, ctx, *, order_id=None, receipt_id=None):
    """Resolve a support subject from the same private buyer/tenant scope as order history."""
    from telegram_identity import placeholders

    bot, merchant, actors = order_scope(conn, ctx)
    marks = placeholders(actors)
    receipt = None
    order_id = resolve_order_reference(conn, order_id, bot, merchant)
    if receipt_id is not None:
        receipt = conn.execute(
            f"SELECT order_id,tracking_code,amount_toman,status FROM payment_receipts "
            f"WHERE id=? AND bot_id=? AND merchant_key=? AND user_id IN ({marks})",
            (receipt_id, bot, merchant, *actors),
        ).fetchone()
        if receipt is None or not receipt["order_id"]:
            raise PermissionError("رسید در محدودهٔ حساب شما پیدا نشد.")
        order_id = receipt["order_id"]
    order = conn.execute(
        f"SELECT order_id,purpose,amount_toman,status,created_at FROM payment_orders "
        f"WHERE order_id=? AND bot_id=? AND merchant_key=? AND actor_tg_id IN ({marks})",
        (order_id, bot, merchant, *actors),
    ).fetchone()
    if order is None:
        raise PermissionError("سفارش در محدودهٔ حساب شما پیدا نشد.")
    reference = display_reference("S", order["order_id"], conn=conn)
    amount = order["amount_toman"] if receipt is None else receipt["amount_toman"]
    if receipt is None:
        subject = f"سفارش {reference}"
        status = _label_fa(order["status"], _ORDER_STATES_FA)
    else:
        from finance_manager import receipt_status_label
        subject = f"رسید سفارش {reference}"
        status = receipt_status_label(receipt["status"])
    date = datetime.fromtimestamp(order["created_at"], tz=timezone.utc).astimezone(_TEHRAN)
    body = (f"{subject}\nنوع: {_label_fa(order['purpose'], _ORDER_PURPOSES_FA)}"
            f"\nمبلغ: {amount:,} تومان\nوضعیت: {status}\nزمان سفارش: {date:%Y-%m-%d %H:%M}")
    return str(order["order_id"]), body


def _order_payment_state(conn, order):
    from order_service import _quote_holds
    import json

    order_id = order["order_id"]
    if (order["payment_rail"] == "exempt" and order["purpose"] == "vpn_renew"
            and order["amount_toman"] == 0 and order["status"] in {"accepted", "completed"}
            and conn.execute("SELECT 1 FROM reserved_packages WHERE order_id=?", (order_id,)).fetchone()):
        return "exempt"
    if order["payment_rail"] == "wallet":
        quote = conn.execute(
            "SELECT price_edges_json FROM quotes WHERE quote_id=? AND actor_tg_id=? AND bot_id=? "
            "AND merchant_key=? AND amount_toman=? AND purpose=?",
            (order["quote_id"], order["actor_tg_id"], order["bot_id"], order["merchant_key"],
             order["amount_toman"], order["purpose"]),
        ).fetchone()
        try:
            expected = _quote_holds({"price_edges": json.loads(quote[0])}) if quote else {}
        except (TypeError, ValueError):
            return "unknown"
        holds = conn.execute(
            "SELECT h.source_key,h.amount_toman,h.state,h.captured_ledger_id,l.order_id AS ledger_order,"
            "l.transaction_type,l.amount,l.business_key FROM financial_holds h "
            "LEFT JOIN financial_ledger l ON l.id=h.captured_ledger_id WHERE h.order_id=?", (order_id,),
        ).fetchall()
        if expected and expected == {h["source_key"]: h["amount_toman"] for h in holds}:
            if all(h["state"] == "active" and h["captured_ledger_id"] is None for h in holds):
                return "reserved"
            if all(h["state"] == "captured" and
                   (h["ledger_order"], h["transaction_type"], h["amount"], h["business_key"]) ==
                   (order_id, "debit", h["amount_toman"], f"order:{order_id}:capture:{h['source_key']}")
                   for h in holds):
                reversal = conn.execute(
                    "SELECT 1 FROM financial_ledger l JOIN financial_holds h ON h.captured_ledger_id=l.reversal_of "
                    "WHERE h.order_id=? LIMIT 1", (order_id,),
                ).fetchone()
                return "unknown" if reversal else "paid"
            if all(h["state"] == "released" and h["captured_ledger_id"] is None for h in holds):
                return "released"
    elif order["payment_rail"] == "card_to_card":
        from telegram_identity import current

        row = conn.execute(
            "SELECT a.state,a.verified_at,r.status,r.amount_toman FROM payment_attempts a "
            "LEFT JOIN payment_receipts r ON r.payment_attempt_id=a.attempt_id AND r.order_id=a.order_id "
            "AND r.bot_id=? AND r.merchant_key=a.merchant_key AND r.user_id IN (?,?) "
            "WHERE a.order_id=? AND a.merchant_key=? AND a.rail='card_to_card' AND a.amount_toman=? "
            "ORDER BY (r.status='approved') DESC,a.created_at DESC,a.attempt_id LIMIT 1",
            (order["bot_id"], order["actor_tg_id"], current(conn, order["actor_tg_id"]),
             order_id, order["merchant_key"], order["amount_toman"]),
        ).fetchone()
        if row:
            if (row[0] == "succeeded" and row[1] is not None and row[2] == "approved"
                    and row[3] == order["amount_toman"]):
                return "confirmed"
            if row[2] == "pending":
                return "review"
            if row[2] == "rejected":
                return "rejected"
            if row[0] == "pending":
                return "awaiting_payment"
    return "unknown"


def _delivered_service_account(conn, order, bot, actors):
    from telegram_identity import placeholders

    if order["purpose"] not in {"vpn_buy", "vpn_renew", "vpn_addon"} or order["status"] != "completed":
        return None
    row = conn.execute(
        "SELECT a.id FROM panel_operations op JOIN accounts a ON a.id=op.account_id AND a.panel_id=op.panel_id "
        "WHERE op.order_id=? AND op.bot_id=? AND op.state='succeeded' "
        f"AND op.actor_tg_id IN ({placeholders(actors)}) AND a.owner_tg_id IN ({placeholders(actors)}) "
        "ORDER BY op.created_at DESC,op.operation_id DESC LIMIT 1",
        (order["order_id"], bot, *actors, *actors),
    ).fetchone()
    return int(row[0]) if row else None


def delivered_account_for_order(ctx, order_id):
    """Resolve an order's delivered account under the current buyer scope."""
    import database
    from telegram_identity import placeholders

    with database.get_db() as conn:
        conn.execute("BEGIN")
        bot, merchant, actors = order_scope(conn, ctx)
        order_id = resolve_order_reference(conn, order_id, bot, merchant)
        order = conn.execute(
            "SELECT * FROM payment_orders WHERE order_id=? AND bot_id=? AND merchant_key=? "
            f"AND actor_tg_id IN ({placeholders(actors)})",
            (order_id, bot, merchant, *actors),
        ).fetchone()
        account = _delivered_service_account(conn, order, bot, actors) if order else None
        if account is None:
            raise PermissionError("سرویس تحویل‌شده در محدودهٔ این سفارش یافت نشد.")
        return account


def order_detail(ctx, order_id, page=1, *, snapshot=None):
    import database
    from telegram_identity import placeholders

    parent = f"v52:orders:{page}"
    try:
        with database.get_db() as conn:
            conn.execute("BEGIN")
            bot, merchant, actors = order_scope(conn, ctx)
            order_id = resolve_order_reference(conn, order_id, bot, merchant)
            order = conn.execute(
                f"SELECT * FROM payment_orders WHERE order_id=? AND bot_id=? AND merchant_key=? "
                f"AND actor_tg_id IN ({placeholders(actors)})", (order_id, bot, merchant, *actors),
            ).fetchone()
            if order is None:
                raise PermissionError("این سفارش در محدودهٔ حساب شما پیدا نشد.")
            if snapshot is not None and any(snapshot.get(key) != order[key]
                                            for key in ("actor_tg_id", "bot_id", "merchant_key", "revision")):
                raise PermissionError("اطلاعات سفارش تغییر کرده است. فهرست را دوباره باز کنید.")
            payment = _order_payment_state(conn, order)
            op = conn.execute(
                "SELECT operation_id,state,idempotency_key FROM panel_operations WHERE order_id=? AND bot_id=? "
                f"AND actor_tg_id IN ({placeholders(actors)}) ORDER BY created_at DESC,operation_id DESC LIMIT 1",
                (order_id, bot, *actors),
            ).fetchone()
            fulfillment = conn.execute("SELECT state FROM goods_fulfillments WHERE order_id=?", (order_id,)).fetchone()
            job = conn.execute("SELECT state FROM scheduled_jobs WHERE job_key=? AND kind='fulfill_order'",
                               ("fulfill:order:" + order_id,)).fetchone()
            operation = op["state"] if op else fulfillment[0] if fulfillment else job[0] if job else "unknown"
            if fulfillment and fulfillment[0] == "delivered":
                delivery = "delivered"
            else:
                resource, purpose, key = ("goods_order", "digital_goods", order_id)
                event = f"digital-order:{order_id}"
                if order["purpose"] != "digital_product_buy":
                    resource, purpose = ("operation", "panel_operation_result")
                    key = op["operation_id"] if op else None
                    result = {"succeeded": "succeeded", "definite_failure": "failed"}.get(op["state"] if op else None)
                    if result == "succeeded" and str(op["idempotency_key"]).startswith("reservation:"):
                        result = "reservation_owner"
                    event = f"panel-operation:{key}:{result}" if key and result else None
                notice = conn.execute(
                    "SELECT state,message_id,resource_id FROM delivery_outbox "
                    "WHERE bot_id=? AND purpose=? AND resource_type=? AND event_key=? AND thread_id IS NULL "
                    f"AND chat_id IN ({placeholders(actors)}) ORDER BY id DESC LIMIT 1",
                    (bot, purpose, resource, event, *actors),
                ).fetchone() if event else None
                delivery = "unknown"
                if notice:
                    from crypto_store import CryptoStoreError, decrypt_secret
                    try:
                        matches = decrypt_secret(notice["resource_id"], "hstagent/columns/v1") == key
                    except CryptoStoreError:
                        matches = False
                    if matches:
                        delivery = notice["state"]
                        if delivery == "sent":
                            delivery = ("notice_sent" if resource == "operation" else "delivered") if notice["message_id"] else "unknown"
            snapshot = dict(order)
            if not op and order["purpose"] == "vpn_renew" and order["status"] == "accepted":
                snapshot["reserved"] = bool(conn.execute(
                    "SELECT 1 FROM reserved_packages WHERE order_id=? AND status='pending'", (order_id,)).fetchone())
            asset = None
            if order["purpose"] == "digital_product_buy" and delivery == "delivered" and order["status"] in {"accepted", "completed"}:
                from uuid import UUID
                try:
                    if str(UUID(str(order_id))) == order_id:
                        asset = ("کالای تحویل‌شده", f"user:dga:{order_id}:{page}")
                except ValueError:
                    pass
            elif _delivered_service_account(conn, order, bot, actors):
                asset = ("سرویس تحویل‌شده", f"v52:oa:{page}:{order_id}")
            receipt = conn.execute(
                f"SELECT id FROM payment_receipts WHERE order_id=? AND bot_id=? AND merchant_key=? "
                f"AND user_id IN ({placeholders(actors)}) ORDER BY id DESC LIMIT 1",
                (order_id, bot, merchant, *actors),
            ).fetchone()
        return _render_order(ctx, snapshot, payment, operation, delivery, parent, _persona(ctx),
                             asset=asset, support_page=page, receipt_id=receipt[0] if receipt else None)
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=_persona(ctx), parent_callback=parent)


def _render_order(ctx, order, payment_state, operation_state, delivery_state, parent_callback, persona, *, asset=None, support_page=1, receipt_id=None):
    lines = [
        f"سفارش: {display_reference('S', order['order_id'])}",
        f"نوع: {_label_fa(order.get('purpose'), _ORDER_PURPOSES_FA)}",
        f"مبلغ: {_money(order.get('amount_toman')):,} تومان",
        f"وضعیت سفارش: {_label_fa(order.get('status'), _ORDER_STATES_FA)}",
        f"وضعیت پرداخت: {_label_fa(payment_state, _PAYMENT_STATES_FA)}",
        f"وضعیت عملیات: {_label_fa(operation_state, _OPERATION_STATES_FA)}",
        f"وضعیت تحویل: {_label_fa(delivery_state, _DELIVERY_STATES_FA)}",
    ]
    if order.get("reserved"):
        lines[-2:] = ["📦 بسته رزرو شده است. فعال‌سازی خودکار با رسیدن به آستانهٔ حجم یا زمان انجام می‌شود."]
    elif any(state in {"unknown", "needs_reconciliation", "operator_review", "delivery_unknown", "exception"}
           for state in (payment_state, operation_state, delivery_state)):
        lines.append("برای پیگیری وضعیت، دکمهٔ پشتیبانی سفارش را بزنید.")
    if payment_state == "rejected":
        lines.append("رسید رد شده است؛ از دکمهٔ «ادامهٔ پرداخت» زیر همین صفحه دوباره اقدام کنید.")
    # CP0166 SVC-36: order detail is not a dead end. Every emitted callback is
    # already registered in v52_router and re-authorizes the actor/object in
    # its handler; no cancel/refund button is emitted until a nonce-bound
    # handler exists (those requests go through support with the order id).
    rows = []
    quote_id = str(order.get("quote_id") or "")
    status = str(order.get("status") or "")
    if (payment_state in {"awaiting_payment", "rejected", "pending"}
            or status == "awaiting_payment") and quote_id:
        rows.append([button("ادامهٔ پرداخت", f"v52:order:{quote_id}")])
    if asset is not None and len(asset[1].encode()) <= 64:
        rows.append([button(*asset)])
    support_callback = f"v52:sorder:{support_page}:{public_reference('S', order['order_id'])}"
    if len(support_callback.encode()) <= 64:
        rows.append([button("پشتیبانی سفارش", support_callback)])
    if receipt_id is not None:
        rows.append([button("پشتیبانی رسید", f"v52:sreceipt:{support_page}:{receipt_id}")])
    if copy := reference_copy_row("کپی شناسه", public_reference("S", order["order_id"])):
        rows.append(copy)
    return render_page("وضعیت سفارش", "\n".join(lines), persona=persona, page_kind="order",
                       parent_callback=parent_callback or "v52:orders", rows=rows)


def order_notice_recipients(order: Mapping[str, Any], *, seller_tg_id=None,
                            parent_tg_id=None, root_tg_id=None) -> list[dict[str, Any]]:
    """CP0166 SVC-10 contract: who learns about a sale/delivery outcome.

    Buyer, direct seller, parent (statistics only) and root (failure only)
    are distinct audiences; config/subscription secrets are never part of a
    seller/parent notice. The caller enqueues one outbox row per recipient
    with its own bot/chat scope and an idempotent event key.
    """
    recipients, seen = [], set()
    def add(tg_id, audience, include_config=False):
        try:
            tg_id = int(tg_id)
        except (TypeError, ValueError):
            return
        if tg_id <= 0 or (tg_id, audience) in seen:
            return
        seen.add((tg_id, audience))
        recipients.append({"tg_id": tg_id, "audience": audience,
                           "include_config": bool(include_config),
                           "order_id": str(order.get("order_id") or "")})
    add(order.get("actor_tg_id"), "buyer", include_config=True)
    add(seller_tg_id, "seller")
    add(parent_tg_id, "parent_stats")
    if str(order.get("status") or "") in {"exception", "failed"}:
        add(root_tg_id, "root_failure")
    return recipients


def _order_seller_key(conn, order):
    """Direct seller key frozen in the quote, falling back to merchant tenant."""
    import json, re
    seller = None
    try:
        row = conn.execute("SELECT spec_json FROM quotes WHERE quote_id=?", (order["quote_id"] if "quote_id" in order.keys() else None,)).fetchone()
        if row:
            spec = json.loads(row[0] or "{}")
            if isinstance(spec, dict):
                seller = spec.get("seller_key") or (spec.get("spec") or {}).get("seller_key") if isinstance(spec.get("spec"), dict) else spec.get("seller_key")
    except Exception:
        seller = None
    merchant = order["merchant_key"] if "merchant_key" in order.keys() else None
    seller = str(seller or merchant or "root")
    return seller if seller == "root" or re.fullmatch(r"rep:[1-9][0-9]*", seller) else str(merchant or "root")


def _rep_identity(conn, rep_id):
    if rep_id is None:
        return None
    columns = {row[1] for row in conn.execute("PRAGMA table_info(representatives)")}
    parent = "parent_rep_id" if "parent_rep_id" in columns else "NULL"
    deleted = "deleted_at" if "deleted_at" in columns else "NULL"
    row = conn.execute(
        f"SELECT id,telegram_id,{parent} AS parent_rep_id,is_active,{deleted} AS deleted_at "
        "FROM representatives WHERE id=?", (int(rep_id),)).fetchone()
    return dict(row) if row else None


def order_audiences(conn, order):
    """Seller/parent identities for SVC-10; never includes config/account data."""
    import config
    seller_key = _order_seller_key(conn, order)
    seller_rep_id = None if seller_key == "root" else int(seller_key.split(":", 1)[1])
    seller = _rep_identity(conn, seller_rep_id)
    parent_rep_id = seller.get("parent_rep_id") if seller else None
    parent = _rep_identity(conn, parent_rep_id)
    root_id = int(getattr(config, "ADMIN_TELEGRAM_ID", 0) or 0) or None
    return {
        "seller_key": seller_key,
        "seller_rep_id": seller_rep_id,
        "seller_tg_id": (seller or {}).get("telegram_id") if seller and seller.get("is_active") and not seller.get("deleted_at") else (root_id if seller_rep_id is None else None),
        "parent_rep_id": parent_rep_id,
        "parent_tg_id": (parent or {}).get("telegram_id") if parent and parent.get("is_active") and not parent.get("deleted_at") else (root_id if seller_rep_id is not None and parent_rep_id is None else None),
        "root_tg_id": root_id,
    }


def _actor_order_audience(conn, ctx, order):
    from identity_service import active_rep_membership
    from telegram_identity import family
    actor = _actor(ctx)
    if int(order["actor_tg_id"]) in family(conn, actor):
        return "buyer"
    audiences = order_audiences(conn, order)
    membership = active_rep_membership(conn, actor)
    if membership:
        if audiences["seller_rep_id"] is not None and membership["rep_id"] == audiences["seller_rep_id"]:
            return "seller"
        if audiences["parent_rep_id"] is not None and membership["rep_id"] == audiences["parent_rep_id"]:
            return "parent_stats"
    if actor == audiences.get("root_tg_id"):
        if audiences["seller_rep_id"] is None:
            return "seller"
        if audiences["parent_rep_id"] is None:
            return "parent_stats"
        return "root_failure"
    return None


def _audience_bot_id(conn, rep_id):
    if rep_id is not None:
        row = conn.execute(
            "SELECT bot_id FROM bot_registry WHERE rep_id=? AND status='active' ORDER BY bot_id LIMIT 1",
            (int(rep_id),)).fetchone()
        if row:
            return int(row[0])
    row = conn.execute(
        "SELECT bot_id FROM bot_registry WHERE is_primary=1 AND status='active' ORDER BY bot_id LIMIT 1").fetchone()
    return int(row[0]) if row else None


def enqueue_order_audience_notices(conn, order_id, outcome):
    """Idempotent seller/parent/root notices; buyer config path stays separate."""
    if outcome not in {"completed", "failed", "exception"}:
        raise ValueError("unsupported order notice outcome")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_outbox'").fetchone():
        return []
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (str(order_id),)).fetchone()
    if order is None:
        return []
    audiences = order_audiences(conn, order)
    # Root is failure-only: a root seller/parent gets no completed-sale
    # notice (and no duplicate seller+root_failure pair on failure).
    recipients = []
    if audiences["seller_rep_id"] is not None:
        recipients.append(("seller", audiences["seller_tg_id"], audiences["seller_rep_id"]))
    if audiences["parent_rep_id"] is not None:
        recipients.append(("parent_stats", audiences["parent_tg_id"], audiences["parent_rep_id"]))
    if outcome in {"failed", "exception"}:
        recipients.append(("root_failure", audiences["root_tg_id"], None))
    from crypto_store import encrypt_secret
    inserted, seen = [], set()
    for audience, tg_id, rep_id in recipients:
        if not tg_id or (int(tg_id), audience) in seen or int(tg_id) == int(order["actor_tg_id"]):
            continue
        seen.add((int(tg_id), audience))
        bot_id = _audience_bot_id(conn, rep_id)
        if bot_id is None:
            continue
        event_key = f"order-audience:{order_id}:{outcome}:{audience}"
        changed = conn.execute(
            "INSERT INTO delivery_outbox(event_key,bot_id,chat_id,thread_id,purpose,resource_type,resource_id,state,next_attempt_at) "
            "VALUES(?,?,?,NULL,'order_audience_notice','order',?,'pending',0) "
            "ON CONFLICT(event_key,bot_id,chat_id,purpose) DO NOTHING",
            (event_key, bot_id, int(tg_id), encrypt_secret(str(order_id), "hstagent/columns/v1")))
        if changed.rowcount:
            inserted.append({"audience": audience, "tg_id": int(tg_id), "bot_id": bot_id, "event_key": event_key})
    return inserted


def audience_orders_page(ctx, page=1, *, persona=None):
    """Seller/parent order list without buyer/config/account identifiers."""
    import database, re
    from authorization_policy import current
    from identity_service import active_rep_membership
    from purchase_references import display, find
    parent_callback = "v52:orders"
    try:
        actor = _actor(ctx); bot = _positive(_get(ctx, "bot_id"), "bot_id")
        if _get(ctx, "chat_type") != "private" or _get(ctx, "chat_id") != actor:
            raise PermissionError("فروش‌ها فقط در گفت‌وگوی خصوصی قابل مشاهده‌اند.")
        page = max(1, int(page or 1)); page_size = 10
        with database.get_db() as conn:
            conn.execute("BEGIN"); current(conn, actor, bot_id=bot)
            membership = active_rep_membership(conn, actor)
            import config
            is_root = actor == int(getattr(config, "ADMIN_TELEGRAM_ID", 0) or 0)
            if membership is None and not is_root:
                raise PermissionError("عضویت فعال نمایندگی برای مشاهدهٔ فروش‌ها تأیید نشد.")
            seller_expr = ("COALESCE(CASE WHEN json_valid(q.spec_json) THEN COALESCE("
                           "NULLIF(json_extract(q.spec_json,'$.seller_key'),''),"
                           "NULLIF(json_extract(q.spec_json,'$.spec.seller_key'),'')) END,o.merchant_key)")
            if is_root:
                where, params = "1=1", ()
            else:
                rep_id = int(membership["rep_id"])
                where = (f"({seller_expr}=? OR {seller_expr} IN "
                         "(SELECT 'rep:'||id FROM representatives WHERE parent_rep_id=?))")
                params = (f"rep:{rep_id}", rep_id)
            rows = conn.execute(
                "SELECT o.*,q.spec_json FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id "
                f"WHERE {where} ORDER BY o.created_at DESC,o.order_id DESC", params).fetchall()
            visible = []
            for order in rows:
                audience = _actor_order_audience(conn, ctx, order)
                if audience in {"seller", "parent_stats", "root_failure"} and int(order["actor_tg_id"]) != actor:
                    visible.append((order, audience, find(conn, "S", order["order_id"])))
            window = order_page_window(len(visible), page, page_size=page_size)
            chunk = visible[window["offset"]:window["offset"] + page_size]
        lines = [f"فروش‌های مرتبط: {window['total']} · صفحهٔ {window['page']} از {window['pages']}",
                 "این نما کانفیگ، لینک اشتراک و شناسهٔ حساب مشتری را نشان نمی‌دهد."]
        rows = []
        for order, audience, reference in chunk:
            role = "فروشنده" if audience == "seller" else "والد/آمار" if audience == "parent_stats" else "پیگیری خطا"
            amount = f" · {_money(order['amount_toman']):,} تومان" if audience != "parent_stats" else ""
            line = f"{_label_fa(order['purpose'], _ORDER_PURPOSES_FA)}{amount} · {_label_fa(order['status'], _ORDER_STATES_FA)} · {role}"
            lines.append(f"• {display(reference) or 'کد در دسترس نیست'} · {line}")
            if re.fullmatch(r"[A-Za-z0-9_-]{1,36}", str(order["order_id"])):
                rows.append([button(f"{reference or 'جزئیات'} · {_label_fa(order['status'], _ORDER_STATES_FA)}", f"v52:salesorders:{window['page']}:{order['order_id']}")])
        if not chunk:
            lines.append("فروش مرتبطی برای این حساب ثبت نشده است.")
        nav = []
        if window["page"] > 1: nav.append(button("صفحهٔ قبل", f"v52:salesorders:{window['page']-1}"))
        if window["page"] < window["pages"]: nav.append(button("صفحهٔ بعد", f"v52:salesorders:{window['page']+1}"))
        if nav: rows.append(nav)
        return render_page("فروش‌ها و سفارش‌های زیرمجموعه", "\n".join(lines), persona=persona or _persona(ctx),
                           page_kind="order", parent_callback=parent_callback, rows=rows)
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


def _sale_support_allowed(conn, ctx, order, audience):
    from quote_service import QuoteError, _bot_context

    bot = _get(ctx, "bot_id")
    if audience != "seller" or order["bot_id"] != bot:
        return False
    try:
        return _bot_context(conn, bot)["merchant_key"] == order["merchant_key"]
    except QuoteError:
        return False


def sale_support_context(conn, ctx, order_id):
    """Allow an exact seller to ask root about their own sale in the source bot."""
    from authorization_policy import current
    from purchase_references import find

    actor, bot = _actor(ctx), _positive(_get(ctx, "bot_id"), "bot_id")
    if _get(ctx, "chat_type") != "private" or _get(ctx, "chat_id") != actor:
        raise PermissionError("پیگیری فروش فقط در گفت‌وگوی خصوصی مجاز است.")
    current(conn, actor, bot_id=bot)
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=? AND bot_id=?",
                         (order_id, bot)).fetchone()
    if order is None or not _sale_support_allowed(conn, ctx, order, _actor_order_audience(conn, ctx, order)):
        raise PermissionError("پیگیری این فروش برای حساب شما مجاز نیست.")
    reference = find(conn, "S", order["order_id"])
    if reference is None:
        raise PermissionError("کد عمومی این فروش در دسترس نیست.")
    status = _label_fa(order["status"], _ORDER_STATES_FA)
    purpose = _label_fa(order["purpose"], _ORDER_PURPOSES_FA)
    return str(order["order_id"]), f"پیگیری فروش {reference}\nنوع: {purpose}\nوضعیت: {status}"


def audience_order_detail(ctx, order_id, page=1, *, persona=None):
    """Redacted seller/parent detail; ACL is rechecked from current membership."""
    import database
    from authorization_policy import current
    parent_callback = f"v52:salesorders:{max(1, int(page or 1))}"
    try:
        actor = _actor(ctx); bot = _positive(_get(ctx, "bot_id"), "bot_id")
        if _get(ctx, "chat_type") != "private" or _get(ctx, "chat_id") != actor:
            raise PermissionError("فروش‌ها فقط در گفت‌وگوی خصوصی قابل مشاهده‌اند.")
        with database.get_db() as conn:
            conn.execute("BEGIN"); current(conn, actor, bot_id=bot)
            order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (str(order_id),)).fetchone()
            if order is None:
                raise PermissionError("این سفارش در محدودهٔ فروش شما پیدا نشد.")
            audience = _actor_order_audience(conn, ctx, order)
            if audience not in {"seller", "parent_stats", "root_failure"} or int(order["actor_tg_id"]) == actor:
                raise PermissionError("این سفارش در محدودهٔ فروش شما پیدا نشد.")
            payment = _order_payment_state(conn, order)
            op = conn.execute("SELECT state FROM panel_operations WHERE order_id=? ORDER BY created_at DESC,operation_id DESC LIMIT 1", (str(order_id),)).fetchone()
            fulfillment = conn.execute("SELECT state FROM goods_fulfillments WHERE order_id=?", (str(order_id),)).fetchone() if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='goods_fulfillments'").fetchone() else None
            operation = op[0] if op else fulfillment[0] if fulfillment else "unknown"
            from purchase_references import find, display

            reference = find(conn, "S", order["order_id"])
            can_contact_sale = bool(reference) and _sale_support_allowed(conn, ctx, order, audience)
            snapshot = dict(order)
        role = "فروشندهٔ مستقیم" if audience == "seller" else "والد (فقط آمار)" if audience == "parent_stats" else "پیگیری خطای مدیر اصلی"
        lines = [f"سفارش: {display(reference) if reference else 'کد در دسترس نیست'}", f"نقش شما: {role}",
                 f"نوع: {_label_fa(snapshot.get('purpose'), _ORDER_PURPOSES_FA)}",
                 f"وضعیت سفارش: {_label_fa(snapshot.get('status'), _ORDER_STATES_FA)}",
                 f"وضعیت پرداخت: {_label_fa(payment, _PAYMENT_STATES_FA)}",
                 f"وضعیت عملیات: {_label_fa(operation, _OPERATION_STATES_FA)}"]
        if audience != "parent_stats":
            lines.insert(3, f"مبلغ: {_money(snapshot.get('amount_toman')):,} تومان")
        lines.append("کانفیگ، لینک اشتراک، شناسهٔ حساب و اطلاعات مشتری در این نما نمایش داده نمی‌شود.")
        rows = []
        if copy := reference_copy_row("کپی کد خرید", reference):
            rows.append(copy)
        if can_contact_sale:
            rows.append([button("پیگیری این فروش", f"v52:ssale:{max(1, int(page or 1))}:{snapshot['order_id']}")])
        else:
            rows.append([button("پشتیبانی عمومی", "v52:newticket")])
        return render_page("جزئیات فروش", "\n".join(lines), persona=persona or _persona(ctx), page_kind="order",
                           parent_callback=parent_callback, rows=rows)
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)



def order_page_window(total: int, page: int, *, page_size: int = 25) -> dict[str, int]:
    """Bounded pagination window (no silent 25-row truncation)."""
    total = max(0, int(total)); size = max(1, min(int(page_size), 100))
    pages = max(1, (total + size - 1) // size)
    current = max(1, min(int(page), pages))
    return {"page": current, "pages": pages, "offset": (current - 1) * size,
            "limit": size, "total": total}

def show_order(
    ctx: Any,
    order: Mapping[str, Any],
    *,
    payment: Mapping[str, Any] | None = None,
    operation: Mapping[str, Any] | None = None,
    delivery: Mapping[str, Any] | None = None,
    parent_callback: str | None = None,
    persona: str | None = None,
):
    """Render payment, operation and delivery as independent states; never auto-refund."""
    try:
        if not isinstance(order, Mapping):
            raise ValueError("order snapshot is required")
        actor = _actor(ctx)
        if order.get("actor_tg_id") != actor:
            raise PermissionError("order belongs to another actor")
        order_id = str(order.get("order_id") or "").strip()
        if not order_id:
            raise ValueError("order_id is required")
        if _get(ctx, "bot_id") is not None:
            if order.get("bot_id") != _get(ctx, "bot_id") or not order.get("merchant_key"):
                raise PermissionError("اطلاعات مالکیت سفارش کامل نیست.")
            return order_detail(ctx, order_id, snapshot=order)
        return _render_order(ctx, order, str((payment or {}).get("status") or "unknown"),
                             str((operation or {}).get("state") or "unknown"),
                             str((delivery or {}).get("state") or "unknown"),
                             parent_callback, persona or _persona(ctx))
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(service_errors_fa.translate(exc), persona=persona or _persona(ctx), parent_callback=parent_callback)


__all__ = [
    "preview_buy", "preview_renew", "begin_addon", "addon_unavailable",
    "choose_rail", "preview_receipt", "show_order", "audience_orders_page", "audience_order_detail",
]
