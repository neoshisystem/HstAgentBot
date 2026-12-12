"""Quote-bound promotion policy, finite funding and completion hooks.

All mutations participate in the caller's serialized order transaction. Coupon
budgets and cashback funds remain reserved while a paid operation is ambiguous.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from decimal import Decimal, ROUND_HALF_UP

from financial_service import InsufficientFunds, _require_transaction, available_balance
from promotion_service import PromotionConflict, PromotionError

PURPOSES = frozenset({"vpn_buy", "vpn_renew", "vpn_addon", "digital_product_buy"})
logger = logging.getLogger(__name__)


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS cashback_budget_holds ("
                 "order_id TEXT PRIMARY KEY REFERENCES payment_orders(order_id),"
                 "source_key TEXT NOT NULL,amount_toman INTEGER NOT NULL CHECK(amount_toman>0),"
                 "state TEXT NOT NULL CHECK(state IN ('active','captured','released')))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cashback_source_state ON cashback_budget_holds(source_key,state)")
    conn.execute("CREATE TABLE IF NOT EXISTS first_purchase_claims ("
                 "payer_tg_id INTEGER PRIMARY KEY,order_id TEXT UNIQUE NOT NULL REFERENCES payment_orders(order_id),"
                 "state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','used')))")


def held_cashback(conn, source_key, *, exclude_order=None):
    if not table_exists(conn, "cashback_budget_holds"):
        return 0
    return int(conn.execute("SELECT COALESCE(SUM(amount_toman),0) FROM cashback_budget_holds "
                            "WHERE source_key=? AND state='active' AND (? IS NULL OR order_id<>?)",
                            (source_key, exclude_order, exclude_order)).fetchone()[0])


def freeze_policy(conn, *, spec, purpose, merchant_key, payer_tg_id, plan_code, amount, account_id=None):
    """Freeze entitlement and rate once; legacy quotes acquire no retroactive reward."""
    if purpose not in PURPOSES:
        return
    from tier_service import _test_marker
    account_columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")} if account_id else set()
    if _test_marker(json.dumps(spec)) is None and account_id and "is_test" in account_columns:
        account = conn.execute("SELECT is_test FROM accounts WHERE id=?", (account_id,)).fetchone()
        if account is not None:
            spec["is_test"] = bool(account[0])
    if plan_code and table_exists(conn, "pricing_plans"):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(pricing_plans)")}
        if "first_purchase_only" in columns:
            row = conn.execute("SELECT first_purchase_only FROM pricing_plans WHERE plan_code=?", (plan_code,)).fetchone()
            if row is not None:
                spec.setdefault("first_purchase_only", bool(row[0]))
    if "cashback" in spec or not table_exists(conn, "tier_policies"):
        return
    if conn.execute("SELECT 1 FROM tier_policies WHERE cashback_bps>0 LIMIT 1").fetchone() is None:
        return
    from tier_service import _actor_tier
    actor_type, tier = _actor_tier(conn, payer_tg_id)
    row = conn.execute("SELECT cashback_bps FROM tier_policies WHERE actor_type=? AND tier_code=?", (actor_type, tier)).fetchone()
    rate = int(row[0]) if row else 0
    if rate <= 0 or amount <= 0 or _test_marker(json.dumps(spec)) is True:
        return
    if merchant_key == "root":
        import config
        issuer_id = int(config.ADMIN_TELEGRAM_ID)
    else:
        issuer = conn.execute("SELECT telegram_id FROM representatives WHERE id=?", (int(merchant_key.split(':')[1]),)).fetchone()
        if issuer is None or not issuer[0]:
            raise PromotionError("هویت تأمین‌کنندهٔ پاداش مشخص نیست.")
        issuer_id = int(issuer[0])
    if issuer_id == payer_tg_id:
        return
    reward = int((Decimal(amount) * rate / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if reward:
        spec["cashback"] = {"rate_bps": rate, "amount_toman": reward,
                            "issuer_source_key": f"wallet:{merchant_key}:{issuer_id}"}


def reserve_promotions(conn, quote, order_id):
    _require_transaction(conn)
    spec = quote["spec"]
    payer = int(spec["payer_tg_id"])
    reward = spec.get("cashback")
    from tier_service import _test_marker
    first_only = spec.get("first_purchase_only") is True and _test_marker(json.dumps(spec)) is not True
    if not first_only and not reward:
        return
    ensure_schema(conn)
    if first_only:
        from tier_service import is_first_purchase
        if not is_first_purchase(conn, payer) or conn.execute(
                "SELECT 1 FROM first_purchase_claims WHERE payer_tg_id=?", (payer,)).fetchone():
            raise PromotionError("این تعرفه فقط برای اولین خرید واقعی قابل استفاده است.")
        conn.execute("INSERT INTO first_purchase_claims(payer_tg_id,order_id) VALUES(?,?)", (payer, order_id))
    if reward:
        amount, source = reward.get("amount_toman"), reward.get("issuer_source_key")
        if type(amount) is not int or amount <= 0 or type(source) is not str:
            raise PromotionError("invalid frozen cashback policy")
        available = available_balance(conn, source)
        if available is None or available < amount:
            raise InsufficientFunds("بودجهٔ فروشنده برای پاداش این خرید کافی نیست.")
        conn.execute("INSERT INTO cashback_budget_holds(order_id,source_key,amount_toman,state) VALUES(?,?,?,'active')",
                     (order_id, source, amount))


def release_promotions(conn, order_id):
    _require_transaction(conn)
    if table_exists(conn, "cashback_budget_holds"):
        conn.execute("UPDATE cashback_budget_holds SET state='released' WHERE order_id=? AND state='active'", (order_id,))
    if table_exists(conn, "first_purchase_claims"):
        conn.execute("DELETE FROM first_purchase_claims WHERE order_id=? AND state='reserved'", (order_id,))


def complete_promotions(conn, order_id, *, now):
    """Consume coupon and post both cashback legs only on actual completion."""
    _require_transaction(conn)
    order = conn.execute("SELECT status FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()
    if order is None or order[0] != "completed":
        raise PromotionConflict("promotions require actual completed fulfillment")
    if table_exists(conn, "referral_rewards"):
        from referral_reward_pipeline import stage_purchase
        reward_order = conn.execute(
            "SELECT o.actor_tg_id,o.purpose,q.spec_json FROM payment_orders o "
            "JOIN quotes q ON q.quote_id=o.quote_id WHERE o.order_id=?", (order_id,)
        ).fetchone()
        if reward_order and reward_order[1] in PURPOSES:
            payload = json.loads(reward_order[2])
            spec = payload.get("spec", payload)
            payer = int(spec.get("payer_tg_id", payload.get("payer_tg_id", reward_order[0])))
            stage_purchase(conn, payer, order_id, actor_id=int(reward_order[0]))
    if table_exists(conn, "first_purchase_claims"):
        conn.execute("UPDATE first_purchase_claims SET state='used' WHERE order_id=? AND state='reserved'", (order_id,))
    coupon = conn.execute("SELECT state FROM coupon_uses WHERE order_id=?", (order_id,)).fetchone() if table_exists(conn, "coupon_uses") else None
    if coupon and coupon[0] == "held":
        from promotion_service import finalize_coupon
        finalize_coupon(conn, order_id=order_id, success=True)
    if table_exists(conn, "cashback_budget_holds"):
        hold = conn.execute("SELECT source_key,amount_toman,state FROM cashback_budget_holds WHERE order_id=?", (order_id,)).fetchone()
        if hold and hold[2] in {"active", "captured"}:
            from promotion_service import post_cashback
            actor_id = conn.execute("SELECT actor_tg_id FROM payment_orders WHERE order_id=?", (order_id,)).fetchone()[0]
            post_cashback(conn, order_id=order_id, amount_toman=int(hold[1]), issuer_source_key=hold[0],
                          actor_id=int(actor_id), now=now)
            conn.execute("UPDATE cashback_budget_holds SET state='captured' WHERE order_id=? AND state='active'", (order_id,))


def complete_delivered_promotions(conn, order_id, *, now):
    """Preserve a Telegram ACK even when a local reward posting needs a retry."""
    _require_transaction(conn)
    conn.execute("SAVEPOINT delivered_promotions")
    try:
        complete_promotions(conn, order_id, now=now)
    except (ValueError, sqlite3.Error) as exc:
        conn.execute("ROLLBACK TO delivered_promotions")
        conn.execute("RELEASE delivered_promotions")
        payload = json.dumps({"order_id": order_id, "error_type": type(exc).__name__})
        conn.execute("INSERT INTO scheduled_jobs(job_key,kind,due_at,state,result_json) "
                     "VALUES(?,'finalize_promotions',?,'pending',?) ON CONFLICT(job_key) DO NOTHING",
                     (f"finalize-promotions:{order_id}", now+5, payload))
        logger.warning("Delivered order promotion finalization queued: %s", type(exc).__name__)
    else:
        conn.execute("RELEASE delivered_promotions")


def process_pending(*, clock=time.time, limit=20):
    """Retry durable completion only; never dispatch a panel or Telegram send."""
    import database
    now = int(clock())
    with database.get_db() as conn:
        jobs = conn.execute("SELECT job_key FROM scheduled_jobs WHERE kind='finalize_promotions' "
                            "AND state='pending' AND due_at<=? ORDER BY due_at LIMIT ?", (now, limit)).fetchall()
        for job in jobs:
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT result_json FROM scheduled_jobs WHERE job_key=? "
                                       "AND state='pending' AND due_at<=?", (job[0],now)).fetchone()
                if current is None:
                    conn.rollback()
                    continue
                payload = json.loads(current[0])
                complete_promotions(conn, payload["order_id"], now=now)
                conn.execute("UPDATE scheduled_jobs SET state='complete',result_json=? WHERE job_key=?",
                             (json.dumps({"order_id":payload["order_id"]}),job[0]))
                conn.commit()
            except Exception as exc:
                conn.rollback()
                conn.execute("UPDATE scheduled_jobs SET due_at=? WHERE job_key=? AND state='pending'", (now+60,job[0]))
                conn.commit()
                logger.warning("Promotion retry remains pending: %s", type(exc).__name__)


def apply_coupon(conn, *, quote_id, actor_tg_id, bot_id, code, now):
    """Create a new quote retaining the frozen item/panel and upstream edges."""
    from quote_service import load_quote_for_actor, create_quote
    from promotion_service import coupon_snapshot
    quote = load_quote_for_actor(conn, quote_id, actor_tg_id, bot_id, now=now)
    if quote["purpose"] not in PURPOSES or quote["amount_toman"] <= 0:
        raise PromotionError("این پیش‌فاکتور امکان استفاده از کوپن ندارد.")
    if conn.execute("SELECT 1 FROM payment_orders WHERE quote_id=?", (quote_id,)).fetchone():
        raise PromotionConflict("برای سفارش ایجادشده، پیش‌فاکتور تازه بگیرید.")
    spec = dict(quote["spec"])
    if spec.get("coupon"):
        raise PromotionConflict("در هر پیش‌فاکتور فقط یک کوپن پذیرفته می‌شود.")
    edges = [dict(edge) for edge in quote["price_edges"]]
    if not edges:
        raise PromotionError("زنجیرهٔ قیمت خرید موجود نیست.")
    upstream = int(edges[-2]["price_toman"]) if len(edges) > 1 else 0
    coupon = coupon_snapshot(conn, code=code, seller_key=quote["merchant_key"],
                             price_toman=quote["amount_toman"], upstream_cost=upstream, now=now)
    amount = coupon["price_after_coupon_toman"]
    edges[-1]["price_toman"] = amount
    spec["coupon"] = coupon
    if spec.get("cashback"):
        spec["cashback"] = {**spec["cashback"], "amount_toman": int((Decimal(amount) * spec["cashback"]["rate_bps"] / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP))}
        if spec["cashback"]["amount_toman"] == 0:
            spec["cashback"] = None
    return create_quote(conn, actor_tg_id=actor_tg_id, bot_id=bot_id, merchant_key=quote["merchant_key"],
                        purpose=quote["purpose"], amount_toman=amount, spec=spec, price_edges=edges,
                        account_id=quote["account_id"], plan_code=quote["plan_code"], product_id=quote["product_id"],
                        panel_id=quote["panel_id"], policy_version=quote["policy_version"], now=quote["created_at"])
