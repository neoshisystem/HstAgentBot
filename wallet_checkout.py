"""Accept one confirmed wallet checkout and commit its fulfillment job with the holds."""
from __future__ import annotations

import json
import time

import database
from confirmation_service import consume_confirmation, create_confirmation
from financial_service import available_balance
from identity_service import active_rep_membership
from order_payment import WALLET_PURPOSES, valid_payment
from order_service import _atomic, _quote_holds, create_order
from quote_service import load_quote_for_actor


ACTION = "wallet.checkout"
_REP_ROLES = {"rep", "representative", "reseller"}


def _quote(conn, quote_id, actor_id, bot_id, now):
    quote = load_quote_for_actor(conn, quote_id, actor_id, bot_id, now=now)
    if (quote["purpose"] not in WALLET_PURPOSES or quote["amount_toman"] <= 0
            or quote["spec"].get("payer_tg_id") != actor_id or not quote["price_edges"]):
        raise ValueError("این پیش‌فاکتور برای پرداخت از منبع مالی درخواست‌کننده معتبر نیست.")
    user = conn.execute("SELECT role,rep_id,is_blocked FROM bot_users WHERE telegram_id=?", (actor_id,)).fetchone()
    if user is None or user["is_blocked"]:
        raise PermissionError("پرداخت کیف‌پولی برای این کاربر در دسترس نیست.")
    merchant = quote["merchant_key"]
    edge = quote["price_edges"][-1]
    source = edge.get("source_key")
    if source != f"wallet:{merchant}:{actor_id}":
        # CP0166 SVC-03/06: a rep buyer pays on their own active edge to
        # their direct parent.  Membership comes from representatives, not
        # bot_users, and the parent need not be the bot merchant (a level-2
        # rep buying in the primary or their own bot pays rep:<parent>).
        membership = active_rep_membership(conn, actor_id)
        rep_id = membership["rep_id"] if membership else None
        edge_id = edge.get("edge_id")
        if (rep_id is None or type(edge_id) is not int
                or source != f"edge:{edge_id}" or edge.get("buyer_key") != f"rep:{rep_id}"
                or edge.get("seller_key") != membership["seller_key"]
                or not conn.execute(
                    "SELECT 1 FROM rep_edges WHERE id=? AND child_rep_id=? AND parent_key=? AND active=1",
                    (edge_id, rep_id, membership["seller_key"]),
                ).fetchone()):
            raise PermissionError("منبع مالی پیش‌فاکتور به درخواست‌کننده تعلق ندارد.")
    if edge.get("price_toman") != quote["amount_toman"]:
        raise ValueError("مبلغ منبع مالی با پیش‌فاکتور یکسان نیست.")
    return quote, source


def preview(conn, *, quote_id, actor_id, bot_id, now):
    with _atomic(conn):
        quote, source = _quote(conn, quote_id, actor_id, bot_id, now)
        prior = conn.execute("SELECT payment_rail FROM payment_orders WHERE quote_id=?", (quote_id,)).fetchone()
        if prior is not None and prior["payment_rail"] != "wallet":
            raise ValueError("روش پرداخت این پیش‌فاکتور قبلاً انتخاب شده است.")
        holds = _quote_holds(quote)
        balances = {key: available_balance(conn, key) for key in holds}
        fundable = all(balances[key] is None or balances[key] >= amount for key, amount in holds.items())
        result = {"amount_toman": quote["amount_toman"], "available": balances[source]}
        from purchase_checkout import assigned_customer, customer_issuance
        if customer_issuance(quote):
            spec = quote["spec"]
            _, result["recipient"] = assigned_customer(conn, actor_id, bot_id, spec["owner_tg_id"])
            result["parent_callback"] = f"v52:riss:{spec['owner_tg_id']}:{spec.get('issuance_page', 1)}:{spec.get('issuance_after', 0)}"
        if fundable or prior is not None:
            result["confirmation"] = create_confirmation(
                conn, actor_tg_id=actor_id, bot_id=bot_id, action=ACTION,
                target_type="quote", target_id=quote_id, expected_revision=1,
                payload={"quote_fingerprint": quote["fingerprint"]}, now=now,
                ttl_seconds=min(300, quote["expires_at"] - now),
            )
        return result


def _existing(conn, quote_id, actor_id, bot_id):
    return conn.execute(
        "SELECT * FROM payment_orders WHERE quote_id=? AND actor_tg_id=? AND bot_id=? AND payment_rail='wallet'",
        (quote_id, actor_id, bot_id),
    ).fetchone()


