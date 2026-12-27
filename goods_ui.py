"""v5.2 digital-goods catalogue and idempotent manual-delivery pages.

This module renders UI and delegates accepted orders to the established quote,
order and goods-fulfillment services. It never creates a second order or stock
allocation while rendering a resend action.
"""
from __future__ import annotations

import random
import sqlite3
from threading import Lock
from collections.abc import Mapping, Sequence
from datetime import datetime
import html
import re
import time
import uuid
from typing import Any, Callable
from zoneinfo import ZoneInfo

import config
import database
from ui_v52 import button, render_error, render_page


def _value(obj: Any, key: str, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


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
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if result < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return result

def _actor(ctx: Any) -> int:
    return _positive(_value(ctx, "actor_tg_id", _value(ctx, "telegram_id")), "actor_tg_id")


def _bot_id(ctx: Any) -> int | None:
    bot = _value(ctx, "bot")
    raw = _value(ctx, "bot_id", _value(bot, "id"))
    try:
        return _positive(raw, "bot_id")
    except ValueError:
        return None


def _root(ctx: Any) -> bool:
    try:
        root_id = _positive(getattr(config, "ADMIN_TELEGRAM_ID", 0) or 0, "ADMIN_TELEGRAM_ID")
        return _actor(ctx) == root_id
    except (TypeError, ValueError):
        return False


def _persona(ctx: Any) -> str:
    raw = str(_value(ctx, "persona", "") or "").lower()
    if raw in {"root", "admin"} or (not raw and _root(ctx)):
        return "admin"
    return "rep" if raw in {"rep", "representative"} else "user"


def _merchant(ctx: Any) -> str:
    explicit = _value(ctx, "merchant_key", _value(ctx, "seller_key"))
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    rep_id = _value(ctx, "rep_id")
    try:
        return f"rep:{_positive(rep_id, 'rep_id')}"
    except ValueError:
        return "root" if _root(ctx) else "unknown"


def _in_scope(ctx: Any, product: Mapping[str, Any]) -> bool:
    """True when the product belongs to the actor's sales route.

    ``digital_products`` has no owner column, so a row loaded from the database
    carries neither ``seller_key`` nor ``merchant_key``. Such a row is a
    platform-wide good and must be visible on every route; only a product that
    explicitly names a seller (or the platform ``root``) is restricted to that
    route. The previous version defaulted a missing seller to ``"root"`` and
    compared it to ``_merchant(ctx)``, which resolves to ``"unknown"`` for a
    plain user and ``"rep:<id>"`` for a representative — so every database row
    was filtered out and the shop always rendered its empty message.
    """
    if _root(ctx):
        return True
    explicit = product.get("seller_key", product.get("merchant_key"))
    seller = str(explicit).strip() if explicit is not None else ""
    if not seller or seller == "root":
        return True
    return seller == _merchant(ctx)


def _stock(product: Mapping[str, Any], stock_count: int | None = None) -> int | None:
    raw = stock_count
    if raw is None:
        raw = product.get("available_count", product.get("available_stock", product.get("stock")))
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("stock count must be a non-negative integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("stock count must be a non-negative integer") from exc
    if value < 0:
        raise ValueError("stock count must be a non-negative integer")
    return value


def _price(product: Mapping[str, Any], persona: str, *, ctx: Any = None) -> int:
    """Catalogue price from the same chain as the quote (CP0166 SVC-64).

    Falls back to the tier-discounted base (HALF_UP, matching the quote)
    only when no database context is available, e.g. synthetic rendering.
    """
    field = "user_price" if persona == "user" else "rep_price"
    base = _money(product.get(field, product.get("price_toman", 0)), field)
    if ctx is None or persona in ("admin", "root"):
        return base
    try:
        from identity_service import active_rep_membership
        from pricing_service import amount_chain
        actor = _actor(ctx)
        with database.get_db() as conn:
            try:
                registered = conn.execute(
                    "SELECT 1 FROM bot_users WHERE telegram_id=?", (actor,)).fetchone()
            except sqlite3.Error:
                return base  # no database context (synthetic rendering)
            if registered is None:
                return base  # synthetic/unregistered actor: base price
            if persona in ("rep", "representative"):
                membership = active_rep_membership(conn, actor)
                if membership is None:
                    return 0
                chain = amount_chain(
                    conn, seller_key=membership["seller_key"],
                    buyer_rep_id=membership["rep_id"],
                    rep_base_toman=product.get("rep_price", 0),
                    user_base_toman=product.get("user_price", 0))
            else:
                seller = str(product.get("seller_key") or product.get("merchant_key")
                             or _merchant(ctx) or "root")
                if seller == "unknown":
                    seller = "root"
                chain = amount_chain(
                    conn, seller_key=seller, buyer_tg_id=actor,
                    rep_base_toman=product.get("rep_price", 0),
                    user_base_toman=product.get("user_price", 0))
        return int(chain["amount_toman"])
    except Exception:
        # Unpriceable for this actor (e.g. rep base unset): hide rather
        # than show a price the quote would not honour.
        return 0


def show_catalog(
    ctx: Any,
    products: Sequence[Mapping[str, Any]],
    *,
    stock_counts: Mapping[int, int] | None = None,
    parent_callback: str | None = None,
):
    """Render active products with persona-specific price and truthful stock."""
    try:
        actor = _actor(ctx)
        persona = _persona(ctx)
        visible = []
        rows = []
        lines = [f"شناسه مشتری: {actor}", "قیمت بر اساس مسیر فروش معتبر انتخاب شده است."]
        for product in products:
            if not isinstance(product, Mapping) or not bool(product.get("is_active", True)):
                continue
            if not _in_scope(ctx, product):
                continue
            product_id = _positive(product.get("id", product.get("product_id")), "product_id")
            delivery = str(product.get("delivery_type") or "")
            if delivery not in {"auto_inventory", "file_document", "manual_fulfill"}:
                continue
            count = _stock(product, (stock_counts or {}).get(product_id))
            title = str(product.get("title") or product.get("product_code") or f"کالا {product_id}")
            price = _price(product, persona, ctx=ctx)
            if price <= 0:
                # The add-product wizard encodes "allowed audience" in the price
                # fields: a zero price on this persona's side means the product is
                # not offered to that audience, so it is not listed for them.
                continue
            unavailable = delivery == "auto_inventory" and count == 0
            if delivery == "file_document" and product.get("file_bot_id") is not None:
                unavailable = _bot_id(ctx) != _positive(product["file_bot_id"], "file_bot_id")
            stock_label = "نامشخص" if count is None else str(count)
            display_title = f"{title} [🔴 ناموجود]" if unavailable else title
            lines.append(f"{display_title} | {price:,} تومان | موجودی: {stock_label} | {delivery}")
            if not unavailable:
                rows.append([button(title[:32], f"v52:goods:{product_id}")])
            visible.append(product_id)
        if not visible:
            lines.append("در این مسیر فروش کالای فعالی در دسترس نیست.")
        return render_page("فروشگاه", "\n".join(lines), persona=persona,
                           page_kind="catalog", parent_callback=parent_callback, rows=rows)
    except (TypeError, ValueError) as exc:
        return render_error(str(exc), persona=_persona(ctx), parent_callback=parent_callback)


def preview_product(
    ctx: Any,
    product: Mapping[str, Any],
    *,
    quote: Mapping[str, Any] | None = None,
    stock_count: int | None = None,
    parent_callback: str | None = "v52:shop",
):
    """Preview one product against the frozen digital-product quote and same checkout engine."""
    try:
        if not isinstance(product, Mapping):
            raise ValueError("product snapshot is required")
        product_id = _positive(product.get("id", product.get("product_id")), "product_id")
        if not bool(product.get("is_active", True)):
            raise ValueError("محصول غیرفعال است.")
        if not _in_scope(ctx, product):
            raise PermissionError("این محصول به مسیر فروش این بات/نماینده تعلق ندارد.")
        delivery = str(product.get("delivery_type") or "")
        if delivery not in {"auto_inventory", "file_document", "manual_fulfill"}:
            raise ValueError("delivery_type پشتیبانی نمی‌شود.")
        count = _stock(product, stock_count)
        if delivery == "auto_inventory" and count == 0:
            raise ValueError("موجودی این کالا صفر است و خرید جدید پذیرفته نمی‌شود.")
        if delivery == "file_document":
            expected_bot = _positive(product.get("file_bot_id"), "file_bot_id")
            if _bot_id(ctx) != expected_bot:
                raise PermissionError("فایل فقط توسط همان بات ثبت‌کننده قابل تحویل است.")
        if quote is None or not isinstance(quote, Mapping):
            raise ValueError("quote نهایی محصول لازم است؛ قیمت از UI حدس زده نمی‌شود.")
        if quote.get("purpose") != "digital_product_buy":
            raise ValueError("quote برای خرید کالای دیجیتال صادر نشده است.")
        snapshot = quote.get("snapshot") or {}
        quote_product_id = quote.get("product_id")
        if quote_product_id is None and isinstance(snapshot, Mapping):
            quote_product_id = snapshot.get("product_id")
        if quote_product_id is not None and _positive(quote_product_id, "quote.product_id") != product_id:
            raise ValueError("quote به محصول دیگری تعلق دارد.")
        amount = _money(quote.get("amount_toman"))
        title = str(product.get("title") or product.get("product_code") or product_id)
        stock_text = "نامشخص" if count is None else str(count)
        callback = str(quote.get("checkout_callback") or "v52:q:" + str(quote.get("quote_nonce") or ""))
        if not re.fullmatch(r"v52:(?:q|order):[A-Za-z0-9_-]{16,40}", callback):
            raise ValueError("checkout callback باید nonce معتبر و حداکثر ۶۴ بایت باشد.")
        from checkout_ui import wallet_option, coupon_option, _quote_lines
        from goods_service import valid_quote_days, validity_label

        validity = validity_label(valid_quote_days(quote.get("spec") or snapshot.get("spec") or {}))
        rows = [[button("ادامه به checkout همان quote", callback)]]
        if wallet := wallet_option(ctx, quote):
            rows.append(wallet)
        if coupon := coupon_option(quote):
            rows.append(coupon)
        return render_page(
            "پیش‌نمایش کالا",
            f"محصول: {title}\nنوع تحویل: {delivery}\nموجودی: {stock_text}\n"
            f"اعتبار: {validity}\nمبلغ قطعی quote: {amount:,} تومان\n" + "\n".join(_quote_lines(amount, quote, [])) + "\n" +
            "تأیید این صفحه سفارش تازه یا تخصیص موجودی را تکراری ایجاد نمی‌کند.",
            persona=_persona(ctx), page_kind="preview", parent_callback=parent_callback,
            rows=rows,
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(str(exc), persona=_persona(ctx), parent_callback=parent_callback)


def prepare_manual_delivery(
    ctx: Any,
    order: Mapping[str, Any],
    *,
    secret_payload: str | None = None,
    claim: Mapping[str, Any] | None = None,
    fulfillment: Mapping[str, Any] | None = None,
    confirm: bool = False,
    claim_service: Callable[..., Any] | None = None,
    complete_service: Callable[..., Any] | None = None,
    resend_service: Callable[..., Any] | None = None,
    now: int | None = None,
    parent_callback: str | None = "v52:shop",
):
    """Claim once and store a manual payload; never display payload or claim token."""
    try:
        if not isinstance(order, Mapping):
            raise ValueError("order snapshot is required")
        order_id = str(order.get("order_id") or "").strip()
        if not order_id or len(order_id.encode("utf-8")) > 64:
            raise ValueError("order_id is invalid")
        if str(order.get("purpose") or "") != "digital_product_buy":
            raise ValueError("order is not a digital-goods purchase")
        if str(order.get("delivery_type") or "") != "manual_fulfill":
            raise ValueError("order is not a manual-fulfillment item")
        if str(order.get("status") or "") not in {"accepted", "completed"}:
            raise ValueError("manual delivery requires an accepted/paid order")
        actor = _actor(ctx)
        seller = str(order.get("merchant_key") or "root")
        is_payer = int(order.get("actor_tg_id", -1)) == actor
        is_assigned_operator = _root(ctx) or (not is_payer and _merchant(ctx) == seller)
        if not is_assigned_operator:
            raise PermissionError("only the payer or an authorized fulfillment operator may view this order")
        if not _root(ctx) and not is_payer and _merchant(ctx) != seller:
            raise PermissionError("manual fulfillment is restricted to the assigned seller/root")
        current = fulfillment or {}
        state = str(current.get("state") or "awaiting_manual")
        if state in {"ready", "delivered"}:
            if confirm:
                if resend_service is None:
                    raise ValueError("resend must use the existing order fulfillment service")
                resend_result = resend_service(order_id)
                resend_state = str(_value(resend_result, "state", state))
            else:
                resend_state = state
            return render_page(
                "تحویل آماده / ارسال مجدد",
                f"سفارش: {order_id}\nوضعیت تحویل: {resend_state}\n"
                "ارسال مجدد فقط به همان order و همان payload مجاز است؛ تخصیص تازه انجام نمی‌شود.",
                persona=_persona(ctx), page_kind="delivery",
                parent_callback=parent_callback,
                rows=[[button("ارسال مجدد همان سفارش", f"v52:fulfill:{order_id}")]],
            )
        if not confirm:
            return render_page(
                "پیش‌نمایش تحویل دستی",
                f"سفارش: {order_id}\nمحصول: {order.get('product_title', 'کالای دیجیتال')}\n"
                "ورود راز فقط در DM انجام می‌شود. پیش‌نمایش، claim یا ذخیره را اجرا نمی‌کند.",
                persona=_persona(ctx), page_kind="preview", parent_callback=parent_callback,
                rows=[[button("تأیید و ثبت تحویل دستی", f"v52:fulfill:{order_id}")]],
            )
        if not isinstance(secret_payload, str) or not secret_payload.strip():
            raise ValueError("payload must be provided in private DM after confirmation")
        if str(_value(ctx, "chat_type", "private")).lower() != "private":
            raise PermissionError("manual fulfillment payload must only be submitted in private DM")
        if len(secret_payload.encode("utf-8")) > 16_384:
            raise ValueError("manual fulfillment payload exceeds the size limit")
        selected_claim = claim
        if selected_claim is None:
            if claim_service is None:
                from goods_fulfillment import claim_manual_order
                claim_service = claim_manual_order
            selected_claim = claim_service(order_id, actor, now=now)
        if not isinstance(selected_claim, Mapping):
            raise ValueError("a unique active manual claim could not be acquired")
        token = selected_claim.get("claim_token")
        operator_id = _positive(selected_claim.get("operator_id", actor), "operator_id")
        if operator_id != actor or not isinstance(token, str) or not token:
            raise PermissionError("manual claim does not belong to this operator")
        if complete_service is None:
            from goods_fulfillment import complete_manual_order
            complete_service = complete_manual_order
        result = complete_service(order_id, actor, secret_payload, claim_token=token, now=now)
        result_state = str(_value(result, "state", "ready"))
        return render_page(
            "ثبت تحویل دستی",
            f"سفارش: {order_id}\nوضعیت: {result_state}\n"
            "محتوای تحویل رمزنگاری شده و در متن صفحه یا گزارش نمایش داده نمی‌شود.",
            persona=_persona(ctx), page_kind="result", parent_callback=parent_callback,
            rows=[[button("بازگشت به سفارش", f"v52:fulfill:{order_id}")]],
        )
    except (TypeError, ValueError, PermissionError) as exc:
        return render_error(str(exc), persona=_persona(ctx), parent_callback=parent_callback)


_DELIVERY_LABELS = {
    "auto_inventory": "تحویل خودکار از موجودی انبار / کد دیجیتال",
    "manual_fulfill": "تحویل دستی توسط ادمین",
    "file_document": "فایل / سند دیجیتال",
}
_AUDIENCE_LABELS = {"all": "همه", "rep": "فقط نمایندگان", "user": "فقط کاربران"}
_WIZARD_STEPS = ("title", "category", "delivery", "file", "price", "description", "audience")


def _now() -> int:
    return int(time.time())


def _require_root(ctx: Any) -> None:
    if not _root(ctx):
        raise PermissionError("مدیریت فروشگاه فقط در اختیار مدیریت کل است.")


def _category_id(conn, title: str) -> int:
    """Return the id of a category by title, creating it when it does not exist."""
    selected = str(title).strip()
    if not selected or len(selected) > 120:
        raise ValueError("نام دسته‌بندی باید بین ۱ تا ۱۲۰ نویسه باشد.")
    matches = conn.execute(
        "SELECT id,is_active FROM digital_categories WHERE title=? ORDER BY id LIMIT 2", (selected,)
    ).fetchall()
    if matches:
        if len(matches) != 1 or not matches[0]["is_active"]:
            raise ValueError("این نام مبهم یا غیرفعال است. دسته را از فهرست انتخاب کنید.")
        return int(matches[0]["id"])
    cursor = conn.execute(
        "INSERT INTO digital_categories(title,parent_id,description,sort_order,is_active) "
        "VALUES(?,NULL,'',0,1)",
        (selected,),
    )
    return int(cursor.lastrowid)


def _available_stock(conn, product_id: int) -> int:
    from goods_service import reclaim_expired_stock
    reclaim_expired_stock(conn)
    row = conn.execute(
        "SELECT COUNT(*) FROM digital_inventory WHERE product_id=? AND status='available'",
        (int(product_id),),
    ).fetchone()
    return int(row[0])


def _audience_prices(audience: str, base: int) -> tuple[int, int]:
    """Map the wizard's allowed-audience choice onto the two price columns.

    ``digital_products`` has no audience column, so the audience is encoded in the
    price pair: a zero price on one side means the product is not offered to that
    persona (``show_catalog`` skips a zero price for the viewing persona).
    """
    if audience == "rep":
        return base, 0
    if audience == "user":
        return 0, base
    return base, base


def admin_shop_page(ctx: Any, *, parent_callback: str | None = "v52:home:admin"):
    """Admin dashboard: stats + paginated catalog link + category management."""
    try:
        _require_root(ctx)
        from goods_service import low_stock_events

        with database.get_db() as conn:
            active_count = conn.execute(
                "SELECT COUNT(*) FROM digital_products WHERE is_active=1"
            ).fetchone()[0]
            cat_count = conn.execute(
                "SELECT COUNT(*) FROM digital_categories WHERE is_active=1"
            ).fetchone()[0]
            low_stock = sorted(
                low_stock_events(conn=conn),
                key=lambda event: (event["available_count"], event["product_id"]),
            )[:3]
        lines = [
            "📊 آمار",
            f"• تعداد محصولات فعال: {active_count}",
            f"• تعداد دسته‌بندی‌ها: {cat_count}",
        ]
        if low_stock:
            lines.append("")
            lines.append("⚠️ هشدار کمبود موجودی:")
            for row in low_stock:
                lines.append(f"• #{row['product_id']} {row['title']} — {row['available_count']} عدد باقی‌مانده")
        buttons = [
            [button("➕ افزودن محصول / کالای جدید", "v52:shop:new")],
            [button("📋 مدیریت کالاها و انبار", "v52:shop:catalog:1")],
            [button("🏷 مدیریت دسته‌بندی‌ها", "v52:shop:categories")],
            [button("🛒 مشاهده فروشگاه مشتریان", "v52:shop:catalog")],
        ]
        return "\n".join(lines), buttons
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت", parent_callback or "v52:home:admin")]]


def admin_product_detail(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """One product's management card. Returns ``(text, rows)``."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT p.*, c.title AS category_title FROM digital_products p "
                "LEFT JOIN digital_categories c ON c.id=p.category_id WHERE p.id=?",
                (pid,),
            ).fetchone()
            if row is None:
                raise ValueError("محصول موردنظر یافت نشد.")
            from goods_service import product_validity, validity_label

            stock = _available_stock(conn, pid)
            validity = validity_label(product_validity(conn, pid))
        delivery = str(row["delivery_type"])
        lines = [
            f"شناسه: {pid}",
            f"نام: {row['title']}",
            f"کد: {row['product_code']}",
            f"دسته‌بندی: {row['category_title'] or 'بدون دسته'}",
            f"نوع تحویل: {_DELIVERY_LABELS.get(delivery, delivery)}",
            f"قیمت نماینده: {int(row['rep_price']):,} تومان",
            f"قیمت کاربر: {int(row['user_price']):,} تومان",
            f"موجودی قابل فروش: {stock}",
            f"اعتبار: {validity}",
            f"وضعیت: {'فعال' if row['is_active'] else 'غیرفعال'}",
        ]
        buttons = [
            [button("📦 مدیریت موجودی و افزودن کد/آیتم به انبار محصول", f"v52:shop:stock:{pid}")],
            [button("✏️ ویرایش قیمت، اعتبار و وضعیت", f"v52:shop:edit:{pid}")],
            [button("🛍 گزارش فروش این کالا", f"v52:shop:sales:{pid}:1")],
            [button("🗑 حذف محصول", f"v52:shop:delete:{pid}")],
            [button("بازگشت به فهرست کالاها" if (parent_callback or "").startswith("v52:shop:catalog:")
                    else "بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")],
        ]
        return "\n".join(lines), buttons
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def _wizard_summary(answers: Mapping[str, Any]) -> str:
    collected = []
    if answers.get("title"):
        collected.append(f"نام: {answers['title']}")
    if answers.get("category_title"):
        collected.append(f"دسته: {answers['category_title']}")
    if answers.get("delivery_type"):
        collected.append(
            f"تحویل: {_DELIVERY_LABELS.get(str(answers['delivery_type']), answers['delivery_type'])}")
    if answers.get("base_price") is not None:
        collected.append(f"قیمت: {int(answers['base_price']):,} تومان")
    if answers.get("description"):
        collected.append("راهنمای استفاده: ثبت شد")
    if answers.get("audience"):
        collected.append(f"مخاطب: {_AUDIENCE_LABELS.get(str(answers['audience']), answers['audience'])}")
    if not collected:
        return ""
    return "\n\nپاسخ‌های ثبت‌شده:\n" + "\n".join(collected)


def _render_wizard_step(ctx: Any, step: str, answers: Mapping[str, Any],
                        parent_callback: str | None):
    import v52_router
    payload = {"step": step, **dict(answers)}
    v52_router.DEFAULT_FSM.set(
        ctx, "goods_product_draft", payload=payload,
        parent_callback=parent_callback, now=_now())
    summary = _wizard_summary(answers)
    cancel = [[button("لغو", parent_callback or "v52:shop")]]
    if step not in {"title", "preview"}:
        # Bind back to the displayed step so an old button cannot skip a step.
        cancel.insert(0, [button("بازگشت به گام قبل", f"v52:shop:wiz:delivery:back_{step}")])
    is_file = answers.get("delivery_type") == "file_document" or step == "file"
    def progress(number):
        total = 7 if is_file else 6
        return f"گام {number} از {total}".translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    prompts = {
        "title": "گام ۱ از ۶ — نام محصول را در پیام بعدی ارسال کنید.",
        "price": progress(5 if is_file else 4) + " — قیمت پایه به تومان را ارسال کنید (فقط عدد).",
        "description": progress(6 if is_file else 5) + " — راهنمای استفاده/توضیحات را ارسال کنید یا رد کنید.",
    }
    if step == "title":
        return prompts["title"] + summary, cancel
    if step == "category":
        if answers.get("_wz_cat_pending_new"):
            # User clicked "➕ جدید" — now prompt for the new name
            return ("گام ۲ از ۶ — نام دسته‌بندی جدید را در پیام بعدی ارسال کنید.\n"
                    "اگر منقضی شد از دکمهٔ لغو استفاده کنید.") + summary, cancel
        # Show existing categories as inline choices
        with database.get_db() as conn:
            choices = _wz_goods_category_choices(conn)
        cat_rows = []
        for title, val in choices:
            cat_rows.append([button(title, f"v52:shop:wiz:category:{val}")])
        return "گام ۲ از ۶ — دسته‌بندی را انتخاب کنید یا یک دستهٔ جدید بسازید." + summary, cat_rows + cancel
    if step == "validity":
        return "اعتبار محصول: «دائمی» یا تعداد روز (نمونه: ۳۰) را بنویسید." + summary, cancel
    if step in prompts:
        rows = cancel
        if step == "description":
            rows = [[button("رد کردن راهنما", "v52:shop:wiz:skip:description")], *cancel]
        return prompts[step] + summary, rows
    if step == "delivery":
        return "گام ۳ از ۶ — نوع تحویل را انتخاب کنید." + summary, [
            [button("تحویل خودکار از موجودی انبار / کد دیجیتال", "v52:shop:wiz:delivery:auto_inventory")],
            [button("تحویل دستی توسط ادمین", "v52:shop:wiz:delivery:manual_fulfill")],
            [button("فایل / سند دیجیتال", "v52:shop:wiz:delivery:file_document")],
            *cancel,
        ]
    if step == "file":
        return progress(4) + " — فایل محصول را به‌صورت سند (Document) در همین گفت‌وگوی خصوصی ارسال کنید." + summary, cancel
    if step == "audience":
        return progress(7 if is_file else 6) + " — گروه مخاطب مجاز را انتخاب کنید." + summary, [
            [button("همه", "v52:shop:wiz:audience:all")],
            [button("فقط نمایندگان", "v52:shop:wiz:audience:rep")],
            [button("فقط کاربران", "v52:shop:wiz:audience:user")],
            *cancel,
        ]
    return _render_product_preview(answers, parent_callback)


def _render_product_preview(answers: Mapping[str, Any], parent_callback: str | None):
    from goods_service import validity_label

    body = "\n".join([
        "پیش‌نمایش محصول جدید",
        "",
        f"نام: {answers.get('title', '')}",
        f"دسته‌بندی: {answers.get('category_title', '')}",
        f"نوع تحویل: {_DELIVERY_LABELS.get(str(answers.get('delivery_type')), answers.get('delivery_type', ''))}",
        f"گروه مخاطب: {_AUDIENCE_LABELS.get(str(answers.get('audience')), answers.get('audience', ''))}",
        f"قیمت پایه: {int(answers.get('base_price') or 0):,} تومان",
        f"راهنمای استفاده: {'ثبت شده' if answers.get('description') else 'ندارد'}",
        f"اعتبار: {validity_label(answers.get('validity_days', 0))}",
        "\nبا تأیید نهایی محصول و دستهٔ جدید (در صورت نیاز) ثبت می‌شوند.",
    ])
    return body, [
        [button("✅ تأیید و ثبت محصول", "v52:shop:wiz:confirm")],
        [button("✏️ ویرایش پاسخ‌ها", "v52:shop:wiz:edit")],
        [button("اعتبار دائمی یا مدت‌دار", "v52:shop:wiz:delivery:validity")],
        [button("لغو", parent_callback or "v52:shop")],
    ]


def _persist_wizard_product(ctx: Any, answers: Mapping[str, Any], parent_callback: str | None):
    import goods_service
    title = str(answers.get("title") or "").strip()
    category_title = str(answers.get("category_title") or "").strip()
    delivery = str(answers.get("delivery_type") or "")
    base = _money(answers.get("base_price", 0), "base_price")
    description = str(answers.get("description") or "")
    audience = str(answers.get("audience") or "all")
    if not title or not category_title or delivery not in {"auto_inventory", "manual_fulfill", "file_document"}:
        raise ValueError("اطلاعات ویزارد ناقص است؛ لطفاً از ابتدا شروع کنید.")
    rep_price, user_price = _audience_prices(audience, base)
    file_fields = {}
    if delivery == "file_document":
        from crypto_store import decrypt_secret
        import json
        reference = answers.get("file_reference")
        if not reference:
            raise ValueError("سند محصول ثبت نشده است.")
        file = json.loads(decrypt_secret(reference, "hstagent/columns/v1"))
        if not isinstance(file, dict) or file.get("file_bot_id") != _bot_id(ctx):
            raise ValueError("فایل از بات دیگری ثبت شده است.")
        file_fields = {key: file.get(key) for key in ("file_telegram_id", "file_bot_id")}

    from operation_service import _atomic
    with database.get_db() as conn, _atomic(conn):
        selected_id = answers.get("category_id")
        if selected_id is None:
            category_id = _category_id(conn, category_title)
        else:
            category_id = _positive(selected_id, "category_id")
        category = conn.execute("SELECT title,is_active FROM digital_categories WHERE id=?",
                                (category_id,)).fetchone()
        if category is None or not category["is_active"] or category["title"] != category_title:
            raise ValueError("دسته‌بندی تغییر کرده است. ویزارد را دوباره باز کنید.")

        # A single writer owns the lookup and insert. Start at a random slot
        # and examine each possible four-digit code at most once.
        used = {row[0] for row in conn.execute(
            "SELECT product_code FROM digital_products WHERE product_code GLOB 'PRD-[1-9][0-9][0-9][0-9]'")}
        start = random.randint(1000, 9999) - 1000
        code = next((code for offset in range(9000)
                     if (code := f"PRD-{1000 + (start + offset) % 9000}") not in used), None)
        if code is None:
            raise ValueError("کد چهاررقمی آزاد برای محصول باقی نمانده است.")
        saved = goods_service.save_product({
            "product_code": code,
            "category_id": category_id,
            "title": title,
            "description": description,
            "delivery_type": delivery,
            "rep_price": rep_price,
            "user_price": user_price,
            "is_active": True,
            **file_fields,
        }, conn=conn)
        goods_service.set_product_usage_guide(int(saved["id"]), description, conn=conn)
        goods_service.set_product_validity(conn, int(saved["id"]), answers.get("validity_days", 0))
    pid = int(saved["id"])
    lines = ["✅ محصول ثبت شد.", f"شناسه: {pid}", f"نام: {title}",
             f"دسته‌بندی: {category_title}",
             f"نوع تحویل: {_DELIVERY_LABELS.get(delivery, delivery)}",
             f"گروه مخاطب: {_AUDIENCE_LABELS.get(audience, audience)}",
             f"قیمت پایه: {base:,} تومان"]
    return "\n".join(lines), [
        [button("📦 مشاهده و مدیریت محصول", f"v52:shop:product:{pid}")],
        [button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")],
    ]


_product_confirmation_lock = Lock()


def confirm_product_wizard(ctx: Any, *, parent_callback: str | None = "v52:shop"):
    """Explicitly confirm the staged product and persist its category/product."""
    try:
        _require_root(ctx)
        import v52_router
        with _product_confirmation_lock:
            entry = v52_router.DEFAULT_FSM.peek(ctx, now=_now())
            if entry is None or entry.state != "goods_product_draft":
                raise ValueError("ویزارد افزودن محصول فعال نیست؛ از ابتدا شروع کنید.")
            payload = dict(entry.payload or {})
            if payload.get("step") != "preview":
                raise ValueError("ابتدا همهٔ گام‌ها را تکمیل کنید.")
            try:
                result = _persist_wizard_product(ctx, payload, parent_callback)
            except sqlite3.Error:
                body, rows = _render_product_preview(payload, parent_callback)
                return "ثبت انجام نشد. برای تلاش دوباره تأیید کنید یا ویزارد را لغو کنید.\n\n" + body, rows
            v52_router.DEFAULT_FSM.clear(ctx)
            return result
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def begin_product_wizard(ctx: Any, *, parent_callback: str | None = "v52:shop"):
    """Start the add-product wizard at its first step. Returns ``(text, rows)``."""
    try:
        _require_root(ctx)
        return build_product_wizard_step(ctx, {"step": "title"}, parent_callback=parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def build_product_wizard_step(ctx: Any, payload: Mapping[str, Any], *, value: Any = None,
                              parent_callback: str | None = "v52:shop"):
    """Advance a product draft; writes happen only in ``confirm_product_wizard``."""
    try:
        _require_root(ctx)
        source = dict(payload or {})
        answers = {key: val for key, val in source.items() if key != "step"}
        current = str(source.get("step") or "title")
        if current == "validity":
            from goods_service import parse_product_validity

            try:
                answers["validity_days"] = parse_product_validity(value)
            except ValueError as exc:
                text, rows = _render_wizard_step(ctx, "validity", answers, parent_callback)
                return f"{exc}\n\n{text}", rows
            return _render_wizard_step(ctx, "preview", answers, parent_callback)
        # ``preview`` is the staged confirmation card, not one of the answered steps:
        # the edit control re-enters the wizard from it, so it must be accepted here.
        if current not in _WIZARD_STEPS and current != "preview":
            raise ValueError("گام ویزارد نامعتبر است.")
        if current == "preview":
            if value == "edit":
                return _render_wizard_step(ctx, "audience", answers, parent_callback)
            return _render_product_preview(answers, parent_callback)
        if value is not None:
            if current == "title":
                title = str(value).strip()
                if not title or len(title) > 200:
                    raise ValueError("نام محصول باید بین ۱ تا ۲۰۰ نویسه باشد.")
                answers["title"] = title
            elif current == "category":
                raw = str(value).strip()
                # If it's a digit — existing category selected via button
                if raw.isdigit():
                    with database.get_db() as conn:
                        row = conn.execute(
                            "SELECT id, title FROM digital_categories WHERE id=? AND is_active=1",
                            (int(raw),),
                        ).fetchone()
                        if row is None:
                            raise ValueError("دسته‌بندی انتخاب‌شده یافت نشد یا غیرفعال است.")
                        answers["category_title"] = str(row["title"])
                        answers["category_id"] = int(row["id"])
                    answers.pop("_wz_cat_pending_new", None)
                elif raw == "__new__":
                    # User clicked "➕ جدید" — keep step, show text prompt
                    answers["_wz_cat_pending_new"] = True
                    return _render_wizard_step(ctx, "category", answers, parent_callback)
                else:
                    # Free-text category name (entered after clicking "➕ جدید")
                    if not raw or len(raw) > 120:
                        raise ValueError("نام دسته‌بندی باید بین ۱ تا ۱۲۰ نویسه باشد.")
                    answers["category_title"] = raw
                    answers.pop("category_id", None)
                    answers.pop("_wz_cat_pending_new", None)
            elif current == "delivery":
                if str(value) not in {"auto_inventory", "manual_fulfill", "file_document"}:
                    raise ValueError("نوع تحویل نامعتبر است.")
                answers["delivery_type"] = str(value)
            elif current == "file":
                if not isinstance(value, dict) or not value.get("file_reference"):
                    raise ValueError("Document معتبر را در همین بات ارسال کنید.")
                answers.update(value)
            elif current == "price":
                try:
                    answers["base_price"] = _money(str(value).replace(",", "").strip(), "base_price")
                except ValueError:
                    prompt, rows = _render_wizard_step(ctx, current, answers, parent_callback)
                    return "قیمت باید عدد صحیح نامنفی به تومان باشد. نمونه: ۵۰۰۰۰\n" + prompt, rows
            elif current == "description":
                from goods_service import MAX_USAGE_GUIDE_BYTES
                guide = str(value).strip()
                if len(guide.encode("utf-8")) > MAX_USAGE_GUIDE_BYTES:
                    prompt, rows = _render_wizard_step(ctx, current, answers, parent_callback)
                    return f"راهنما باید حداکثر {MAX_USAGE_GUIDE_BYTES} بایت باشد.\n" + prompt, rows
                answers["description"] = guide
            elif current == "audience":
                if str(value) not in _AUDIENCE_LABELS:
                    raise ValueError("گروه مخاطب نامعتبر است.")
                answers["audience"] = str(value)
            index = _WIZARD_STEPS.index(current)
            if index + 1 >= len(_WIZARD_STEPS):
                current = "preview"
            else:
                current = _WIZARD_STEPS[index + 1]
                if current == "file" and answers.get("delivery_type") != "file_document":
                    current = "price"
        return _render_wizard_step(ctx, current, answers, parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def handle_product_wizard_choice(ctx: Any, field: str, value: str, *,
                                 parent_callback: str | None = "v52:shop"):
    """Handle delivery/audience/preview actions in the current product wizard."""
    try:
        _require_root(ctx)
        import v52_router
        entry = v52_router.DEFAULT_FSM.peek(ctx, now=_now())
        if entry is None or entry.state != "goods_product_draft":
            raise ValueError("ویزارد افزودن محصول فعال نیست؛ از ابتدا شروع کنید.")
        payload = dict(entry.payload or {})
        current = str(payload.get("step"))
        if field == "delivery" and value == "validity" and current == "preview":
            payload.pop("step", None)
            return _render_wizard_step(ctx, "validity", payload, parent_callback)
        if field == "delivery" and value == "back_validity" and current == "validity":
            payload.pop("step", None)
            return _render_wizard_step(ctx, "preview", payload, parent_callback)
        if field == "delivery" and value.startswith("back_"):
            if value != "back_" + current or current not in _WIZARD_STEPS[1:]:
                raise ValueError("این دکمه مربوط به گام فعلی نیست.")
            payload.pop("step", None)
            if current == "category" and payload.pop("_wz_cat_pending_new", False):
                return _render_wizard_step(ctx, current, payload, parent_callback)
            previous = _WIZARD_STEPS[_WIZARD_STEPS.index(current) - 1]
            if previous == "file" and payload.get("delivery_type") != "file_document":
                previous = "delivery"
            fields = ("title", "category_title", "delivery_type", "file_reference",
                      "base_price", "description", "audience")
            for key in fields[_WIZARD_STEPS.index(previous):]:
                payload.pop(key, None)
            if "category_title" not in payload:
                payload.pop("category_id", None)
            return _render_wizard_step(ctx, previous, payload, parent_callback)
        if field == "confirm":
            return confirm_product_wizard(ctx, parent_callback=parent_callback)
        if field == "edit" and current == "preview":
            return build_product_wizard_step(ctx, payload, value="edit", parent_callback=parent_callback)
        if field == "skip" and current == "description":
            if not payload.get("description"):
                payload["description"] = ""
            return build_product_wizard_step(ctx, payload, value="", parent_callback=parent_callback)
        if current != str(field):
            raise ValueError("این گزینه با گام فعلی ویزارد هم‌خوان نیست.")
        return build_product_wizard_step(ctx, payload, value=value, parent_callback=parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def begin_stock_import(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Arm the one-code-per-line inventory import for an auto-inventory product.

    The pasted batch is consumed by the existing ``inventory_digital_batch`` text
    route, which previews and then calls ``goods_service.import_inventory``.
    """
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title,delivery_type,is_active FROM digital_products WHERE id=?",
                (pid,),
            ).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        if str(row["delivery_type"]) != "auto_inventory":
            raise ValueError("افزودن کد/آیتم فقط برای محصول با تحویل خودکار از انبار ممکن است.")
        if not row["is_active"]:
            raise ValueError("محصول غیرفعال است؛ ابتدا آن را فعال کنید.")
        if str(_value(ctx, "chat_type", "private")).lower() != "private":
            raise PermissionError("ورود کد/آیتم انبار فقط در پیوی مدیریت انجام می‌شود.")
        text = (
            f"محصول: {pid} · {row['title']}\n\n"
            "روش ورود موجودی را انتخاب کنید؛ مقادیر رمزنگاری می‌شوند و در لاگ "
            "نمایش داده نمی‌شوند."
        )
        return text, [
            [button("📄 افزودن فهرست تک‌خطی (هر خط یک کد)",
                    f"v52:shop:stock:line:{pid}")],
            [button("📦 افزودن کارت چندخطی (با جداکننده ---)",
                    f"v52:shop:stock:block:{pid}")],
            [button("🧩 ویزارد ساخت آیتم ساختاریافته",
                    f"v52:shop:stock:wiz:{pid}")],
            [button("مدیریت اقلام قابل فروش", f"v52:shop:sl:{pid}:1")],
            [button("بازگشت به محصول", f"v52:shop:product:{pid}")],
        ]
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


#: The two explicit split modes, each with a worked Persian example. The operator
#: picks the shape instead of relying on the auto-detector guessing right.
_STOCK_MODE_PROMPTS = {
    "line": (
        "📄 فهرست تک‌خطی\n\n"
        "هر خط را یک کد/آیتم جداگانه در پیام بعدی ارسال کنید.\n"
        "مثال:\n"
        "CODE-AAAA-1111\n"
        "CODE-BBBB-2222\n\n"
        "مقادیر رمزنگاری می‌شوند و در لاگ نمایش داده نمی‌شوند."
    ),
    "block": (
        "📦 کارت چندخطی\n\n"
        "هر کارت را در چند خط بنویسید و بین کارت‌ها یک خط «---» بگذارید. "
        "کل هر کارت یک قلم کامل ذخیره می‌شود.\n"
        "مثال:\n"
        "نام کاربری: ali@example.com\n"
        "رمز عبور: p@ssw0rd\n"
        "کلید: API-ONE\n"
        "توضیحات: پس از ورود، رمز را تغییر دهید.\n"
        "---\n"
        "نام کاربری: sara@example.com\n"
        "رمز عبور: qwerty\n\n"
        "مقادیر رمزنگاری می‌شوند و در لاگ نمایش داده نمی‌شوند."
    ),
}


def managed_stock_page(ctx, product_id, page=1):
    from goods_service import managed_stock
    import v52_router

    back = f"v52:shop:stock:{product_id}"
    try:
        ids, page, pages = managed_stock(ctx, product_id, page=page)
        v52_router.DEFAULT_FSM.clear(ctx)
    except (PermissionError, ValueError):
        return "موجودی در این مسیر در دسترس نیست.", [[button("بازگشت", back)]]
    rows = []
    for item in ids:
        rows.append([button(f"ویرایش قلم {item}", f"v52:shop:si:e:{product_id}:{item}:{page}"),
                     button("خروج از موجودی", f"v52:shop:si:r:{product_id}:{item}:{page}")])
    nav = [button(label, f"v52:shop:sl:{product_id}:{target}")
           for label, target in (("قبلی", page-1), ("بعدی", page+1)) if 1 <= target <= pages]
    if nav:
        rows.append(nav)
    rows.append([button("بازگشت به ورود موجودی", back)])
    text = f"اقلام قابل فروش · صفحه {page} از {pages}\nمقادیر اقلام پنهان هستند."
    return (text if ids else text + "\nقلم قابل فروش وجود ندارد."), rows


def _stock_confirm_card(ctx, payload, back):
    from secrets import token_hex
    import v52_router

    nonce = token_hex(16)
    v52_router.DEFAULT_FSM.set(ctx, "inventory_digital_confirm", payload={**payload, "nonce": nonce},
                               parent_callback=back, now=_now())
    choice = "جایگزین" if payload.get("replacement") is not None else "از فروش خارج"
    return f"قلم {payload['item']} {choice} می‌شود. تأیید می‌کنید؟", [
        [button("تأیید", f"v52:shop:sc:{nonce}")], [button("لغو و بازگشت", back)],
    ]


def begin_stock_change(ctx, product_id, item, page, operation):
    from goods_service import managed_stock
    import v52_router

    back = f"v52:shop:sl:{product_id}:{page}"
    try:
        managed_stock(ctx, product_id, inventory_id=item)
    except (PermissionError, ValueError):
        return "قلم برای این عملیات در دسترس نیست.", [[button("بازگشت", back)]]
    payload = {"product_id": product_id, "item": item, "page": page}
    if operation == "r":
        return _stock_confirm_card(ctx, payload, back)
    v52_router.DEFAULT_FSM.set(ctx, "inventory_digital_replace", payload=payload,
                               parent_callback=back, now=_now())
    return "مقدار جایگزین را در همین گفت‌وگوی خصوصی بفرستید. مقدار فعلی نمایش داده نمی‌شود.", [
        [button("لغو و بازگشت", back)],
    ]


def stage_stock_replacement(ctx, payload, text, back):
    from crypto_store import encrypt_secret
    from goods_service import managed_stock

    try:
        managed_stock(ctx, payload["product_id"], inventory_id=payload["item"])
        if not text.strip() or len(text.encode("utf-8")) > 8192:
            return "مقدار خالی یا بیش از حد طولانی است. از فهرست دوباره تلاش کنید.", [[button("بازگشت", back)]]
        cipher = encrypt_secret(text, "hstagent/columns/v1")
    except (PermissionError, ValueError):
        return "آماده‌سازی جایگزین ممکن نبود.", [[button("بازگشت", back)]]
    return _stock_confirm_card(ctx, {**payload, "replacement": cipher}, back)


def confirm_stock_change(ctx, nonce):
    from goods_service import archive_managed_stock
    import v52_router

    entry = v52_router.DEFAULT_FSM.peek(ctx, now=_now())
    if entry is None or entry.state != "inventory_digital_confirm" or entry.payload.get("nonce") != nonce:
        return "این تأیید معتبر نیست.", [[button("بازگشت به مدیریت فروشگاه", "v52:shop")]]
    payload = entry.payload
    back = entry.parent_callback
    v52_router.DEFAULT_FSM.clear(ctx)
    try:
        result = archive_managed_stock(ctx, payload["product_id"], payload["item"],
                                       replacement=payload.get("replacement"))
        text = "قلم از فروش خارج شد." if result is None else f"قلم با شناسهٔ جدید {result} جایگزین شد."
    except (PermissionError, ValueError, sqlite3.Error):
        text = "عملیات انجام نشد. دسترسی، وضعیت قلم یا تکراری نبودن جایگزین را بررسی کنید."
    return text, [[button("بازگشت به فهرست", back)]]


def begin_stock_import_mode(ctx: Any, product_id: int, mode: str, *,
                            parent_callback: str | None = "v52:shop"):
    """Arm the inventory text route with an explicit split mode.

    ``line`` treats every line as its own item and ``block`` keeps each ``---``
    separated card together, so the operator states the shape rather than leaving it
    to the auto-detector.
    """
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        selected = str(mode or "").strip().lower()
        if selected not in _STOCK_MODE_PROMPTS:
            raise ValueError("حالت ورود موجودی نامعتبر است.")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title,delivery_type,is_active FROM digital_products WHERE id=?",
                (pid,),
            ).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        if str(row["delivery_type"]) != "auto_inventory":
            raise ValueError("افزودن کد/آیتم فقط برای محصول با تحویل خودکار از انبار ممکن است.")
        if not row["is_active"]:
            raise ValueError("محصول غیرفعال است؛ ابتدا آن را فعال کنید.")
        if str(_value(ctx, "chat_type", "private")).lower() != "private":
            raise PermissionError("ورود کد/آیتم انبار فقط در پیوی مدیریت انجام می‌شود.")
        import v52_router
        v52_router.DEFAULT_FSM.set(
            ctx, "inventory_digital_batch",
            payload={"product_id": pid, "mode": selected},
            parent_callback=parent_callback, now=_now())
        text = f"محصول: {pid} · {row['title']}\n\n" + _STOCK_MODE_PROMPTS[selected]
        return text, [[button("بازگشت به محصول", f"v52:shop:product:{pid}")]]
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def begin_product_edit(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Price/status editor for one product. Returns ``(text, rows)``."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute("SELECT * FROM digital_products WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        lines = [
            f"ویرایش محصول #{pid} · {row['title']}",
            f"قیمت نماینده: {int(row['rep_price']):,} تومان",
            f"قیمت کاربر: {int(row['user_price']):,} تومان",
            f"وضعیت: {'فعال' if row['is_active'] else 'غیرفعال'}",
        ]
        guide = ""
        try:
            import goods_service
            guide = goods_service.get_product_usage_guide(pid)
        except (TypeError, ValueError):
            guide = ""
        lines.append(
            "📘 راهنمای استفاده: " + (f"{len(guide)} کاراکتر ثبت شده" if guide else "ثبت نشده")
        )
        rows = [
            [button("💵 تغییر قیمت پایه یا اعتبار", f"v52:shop:price:{pid}")],
            [button("📘 راهنمای استفاده / توضیحات محصول", f"v52:shop:guide:{pid}")],
            [button("🔁 فعال/غیرفعال کردن", f"v52:shop:toggle:{pid}")],
            [button("بازگشت به محصول", f"v52:shop:product:{pid}")],
        ]
        return "\n".join(lines), rows
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def begin_product_guide(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Arm the usage-guide editor and show the current text. Returns (text, rows)."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title FROM digital_products WHERE id=?", (pid,)
            ).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        if str(_value(ctx, "chat_type", "private")).lower() != "private":
            raise PermissionError("ویرایش راهنمای محصول فقط در پیوی مدیریت انجام می‌شود.")
        import goods_service
        guide = goods_service.get_product_usage_guide(pid)
        import v52_router
        v52_router.DEFAULT_FSM.set(
            ctx, "goods_product_guide", payload={"product_id": pid},
            parent_callback=parent_callback, now=_now())
        text = (
            f"📘 راهنمای استفاده محصول #{pid} · {row['title']}\n\n"
            + (f"متن فعلی ({len(guide)} کاراکتر):\n{guide}\n\n" if guide else "هنوز راهنمایی ثبت نشده است.\n\n")
            + "این متن هنگام خرید همراه با محتوای تحویل برای خریدار ارسال می‌شود. "
            "برای ثبت متن جدید، آن را در پیام بعدی ارسال کنید. "
            "برای پاک کردن راهنما، عبارت «حذف» را بفرستید."
        )
        rows = [
            [button("🗑 پاک کردن راهنما", f"v52:shop:guideclear:{pid}")],
            [button("بازگشت به ویرایش محصول", f"v52:shop:edit:{pid}")],
        ]
        return text, rows
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def apply_product_guide(ctx: Any, payload: Mapping[str, Any], value: Any, *,
                        parent_callback: str | None = "v52:shop"):
    """Persist the pasted guide text. Returns (text, rows)."""
    try:
        _require_root(ctx)
        pid = _positive(payload.get("product_id"), "product_id")
        text = str(value or "").strip()
        import goods_service
        if text in {"حذف", "پاک", "clear", "-"}:
            goods_service.set_product_usage_guide(pid, "")
            body = "راهنمای استفاده پاک شد."
        else:
            result = goods_service.set_product_usage_guide(pid, text)
            body = (
                "راهنمای استفاده ثبت شد.\n"
                f"طول متن: {result['length']} کاراکتر\n"
                "این متن از این پس همراه هر تحویل این محصول برای خریدار ارسال می‌شود."
            )
        return body, [
            [button("📘 مشاهده/ویرایش راهنما", f"v52:shop:guide:{pid}")],
            [button("بازگشت به ویرایش محصول", f"v52:shop:edit:{pid}")],
        ]
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def clear_product_guide(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Drop a product's usage guide. Returns (text, rows)."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        import goods_service
        goods_service.set_product_usage_guide(pid, "")
        return ("راهنمای استفاده پاک شد.", [
            [button("بازگشت به ویرایش محصول", f"v52:shop:edit:{pid}")],
        ])
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def toggle_product_active(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Flip a product's enabled flag and return its refreshed management card."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT is_active FROM digital_products WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise ValueError("محصول موردنظر یافت نشد.")
            new_state = 0 if row["is_active"] else 1
            conn.execute("UPDATE digital_products SET is_active=? WHERE id=?", (new_state, pid))
            conn.commit()
        return admin_product_detail(ctx, pid, parent_callback=parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def begin_product_price(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Ask for a new base price (text step) for one product."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title FROM digital_products WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        import v52_router
        v52_router.DEFAULT_FSM.set(
            ctx, "goods_product_price", payload={"product_id": pid},
            parent_callback=parent_callback, now=_now())
        text = (
            f"محصول #{pid} · {row['title']}\n"
            "قیمت پایهٔ جدید را به تومان (فقط عدد) ارسال کنید.\n"
            "برای تغییر فقط اعتبار بنویسید «دائمی» یا «مدت ۳۰» (تعداد روز)."
        )
        return text, [[button("بازگشت به محصول", f"v52:shop:product:{pid}")]]
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def apply_product_price(ctx: Any, payload: Mapping[str, Any], value: Any, *,
                        parent_callback: str | None = "v52:shop"):
    """Persist a new base price, preserving the audience shape of the price pair."""
    try:
        _require_root(ctx)
        pid = _positive((payload or {}).get("product_id"), "product_id")
        from goods_service import parse_product_validity, set_product_validity
        from operation_service import _atomic

        text = str(value).strip()
        duration = (parse_product_validity(text.removeprefix("مدت ").strip())
                    if text in {"دائم", "دائمی"} or text.startswith("مدت ") else None)
        if duration is not None:
            with database.get_db() as conn, _atomic(conn):
                if conn.execute("SELECT 1 FROM digital_products WHERE id=?", (pid,)).fetchone() is None:
                    raise ValueError("محصول موردنظر یافت نشد.")
                set_product_validity(conn, pid, duration)
            return admin_product_detail(ctx, pid, parent_callback=parent_callback)
        base = _money(text.replace(",", ""), "base_price")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT rep_price,user_price FROM digital_products WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise ValueError("محصول موردنظر یافت نشد.")
            rep_price, user_price = int(row["rep_price"]), int(row["user_price"])
            new_rep = base if rep_price > 0 else 0
            new_user = base if user_price > 0 else 0
            if new_rep == 0 and new_user == 0:
                new_rep = new_user = base
            conn.execute(
                "UPDATE digital_products SET rep_price=?, user_price=? WHERE id=?",
                (new_rep, new_user, pid))
            conn.commit()
        return admin_product_detail(ctx, pid, parent_callback=parent_callback)
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def preview_product_delete(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """First of the two delete steps: show what will be removed and ask to confirm."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title FROM digital_products WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise ValueError("محصول موردنظر یافت نشد.")
        text = (
            f"غیرفعال‌سازی محصول #{pid} · {row['title']}\n"
            "محصول از فروش خارج می‌شود و سابقهٔ آن باقی می‌ماند."
        )
        rows = [
            [button("✅ تأیید غیرفعال‌سازی", f"v52:shop:delete:{pid}:confirm")],
            [button("لغو و بازگشت", f"v52:shop:product:{pid}")],
        ]
        return text, rows
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


def confirm_product_delete(ctx: Any, product_id: int, *, parent_callback: str | None = "v52:shop"):
    """Second delete step: archive (set is_active=0) instead of hard-delete."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id,title,is_active FROM digital_products WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise ValueError("محصول موردنظر یافت نشد.")
            conn.execute("UPDATE digital_products SET is_active=0 WHERE id=?", (pid,))
            conn.commit()
        text = (f"🗑 محصول #{pid} · {row['title']} بایگانی شد (is_active=0).\n"
                "برای بازیابی از دکمهٔ فعال/غیرفعال در کارت محصول استفاده کنید.")
        rows = [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]
        return text, rows
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")]]


# ── Paginated admin product catalog ──────────────────────────────────────────

def show_admin_product_catalog_page(ctx: Any, page: int, *,
                                    parent_callback: str | None = "v52:shop"):
    """Paginated admin catalog (10 per page). Returns ``(text, rows)``."""
    try:
        _require_root(ctx)
        page = max(1, int(page))
        per_page = 10
        offset = (page - 1) * per_page
        with database.get_db() as conn:
            from goods_service import reclaim_expired_stock
            reclaim_expired_stock(conn)
            total = conn.execute(
                "SELECT COUNT(*) FROM digital_products"
            ).fetchone()[0]
            product_rows = conn.execute(
                "SELECT p.*, c.title AS category_title FROM digital_products p "
                "LEFT JOIN digital_categories c ON c.id=p.category_id "
                "ORDER BY p.sort_order, p.id LIMIT ? OFFSET ?",
                (per_page, offset),
            ).fetchall()
            stock_map = {
                int(row["product_id"]): int(row["count"])
                for row in conn.execute(
                    "SELECT product_id, COUNT(*) AS count FROM digital_inventory "
                    "WHERE status='available' GROUP BY product_id"
                ).fetchall()
            }
        total_pages = max(1, (total + per_page - 1) // per_page)
        lines = [f"📋 کاتالوگ مدیریت کالا — صفحهٔ {page} از {total_pages}", ""]
        buttons = []
        for row in product_rows:
            pid = int(row["id"])
            title = str(row["title"])
            category = str(row["category_title"] or "بدون دسته")
            delivery = str(row["delivery_type"])
            price = int(row["user_price"])
            stock = stock_map.get(pid, 0)
            enabled = "فعال" if row["is_active"] else "غیرفعال"
            lines.append(
                f"#{pid} · {title} | {_DELIVERY_LABELS.get(delivery, delivery)} | "
                f"{price:,}ت | موجودی {stock} | {enabled} | {category}"
            )
            buttons.append([button(
                f"#{pid} {title[:24]} · {price:,}ت · {stock} · {enabled}",
                f"v52:shop:product:{pid}",
            )])
        if not product_rows:
            lines.append("هیچ محصولی در این صفحه وجود ندارد.")
        # Pagination row
        nav = []
        if page > 1:
            nav.append(button("◀️ صفحهٔ قبل", f"v52:shop:catalog:{page - 1}"))
        if page < total_pages:
            nav.append(button("صفحهٔ بعد ▶️", f"v52:shop:catalog:{page + 1}"))
        if nav:
            buttons.append(nav)
        buttons.append([button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")])
        return "\n".join(lines), buttons
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت", parent_callback or "v52:shop")]]


# ── Sales report per product ────────────────────────────────────────────────

def show_sales_report(ctx: Any, product_id: int, page: int = 1, *,
                      parent_callback: str | None = "v52:shop"):
    """Paginated buyers list for a product. Returns ``(text, rows)``."""
    try:
        _require_root(ctx)
        pid = _positive(product_id, "product_id")
        page = max(1, int(page))
        from goods_service import product_sales
        report = product_sales(pid, page=page)
        product, sales = report["product"], report["sales"]
        total, page, total_pages = report["total"], report["page"], report["total_pages"]
        lines = [
            f"🛍 گزارش فروش: #{pid} · {html.escape(str(product['title']))}",
            f"تعداد کل فروش: {total}",
            f"صفحهٔ {page} از {total_pages}",
            "",
        ]
        if not sales:
            lines.append("هنوز هیچ فروشی برای این کالا ثبت نشده است.")
        for s in sales:
            try:
                sold_at_str = datetime.fromtimestamp(int(s["sold_at"]), ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OverflowError, OSError):
                sold_at_str = "نامشخص"
            lines.append(f"• خریدار: {html.escape(str(s['sold_to_tg_id']))} در {sold_at_str}")
        buttons = []
        nav = []
        if page > 1:
            nav.append(button("◀️ قبل", f"v52:shop:sales:{pid}:{page - 1}"))
        nav.append(button(f"📄 {page}/{total_pages}", f"v52:shop:product:{pid}"))
        if page < total_pages:
            nav.append(button("بعد ▶️", f"v52:shop:sales:{pid}:{page + 1}"))
        if nav:
            buttons.append(nav)
        buttons.append([button("بازگشت به محصول", f"v52:shop:product:{pid}")])
        return "\n".join(lines), buttons
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت", parent_callback or "v52:shop")]]


# ── Category management dashboard ───────────────────────────────────────────

def show_category_management(ctx: Any, *,
                             parent_callback: str | None = "v52:shop"):
    """List all categories with back button."""
    try:
        _require_root(ctx)
        with database.get_db() as conn:
            cats = conn.execute(
                "SELECT c.*, (SELECT COUNT(*) FROM digital_products p "
                "WHERE p.category_id=c.id AND p.is_active=1) AS product_count "
                "FROM digital_categories c ORDER BY c.sort_order, c.id"
            ).fetchall()
        lines = [
            "🏷 مدیریت دسته‌بندی‌ها",
            "",
            "برای ساخت دسته، ویزارد افزودن محصول را باز کنید. پس از وارد کردن نام محصول، "
            "در گام «دسته‌بندی» گزینهٔ «دسته‌بندی جدید» را بزنید.",
            "ثبت دسته در مرحلهٔ تأیید ویزارد محصول انجام می‌شود.",
            "",
        ]
        if not cats:
            lines.append("هیچ دسته‌بندی‌ای ثبت نشده است.")
        for c in cats:
            status = "فعال" if c["is_active"] else "غیرفعال"
            lines.append(
                f"#{c['id']} · {c['title']} | {c['product_count']} محصول | {status}"
            )
        return "\n".join(lines), [
            [button("➕ باز کردن ویزارد افزودن محصول", "v52:shop:new")],
            [button("بازگشت به مدیریت فروشگاه", parent_callback or "v52:shop")],
        ]
    except (TypeError, ValueError, PermissionError) as exc:
        return str(exc), [[button("بازگشت", parent_callback or "v52:shop")]]


# ── Category choices helper for the wizard ──────────────────────────────────

def _wz_goods_category_choices(conn) -> list[tuple[str, str]]:
    """Return [(title, callback_value)] for existing active categories."""
    rows = conn.execute(
        "SELECT id, title FROM digital_categories WHERE is_active=1 ORDER BY sort_order, id"
    ).fetchall()
    choices = [(str(row["title"]), str(row["id"])) for row in rows]
    choices.append(("➕ دسته‌بندی جدید", "__new__"))
    return choices


__all__ = ["show_catalog", "preview_product", "prepare_manual_delivery",
           "admin_shop_page", "admin_product_detail", "build_product_wizard_step",
           "begin_product_wizard", "handle_product_wizard_choice", "begin_stock_import",
           "begin_product_edit", "toggle_product_active", "begin_product_price",
           "apply_product_price", "preview_product_delete", "confirm_product_delete",
           "show_admin_product_catalog_page", "show_sales_report",
           "show_category_management"]
