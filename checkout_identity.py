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
    from purchase_checkout import assigned_customer

    try:
        assigned_customer(conn, identity["payer"], order["bot_id"], identity["owner"])
    except PermissionError:
        return False
    return True


def representative_funding(conn, account, actor_id):
    """The owner uses personal funding even when opening a card from the rep desk."""
    from access_service import _is_direct_seller
    return account["owner_tg_id"] != actor_id and _is_direct_seller(conn, account, actor_id)


def account_checkout_identity(conn, *, actor_id, bot_id, account, as_rep):
    """Bind service ownership separately from the payer and registered bot."""
    from access_service import _actor, _authorize_row
    from authorization_policy import current
    from identity_service import active_rep_membership
    from quote_service import _bot_context

    current(conn, actor_id, bot_id=bot_id)
    bot = _bot_context(conn, bot_id)
    tenant = bot["merchant_key"]
    seller = str(account["seller_key"] or "root")
    owner = account["owner_tg_id"]
    membership = active_rep_membership(conn, actor_id)
    rep_id = membership["rep_id"] if membership else None
    allowed = _authorize_row(conn, _actor({"actor_tg_id": actor_id, "rep_id": rep_id}),
                             account, "renew")
    if not allowed:
        raise PermissionError("اختیار پرداخت برای این حساب تأیید نشد.")
    if as_rep:
        if (not membership or account["rep_id"] != rep_id
                or tenant not in {"root", f"rep:{rep_id}"}
                or seller not in {f"rep:{rep_id}", membership["seller_key"]}):
            raise PermissionError("حساب در دامنهٔ نماینده و بات جاری نیست.")
        funding_seller = membership["seller_key"]
    else:
        if seller != tenant:
            raise PermissionError("فروشندهٔ حساب با بات جاری مطابقت ندارد.")
        funding_seller = seller
    return {"payer": actor_id, "owner": owner, "seller": seller, "tenant": tenant,
            "funding_seller": funding_seller, "buyer_rep": rep_id if as_rep else None}


def validate_account_checkout(conn, account, quote, *, rail):
    """Old quotes retain their original tenant check; scoped new ones bind all roles."""
    binding = quote["spec"].get("account_checkout")
    if binding is None:
        if str(account["seller_key"] or "root") != quote["merchant_key"]:
            raise PermissionError("فروشندهٔ حساب با بات جاری مطابقت ندارد.")
        return
    if not isinstance(binding, dict):
        raise PermissionError("دامنهٔ سفارش معتبر نیست.")
    current = account_checkout_identity(conn, actor_id=quote["actor_tg_id"], bot_id=quote["bot_id"],
                                        account=account, as_rep=binding.get("buyer_rep") is not None)
    if current != binding or quote["merchant_key"] != current["tenant"] or quote["spec"].get("payer_tg_id") != current["payer"]:
        raise PermissionError("مالکیت یا پرداخت‌کنندهٔ سفارش تغییر کرده است.")
    if rail != "wallet" and current["buyer_rep"] is not None:
        raise PermissionError("برای تمدید یا افزونهٔ نمایندگی از مسیر اعتبار نمایندگی استفاده کنید.")


def bind_customer_price(result, scope):
    """Keep the beneficiary's retail price and bind the final wallet to the sponsor."""
    priced_customer = scope["owner"] or scope["payer"]
    if scope["buyer_rep"] is not None or priced_customer == scope["payer"] or not result["price_edges"]:
        return result
    from order_payment import wallet_edge

    edges = list(result["price_edges"])
    expected = wallet_edge(scope["tenant"], priced_customer, result["amount_toman"])
    if any(edges[-1].get(key) != value for key, value in expected.items()):
        raise QuoteError("retail price has no matching customer wallet edge")
    funding = wallet_edge(scope["tenant"], scope["payer"], result["amount_toman"])
    edges[-1] = {**edges[-1], **funding}
    return {**result, "buyer_key": funding["buyer_key"], "price_edges": edges}
