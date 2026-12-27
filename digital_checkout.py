"""Freeze a digital sale for the registered bot and reserve inventory before payment."""
from __future__ import annotations

import hashlib
import time
from decimal import Decimal

from goods_service import GoodsValidationError, InventoryUnavailable, product_validity, reserve_inventory
from identity_service import active_rep_membership
from pricing_service import PricingError, amount_chain
from quote_service import _bot_context, create_quote
from crypto_store import encrypt_secret, decrypt_secret
import json


_REP_ROLES = {"rep", "representative", "reseller"}


def product_terms(product, *, validity_days=None):
    terms = {"product_id": product["id"], "delivery_type": product["delivery_type"]}
    if product["delivery_type"] == "file_document":
        file_id = product["file_telegram_id"]
        if not isinstance(file_id, str) or not file_id.strip() or not product["file_bot_id"]:
            raise GoodsValidationError("فایل محصول برای تحویل آماده نیست.")
        terms.update(file_bot_id=product["file_bot_id"],
                     file_digest=hashlib.sha256(file_id.encode()).hexdigest())
    version = {key:product[key] for key in ("id","title","category_id","description","delivery_type","rep_price","user_price","file_telegram_id","file_bot_id","is_active")}
    if validity_days is not None:
        validity = {"validity_mode": "permanent" if validity_days == 0 else "limited",
                    "validity_days": validity_days}
        terms.update(validity)
        version.update(validity)
    terms["product_version"] = hashlib.sha256(json.dumps(version,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    return terms


def make_quote(conn, ctx, product):
    actor = ctx["actor_tg_id"]
    bot = _bot_context(conn, ctx["bot_id"])
    user = conn.execute("SELECT role,tier,is_blocked FROM bot_users WHERE telegram_id=?", (actor,)).fetchone()
    if user is None or user["is_blocked"] or not product["is_active"]:
        raise GoodsValidationError("این کالا برای خرید در دسترس نیست.")
    terms = product_terms(product, validity_days=product_validity(conn, product["id"]))
    if terms.get("file_bot_id", bot["bot_id"]) != bot["bot_id"]:
        raise GoodsValidationError("فایل فقط از بات ثبت‌کننده قابل خرید و تحویل است.")
    # CP0166 SVC-06/45/64: rep buyer from active membership; seller is the
    # direct parent for a rep purchase and the bot merchant for a customer.
    # amount_chain is the single pricing function shared with the catalogue.
    membership = active_rep_membership(conn, actor)
    persona = str(ctx.get("persona") or "").strip().lower()
    is_rep = bool(membership) and persona not in {"user", "end_user", "customer"} and (
        persona in {"rep", "representative", "reseller"}
        or bot["merchant_key"] in {"root", membership["seller_key"],
                                   f"rep:{membership['rep_id']}"})
    try:
        if is_rep:
            chain = amount_chain(
                conn, seller_key=membership["seller_key"],
                buyer_rep_id=membership["rep_id"],
                rep_base_toman=product["rep_price"], user_base_toman=product["user_price"])
        else:
            chain = amount_chain(
                conn, seller_key=bot["merchant_key"], buyer_tg_id=actor,
                rep_base_toman=product["rep_price"], user_base_toman=product["user_price"])
    except PricingError as exc:
        raise GoodsValidationError(f"قیمت خرید این کالا برای نقش فعلی تنظیم نشده است: {exc}") from exc
    price = chain["amount_toman"]
    if price <= 0:
        raise GoodsValidationError("قیمت خرید این کالا برای نقش فعلی تنظیم نشده است.")
    terms = {**terms, "seller_key": chain["seller_key"],
             "buyer_rep_id": membership["rep_id"] if is_rep else None}
    quote = create_quote(
        conn, actor_tg_id=actor, bot_id=bot["bot_id"], merchant_key=bot["merchant_key"],
        purpose="digital_product_buy", amount_toman=price, product_id=product["id"],
        price_edges=chain["price_edges"],
        spec=terms, now=int(time.time()),
    )
    if terms["delivery_type"] == "file_document":
        conn.execute("CREATE TABLE IF NOT EXISTS goods_quote_files (quote_id TEXT PRIMARY KEY REFERENCES quotes(quote_id),"
                     "reference_cipher TEXT NOT NULL)")
        conn.execute("CREATE TRIGGER IF NOT EXISTS goods_quote_files_no_replace BEFORE INSERT ON goods_quote_files "
                     "WHEN EXISTS(SELECT 1 FROM goods_quote_files WHERE quote_id=NEW.quote_id) "
                     "BEGIN SELECT RAISE(ABORT,'goods_quote_file_immutable'); END")
        for event in ("UPDATE","DELETE"):
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS goods_quote_files_no_{event.lower()} BEFORE {event} "
                         "ON goods_quote_files BEGIN SELECT RAISE(ABORT,'goods_quote_file_immutable'); END")
        frozen=encrypt_secret(json.dumps({"file_telegram_id":product["file_telegram_id"],
                                         "file_bot_id":product["file_bot_id"]}),"hstagent/columns/v1")
        conn.execute("INSERT INTO goods_quote_files(quote_id,reference_cipher) VALUES(?,?)",(quote["quote_id"],frozen))
    quote["checkout_callback"] = f"v52:order:{quote['quote_id']}"
    return quote


def reserve_order_stock(conn, quote, order_id, now):
    product = conn.execute("SELECT * FROM digital_products WHERE id=?", (quote["product_id"],)).fetchone()
    if product is None or not product["is_active"]:
        raise GoodsValidationError("این کالا برای خرید در دسترس نیست.")
    terms = product_terms(product, validity_days=product_validity(conn, product["id"]))
    if "delivery_type" not in quote["spec"]:
        raise GoodsValidationError("پیش‌نمایش قدیمی فاقد شرایط تحویل است.")
    if any(quote["spec"].get(key) != value for key, value in terms.items()):
        raise GoodsValidationError("شرایط تحویل کالا تغییر کرده است. پیش‌نمایش تازه بگیرید.")
    if terms.get("file_bot_id", quote["bot_id"]) != quote["bot_id"]:
        raise GoodsValidationError("فایل محصول به بات دیگری تعلق دارد.")
    if terms["delivery_type"] == "file_document":
        try:
            reference=conn.execute("SELECT reference_cipher FROM goods_quote_files WHERE quote_id=?",(quote["quote_id"],)).fetchone()
            file=json.loads(decrypt_secret(reference[0],"hstagent/columns/v1"))
            if (file["file_bot_id"] != quote["bot_id"]
                    or hashlib.sha256(file["file_telegram_id"].encode()).hexdigest()!=terms["file_digest"]):
                raise ValueError("file reference mismatch")
        except Exception:
            raise GoodsValidationError("مرجع تثبیت‌شده فایل معتبر نیست. پیش‌نمایش تازه بگیرید.") from None
    if terms["delivery_type"] == "auto_inventory":
        reservation = reserve_inventory(product["id"], order_id, conn=conn, now=now,
                                        hold_seconds=quote["expires_at"] - now)
        if reservation is None:
            raise InventoryUnavailable("موجودی این کالا تمام شده است.")