def _accept(conn, quote, order, nonce, now):
    order_id, actor_id, bot_id = order["order_id"], quote["actor_tg_id"], quote["bot_id"]
    current = conn.execute(
        "SELECT target_id,payload_json FROM action_confirmations WHERE nonce=?", (nonce,),
    ).fetchone()
    if (current is None or current["target_id"] != quote["quote_id"]
            or json.loads(current["payload_json"]).get("quote_fingerprint") != quote["fingerprint"]):
        raise ValueError("پیش‌فاکتور تأییدشده تغییر کرده است.")
    proof = consume_confirmation(
        conn, nonce=nonce, actor_tg_id=actor_id, bot_id=bot_id, action=ACTION,
        target_type="quote", target_id=quote["quote_id"], expected_revision=1, operation_id=order_id, now=now,
    )
    if proof["operation_id"] != order_id:
        raise ValueError("این تأیید به سفارش دیگری متصل است.")
    if order["status"] != "awaiting_payment":
        return dict(order)
    changed = conn.execute(
        "UPDATE payment_orders SET status='accepted',revision=revision+1 "
        "WHERE order_id=? AND payment_rail='wallet' AND status='awaiting_payment' AND expires_at>?",
        (order_id, now),
    )
    accepted = _existing(conn, quote["quote_id"], actor_id, bot_id)
    if changed.rowcount != 1 or not valid_payment(conn, accepted, "wallet", None, fundable=True):
        raise ValueError("رزرو کامل و معتبر کیف پول برای این سفارش برقرار نشد.")
    from reservation_service import accept
    if accept(conn, accepted, now):
        return dict(accepted)
    job_key = f"fulfill:order:{order_id}"
    payload = json.dumps({"order_id": order_id, "source": "wallet"}, sort_keys=True, separators=(",", ":"))
    conn.execute(
        "INSERT INTO scheduled_jobs(job_key,kind,due_at,state,result_json) VALUES(?,'fulfill_order',?,'pending',?)",
        (job_key, now, payload),
    )
    return dict(accepted)


async def confirm(ctx, row):
    actor, bot = ctx["actor_tg_id"], ctx["bot_id"]
    quote_id, nonce = row["target_id"], row["nonce"]
    if (row["action"], row["target_type"], row["actor_tg_id"], row["bot_id"]) != (ACTION, "quote", actor, bot):
        raise PermissionError("تأیید کیف‌پولی به این کاربر و بات تعلق ندارد.")
    from quote_service import verify_renewal_start
    await verify_renewal_start(quote_id, actor, bot)
    with database.get_db() as conn, _atomic(conn):
        existing = _existing(conn, quote_id, actor, bot)
        latest = conn.execute("SELECT consumed_at,operation_id,expires_at FROM action_confirmations WHERE nonce=?",
                              (nonce,)).fetchone()
        now = int(time.time())
        if latest is None:
            raise ValueError("درخواست تأیید کیف‌پولی پیدا نشد.")
        if latest["consumed_at"] is not None:
            if existing is not None and latest["operation_id"] == existing["order_id"]:
                return dict(existing)
            raise ValueError("درخواست کیف‌پولی لغو شده است.")
        if latest["expires_at"] <= now:
            raise ValueError("مهلت تأیید پرداخت کیف‌پولی تمام شده است.")
        frozen, _ = _quote(conn, quote_id, actor, bot, now)
        from runtime_workers import require_service_admission

        require_service_admission(ctx, frozen["purpose"])
        if frozen["purpose"] == "vpn_renew" and frozen["spec"].get("mode") == "reserve":
            from runtime_workers import require_watchdog
            require_watchdog(ctx)
        if existing is not None:
            if frozen["purpose"] == "digital_product_buy":
                from runtime_workers import require_digital_admission
                require_digital_admission(bot)
            return _accept(conn, frozen, existing, nonce, now)
        if frozen["purpose"] != "vpn_buy":
            order = create_order(conn, quote_id=quote_id, actor_tg_id=actor, bot_id=bot,
                                 payment_rail="wallet", now=now)
            return _accept(conn, frozen, order, nonce, now)
    from purchase_checkout import create_sale_order

    def finalize(conn, order, now):
        current, _ = _quote(conn, quote_id, actor, bot, now)
        return _accept(conn, current, order, nonce, now)

    return await create_sale_order(ctx, quote_id, payment_rail="wallet", finalize=finalize)
