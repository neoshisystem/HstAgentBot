"""Match executable orders to their approved receipt or exact wallet holds."""
from __future__ import annotations

import json

from financial_service import FinancialError, _available_excluding_own_hold
from order_service import _quote_holds, release_order_resources
from payment_service import approved_card_receipts
from quote_service import load_quote_for_actor


RAILS = {"card_to_card", "wallet"}
WALLET_PURPOSES = {"vpn_buy", "vpn_renew", "vpn_addon", "digital_product_buy"}


def wallet_edge(merchant, actor_id, amount):
    return {"seller_key": merchant, "buyer_key": f"user:{actor_id}",
            "source_key": f"wallet:{merchant}:{actor_id}", "price_toman": amount}


def valid_payment(conn, order, source, receipt_id, *, hold_state="active", fundable=False):
    if (order is None or order["status"] != "accepted" or order["amount_toman"] <= 0
            or order["payment_rail"] != source):
        return False
    if source == "card_to_card":
        if type(receipt_id) is not int or order["received_toman"] != order["amount_toman"]:
            return False
        receipts = approved_card_receipts(conn, order)
        if len(receipts) != 1 or receipts[0][0] != receipt_id:
            return False
        try:
            quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"],
                                         order["bot_id"], now=order["created_at"])
            expected = {key: value for key, value in _quote_holds(quote).items()
                        if key.startswith("edge:")}
        except ValueError:
            return False
        if quote["purpose"] in {"vpn_renew", "vpn_addon"} and any(
                type(quote["spec"].get(key)) is not int
                for key in ("account_revision", "acl_revision", "panel_revision")):
            return False
        holds = conn.execute(
            "SELECT h.source_key,h.amount_toman,h.state,h.captured_ledger_id,l.business_key,"
            "l.amount,l.transaction_type,l.order_id AS ledger_order "
            "FROM financial_holds h LEFT JOIN financial_ledger l ON l.id=h.captured_ledger_id "
            "WHERE h.order_id=?", (order["order_id"],),
        ).fetchall()
        if not holds and expected:
            # Migration window: card orders approved before CP0166 have no
            # upstream holds.  New orders reserve them at creation and
            # approval backfills/captures, so this branch only drains
            # already-accepted legacy orders.  Remove after drain.
            return True
        if {row["source_key"]: row["amount_toman"] for row in holds} != expected:
            return False
        return all(
            row["state"] == "captured"
            and (row["business_key"], row["amount"], row["transaction_type"], row["ledger_order"])
            == (f"order:{order['order_id']}:capture:{row['source_key']}",
                row["amount_toman"], "debit", order["order_id"])
            for row in holds)
    if source != "wallet" or receipt_id is not None or order["received_toman"] != 0:
        return False
    try:
        quote = load_quote_for_actor(conn, order["quote_id"], order["actor_tg_id"], order["bot_id"],
                                     now=order["created_at"])
        expected = _quote_holds(quote)
    except ValueError:
        return False
    if (not expected or quote["amount_toman"] != order["amount_toman"]
            or quote["merchant_key"] != order["merchant_key"] or quote["purpose"] != order["purpose"]
            or quote["spec"].get("payer_tg_id") != order["actor_tg_id"]):
        return False
    if quote["purpose"] in {"vpn_renew", "vpn_addon"} and any(
            type(quote["spec"].get(key)) is not int
            for key in ("account_revision", "acl_revision", "panel_revision")):
        return False
    holds = conn.execute(
        "SELECT h.source_key,h.amount_toman,h.state,h.captured_ledger_id,l.business_key,"
        "l.amount,l.transaction_type,l.order_id AS ledger_order "
        "FROM financial_holds h LEFT JOIN financial_ledger l ON l.id=h.captured_ledger_id "
        "WHERE h.order_id=?", (order["order_id"],),
    ).fetchall()
    if {row["source_key"]: row["amount_toman"] for row in holds} != expected:
        return False
    for row in holds:
        if row["state"] != hold_state:
            return False
        if hold_state == "captured" and (
            row["business_key"], row["amount"], row["transaction_type"], row["ledger_order"]
        ) != (f"order:{order['order_id']}:capture:{row['source_key']}", row["amount_toman"], "debit", order["order_id"]):
            return False
        if hold_state == "active" and row["captured_ledger_id"] is not None:
            return False
        if fundable:
            try:
                capacity = _available_excluding_own_hold(conn, row["source_key"], order["order_id"], row["amount_toman"])
            except FinancialError:
                return False
            if capacity is not None and capacity < row["amount_toman"]:
                return False
    return True


def wallet_purchase_deadline_passed(conn, order_id, now):
    """The wallet authorization deadline for a new service purchase."""
    return conn.execute(
        "SELECT 1 FROM financial_holds h JOIN payment_orders o ON o.order_id=h.order_id "
        "WHERE h.order_id=? AND o.purpose='vpn_buy' AND o.payment_rail='wallet' "
        "AND h.state='active' AND h.expires_at<=? LIMIT 1", (order_id, now),
    ).fetchone() is not None


def cancel_unstarted_wallet(conn, order_id, now):
    """Release verified holds only when no operation or delivery has begun."""
    order = conn.execute("SELECT * FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
    if not valid_payment(conn, order, "wallet", None):
        return False
    job = conn.execute("SELECT result_json FROM scheduled_jobs WHERE job_key=? AND kind='fulfill_order' "
                       "AND state IN ('pending','running')", (f"fulfill:order:{order_id}",)).fetchone()
    if job is None:
        return False
    try:
        payload = json.loads(job[0])
    except (TypeError, ValueError):
        return False
    if payload != {"source": "wallet", "order_id": order_id}:
        return False
    if conn.execute("SELECT 1 FROM panel_operations WHERE order_id=?", (order_id,)).fetchone():
        return False
    if order["purpose"] == "vpn_buy" and (
        conn.execute("SELECT 1 FROM financial_ledger WHERE order_id=? LIMIT 1", (order_id,)).fetchone()
        or conn.execute(
            "SELECT 1 FROM capacity_reservations WHERE order_id=? "
            "AND (state='allocated' OR account_id IS NOT NULL) LIMIT 1", (order_id,),
        ).fetchone()
    ):
        return False
    if order["purpose"] == "digital_product_buy" and conn.execute(
        "SELECT 1 FROM goods_fulfillments WHERE order_id=? AND exposed_at IS NOT NULL", (order_id,),
    ).fetchone():
        return False
    conn.execute("UPDATE payment_orders SET status='cancelled',revision=revision+1 WHERE order_id=?",
                 (order_id,))
    release_order_resources(conn, order_id=order_id, now=now)
    return True
