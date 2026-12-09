"""Root-only change of the live Telegram identity with append-only history."""
from __future__ import annotations

import json
import time

import config
import database
import telegram_identity as lineage
from confirmation_service import consume_confirmation, create_confirmation
from crypto_store import CryptoStoreError, decrypt_secret
from operation_service import _atomic

ACTION = "identity.transfer"

# These columns represent current membership, ownership, or a projection key.
# Historical actor IDs and original ledger/quote/order payloads are immutable.
_LIVE_LINKS = {
    "bot_users": ("referred_by_user_id",),
    "representatives": ("telegram_id",),
    "user_wallets": ("user_id",),
    "merchant_wallets": ("user_tg_id",),
    "user_settings": ("user_id",),
    "bot_customers": ("user_tg_id",),
    "accounts": ("owner_tg_id",),
    "subscription_profiles": ("owner_tg_id",),
    "account_access_grants": ("grantee_tg_id",),
    "daily_test_usage": ("actor_tg_id",),
    "payment_receipts": ("user_id",),
    "refund_requests": ("user_tg_id",),
    "wallet_refund_holds": ("user_tg_id",),
    "first_purchase_claims": ("payer_tg_id",),
    "referral_rewards": ("referred_user_id", "referrer_user_id"),
    "referral_reward_intents": ("referred_user_id", "referrer_user_id"),
    "referral_first_purchases": ("user_id",),
    "support_tickets": ("sender_tg_id",),
    "digital_inventory": ("sold_to_tg_id",),
    "profile_admin_notes": ("subject_tg_id",),
}
_HISTORIC_LINKS = {
    "financial_ledger": ("user_id", "actor_id"),
    "audit_logs": ("actor_id",),
    "payment_orders": ("actor_tg_id",),
    "payment_receipts": ("reviewed_by", "cancelled_by"),
    "refund_requests": ("reviewer_tg_id",),
    "profile_admin_notes": ("author_tg_id",),
    "quotes": ("actor_tg_id",),
    "panel_operations": ("actor_tg_id",),
    "action_confirmations": ("actor_tg_id",),
    "user_action_intents": ("user_id",),
    "rep_action_intents": ("actor_tg_id",),
    "rep_renewal_intents": ("actor_tg_id",),
    "account_renewal_confirmations": ("actor_id",),
    "reserved_packages": ("actor_id",),
    "support_messages": ("actor_tg_id",),
    "inventory_import_staging": ("actor_tg_id",),
    "delivery_outbox": ("chat_id",),
    "subscription_profile_accounts": ("added_by_tg_id",),
    "account_access_grants": ("granted_by_tg_id",),
}


