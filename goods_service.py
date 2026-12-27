"""Offline backend services for the digital-goods catalog and inventory.

The service reuses the schema introduced by migrations 012 and 017. It does not
own Telegram handlers or perform network I/O. Validity uses additive side tables.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import time
from typing import Any, Iterable, Mapping

from crypto_store import encrypt_secret, decrypt_secret

_COLUMNS_LABEL = "hstagent/columns/v1"
_DELIVERY_TYPES = frozenset({"auto_inventory", "file_document", "manual_fulfill"})
_MAX_HOLD_SECONDS = 86400


class GoodsError(ValueError):
    """Base class for safe digital-goods domain errors."""


class GoodsValidationError(GoodsError):
    """Raised for invalid catalog, inventory, or category data."""


class InventoryUnavailable(GoodsError):
    """Raised when an inventory transition is not valid."""


class GoodsReturnError(GoodsError):
    """Raised when an item cannot be marked as a defective return."""


MAX_VALIDITY_DAYS = 3650


def parse_product_validity(value: Any) -> int:
    text = str(value).strip()
    if text in {"دائم", "دائمی"}:
        return 0
    if text.isdecimal() and len(text) <= 4 and 1 <= int(text) <= MAX_VALIDITY_DAYS:
        return int(text)
    raise ValueError(f"«دائمی» یا تعداد روز اعتبار از ۱ تا {MAX_VALIDITY_DAYS} را وارد کنید.")


def validity_label(days: int | None) -> str:
    if days is None:
        return "مدت اعتبار ثبت نشده"
    return "دائمی" if days == 0 else f"مدت‌دار ({days} روز از تحویل تأییدشده)"


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def product_validity(conn, product_id: int) -> int | None:
    if not _table_exists(conn, "goods_product_validity"):
        return None
    row = conn.execute("SELECT days FROM goods_product_validity WHERE product_id=?", (product_id,)).fetchone()
    return int(row[0]) if row is not None else None


def set_product_validity(conn, product_id: int, days: int) -> None:
    if type(days) is not int or not 0 <= days <= MAX_VALIDITY_DAYS:
        raise ValueError("مدت اعتبار نامعتبر است.")
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS goods_product_validity (product_id INTEGER PRIMARY KEY "
        f"REFERENCES digital_products(id) ON DELETE CASCADE, days INTEGER NOT NULL "
        f"CHECK(days BETWEEN 0 AND {MAX_VALIDITY_DAYS}))"
    )
    conn.execute(
        "INSERT INTO goods_product_validity(product_id,days) VALUES(?,?) "
        "ON CONFLICT(product_id) DO UPDATE SET days=excluded.days", (product_id, days),
    )


def valid_quote_days(spec: Mapping[str, Any]) -> int | None:
    days = spec.get("validity_days")
    if type(days) is not int or not 0 <= days <= MAX_VALIDITY_DAYS:
        return None
    return days if spec.get("validity_mode") == ("permanent" if days == 0 else "limited") else None


def record_confirmed_validity(conn, order_id: str, delivery_id: int, *, event_key: str,
                              purpose: str, resource_type: str, now: int) -> None:
    """Anchor the immutable quote only to the definite, scoped outbox acknowledgment."""
    row = conn.execute(
        "SELECT q.spec_json,d.message_id,d.resource_id FROM payment_orders o "
        "JOIN quotes q ON q.quote_id=o.quote_id AND q.bot_id=o.bot_id AND q.merchant_key=o.merchant_key "
        "AND q.actor_tg_id=o.actor_tg_id AND q.purpose=o.purpose AND q.amount_toman=o.amount_toman "
        "JOIN delivery_outbox d ON d.bot_id=o.bot_id AND d.chat_id=o.actor_tg_id "
        "WHERE o.order_id=? AND o.purpose='digital_product_buy' AND d.id=? AND d.event_key=? "
        "AND d.purpose=? AND d.resource_type=? AND d.thread_id IS NULL "
        "AND d.state='sent' AND d.message_id>0",
        (order_id, delivery_id, event_key, purpose, resource_type),
    ).fetchone()
    if row is None or decrypt_secret(row["resource_id"], _COLUMNS_LABEL) != order_id:
        raise ValueError("digital delivery acknowledgment does not match the order")
    days = valid_quote_days(json.loads(row["spec_json"]).get("spec", {}))
    if days is None:
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS goods_validity_anchors (order_id TEXT PRIMARY KEY REFERENCES payment_orders(order_id), "
        "delivery_id INTEGER NOT NULL REFERENCES delivery_outbox(id), message_id INTEGER NOT NULL CHECK(message_id>0), "
        "starts_at INTEGER NOT NULL, ends_at INTEGER CHECK(ends_at IS NULL OR ends_at>starts_at))"
    )
    for action in ("UPDATE", "DELETE"):
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS goods_validity_no_{action.lower()} BEFORE {action} ON goods_validity_anchors "
            "BEGIN SELECT RAISE(ABORT,'goods_validity_anchor_immutable'); END"
        )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS goods_validity_no_replace BEFORE INSERT ON goods_validity_anchors "
        "WHEN EXISTS(SELECT 1 FROM goods_validity_anchors WHERE order_id=NEW.order_id) "
        "BEGIN SELECT RAISE(ABORT,'goods_validity_anchor_immutable'); END"
    )
    if conn.execute("SELECT 1 FROM goods_validity_anchors WHERE order_id=?", (order_id,)).fetchone() is None:
        conn.execute(
            "INSERT INTO goods_validity_anchors(order_id,delivery_id,message_id,starts_at,ends_at) VALUES(?,?,?,?,?)",
            (order_id, delivery_id, row["message_id"], now, now + days * 86400 if days else None),
        )


def delivered_validity(conn, order_id: str, *, now: int) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if _table_exists(conn, "goods_validity_anchors"):
        row = conn.execute("SELECT starts_at,ends_at FROM goods_validity_anchors WHERE order_id=?",
                           (order_id,)).fetchone()
        if row is not None:
            zone = ZoneInfo("Asia/Tehran")
            start, end = row
            start_text = datetime.fromtimestamp(start, zone).strftime("%Y/%m/%d %H:%M")
            end_text = datetime.fromtimestamp(end, zone).strftime("%Y/%m/%d %H:%M") if end is not None else "دائمی"
            state = "غیرفعال (پایان اعتبار)" if end is not None and now >= end else "فعال"
            return f"اعتبار قراردادی: {state}\nشروع (تهران): {start_text}\nپایان: {end_text}"
    return "شروع، پایان و وضعیت اعتبار قراردادی: نامشخص"


def product_sales(product_id, *, page=1, page_size=10, conn=None):
    """Completed orders (all delivery types) plus explicit unlinked legacy sales."""
    product_id = _integer(product_id, "product_id", minimum=1)
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 50))
    from report_service import read_snapshot
    with _database_connection(conn) as db, read_snapshot(db):
        product = db.execute("SELECT id,title FROM digital_products WHERE id=?", (product_id,)).fetchone()
        if product is None:
            raise GoodsValidationError("محصول موردنظر یافت نشد.")
        sales_sql = (
            "WITH sales AS (SELECT o.order_id, o.merchant_key, "
            "CASE WHEN json_valid(q.spec_json) THEN COALESCE(json_extract(q.spec_json,'$.spec.payer_tg_id'),"
            "json_extract(q.spec_json,'$.payer_tg_id'),o.actor_tg_id) ELSE o.actor_tg_id END AS sold_to_tg_id,"
            "COALESCE(i.sold_at,o.created_at) AS sold_at,o.amount_toman "
            "FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id "
            "LEFT JOIN digital_inventory i ON i.order_id=o.order_id AND i.product_id=q.product_id "
            "WHERE q.product_id=? AND o.purpose='digital_product_buy' AND o.status='completed' "
            "UNION ALL SELECT NULL,NULL,sold_to_tg_id,sold_at,NULL FROM digital_inventory "
            "WHERE product_id=? AND status='sold' AND sold_to_tg_id IS NOT NULL "
            "AND sold_at IS NOT NULL AND order_id IS NULL) "
        )
        params = (product_id, product_id)
        total = int(db.execute(sales_sql + "SELECT COUNT(*) FROM sales", params).fetchone()[0])
        pages = max(1, (total + page_size-1) // page_size)
        page = min(page, pages)
        rows = db.execute(sales_sql + "SELECT * FROM sales ORDER BY sold_at DESC,COALESCE(order_id,'') DESC,"
                          "sold_to_tg_id LIMIT ? OFFSET ?", (*params,page_size,(page-1)*page_size)).fetchall()
        return {"product":dict(product), "sales":[dict(row) for row in rows],
                "total":total,"page":page,"total_pages":pages}


@contextmanager
def _database_connection(conn=None):
    """Use an injected connection or the application's configured SQLite DB."""
    if conn is not None:
        yield conn
        return
    import database
    with database.get_db() as managed:
        yield managed


