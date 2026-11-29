"""Freeze a digital sale for the registered bot and reserve inventory before payment."""
from __future__ import annotations

import hashlib
import time
from decimal import Decimal

from goods_service import GoodsValidationError, InventoryUnavailable, reserve_inventory
from order_payment import wallet_edge
from pricing_service import _tier_discount, round_toman
from quote_service import _bot_context, create_quote


_REP_ROLES = {"rep", "representative", "reseller"}


def product_terms(product):
    terms = {"product_id": product["id"], "delivery_type": product["delivery_type"]}
    if product["delivery_type"] == "file_document":
        file_id = product["file_telegram_id"]
        if not isinstance(file_id, str) or not file_id.strip() or not product["file_bot_id"]:
            raise GoodsValidationError("فایل محصول برای تحویل آماده نیست.")
        terms.update(file_bot_id=product["file_bot_id"],
                     file_digest=hashlib.sha256(file_id.encode()).hexdigest())
    return terms


def make_quote(conn, ctx, product):
    actor = ctx["actor_tg_id"]
    bot = _bot_context(conn, ctx["bot_id"])
    user = conn.execute("SELECT role,tier,is_blocked FROM bot_users WHERE telegram_id=?", (actor,)).fetchone()
    if user is None or user["is_blocked"] or not product["is_active"]:
        raise GoodsValidationError("این کالا برای خرید در دسترس نیست.")
    terms = product_terms(product)
    if terms.get("file_bot_id", bot["bot_id"]) != bot["bot_id"]:
        raise GoodsValidationError("فایل فقط از بات ثبت‌کننده قابل خرید و تحویل است.")
    is_rep = user["role"] in _REP_ROLES
    price = product["rep_price" if is_rep else "user_price"]
    price = round_toman(Decimal(price) * (10000 - _tier_discount(
        conn, "rep" if is_rep else "end_user", user["tier"] or "normal")) / 10000)
    if price <= 0:
        raise GoodsValidationError("قیمت خرید این کالا برای نقش فعلی تنظیم نشده است.")
    quote = create_quote(
        conn, actor_tg_id=actor, bot_id=bot["bot_id"], merchant_key=bot["merchant_key"],
        purpose="digital_product_buy", amount_toman=price, product_id=product["id"],
        price_edges=[wallet_edge(bot["merchant_key"], actor, price)],
        spec=terms, now=int(time.time()),
    )
    quote["checkout_callback"] = f"v52:order:{quote['quote_id']}"
    return quote


def reserve_order_stock(conn, quote, order_id, now):
    product = conn.execute("SELECT * FROM digital_products WHERE id=?", (quote["product_id"],)).fetchone()
    if product is None or not product["is_active"]:
        raise GoodsValidationError("این کالا برای خرید در دسترس نیست.")
    terms = product_terms(product)
    if "delivery_type" in quote["spec"] and any(quote["spec"].get(key) != value for key, value in terms.items()):
        raise GoodsValidationError("شرایط تحویل کالا تغییر کرده است. پیش‌نمایش تازه بگیرید.")
    if terms.get("file_bot_id", quote["bot_id"]) != quote["bot_id"]:
        raise GoodsValidationError("فایل محصول به بات دیگری تعلق دارد.")
    if terms["delivery_type"] == "auto_inventory":
        reservation = reserve_inventory(product["id"], order_id, conn=conn, now=now,
                                        hold_seconds=quote["expires_at"] - now)
        if reservation is None:
            raise InventoryUnavailable("موجودی این کالا تمام شده است.")