def _positive(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("شناسهٔ تلگرام باید عدد صحیح مثبت باشد.")
    return value


def _root(conn, ctx):
    actor, bot = _positive(ctx["actor_tg_id"]), _positive(ctx["bot_id"])
    if (actor != int(config.ADMIN_TELEGRAM_ID) or ctx.get("chat_type") != "private"
            or ctx.get("chat_id") != actor or lineage.retired(conn, actor)):
        raise PermissionError("تغییر شناسه فقط در گفت‌وگوی خصوصی مدیر کل مجاز است.")
    user = conn.execute("SELECT is_blocked FROM bot_users WHERE telegram_id=?", (actor,)).fetchone()
    if user is not None and user[0]:
        raise PermissionError("مدیر کل مسدود است.")
    if lineage.columns(conn, "bot_registry") and conn.execute(
        "SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'", (bot,)
    ).fetchone() is None:
        raise PermissionError("بات تأیید فعال نیست.")
    return actor, bot


def _has(conn, table, predicate, *params):
    """Check a relationship only if the older database has that table."""
    return bool(lineage.columns(conn, table) and conn.execute(
        f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1", params,
    ).fetchone())


def _destination_present(conn, target):
    if conn.execute("SELECT 1 FROM bot_users WHERE telegram_id=?", (target,)).fetchone():
        return True
    for table in set(_LIVE_LINKS) | set(_HISTORIC_LINKS):
        fields = set(_LIVE_LINKS.get(table, ())) | set(_HISTORIC_LINKS.get(table, ()))
        for field in fields & lineage.columns(conn, table):
            if _has(conn, table, f"{field}=?", target):
                return True
    if _has(conn, "quotes", """CASE WHEN json_valid(spec_json) THEN COALESCE(
                json_extract(spec_json,'$.spec.payer_tg_id'),json_extract(spec_json,'$.payer_tg_id')) END=?""", target):
        return True
    return _has(conn, "financial_holds", "source_key GLOB ?", f"wallet:*:{target}")


def _validate_ids(conn, old_id, new_id, root_id):
    if old_id == new_id or root_id in (old_id, new_id):
        raise ValueError("شناسهٔ فعلی و مقصد باید متفاوت و خارج از هویت مدیر کل باشند.")
    if lineage.retired(conn, old_id) or lineage.retired(conn, new_id):
        raise ValueError("استفاده از شناسهٔ بازنشسته مجاز نیست.")
    if not conn.execute("SELECT 1 FROM bot_users WHERE telegram_id=?", (old_id,)).fetchone():
        raise ValueError("کاربر مبدأ یافت نشد.")
    if _destination_present(conn, new_id) or conn.execute(
        "SELECT 1 FROM telegram_identity_transfers WHERE new_tg_id=?", (new_id,)
    ).fetchone():
        raise ValueError("شناسهٔ مقصد دارای هویت یا سابقه است.")


def _related(conn, actor):
    account_ids = {row[0] for row in conn.execute("SELECT id FROM accounts WHERE owner_tg_id=?", (actor,))}
    if lineage.columns(conn, "account_access_grants"):
        account_ids.update(row[0] for row in conn.execute(
            "SELECT account_id FROM account_access_grants WHERE grantee_tg_id=? AND revoked_at IS NULL", (actor,)))
    profiles = set()
    if lineage.columns(conn, "subscription_profiles"):
        profiles.update(row[0] for row in conn.execute(
            "SELECT profile_id FROM subscription_profiles WHERE owner_tg_id=?", (actor,)))
    orders = set()
    if lineage.columns(conn, "payment_orders"):
        family = lineage.family(conn, actor)
        order_marks = lineage.placeholders(family)
        account_marks = lineage.placeholders(account_ids)
        orders.update(row[0] for row in conn.execute(
            f"""SELECT o.order_id FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id
                WHERE o.actor_tg_id IN ({order_marks}) OR q.account_id IN ({account_marks})
                OR CASE WHEN json_valid(q.spec_json) THEN COALESCE(json_extract(q.spec_json,'$.spec.payer_tg_id'),
                        json_extract(q.spec_json,'$.payer_tg_id')) END IN ({order_marks})""",
            (*family, *account_ids, *family),
        ))
    return account_ids, profiles, orders


def _delivery_pending(conn, actor, accounts, orders):
    if not lineage.columns(conn, "delivery_outbox"):
        return False
    pending = "state NOT IN ('sent','cancelled','delivery_blocked')"
    if _has(conn, "delivery_outbox", pending + " AND chat_id=?", actor):
        return True
    refs = {}
    if orders:
        refs.update(goods_order=orders, order=orders)
    if accounts:
        ids = set(map(str, accounts))
        refs.update(account=ids, expiry_warning=ids)
    if lineage.columns(conn, "support_tickets"):
        tickets = {row[0] for row in conn.execute(
            "SELECT ticket_id FROM support_tickets WHERE sender_tg_id=?", (actor,))}
        if tickets:
            refs["support_ticket"] = tickets
            refs["support_message"] = {str(row[0]) for row in conn.execute(
                f"SELECT id FROM support_messages WHERE ticket_id IN ({lineage.placeholders(tickets)})", tuple(tickets))}
    if not refs:
        return False
    for kind, cipher in conn.execute(
        f"SELECT resource_type,resource_id FROM delivery_outbox WHERE {pending} "
        f"AND resource_type IN ({lineage.placeholders(refs)})", tuple(refs),
    ):
        try:
            ref = decrypt_secret(cipher, "hstagent/columns/v1")
        except CryptoStoreError:
            # An unverified pending reference with a related resource type
            # cannot be ruled out while moving the identity.
            return True
        if kind == "expiry_warning":
            ref = ref.partition(":")[0]
        if ref in refs[kind]:
            return True
    return False


def _open_reason(conn, actor, now):
    accounts, profiles, orders = _related(conn, actor)
    order_marks = lineage.placeholders(orders)
    account_marks = lineage.placeholders(accounts)
    if _has(conn, "payment_orders", f"order_id IN ({order_marks}) "
            "AND status NOT IN ('completed','closed_refunded','expired','cancelled')", *orders):
        return "سفارش باز"
    receipt_fields = lineage.columns(conn, "payment_receipts")
    receipt_scope = f"(user_id=? OR order_id IN ({order_marks}))" if "order_id" in receipt_fields else "user_id=?"
    receipt_params = (actor, *orders) if "order_id" in receipt_fields else (actor,)
    if _has(conn, "payment_receipts", receipt_scope + " AND status NOT IN ('approved','rejected','cancelled','expired')",
            *receipt_params):
        return "رسید باز"
    for table, field in (("user_action_intents", "user_id"), ("rep_action_intents", "actor_tg_id"),
                         ("rep_renewal_intents", "actor_tg_id"), ("account_renewal_confirmations", "actor_id")):
        fields = lineage.columns(conn, table)
        if not fields:
            continue
        scope, params = f"{field}=?", (actor,)
        if accounts and "account_code" in fields:
            scope = f"({scope} OR LOWER(account_code) IN (SELECT LOWER(account_code) FROM accounts WHERE id IN ({account_marks})))"
            params += tuple(accounts)
        predicate = "status IN ('pending','processing','needs_reconciliation','dispatching','unknown')"
        if "expires_at" in fields:
            predicate += " AND (status<>'pending' OR expires_at>?)"
            params += (now,)
        if _has(conn, table, f"{scope} AND {predicate}", *params):
            return "عملیات یا تأیید در جریان"
    if _has(conn, "action_confirmations",
            f"""consumed_at IS NULL AND expires_at>? AND action<>? AND (
                actor_tg_id=? OR (target_type IN ('user','bot_user','telegram_identity') AND target_id=?)
                OR (target_type='account' AND CAST(target_id AS INTEGER) IN ({account_marks}))
                OR (target_type IN ('profile','subscription_profile') AND CAST(target_id AS INTEGER) IN ({lineage.placeholders(profiles)}))
                OR (target_type='order' AND target_id IN ({order_marks}))
                OR (target_type='quote' AND target_id IN (SELECT quote_id FROM quotes WHERE actor_tg_id=?))
                OR (target_type='receipt' AND target_id IN (
                    SELECT CAST(id AS TEXT) FROM payment_receipts WHERE {receipt_scope}
                )))""", now, ACTION, actor, str(actor), *accounts, *profiles, *orders, actor, *receipt_params):
        return "تأیید معتبر"
    for table, condition, values in (
        ("payment_attempts", f"state IN ('pending','submitted','unknown') AND order_id IN ({order_marks})", tuple(orders)),
        ("financial_holds", f"state='active' AND (source_key GLOB ? OR order_id IN ({order_marks}))",
         (f"wallet:*:{actor}", *orders)),
        ("cashback_budget_holds", f"state='active' AND (source_key GLOB ? OR order_id IN ({order_marks}))",
         (f"wallet:*:{actor}", *orders)),
        ("wallet_refund_holds", "user_tg_id=? AND state='active'", (actor,)),
        ("refund_requests", f"(user_tg_id=? OR order_id IN ({order_marks})) AND state IN ('requested','processing','unknown')",
         (actor, *orders)),
        ("capacity_reservations", f"state='active' AND (order_id IN ({order_marks}) OR account_id IN ({account_marks}))",
         (*orders, *accounts)),
        ("coupon_uses", f"state='held' AND order_id IN ({order_marks})", tuple(orders)),
        ("first_purchase_claims", f"state='reserved' AND (payer_tg_id=? OR order_id IN ({order_marks}))",
         (actor, *orders)),
        ("panel_operations", f"state IN ('prepared','dispatching','needs_reconciliation') AND "
         f"(actor_tg_id=? OR account_id IN ({account_marks}) OR order_id IN ({order_marks}))", (actor, *accounts, *orders)),
        ("goods_fulfillments", f"state<>'delivered' AND order_id IN ({order_marks})", tuple(orders)),
        ("referral_reward_intents", f"state='pending' AND (referred_user_id=? OR referrer_user_id=? OR order_id IN ({order_marks}))",
         (actor, actor, *orders)),
        ("receipt_notification_outbox", f"receipt_id IN (SELECT id FROM payment_receipts WHERE {receipt_scope}) "
         "AND status='pending'", receipt_params),
    ):
        if _has(conn, table, condition, *values):
            return "رزرو، تحویل یا کار مالی در جریان"
    if _delivery_pending(conn, actor, accounts, orders):
        return "تحویل معوق"
    if _has(conn, "scheduled_jobs", f"""state IN ('pending','running','reserved','unknown','operator_review') AND (
            (kind='expiry_warning' AND EXISTS (
                SELECT 1 FROM accounts WHERE id IN ({account_marks})
                AND scheduled_jobs.job_key GLOB 'expiry_warning:' || id || ':*'
            )) OR CASE WHEN json_valid(result_json) THEN
                COALESCE(json_extract(result_json,'$.actor_tg_id'),json_extract(result_json,'$.user_id'),
                         json_extract(result_json,'$.user_tg_id'))=? OR
                json_extract(result_json,'$.order_id') IN ({order_marks}) OR
                json_extract(result_json,'$.account_id') IN ({account_marks}) OR
                json_extract(result_json,'$.receipt_id') IN (
                    SELECT id FROM payment_receipts WHERE {receipt_scope}
                )
            ELSE 0 END)""", *accounts, actor, *orders, *accounts, *receipt_params):
        return "کار پس‌زمینه در جریان"
    for aid, code in conn.execute(f"SELECT id,account_code FROM accounts WHERE id IN ({account_marks})", tuple(accounts)):
        if _has(conn, "operation_locks", "expires_at>? AND lock_key IN (?,?,?,?)", now, f"account:{aid}",
                f"account-renewal:{str(code).lower()}", f"renewal:{str(code).lower()}",
                f"subscription-reset:{str(code).lower()}"):
            return "قفل حساب"
    if _has(conn, "operation_locks", "expires_at>? AND lock_key=?", now, f"user-buy:{actor}"):
        return "قفل خرید"
    if _has(conn, "reserved_packages", f"status='pending' AND (actor_id=? OR account_code IN "
            f"(SELECT account_code FROM accounts WHERE id IN ({account_marks})))", actor, *accounts):
        return "بستهٔ رزرو باز"
    return None


def _require_idle(conn, actor, now):
    reason = _open_reason(conn, actor, now)
    if reason:
        raise ValueError(f"تغییر شناسه فعلاً ممکن نیست ({reason}). پس از تعیین تکلیف، پیش‌نمایش تازه بسازید.")


def preview(ctx, old_id, new_id, *, now=None):
    timestamp = int(time.time()) if now is None else now
    old_id, new_id = _positive(old_id), _positive(new_id)
    with database.get_db() as conn, _atomic(conn):
        root, bot = _root(conn, ctx)
        if not lineage.columns(conn, "action_confirmations"):
            raise ValueError("ابتدا مهاجرت‌های SQLite نسخهٔ ۵.۲ را اعمال کنید.")
        lineage.ensure_schema(conn)
        _validate_ids(conn, old_id, new_id, root)
        _require_idle(conn, old_id, timestamp)
        return create_confirmation(
            conn, actor_tg_id=root, bot_id=bot, action=ACTION, target_type="telegram_identity",
            target_id=old_id, expected_revision=1, payload={"new_tg_id": new_id, "chat_id": root},
            now=timestamp,
        )


def _move_links(conn, old_id, new_id):
    for table, fields in _LIVE_LINKS.items():
        present = lineage.columns(conn, table)
        for name in fields:
            if name not in present:
                continue
            version = ""
            if table in {"accounts", "subscription_profiles", "account_access_grants"} and "revision" in present:
                version += ",revision=revision+1"
            if table == "accounts" and "acl_revision" in present:
                version += ",acl_revision=acl_revision+1"
            conn.execute(f"UPDATE {table} SET {name}=?{version} WHERE {name}=?", (new_id, old_id))


def confirm(ctx, nonce, *, now=None):
    timestamp = int(time.time()) if now is None else now
    with database.get_db() as conn, _atomic(conn):
        root, bot = _root(conn, ctx)
        lineage.ensure_schema(conn)
        row = conn.execute("SELECT * FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if row is None or (row["actor_tg_id"], row["bot_id"], row["action"], row["target_type"]) != (
            root, bot, ACTION, "telegram_identity",
        ):
            raise PermissionError("تأیید به مدیر یا بات جاری تعلق ندارد.")
        old_id = _positive(int(row["target_id"]))
        payload = json.loads(row["payload_json"])
        new_id = _positive(payload["new_tg_id"])
        if payload["chat_id"] != ctx["chat_id"]:
            raise PermissionError("گفت‌وگو با پیش‌نمایش منطبق نیست.")
        if row["consumed_at"] is not None:
            prior = conn.execute(
                "SELECT 1 FROM telegram_identity_transfers "
                "WHERE confirmation_nonce=? AND old_tg_id=? AND new_tg_id=? AND actor_tg_id=?",
                (nonce, old_id, new_id, root),
            ).fetchone()
            if not prior or row["operation_id"] != f"identity:{old_id}:{new_id}":
                raise ValueError("تأیید لغو شده یا به انتقال معتبر متصل نیست.")
            return {"old_id": old_id, "new_id": new_id, "replayed": True}
        _validate_ids(conn, old_id, new_id, root)
        _require_idle(conn, old_id, timestamp)
        consume_confirmation(
            conn, nonce=nonce, actor_tg_id=root, bot_id=bot, action=ACTION, target_type="telegram_identity",
            target_id=old_id, expected_revision=1, now=timestamp, operation_id=f"identity:{old_id}:{new_id}",
        )
        conn.execute(
            "INSERT INTO telegram_identity_transfers(old_tg_id,new_tg_id,actor_tg_id,changed_at,confirmation_nonce) "
            "VALUES(?,?,?,?,?)", (old_id, new_id, root, timestamp, nonce),
        )
        conn.execute("UPDATE bot_users SET telegram_id=? WHERE telegram_id=?", (new_id, old_id))
        _move_links(conn, old_id, new_id)
        database._insert_audit(conn.cursor(), None, "", "", "telegram_identity_transfer", root, "Root",
                               {"old_tg_id": old_id, "new_tg_id": new_id, "changed_at": timestamp}, "success")
        return {"old_id": old_id, "new_id": new_id, "replayed": False}
