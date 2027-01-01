"""Representative debt payments bound to a specific historical edge."""
import json
import uuid
import secrets

import config
from financial_service import _edge_debt, _sync_projection_cache, post_entry
from order_service import _atomic


def edge_snapshot(conn, edge_id):
    row = conn.execute("SELECT id,child_rep_id,parent_key,active FROM rep_edges WHERE id=?", (edge_id,)).fetchone()
    if row is None:
        raise ValueError("یال مالی یافت نشد.")
    return {"edge_id": int(row[0]), "child_rep_id": int(row[1]), "parent_key": row[2],
            "active": bool(row[3]), "debt_toman": _edge_debt(conn, int(row[0]))}


def current_edge(conn, rep_id):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rep_edges'").fetchone() is None:
        raise ValueError("یال مالی هنوز برای این پایگاه آماده نشده است.")
    rows = conn.execute("SELECT id FROM rep_edges WHERE child_rep_id=? AND active=1", (rep_id,)).fetchall()
    if len(rows) != 1:
        raise ValueError("یک یال مالی فعال و مشخص برای نماینده لازم است.")
    return edge_snapshot(conn, rows[0][0])


def freeze_quote_edge(conn, *, actor_id, merchant_key, spec):
    requested = spec.get("settlement", {}).get("edge_id")
    if requested is not None:
        snapshot = edge_snapshot(conn, requested)
    else:
        rep = conn.execute("SELECT id FROM representatives WHERE telegram_id=?", (actor_id,)).fetchone()
        # Existing internal quote callers identify the payer's dedicated merchant.
        rep_id = int(merchant_key[4:]) if merchant_key.startswith("rep:") else (rep[0] if rep else None)
        snapshot = current_edge(conn, rep_id)
    owner = conn.execute("SELECT telegram_id,is_active,deleted_at FROM representatives WHERE id=?", (snapshot["child_rep_id"],)).fetchone()
    if owner is None or not owner[1] or owner[2] is not None:
        raise ValueError("نمایندهٔ فعال برای سفارش تازه لازم است.")
    if actor_id != config.ADMIN_TELEGRAM_ID and (owner is None or owner[0] != actor_id):
        raise PermissionError("تسویه فقط برای نمایندهٔ صاحب همین یال مجاز است.")
    if actor_id != config.ADMIN_TELEGRAM_ID and merchant_key not in {"root", f"rep:{snapshot['child_rep_id']}"}:
        raise PermissionError("بات فروشندهٔ دیگری نمی‌تواند سفارش تسویهٔ شما را بسازد.")
    if not snapshot["active"]:
        raise ValueError("برای سفارش تازه، یال فعال لازم است.")
    return snapshot


def order_edge(conn, order_id):
    row = conn.execute("SELECT q.* FROM payment_orders o JOIN quotes q USING(quote_id) "
                       "WHERE o.order_id=? AND o.purpose='rep_settlement'", (order_id,)).fetchone()
    if row is not None:
        from quote_service import _fingerprint
        fingerprint = _fingerprint(row["quote_id"],row["actor_tg_id"],row["bot_id"],row["merchant_key"],row["purpose"],
                                   row["amount_toman"],row["spec_json"],row["price_edges_json"],row["policy_version"],
                                   row["created_at"],row["expires_at"],
                                   account_id=row["account_id"],plan_code=row["plan_code"],
                                   product_id=row["product_id"],panel_id=row["panel_id"])
        legacy = _fingerprint(row["quote_id"],row["actor_tg_id"],row["bot_id"],row["merchant_key"],row["purpose"],
                              row["amount_toman"],row["spec_json"],row["price_edges_json"],row["policy_version"],
                              row["created_at"],row["expires_at"],legacy=True)
        if not (secrets.compare_digest(fingerprint,row["fingerprint"])
                or secrets.compare_digest(legacy,row["fingerprint"])):
            raise ValueError("اثر انگشت سفارش تسویه معتبر نیست.")
    frozen = json.loads(row["spec_json"])["spec"].get("settlement") if row else None
    if not isinstance(frozen, dict):
        raise ValueError("سفارش، اتصال تثبیت‌شدهٔ یال تسویه ندارد.")
    actual = edge_snapshot(conn, frozen["edge_id"])
    if (actual["child_rep_id"], actual["parent_key"]) != (frozen["child_rep_id"], frozen["parent_key"]):
        raise ValueError("مالکیت یال تاریخی با سفارش تطابق ندارد.")
    return actual


def manual_payment(conn, *, rep_id, amount, actor_id, actor_name, description,
                   edge_id=None, business_key=None):
    if actor_id != config.ADMIN_TELEGRAM_ID:
        raise PermissionError("ثبت تسویهٔ دستی فقط برای مدیر کل مجاز است.")
    if type(amount) is not int or amount <= 0:
        raise ValueError("مبلغ تسویه باید صحیح و مثبت باشد.")
    key = business_key or "manual-settlement:"+uuid.uuid4().hex
    if not key.startswith("manual-settlement:"):
        raise ValueError("شناسهٔ تسویه معتبر نیست.")
    with _atomic(conn):
        edge = edge_snapshot(conn, edge_id) if edge_id is not None else current_edge(conn, rep_id)
        if edge["child_rep_id"] != rep_id:
            raise ValueError("یال متعلق به این نماینده نیست.")
        previous = conn.execute("SELECT edge_id,amount,transaction_type FROM financial_ledger WHERE business_key=?", (key,)).fetchone()
        if previous:
            if tuple(previous) != (edge["edge_id"], amount, "credit"):
                raise ValueError("شناسهٔ تسویه با تصمیم دیگری استفاده شده است.")
            return edge["debt_toman"]
        if amount > max(edge["debt_toman"], 0):
            raise ValueError("مبلغ تسویه بیشتر از بدهی همین یال است.")
        post_entry(conn, rep_id=rep_id, user_id=None, transaction_type="credit", amount=amount,
                   balance_after=edge["debt_toman"]-amount, description=description,
                   actor_id=actor_id, business_key=key, merchant_key=edge["parent_key"],
                   ledger_scope="edge", edge_id=edge["edge_id"], operation_id=key)
        balance = _sync_projection_cache(conn, ledger_scope="edge", merchant_key=edge["parent_key"], edge_id=edge["edge_id"])
        import database
        database._insert_audit(conn.cursor(), rep_id, "", "", "representative_settlement", actor_id,
                               actor_name, {"edge_id":edge["edge_id"], "parent_key":edge["parent_key"],
                                            "amount":amount, "business_key":key, "description":description}, "recorded")
        return balance
