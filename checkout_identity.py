"""Immutable service ownership for purchases; current authority is checked separately."""
import re

from quote_service import QuoteError, load_accepted_order_quote


def purchase_identity(order, terms):
    payer = order["actor_tg_id"]
    beneficiary = terms.get("owner_tg_id", payer)
    seller = terms.get("seller_key", order["merchant_key"])
    rep = terms.get("buyer_rep_id")
    if (type(beneficiary) is not int or beneficiary <= 0 or terms.get("payer_tg_id", payer) != payer
            or not isinstance(seller, str) or not re.fullmatch(r"root|rep:[1-9][0-9]*", seller)
            or (rep is not None and (type(rep) is not int or rep <= 0))
            or (beneficiary != payer and rep is None)):
        raise QuoteError("purchase ownership binding is invalid")
    if rep is None and seller.startswith("rep:"):
        rep = int(seller[4:])
    return {"payer": payer, "owner": beneficiary, "seller": seller, "rep": rep,
            "buyer_rep": terms.get("buyer_rep_id")}


def accepted_purchase_identity(conn, order):
    if order["purpose"] != "vpn_buy":
        raise QuoteError("a service purchase is required")
    return purchase_identity(order, load_accepted_order_quote(conn, order)["spec"])


def purchase_dispatch_authorized(conn, order, identity):
    from authorization_policy import current
    from identity_service import active_rep_membership

    try:
        current(conn, identity["payer"], bot_id=order["bot_id"])
    except PermissionError:
        return False
    rep = identity["buyer_rep"]
    if rep is not None:
        member = active_rep_membership(conn, identity["payer"])
        if member is None or member["rep_id"] != rep or member["seller_key"] != identity["seller"]:
            return False
    elif identity["seller"] != order["merchant_key"]:
        return False
    if identity["owner"] == identity["payer"]:
        return True
    return conn.execute(
        "SELECT 1 FROM bot_users WHERE telegram_id=? AND is_blocked=0 AND "
        "registration_status='approved' AND assigned_rep_id=?", (identity["owner"], rep),
    ).fetchone() is not None