from operation_service import _atomic


def _timestamp(value=None) -> int:
    value = int(time.time()) if value is None else value
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GoodsValidationError("timestamp must be non-negative integer epoch seconds")
    return value


def _integer(value, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise GoodsValidationError(f"{name} must be an integer")
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        raise GoodsValidationError(f"{name} must be an integer") from None
    if result != value or result < minimum:
        raise GoodsValidationError(f"{name} must be at least {minimum}")
    return result


def _assert_category_chain(conn, category_id: int) -> None:
    """Reject missing categories and parent cycles before saving a product."""
    current = category_id
    visited: set[int] = set()
    while current is not None:
        if current in visited:
            raise GoodsValidationError("category parent cycle detected")
        visited.add(current)
        row = conn.execute(
            "SELECT parent_id FROM digital_categories WHERE id=?", (current,)
        ).fetchone()
        if row is None:
            raise GoodsValidationError("category does not exist")
        current = row["parent_id"]


def save_product(
    product: Mapping[str, Any] | None = None,
    *,
    product_id: int | None = None,
    conn=None,
    **fields,
) -> dict[str, Any]:
    """Create or update a digital product after validating its category path.

    The product argument may be a mapping or callers may pass the fields as
    keywords. The returned row is a plain dictionary without inventory payload.
    """
    data = dict(product or {})
    data.update(fields)
    code = str(data.get("product_code", "")).strip()
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "") or "")
    delivery_type = str(data.get("delivery_type", "")).strip()
    if not code or len(code) > 80:
        raise GoodsValidationError("product_code is required and must be at most 80 characters")
    if not title or len(title) > 200:
        raise GoodsValidationError("title is required and must be at most 200 characters")
    if delivery_type not in _DELIVERY_TYPES:
        raise GoodsValidationError("unsupported digital delivery_type")
    category_id = _integer(data.get("category_id"), "category_id", minimum=1)
    rep_price = _integer(data.get("rep_price", 0), "rep_price")
    user_price = _integer(data.get("user_price", 0), "user_price")
    threshold = _integer(data.get("stock_warning_threshold", 3), "stock_warning_threshold")
    sort_order = _integer(data.get("sort_order", 0), "sort_order")
    is_active = 1 if bool(data.get("is_active", True)) else 0
    file_telegram_id = data.get("file_telegram_id")
    file_bot_id = data.get("file_bot_id")
    if file_telegram_id is not None:
        file_telegram_id = str(file_telegram_id).strip() or None
    if file_bot_id is not None:
        file_bot_id = _integer(file_bot_id, "file_bot_id", minimum=1)

    with _database_connection(conn) as db, _atomic(db):
        _assert_category_chain(db, category_id)
        if delivery_type == "file_document":
            if not file_telegram_id or not file_bot_id or db.execute(
                    "SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'",(file_bot_id,)).fetchone() is None:
                raise GoodsValidationError("file product requires a valid issuing bot and file reference")
        values = (
            code, category_id, title, description, delivery_type, rep_price,
            user_price, file_telegram_id, file_bot_id, threshold, is_active, sort_order,
        )
        if product_id is None:
            cursor = db.execute(
                """
                INSERT INTO digital_products(
                    product_code,category_id,title,description,delivery_type,
                    rep_price,user_price,file_telegram_id,file_bot_id,
                    stock_warning_threshold,is_active,sort_order
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                values,
            )
            saved_id = int(cursor.lastrowid)
        else:
            saved_id = _integer(product_id, "product_id", minimum=1)
            cursor = db.execute(
                """
                UPDATE digital_products SET
                    product_code=?,category_id=?,title=?,description=?,delivery_type=?,
                    rep_price=?,user_price=?,file_telegram_id=?,file_bot_id=?,
                    stock_warning_threshold=?,is_active=?,sort_order=?
                WHERE id=?
                """,
                (*values, saved_id),
            )
            if cursor.rowcount != 1:
                raise GoodsValidationError("product does not exist")
        row = db.execute(
            "SELECT * FROM digital_products WHERE id=?", (saved_id,)
        ).fetchone()
        return dict(row)


class InventoryImportResult(list):
    @property
    def inserted_count(self):
        return len(self)


def reclaim_expired_stock(db, now=None):
    timestamp = _timestamp(now)
    db.execute("""
        UPDATE digital_inventory SET status='available',order_id=NULL,sold_to_tg_id=NULL,reservation_until=NULL
        WHERE status='reserved' AND exposed_at IS NULL AND reservation_until<=?
        AND EXISTS(SELECT 1 FROM payment_orders o WHERE o.order_id=digital_inventory.order_id
                   AND (o.status IN ('expired','cancelled','closed_refunded')
                        OR (o.status='awaiting_payment' AND o.expires_at<=?)))
    """, (timestamp,timestamp))


def _inventory_digest(secret):
    import hmac
    from crypto_store import load_master_key
    return hmac.digest(load_master_key(), b"goods-inventory-v1\0"+secret.encode("utf-8"),"sha256")


def _ensure_inventory_identity(db):
    db.execute("CREATE TABLE IF NOT EXISTS digital_inventory_identity ("
               "digest BLOB PRIMARY KEY,inventory_id INTEGER NOT NULL UNIQUE REFERENCES digital_inventory(id))")
    for row in db.execute("SELECT id,secret_cipher FROM digital_inventory WHERE id NOT IN "
                          "(SELECT inventory_id FROM digital_inventory_identity) ORDER BY id"):
        digest = _inventory_digest(decrypt_secret(row["secret_cipher"],_COLUMNS_LABEL))
        db.execute("INSERT OR IGNORE INTO digital_inventory_identity(digest,inventory_id) VALUES(?,?)",(digest,row["id"]))


def import_structured_item(actor, product_id, card):
    from authorization_policy import require_root
    with _database_connection(None) as db, _atomic(db):
        require_root(db, actor)
        return import_inventory(product_id, [card], conn=db)


def import_inventory(
    product_id: int,
    items: Iterable[str | Mapping[str, Any]],
    *,
    notes: str = "",
    now: int | None = None,
    conn=None,
) -> list[int]:
    """Encrypt and atomically import inventory secrets for auto-inventory products."""
    product_id = _integer(product_id, "product_id", minimum=1)
    timestamp = _timestamp(now)
    if isinstance(items, (str, bytes, Mapping)):
        items = [items]
    prepared = []
    for item in items:
        if isinstance(item, Mapping):
            secret = item.get("secret", item.get("payload"))
            item_notes = str(item.get("notes", notes) or "")
        else:
            secret = item
            item_notes = str(notes or "")
        if not isinstance(secret, str) or not secret.strip():
            raise GoodsValidationError("each inventory item must contain a non-empty text secret")
        prepared.append((encrypt_secret(secret, _COLUMNS_LABEL), item_notes, _inventory_digest(secret)))
    if not prepared:
        return []

    with _database_connection(conn) as db, _atomic(db):
        product = db.execute(
            "SELECT delivery_type,is_active FROM digital_products WHERE id=?",
            (product_id,),
        ).fetchone()
        if product is None or not product["is_active"]:
            raise GoodsValidationError("active product does not exist")
        if product["delivery_type"] != "auto_inventory":
            raise GoodsValidationError("inventory secrets require auto_inventory delivery")
        _ensure_inventory_identity(db)
        inserted = InventoryImportResult()
        inserted.duplicate_count = 0
        for cipher, item_notes, digest in prepared:
            if db.execute("SELECT 1 FROM digital_inventory_identity WHERE digest=?", (digest,)).fetchone():
                inserted.duplicate_count += 1
                continue
            cursor = db.execute(
                """
                INSERT INTO digital_inventory(
                    product_id,secret_cipher,notes,status,created_at
                ) VALUES(?,?,?,'available',?)
                """,
                (product_id, cipher, item_notes, timestamp),
            )
            inserted.append(int(cursor.lastrowid))
            db.execute("INSERT INTO digital_inventory_identity(digest,inventory_id) VALUES(?,?)",(digest,cursor.lastrowid))
        return inserted


_UNUSED_STOCK = (
    "i.status='available' AND i.order_id IS NULL AND i.sold_to_tg_id IS NULL "
    "AND i.reservation_until IS NULL AND i.exposed_at IS NULL AND i.sold_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM goods_fulfillments f WHERE f.inventory_id=i.id)"
)


def _require_stock_admin(conn, actor, product_id):
    from authorization_policy import require_root

    if (actor.get("chat_type") != "private" or not actor.get("bot_id")
            or actor.get("chat_id") != actor.get("actor_tg_id")):
        raise PermissionError("مدیریت موجودی فقط در گفت‌وگوی خصوصی بات اصلی مجاز است.")
    require_root(conn, actor)
    if not conn.execute(
        "SELECT 1 FROM bot_registry WHERE bot_id=? AND is_primary=1 AND rep_id IS NULL AND status='active'",
        (actor["bot_id"],),
    ).fetchone():
        raise PermissionError("مدیریت موجودی فقط در بات اصلی مجاز است.")
    if not conn.execute(
        "SELECT 1 FROM digital_products WHERE id=? AND delivery_type='auto_inventory'",
        (product_id,),
    ).fetchone():
        raise GoodsValidationError("محصول انبار معتبر نیست.")


def managed_stock(actor, product_id, *, page=1, inventory_id=None):
    """Read actionable IDs only. No ciphertext or notes leave the database."""
    with _database_connection() as conn:
        conn.execute("BEGIN")
        _require_stock_admin(conn, actor, product_id)
        scope = " FROM digital_inventory i WHERE i.product_id=? AND " + _UNUSED_STOCK
        if inventory_id is not None:
            if not conn.execute("SELECT 1" + scope + " AND i.id=?", (product_id, inventory_id)).fetchone():
                raise GoodsValidationError("این قلم دیگر قابل تغییر نیست.")
            return
        total = conn.execute("SELECT count(*)" + scope, (product_id,)).fetchone()[0]
        pages = max(1, (total+4)//5)
        page = min(max(1, page), pages)
        ids = conn.execute("SELECT i.id" + scope + " ORDER BY i.id DESC LIMIT 5 OFFSET ?",
                           (product_id, (page-1)*5)).fetchall()
        return [row[0] for row in ids], page, pages


def archive_managed_stock(actor, product_id, inventory_id, *, replacement=None):
    """Retire the original row and optionally replace it with a fresh unique item."""
    with _database_connection() as conn, _atomic(conn):
        _require_stock_admin(conn, actor, product_id)
        if not conn.execute(
            "SELECT 1 FROM digital_inventory i WHERE i.id=? AND i.product_id=? AND " + _UNUSED_STOCK,
            (inventory_id, product_id),
        ).fetchone():
            raise GoodsValidationError("این قلم دیگر قابل تغییر نیست.")
        # Preserve the original credential identity even for unexposed stock.
        _ensure_inventory_identity(conn)
        conn.execute("UPDATE digital_inventory SET status='defective' WHERE id=?", (inventory_id,))
        new_id = None
        if replacement is not None:
            secret = decrypt_secret(replacement, _COLUMNS_LABEL)
            ids = import_inventory(product_id, [secret], conn=conn)
            if not ids:
                raise GoodsValidationError("مقدار جایگزین قبلاً ثبت شده است.")
            new_id = ids[0]
        audit = encrypt_secret(json.dumps({"product_id": product_id, "inventory_id": inventory_id,
                                          "replacement_id": new_id}), _COLUMNS_LABEL)
        conn.execute(
            "INSERT INTO audit_logs(action,actor_id,actor_name,details_cipher,result_status) "
            "VALUES('goods_stock_retired',?,'Root',?,'success')",
            (actor["actor_tg_id"], audit),
        )
        return new_id


MAX_USAGE_GUIDE_BYTES = 4000


def set_product_usage_guide(
    product_id: int,
    usage_guide: str,
    *,
    conn=None,
) -> dict[str, Any]:
    """Store the fixed usage guide shown to the buyer alongside the item.

    A digital product is rarely self-explanatory: an account needs "log in, change
    the password, do not share", a config needs "import this URI into the client".
    The guide is product-level, so it is written once and delivered with every
    item of that product.
    """
    product_id = _integer(product_id, "product_id", minimum=1)
    guide = str(usage_guide or "").strip()
    if len(guide.encode("utf-8")) > MAX_USAGE_GUIDE_BYTES:
        raise GoodsValidationError(
            f"راهنمای استفاده از حد مجاز ({MAX_USAGE_GUIDE_BYTES} بایت) بزرگ‌تر است."
        )
    with _database_connection(conn) as db, _atomic(db):
        _ensure_usage_guide_column(db)
        product = db.execute(
            "SELECT id FROM digital_products WHERE id=?", (product_id,)
        ).fetchone()
        if product is None:
            raise GoodsValidationError("محصول موردنظر یافت نشد.")
        db.execute(
            "UPDATE digital_products SET usage_guide=? WHERE id=?", (guide, product_id)
        )
    return {"product_id": product_id, "usage_guide": guide, "length": len(guide)}


def get_product_usage_guide(product_id: int, *, conn=None) -> str:
    """Read one product's usage guide; an absent column or product reads as empty."""
    product_id = _integer(product_id, "product_id", minimum=1)
    with _database_connection(conn) as db:
        _ensure_usage_guide_column(db)
        row = db.execute(
            "SELECT usage_guide FROM digital_products WHERE id=?", (product_id,)
        ).fetchone()
    if row is None:
        return ""
    return str(row[0] or "")


def _ensure_usage_guide_column(db) -> None:
    import database
    database.ensure_product_usage_guide_column(db)


def compose_delivery_text(
    product_title: str,
    item: str,
    *,
    usage_guide: str = "",
    order_id: str | None = None,
) -> str:
    """Build the buyer-facing delivery message: guide first, then the item.

    The item is kept verbatim inside a fenced block so a multi-line account or
    config survives Telegram's HTML rendering and can be copied in one tap. The
    guide is plain text and never contains the secret.
    """
    title = str(product_title or "").strip() or "محصول دیجیتال"
    body = str(item or "").strip()
    if not body:
        raise GoodsValidationError("محتوای تحویل نمی‌تواند خالی باشد.")
    lines = [f"🧾 <b>{_escape_html(title)}</b>"]
    if order_id:
        lines.append(f"شناسه سفارش: <code>{_escape_html(str(order_id))}</code>")
    lines.append("")
    lines.append("🔑 <b>محتوای تحویل</b>")
    lines.append(f"<pre>{_escape_html(body)}</pre>")
    guide = str(usage_guide or "").strip()
    if guide:
        lines.append("")
        lines.append("📘 <b>راهنمای استفاده</b>")
        lines.append(_escape_html(guide))
    lines.append("")
    lines.append("⚠️ این محتوا فقط یک‌بار برای شما ارسال شده است؛ آن را در جای امن نگه دارید.")
    return "\n".join(lines)


def _escape_html(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def reserve_inventory(
    product_id: int,
    order_id: str,
    *,
    hold_seconds: int = 900,
    now: int | None = None,
    conn=None,
) -> dict[str, Any] | None:
    """Atomically reserve one available item, including expiry reclamation.

    An order can hold at most one item. Expired, unexposed holds are returned to
    stock before selecting the next item. Exposed and sold items are never reclaimed.
    """
    product_id = _integer(product_id, "product_id", minimum=1)
    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    hold_seconds = _integer(hold_seconds, "hold_seconds", minimum=1)
    if hold_seconds > _MAX_HOLD_SECONDS:
        raise GoodsValidationError("hold_seconds exceeds the one-day safety bound")
    timestamp = _timestamp(now)
    expires_at = timestamp + hold_seconds

    with _database_connection(conn) as db, _atomic(db):
        order = db.execute(
            """
            SELECT o.actor_tg_id,o.purpose,o.status,o.expires_at,q.product_id
            FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id
            WHERE o.order_id=?
            """,
            (order_id,),
        ).fetchone()
        prior = db.execute("SELECT id,status,reservation_until FROM digital_inventory WHERE product_id=? AND order_id=?",
                           (product_id,order_id)).fetchone()
        if (order is not None and order["product_id"] == product_id and prior is not None
                and prior["status"] == "sold" and order["status"] in {"accepted","completed"}):
            return {"inventory_id":prior["id"],"order_id":order_id,"reservation_until":None,"replayed":True}
        if prior is not None and prior["status"] == "defective":
            raise InventoryUnavailable("assigned inventory is defective")
        if (
            order is None
            or order["purpose"] != "digital_product_buy"
            or order["product_id"] != product_id
            or order["status"] not in {"awaiting_payment", "pending_review", "accepted"}
        ):
            raise GoodsValidationError("order cannot reserve this product")
        if order["status"]=="awaiting_payment" and order["expires_at"]<=timestamp:
            raise GoodsValidationError("unpaid order has expired")
        product = db.execute(
            "SELECT delivery_type,is_active FROM digital_products WHERE id=?",
            (product_id,),
        ).fetchone()
        if (product is None or product["delivery_type"] != "auto_inventory"
                or (not product["is_active"] and order["status"] == "awaiting_payment")):
            raise GoodsValidationError("product does not support automatic inventory")
        db.execute(
            """
            UPDATE digital_inventory
            SET status='available',order_id=NULL,sold_to_tg_id=NULL,reservation_until=NULL
            WHERE product_id=? AND status='reserved'
              AND reservation_until IS NOT NULL AND reservation_until<=?
              AND exposed_at IS NULL
              AND EXISTS(SELECT 1 FROM payment_orders o WHERE o.order_id=digital_inventory.order_id
                         AND (o.status IN ('expired','cancelled','closed_refunded')
                              OR (o.status='awaiting_payment' AND o.expires_at<=?)))
            """,
            (product_id, timestamp, timestamp),
        )
        existing = db.execute(
            """
            SELECT id,order_id,reservation_until FROM digital_inventory
            WHERE product_id=? AND order_id=? AND status='reserved'
            """,
            (product_id, order_id),
        ).fetchone()
        if existing is not None:
            return {
                "inventory_id": int(existing["id"]),
                "order_id": order_id,
                "reservation_until": existing["reservation_until"],
                "replayed": True,
            }
        item = db.execute(
            """
            SELECT id FROM digital_inventory
            WHERE product_id=? AND status='available'
            ORDER BY id LIMIT 1
            """,
            (product_id,),
        ).fetchone()
        if item is None:
            return None
        cursor = db.execute(
            """
            UPDATE digital_inventory
            SET status='reserved',order_id=?,sold_to_tg_id=?,reservation_until=?
            WHERE id=? AND status='available'
            """,
            (order_id, int(order["actor_tg_id"]), expires_at, int(item["id"])),
        )
        if cursor.rowcount != 1:
            raise InventoryUnavailable("inventory changed while reserving")
        return {
            "inventory_id": int(item["id"]),
            "order_id": order_id,
            "reservation_until": expires_at,
            "replayed": False,
        }


def release_inventory(
    order_id: str,
    *,
    now: int | None = None,
    conn=None,
) -> bool:
    """Release an unexposed reservation; never release an exposed fulfillment."""
    del now
    order_id = str(order_id).strip()
    if not order_id:
        raise GoodsValidationError("order_id is required")
    with _database_connection(conn) as db, _atomic(db):
        fulfillment = db.execute(
            "SELECT state,exposed_at FROM goods_fulfillments WHERE order_id=?",
            (order_id,),
        ).fetchone()
        if fulfillment is not None and (
            fulfillment["exposed_at"] is not None
            or fulfillment["state"] in {"ready", "delivered", "exception"}
        ):
            return False
        cursor = db.execute(
            """
            UPDATE digital_inventory
            SET status='available',order_id=NULL,sold_to_tg_id=NULL,reservation_until=NULL
            WHERE order_id=? AND status='reserved' AND exposed_at IS NULL
              AND EXISTS(SELECT 1 FROM payment_orders o WHERE o.order_id=digital_inventory.order_id
                         AND o.status IN ('awaiting_payment','expired','cancelled','closed_refunded'))
            """,
            (order_id,),
        )
        return cursor.rowcount > 0


def mark_returned(
    inventory_id: int,
    *,
    reason: str,
    actor_id: int = 0,
    actor_name: str = "system",
    now: int | None = None,
    conn=None,
) -> dict[str, Any]:
    """Mark an exposed sold item defective and append an encrypted audit record."""
    inventory_id = _integer(inventory_id, "inventory_id", minimum=1)
    timestamp = _timestamp(now)
    reason = str(reason).strip()
    if not reason or len(reason) > 1000:
        raise GoodsValidationError("return reason is required and must be at most 1000 characters")
    actor_id = _integer(actor_id, "actor_id")
    actor_name = str(actor_name).strip()[:120] or "system"
    with _database_connection(conn) as db, _atomic(db):
        row = db.execute(
            """
            SELECT i.id,i.product_id,i.order_id,i.status,i.exposed_at
            FROM digital_inventory i WHERE i.id=?
            """,
            (inventory_id,),
        ).fetchone()
        if row is None or row["status"] != "sold" or row["exposed_at"] is None:
            raise GoodsReturnError("only an exposed sold inventory item can be returned")
        cursor = db.execute(
            "UPDATE digital_inventory SET status='defective' WHERE id=? AND status='sold'",
            (inventory_id,),
        )
        if cursor.rowcount != 1:
            raise GoodsReturnError("inventory return lost a concurrent update")
        db.execute("UPDATE goods_fulfillments SET state='exception',revision=revision+1 WHERE inventory_id=? "
                   "AND state IN ('ready','awaiting_manual')",(inventory_id,))
        db.execute("UPDATE delivery_outbox SET state='delivery_blocked' WHERE event_key=? AND purpose='digital_goods' "
                   "AND state='pending'",(f"digital-order:{row['order_id']}",))
        from crypto_store import encrypt_secret
        audit_cipher = encrypt_secret(
            json.dumps(
                {
                    "inventory_id": inventory_id,
                    "product_id": int(row["product_id"]),
                    "order_id": row["order_id"],
                    "reason": reason,
                    "returned_at": timestamp,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            _COLUMNS_LABEL,
        )
        db.execute(
            """
            INSERT INTO audit_logs(
                action,actor_id,actor_name,details_cipher,result_status
            ) VALUES('goods_return_defective',?,?,?,'success')
            """,
            (actor_id, actor_name, audit_cipher),
        )
        return {
            "inventory_id": inventory_id,
            "product_id": int(row["product_id"]),
            "order_id": row["order_id"],
            "status": "defective",
            "returned_at": timestamp,
        }


def low_stock_events(*, conn=None) -> list[dict[str, Any]]:
    """Return deterministic low-stock events for active auto-inventory products."""
    with _database_connection(conn) as db, _atomic(db):
        reclaim_expired_stock(db)
        rows = db.execute(
            """
            SELECT p.id AS product_id,p.product_code,p.title,
                   p.stock_warning_threshold AS threshold,
                   COUNT(i.id) AS available_count
            FROM digital_products p
            LEFT JOIN digital_inventory i
              ON i.product_id=p.id AND i.status='available'
            WHERE p.is_active=1 AND p.delivery_type='auto_inventory'
            GROUP BY p.id,p.product_code,p.title,p.stock_warning_threshold
            HAVING COUNT(i.id)<p.stock_warning_threshold
            ORDER BY p.id
            """
        ).fetchall()
        return [
            {
                "event": "low_stock",
                "product_id": int(row["product_id"]),
                "product_code": row["product_code"],
                "title": row["title"],
                "available_count": int(row["available_count"]),
                "threshold": int(row["threshold"]),
            }
            for row in rows
        ]
