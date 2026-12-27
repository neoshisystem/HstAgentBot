"""Private, actor/bot-scoped coupon entry from any frozen checkout preview."""
import time

import database
import v52_router
from checkout_ui import _quote_lines, wallet_option
from ui_v52 import button, render_page


def coupon_terms_fa(coupon):
    """SVC-50: percent, cap and applied discount are three different facts."""
    if not isinstance(coupon, dict):
        return []
    percent = coupon.get("discount_percent") or coupon.get("percent")
    if percent:
        lines = [f"نوع کوپن: درصدی ({percent}٪)"]
        cap = coupon.get("cap_toman", coupon.get("discount_toman"))
        if cap is not None:
            lines.append(f"سقف تخفیف: {int(cap):,} تومان")
        return lines
    amount = coupon.get("discount_toman")
    return [f"نوع کوپن: مبلغ ثابت ({int(amount):,} تومان)"] if amount is not None else []


def _private(ctx):
    if ctx.get("chat_type") != "private" or ctx.get("chat_id") != ctx.get("actor_tg_id"):
        raise PermissionError("کد تخفیف را در گفت‌وگوی خصوصی همان بات وارد کنید.")


def begin(ctx, quote_id):
    _private(ctx)
    from quote_service import load_quote_for_actor
    with database.get_db() as conn:
        quote = load_quote_for_actor(conn, quote_id, ctx["actor_tg_id"], ctx["bot_id"], now=int(time.time()))
        if quote["spec"].get("coupon"):
            raise ValueError("این پیش‌فاکتور یک کوپن دارد؛ برای تغییر آن پیش‌نمایش تازه بگیرید.")
    v52_router.DEFAULT_FSM.set(ctx, "checkout_coupon", payload={"quote_id": quote_id},
                               parent_callback="v52:shop", now=int(time.time()))
    return render_page("کد تخفیف", "کد کوپن را ارسال کنید. تخفیف پیش از تأیید پرداخت نمایش داده می‌شود.",
                       persona=ctx["persona"], page_kind="preview", parent_callback="v52:shop", rows=[])


def apply(ctx, payload, text):
    _private(ctx)
    from checkout_promotions import apply_coupon
    try:
        with database.get_db() as conn:
            quote = apply_coupon(conn, quote_id=payload["quote_id"], actor_tg_id=ctx["actor_tg_id"],
                                 bot_id=ctx["bot_id"], code=text, now=int(time.time()))
    except Exception:
        v52_router.DEFAULT_FSM.set(ctx, "checkout_coupon", payload=payload,
                                   parent_callback="v52:shop", now=int(time.time()))
        raise
    rows = [[button("ادامه به انتخاب روش پرداخت", f"v52:order:{quote['quote_id']}")]]
    if wallet := wallet_option(ctx, quote):
        rows.append(wallet)
    lines = _quote_lines(quote["amount_toman"], quote, quote["price_edges"])
    spec_coupon = (quote.get("spec") or {}).get("coupon") or quote.get("coupon") or {}
    lines.extend(coupon_terms_fa(spec_coupon if isinstance(spec_coupon, dict) else {}))
    if quote["purpose"] in {"vpn_renew", "vpn_addon"}:
        from checkout_ui import _renewal_side_fa
        spec = quote["snapshot"]["spec"]
        lines.extend(_renewal_side_fa("وضعیت پیش از تغییر", spec.get("before", {})))
        lines.extend(_renewal_side_fa("وضعیت پس از تغییر", spec.get("after", {})))
    return render_page("پیش‌فاکتور با تخفیف", "\n".join(lines), persona=ctx["persona"],
                       page_kind="preview", parent_callback="v52:shop", rows=rows)
