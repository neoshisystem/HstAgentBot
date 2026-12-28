"""CP0166 WP01/WP02 synthetic acceptance (auth + finance).

All identities, money and panels are synthetic; no live access.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import authorization_policy
import database
import payment_service
import pricing_service
import quote_service
from crypto_store import encrypt_secret
from financial_service import _edge_debt, post_entry
from identity_service import active_rep_membership
from order_payment import valid_payment
from order_service import create_order
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, db  # noqa: F401

REP1, REP1_TG = 202, 303
REP2, REP2_TG = 204, 404
EDGE1, EDGE2 = 601, 602


def _tree(conn):
    now = int(time.time())
    conn.execute(
        "UPDATE representatives SET parent_rep_id=NULL,tier='normal',markup_bps=1000,"
        "is_active=1,deleted_at=NULL WHERE id=?", (REP1,))
    conn.execute(
        "INSERT INTO representatives(id,rep_code,name,telegram_id,parent_rep_id,tier,"
        "markup_bps,is_active,deleted_at,scope_filter) VALUES(?,?,?,?,?,'normal',2000,1,NULL,'cp0166')",
        (REP2, "CP0166-L2", "Synthetic L2", REP2_TG, REP1))
    conn.executemany(
        "INSERT INTO bot_users(telegram_id,role,rep_id,registration_status) VALUES(?,?,?,'approved') "
        "ON CONFLICT(telegram_id) DO UPDATE SET role=excluded.role,rep_id=excluded.rep_id",
        [(REP1_TG, "rep", REP1), (REP2_TG, "rep", REP2), (ROOT, "admin", None)])
    conn.execute(
        "UPDATE bot_users SET assigned_rep_id=?,registration_status='approved',"
        "registration_decided_at=CURRENT_TIMESTAMP WHERE telegram_id=?", (REP2, OWNER))
    conn.executemany(
        "INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,"
        "debt_toman,active,started_at) VALUES(?,?,?,'credit',0,0,1,?)",
        [(EDGE1, "root", REP1, now), (EDGE2, f"rep:{REP1}", REP2, now)])
    conn.execute(
        "UPDATE pricing_plans SET rep_price=100000,user_price=120000,is_active=1,"
        "for_reps=1,for_end_users=1,sale_status='active',panel_scope='all' "
        "WHERE plan_code='20gb_30d'")
    conn.executemany(
        "INSERT INTO tier_policies(actor_type,tier_code,title_fa,rank,discount_bps) "
        "VALUES(?,?,'Synthetic',0,0) ON CONFLICT(actor_type,tier_code) "
        "DO UPDATE SET discount_bps=0",
        [("rep", "normal"), ("end_user", "normal"), ("rep", "gold")])
    conn.execute(
        "INSERT INTO panels(id,panel_code,name,panel_type) VALUES(9,'cp0166','Synthetic','3x-ui') "
        "ON CONFLICT(id) DO NOTHING")
    conn.execute(
        "UPDATE panels SET lifecycle='active',for_reps=1,for_end_users=1,"
        "access_type='public',allow_addons=1,username_strategy='numeric_id_random' WHERE id=9")
    conn.execute("UPDATE bot_registry SET rep_id=? WHERE bot_id=?", (REP1, OTHER_BOT))
    return now


def _card(conn, card_id, merchant, limit=0):
    conn.execute(
        "INSERT INTO bank_cards(id,merchant_key,card_number_cipher,card_holder,bank_name,"
        "target_scope,priority,daily_limit_toman,is_active) VALUES(?,?,?,'Synthetic','Bank','all',1,?,1)",
        (card_id, merchant, encrypt_secret("4111111111111111", "hstagent/columns/v1"), limit))


def _nonce(conn, receipt_id, expires):
    conn.execute(
        "INSERT INTO action_confirmations(nonce,actor_tg_id,bot_id,action,target_type,"
        "target_id,expected_revision,payload_json,expires_at) "
        "VALUES(?,?,?,'receipt.approve','receipt',?,1,'{}',?)",
        (f"cp0166-nonce-{receipt_id}", ROOT, BOT, str(receipt_id), expires))
    return f"cp0166-nonce-{receipt_id}"


# --- SVC-06/07 membership authority ---------------------------------------

def test_membership_ignores_bot_users_projection_and_deleted_rep(db):
    with database.get_db() as conn:
        _tree(conn)
        conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(999,'rep',?)", (REP1,))
        assert active_rep_membership(conn, 999) is None
        assert active_rep_membership(conn, REP2_TG)["rep_id"] == REP2
        conn.execute("UPDATE representatives SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (REP2,))
        assert active_rep_membership(conn, REP2_TG) is None


def test_rep_purchase_scope_parent_seller_in_primary_and_own_bot(db):
    from purchase_checkout import _scope
    with database.get_db() as conn:
        _tree(conn)
        conn.execute("INSERT INTO bot_registry(bot_id,rep_id,is_primary,status,revision) "
                     "VALUES(9004,?,0,'active',1)", (REP2,))
        for bot_id in (BOT, 9004):
            _bot, _plan, _panels, buyer, scope = _scope(
                conn, REP2_TG, bot_id, "20gb_30d", persona="rep")
            assert buyer == {"buyer_rep_id": REP2}
            assert scope["seller_key"] == f"rep:{REP1}"
        chain = pricing_service.price_chain(
            conn, plan_code="20gb_30d", seller_key=f"rep:{REP1}", buyer_rep_id=REP2)
        assert [edge["price_toman"] for edge in chain["price_edges"]] == [100000, 110000]
        with pytest.raises(ValueError):
            _scope(conn, 999, BOT, "20gb_30d", persona="rep")


# --- SVC-48 origin / SVC-31 commands ---------------------------------------

def test_decided_customer_not_origin_locked_undecided_is(db):
    with database.get_db() as conn:
        _tree(conn)
        conn.execute("UPDATE bot_users SET origin_bot_id=? WHERE telegram_id=?", (BOT, OWNER))
        authorization_policy.current(conn, OWNER, bot_id=OTHER_BOT)  # decided+approved
        conn.execute("UPDATE bot_users SET registration_decided_at=NULL WHERE telegram_id=?", (OWNER,))
        with pytest.raises(PermissionError):
            authorization_policy.current(conn, OWNER, bot_id=OTHER_BOT)


def test_command_policy_gate(db):
    with database.get_db() as conn:
        _tree(conn)

    def update(actor, chat_type="private"):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=actor),
            effective_chat=SimpleNamespace(id=actor, type=chat_type),
            callback_query=None, effective_message=None)

    def ctx(bot=BOT):
        return SimpleNamespace(bot=SimpleNamespace(id=bot), bot_data={}, user_data={})

    assert authorization_policy.command_allowed(update(OWNER), ctx(), "pricing")
    assert not authorization_policy.command_allowed(update(OWNER, "group"), ctx(), "pricing")
    assert not authorization_policy.command_allowed(update(OWNER), ctx(), "unknowncmd")
    assert authorization_policy.command_allowed(update(ROOT), ctx(), "setprice")
    assert not authorization_policy.command_allowed(update(ROOT), ctx(OTHER_BOT), "setprice")
    assert not authorization_policy.command_allowed(update(OWNER), ctx(), "setprice")


# --- SVC-09 pricing floor + writers ----------------------------------------

def test_fixed_tier_price_below_upstream_fails_closed(db):
    with database.get_db() as conn:
        _tree(conn)
        database.ensure_tier_plan_prices_table(conn)
        conn.execute("UPDATE representatives SET tier='gold' WHERE id=?", (REP2,))
        conn.execute(
            "INSERT INTO tier_plan_prices(tier_key,role_scope,plan_code,custom_price_toman) "
            "VALUES('gold','rep','20gb_30d',1000)")
        with pytest.raises(pricing_service.PricingError, match="below upstream"):
            pricing_service.price_chain(
                conn, plan_code="20gb_30d", seller_key=f"rep:{REP1}", buyer_rep_id=REP2)


def test_custom_price_and_markup_writers_authorized_and_versioned(db):
    with database.get_db() as conn:
        _tree(conn)
        first = pricing_service.set_rep_custom_price(
            conn, actor_tg_id=REP1_TG, seller_key=f"rep:{REP1}", buyer_rep_id=REP2,
            plan_code="20gb_30d", price_toman=95000)
        second = pricing_service.set_rep_custom_price(
            conn, actor_tg_id=ROOT, seller_key=f"rep:{REP1}", buyer_rep_id=REP2,
            plan_code="20gb_30d", price_toman=94000)
        assert (first["revision"], second["revision"]) == (1, 2)
        with pytest.raises(PermissionError):
            pricing_service.set_rep_custom_price(
                conn, actor_tg_id=OWNER, seller_key=f"rep:{REP1}", buyer_rep_id=REP2,
                plan_code="20gb_30d", price_toman=1)
        assert pricing_service.set_rep_markup(
            conn, actor_tg_id=REP1_TG, rep_id=REP1, markup_bps=1500)["markup_bps"] == 1500
        chain = pricing_service.price_chain(
            conn, plan_code="20gb_30d", seller_key=f"rep:{REP1}", buyer_rep_id=REP2)
        assert chain["amount_toman"] == 94000


# --- SVC-45/58/64 addon + digital chains -----------------------------------

def test_amount_chain_customer_and_rep_buyer(db):
    with database.get_db() as conn:
        _tree(conn)
        customer = pricing_service.amount_chain(
            conn, seller_key=f"rep:{REP2}", buyer_tg_id=OWNER,
            rep_base_toman=1000, user_base_toman=5000)
        assert customer["amount_toman"] == 5000
        assert [e["source_key"] for e in customer["price_edges"]] == [
            f"edge:{EDGE1}", f"edge:{EDGE2}", f"wallet:rep:{REP2}:{OWNER}"]
        assert [e["price_toman"] for e in customer["price_edges"]] == [1000, 1100, 5000]
        rep = pricing_service.amount_chain(
            conn, seller_key=f"rep:{REP1}", buyer_rep_id=REP2,
            rep_base_toman=1000, user_base_toman=5000)
        assert rep["amount_toman"] == 1100
        with pytest.raises(pricing_service.PricingError, match="below upstream"):
            pricing_service.amount_chain(
                conn, seller_key=f"rep:{REP2}", buyer_tg_id=OWNER,
                rep_base_toman=1000, user_base_toman=1000)
        with pytest.raises(pricing_service.PricingError, match="not configured"):
            pricing_service.amount_chain(
                conn, seller_key=f"rep:{REP2}", buyer_tg_id=OWNER,
                rep_base_toman=0, user_base_toman=5000)


def test_addon_available_kinds_both_dimensions(db):
    from addon_checkout import available_kinds
    now = 1_800_000_000

    def client(**kw):
        base = dict(quota_mode="finite", quota_bytes=100, used_bytes=0,
                    time_mode="dated", expires_at=now + 100)
        return SimpleNamespace(**{**base, **kw})

    assert available_kinds(client(), now) == ["gib", "day"]
    assert available_kinds(client(expires_at=now - 1), now) == []
    assert available_kinds(client(used_bytes=100), now) == ["gib"]
    assert available_kinds(client(expires_at=now - 1, used_bytes=100), now) == []
    assert available_kinds(client(quota_mode="unknown"), now) == []


def test_goods_catalogue_price_matches_quote_chain(db):
    import goods_ui
    with database.get_db() as conn:
        _tree(conn)
    product = {"id": 5, "rep_price": 1000, "user_price": 5000, "is_active": 1}
    assert goods_ui._price(product, "user", ctx={
        "actor_tg_id": OWNER, "merchant_key": f"rep:{REP2}"}) == 5000
    assert goods_ui._price(product, "rep", ctx={"actor_tg_id": REP2_TG}) == 1100


# --- SVC-01/28 card upstream + timely receipt ------------------------------

def test_card_sale_reserves_and_captures_upstream_timely_receipt_late_review(db):
    with database.get_db() as conn:
        now = _tree(conn)
        _card(conn, 1, f"rep:{REP1}")
        conn.execute("UPDATE accounts SET seller_key=?,panel_id=9 WHERE id=303", (f"rep:{REP1}",))
        account = conn.execute("SELECT revision,acl_revision FROM accounts WHERE id=303").fetchone()
        panel = conn.execute("SELECT revision FROM panels WHERE id=9").fetchone()
        chain = pricing_service.price_chain(
            conn, plan_code="20gb_30d", seller_key=f"rep:{REP1}", buyer_tg_id=OWNER)
        quote = quote_service.create_quote(
            conn, actor_tg_id=OWNER, bot_id=OTHER_BOT, merchant_key=f"rep:{REP1}",
            purpose="vpn_addon", amount_toman=chain["amount_toman"],
            price_edges=chain["price_edges"], account_id=303, panel_id=9, now=now,
            spec={"purpose": "vpn_addon", "account_revision": account[0],
                  "acl_revision": account[1], "panel_revision": panel[0]})
        order = create_order(conn, quote_id=quote["quote_id"], actor_tg_id=OWNER,
                             bot_id=OTHER_BOT, payment_rail="card_to_card", now=now)
        holds = conn.execute(
            "SELECT source_key,amount_toman,state FROM financial_holds WHERE order_id=?",
            (order["order_id"],)).fetchall()
        assert [tuple(h) for h in holds] == [(f"edge:{EDGE1}", 100000, "active")]
        attempt = payment_service.create_card_attempt(
            conn, order_id=order["order_id"], actor_tg_id=OWNER, bot_id=OTHER_BOT, now=now)
        receipt = payment_service.submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=OTHER_BOT,
            amount_toman=chain["amount_toman"], receipt_photo_id="cp0166-photo", now=now + 10)
        # Review happens long after quote expiry; submission was timely.
        conn.execute(
            "INSERT INTO action_confirmations(nonce,actor_tg_id,bot_id,action,target_type,"
            "target_id,expected_revision,payload_json,expires_at) "
            "VALUES('cp0166-approve',?,?,'receipt.approve','receipt',?,1,'{}',?)",
            (ROOT, OTHER_BOT, str(receipt["receipt_id"]), now + 100000))
        result = payment_service.approve_order_receipt(
            conn, receipt_id=receipt["receipt_id"], reviewer_tg_id=ROOT, bot_id=OTHER_BOT,
            nonce="cp0166-approve", now=now + 7200)
        assert result["status"] == "accepted" and result["panel_job"] is True
        assert _edge_debt(conn, EDGE1) == 100000
        assert conn.execute(
            "SELECT state FROM financial_holds WHERE order_id=?",
            (order["order_id"],)).fetchone()[0] == "captured"
        order_row = conn.execute(
            "SELECT * FROM payment_orders WHERE order_id=?", (order["order_id"],)).fetchone()
        assert valid_payment(conn, order_row, "card_to_card", receipt["receipt_id"])


def test_wallet_checkout_rep_buyer_parent_edge_not_bot_merchant(db):
    import wallet_checkout
    with database.get_db() as conn:
        now = _tree(conn)
        chain = pricing_service.price_chain(
            conn, plan_code="20gb_30d", seller_key=f"rep:{REP1}", buyer_rep_id=REP2)
        quote = quote_service.create_quote(
            conn, actor_tg_id=REP2_TG, bot_id=BOT, merchant_key="root",
            purpose="vpn_buy", amount_toman=chain["amount_toman"],
            price_edges=chain["price_edges"], plan_code="20gb_30d", panel_id=9, now=now,
            spec={"plan_code": "20gb_30d", "panel_id": 9, "payer_tg_id": REP2_TG})
        preview = wallet_checkout.preview(
            conn, quote_id=quote["quote_id"], actor_id=REP2_TG, bot_id=BOT, now=now)
        assert preview["amount_toman"] == 110000 and "confirmation" in preview


# --- SVC-46 settlement partial/excess ---------------------------------------

def _settlement_order(conn, now, amount):
    quote = quote_service.create_quote(
        conn, actor_tg_id=REP1_TG, bot_id=BOT, merchant_key="root",
        purpose="rep_settlement", amount_toman=amount,
        spec={"settlement": {"edge_id": EDGE1}}, price_edges=[], now=now)
    return create_order(conn, quote_id=quote["quote_id"], actor_tg_id=REP1_TG,
                        bot_id=BOT, payment_rail="card_to_card", now=now)


def test_settlement_partial_excess_and_late_receipt(db):
    with database.get_db() as conn:
        now = _tree(conn)
        _card(conn, 1, "root")
        post_entry(conn, rep_id=REP1, user_id=None, transaction_type="debit", amount=500,
                   balance_after=500, description="synthetic debt", actor_id=ROOT,
                   business_key="cp0166-debt-1", merchant_key="root",
                   ledger_scope="edge", edge_id=EDGE1)
        order = _settlement_order(conn, now, 500)
        attempt = payment_service.create_card_attempt(
            conn, order_id=order["order_id"], actor_tg_id=REP1_TG, bot_id=BOT, now=now)
        receipt = payment_service.submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=REP1_TG, bot_id=BOT,
            amount_toman=500, receipt_photo_id="cp0166-settle", now=now + 10)
        # Debt shrinks before review: 200 applied, 300 excess to wallet.
        post_entry(conn, rep_id=REP1, user_id=None, transaction_type="credit", amount=300,
                   balance_after=200, description="synthetic partial", actor_id=ROOT,
                   business_key="cp0166-partial-1", merchant_key="root",
                   ledger_scope="edge", edge_id=EDGE1)
        result = payment_service.approve_order_receipt(
            conn, receipt_id=receipt["receipt_id"], reviewer_tg_id=ROOT, bot_id=BOT,
            nonce=_nonce(conn, receipt["receipt_id"], now + 100000), now=now + 7200)
        assert result["status"] == "accepted"
        assert result["settlement_applied_toman"] == 200
        assert result["settlement_excess_toman"] == 300
        assert _edge_debt(conn, EDGE1) == 0

        # Genuinely late settlement receipt still posts (all excess here).
        post_entry(conn, rep_id=REP1, user_id=None, transaction_type="debit", amount=100,
                   balance_after=100, description="synthetic debt 2", actor_id=ROOT,
                   business_key="cp0166-debt-2", merchant_key="root",
                   ledger_scope="edge", edge_id=EDGE1)
        order2 = _settlement_order(conn, now, 100)
        attempt2 = payment_service.create_card_attempt(
            conn, order_id=order2["order_id"], actor_tg_id=REP1_TG, bot_id=BOT, now=now)
        receipt2 = payment_service.submit_receipt(
            conn, attempt_id=attempt2["attempt_id"], actor_tg_id=REP1_TG, bot_id=BOT,
            amount_toman=100, receipt_photo_id="cp0166-settle-late", now=now + 200)
        conn.execute("UPDATE payment_orders SET status='expired' WHERE order_id=?",
                     (order2["order_id"],))
        conn.execute(
            "UPDATE payment_receipts SET created_at=datetime(?,'unixepoch') WHERE id=?",
            (now + 99999, receipt2["receipt_id"]))
        result2 = payment_service.approve_order_receipt(
            conn, receipt_id=receipt2["receipt_id"], reviewer_tg_id=ROOT, bot_id=BOT,
            nonce=_nonce(conn, receipt2["receipt_id"], now + 200000), now=now + 100000)
        assert result2["status"] == "accepted" and result2["late_payment"] is True
        assert result2["settlement_applied_toman"] == 100
        assert _edge_debt(conn, EDGE1) == 0


# --- SVC-37 card cap reservation --------------------------------------------

def test_open_attempt_reserves_daily_card_capacity(db):
    with database.get_db() as conn:
        now = _tree(conn)
        _card(conn, 1, "root", limit=1000)
        orders = []
        for actor in (OWNER, 102):
            quote = quote_service.create_quote(
                conn, actor_tg_id=actor, bot_id=BOT, merchant_key="root",
                purpose="wallet_topup", amount_toman=600,
                price_edges=[{"seller_key": "root", "buyer_key": f"user:{actor}",
                              "source_key": f"wallet:root:{actor}", "price_toman": 600}],
                spec={"purpose": "wallet_topup", "payer_tg_id": actor}, now=now)
            orders.append(create_order(
                conn, quote_id=quote["quote_id"], actor_tg_id=actor, bot_id=BOT,
                payment_rail="card_to_card", now=now))
        payment_service.create_card_attempt(
            conn, order_id=orders[0]["order_id"], actor_tg_id=OWNER, bot_id=BOT, now=now)
        with pytest.raises(payment_service.NoEligibleCard):
            payment_service.create_card_attempt(
                conn, order_id=orders[1]["order_id"], actor_tg_id=102, bot_id=BOT, now=now)


# --- SVC-49/19 quote integrity ----------------------------------------------

def test_quote_destination_tamper_and_missing_revisions_rejected(db):
    with database.get_db() as conn:
        now = _tree(conn)
        quote = quote_service.create_quote(
            conn, actor_tg_id=OWNER, bot_id=BOT, merchant_key="root",
            purpose="wallet_topup", amount_toman=100, product_id=5,
            price_edges=[{"seller_key": "root", "buyer_key": f"user:{OWNER}",
                          "source_key": f"wallet:root:{OWNER}", "price_toman": 100}],
            spec={"purpose": "wallet_topup"}, now=now)
        # Simulate tampering below the immutability trigger.
        triggers = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='quotes'")]
        for trigger in triggers:
            conn.execute(f'DROP TRIGGER "{trigger}"')
        conn.execute("UPDATE quotes SET product_id=6 WHERE quote_id=?", (quote["quote_id"],))
        with pytest.raises(quote_service.QuoteError):
            quote_service.load_quote_for_actor(conn, quote["quote_id"], OWNER, BOT, now=now)
        with pytest.raises(quote_service.QuoteError, match="account_revision"):
            quote_service.create_quote(
                conn, actor_tg_id=OWNER, bot_id=BOT, merchant_key="root",
                purpose="vpn_renew", amount_toman=100, account_id=303,
                price_edges=[{"seller_key": "root", "buyer_key": f"user:{OWNER}",
                              "source_key": f"wallet:root:{OWNER}", "price_toman": 100}],
                spec={"purpose": "vpn_renew"}, now=now)


# --- SVC-51 referral budget --------------------------------------------------

def test_referral_disabled_without_budget_and_capped_with_budget(db):
    import referral_reward_pipeline as referral
    with database.get_db() as conn:
        _tree(conn)
        conn.executemany(
            "INSERT INTO system_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [("referral_signup_bonus", "1000")])
        conn.execute(
            "INSERT INTO bot_users(telegram_id,role,registration_status,referred_by_user_id) "
            "VALUES(1001,'end_user','approved',?)", (OWNER,))
        intent = referral.stage_signup(conn, 1001)
        assert intent["state"] == "disabled"
        conn.executemany(
            "INSERT INTO system_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [("referral_budget_toman", "700"), ("referral_reward_cap_toman", "400")])
        conn.execute(
            "INSERT INTO bot_users(telegram_id,role,registration_status,referred_by_user_id) "
            "VALUES(1002,'end_user','approved',?)", (OWNER,))
        intent2 = referral.stage_signup(conn, 1002)
        assert intent2["state"] == "pending" and intent2["amount_toman"] == 400
        conn.execute(
            "INSERT INTO bot_users(telegram_id,role,registration_status,referred_by_user_id) "
            "VALUES(1003,'end_user','approved',?)", (OWNER,))
        # 400 reserved of 700 budget: another capped 400 does not fit.
        assert referral.stage_signup(conn, 1003)["state"] == "disabled"
        result = referral.pay(1002, "signup", conn=conn)
        assert result["status"] == "credited" and result["amount_toman"] == 400


# --- SVC-04/02 legacy customer + gate ----------------------------------------

def test_legacy_customer_resolution_and_corefinance_gate(db, monkeypatch):
    import legacy_rep_issuance
    with database.get_db() as conn:
        _tree(conn)
        customer, name = legacy_rep_issuance.resolve_customer(conn, REP2, f"Synthetic | {OWNER}")
        assert (customer, name) == (OWNER, "Synthetic")
        with pytest.raises(ValueError):
            legacy_rep_issuance.resolve_customer(conn, REP1, str(OWNER))
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    assert legacy_rep_issuance.legacy_issuance_allowed() is False
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: False)
    assert legacy_rep_issuance.legacy_issuance_allowed() is False
    def _boom(feature=None):
        raise RuntimeError("readiness unavailable")
    monkeypatch.setattr(database, "v52_feature_available", _boom)
    assert legacy_rep_issuance.legacy_issuance_allowed() is False


# --- Canonical pricing + two-level upstream debt, both rails ---------------

def _two_level_quote(conn, now, *, bot_id=9004):
    conn.execute(
        "INSERT INTO bot_registry(bot_id,rep_id,is_primary,status,revision) "
        "VALUES(9004,?,0,'active',1) ON CONFLICT(bot_id) DO UPDATE SET rep_id=excluded.rep_id",
        (REP2,))
    conn.execute("UPDATE accounts SET seller_key=?,panel_id=9 WHERE id=303", (f"rep:{REP2}",))
    account = conn.execute("SELECT revision,acl_revision FROM accounts WHERE id=303").fetchone()
    panel = conn.execute("SELECT revision FROM panels WHERE id=9").fetchone()
    chain = pricing_service.price_chain(
        conn, plan_code="20gb_30d", seller_key=f"rep:{REP2}", buyer_tg_id=OWNER)
    assert [edge["price_toman"] for edge in chain["price_edges"]] == [100000, 110000, 132000]
    assert chain["amount_toman"] == 132000
    quote = quote_service.create_quote(
        conn, actor_tg_id=OWNER, bot_id=bot_id, merchant_key=f"rep:{REP2}",
        purpose="vpn_addon", amount_toman=chain["amount_toman"],
        price_edges=chain["price_edges"], account_id=303, panel_id=9, now=now,
        spec={"purpose": "vpn_addon", "account_revision": account[0],
              "acl_revision": account[1], "panel_revision": panel[0]})
    return chain, quote


def test_two_level_customer_card_captures_both_edges(db):
    with database.get_db() as conn:
        now = _tree(conn)
        _card(conn, 2, f"rep:{REP2}")
        chain, quote = _two_level_quote(conn, now)
        order = create_order(conn, quote_id=quote["quote_id"], actor_tg_id=OWNER,
                             bot_id=9004, payment_rail="card_to_card", now=now)
        holds = {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT source_key,amount_toman,state FROM financial_holds WHERE order_id=?",
            (order["order_id"],))}
        assert holds == {f"edge:{EDGE1}": (100000, "active"),
                         f"edge:{EDGE2}": (110000, "active")}
        attempt = payment_service.create_card_attempt(
            conn, order_id=order["order_id"], actor_tg_id=OWNER, bot_id=9004, now=now)
        receipt = payment_service.submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=9004,
            amount_toman=chain["amount_toman"], receipt_photo_id="cp0166-photo-2", now=now + 10)
        conn.execute(
            "INSERT INTO action_confirmations(nonce,actor_tg_id,bot_id,action,target_type,"
            "target_id,expected_revision,payload_json,expires_at) "
            "VALUES('cp0166-approve-2',?,9004,'receipt.approve','receipt',?,1,'{}',?)",
            (ROOT, str(receipt["receipt_id"]), now + 100000))
        result = payment_service.approve_order_receipt(
            conn, receipt_id=receipt["receipt_id"], reviewer_tg_id=ROOT, bot_id=9004,
            nonce="cp0166-approve-2", now=now + 20)
        assert result["status"] == "accepted"
        assert (_edge_debt(conn, EDGE1), _edge_debt(conn, EDGE2)) == (100000, 110000)
        assert {row[0] for row in conn.execute(
            "SELECT state FROM financial_holds WHERE order_id=?", (order["order_id"],))
        } == {"captured"}


def test_two_level_customer_wallet_captures_both_edges(db):
    from financial_service import capture_holds

    with database.get_db() as conn:
        now = _tree(conn)
        chain, quote = _two_level_quote(conn, now)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        post_entry(conn, rep_id=REP2, user_id=OWNER, transaction_type="credit",
                   amount=132000, balance_after=132000, description="synthetic fund",
                   actor_id=ROOT, business_key="cp0166-fund-2level",
                   merchant_key=f"rep:{REP2}", ledger_scope="wallet")
        conn.execute("COMMIT")
        order = create_order(conn, quote_id=quote["quote_id"], actor_tg_id=OWNER,
                             bot_id=9004, payment_rail="wallet", now=now)
        holds = {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT source_key,amount_toman,state FROM financial_holds WHERE order_id=?",
            (order["order_id"],))}
        assert holds == {f"edge:{EDGE1}": (100000, "active"),
                         f"edge:{EDGE2}": (110000, "active"),
                         f"wallet:rep:{REP2}:{OWNER}": (132000, "active")}
        conn.execute("UPDATE payment_orders SET status='accepted' WHERE order_id=?",
                     (order["order_id"],))
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        capture_holds(conn, order_id=order["order_id"], actor_id=ROOT, now=now + 30)
        conn.execute("COMMIT")
        assert (_edge_debt(conn, EDGE1), _edge_debt(conn, EDGE2)) == (100000, 110000)
        ledger = {(row[0], row[1]): row[2] for row in conn.execute(
            "SELECT ledger_scope,edge_id,amount FROM financial_ledger "
            "WHERE order_id=? AND transaction_type='debit'", (order["order_id"],))}
        assert ledger[("edge", EDGE1)] == 100000
        assert ledger[("edge", EDGE2)] == 110000
        # Replay does not double-post the upstream debts.
        conn.execute("BEGIN IMMEDIATE")
        capture_holds(conn, order_id=order["order_id"], actor_id=ROOT, now=now + 40)
        conn.execute("COMMIT")
        assert (_edge_debt(conn, EDGE1), _edge_debt(conn, EDGE2)) == (100000, 110000)


# --- Invalid duration: rejected before quote/issuance ----------------------

@pytest.mark.parametrize("days", [0, -5, 1.5, "abc", 3651, 10 ** 9])
def test_invalid_plan_days_never_issuable(db, days):
    import eligibility_service

    with database.get_db() as conn:
        _tree(conn)
        conn.execute("UPDATE pricing_plans SET days=? WHERE plan_code='20gb_30d'", (days,))
        plan = conn.execute(
            "SELECT * FROM pricing_plans WHERE plan_code='20gb_30d'").fetchone()
        terms = eligibility_service.plan_terms_decision(plan)
        assert terms["issuable"] is False
        assert "plan_days_invalid" in terms["reasons"]
        decision = eligibility_service.sale_decision(
            conn, plan_code="20gb_30d", panel_id=9, actor_type="end_user")
        assert decision["sellable"] is False
        assert conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0


@pytest.mark.parametrize("days", [0, -1, 1.5, True, "30", 3651, 10 ** 9])
def test_plan_writers_reject_invalid_duration(db, days):
    with database.get_db() as conn:
        _tree(conn)
    with pytest.raises(ValueError):
        database.add_or_update_plan("bad-days", "Bad", 20, days, 100, 200)
    with pytest.raises(ValueError):
        database.update_plan_specs("20gb_30d", "Plan", 20, days)
    assert database.get_plan("bad-days") is None
    assert database.get_plan("20gb_30d")["days"] == 30


@pytest.mark.parametrize("days", [0, -1, 1.5, True, "30", 3651, 10 ** 9])
def test_provisioning_rejects_invalid_duration(db, days):
    import panel_provisioning_service as provisioning

    with database.get_db() as conn:
        _tree(conn)
        panel = dict(conn.execute("SELECT * FROM panels WHERE id=9").fetchone())
        with pytest.raises(provisioning.ProvisioningError):
            provisioning.prepare_provisioning(
                conn, panel=panel, email="bad-days@example.invalid", gb=20, days=days,
                owner_tg_id=OWNER, actor_tg_id=OWNER, bot_id=BOT)
        with pytest.raises(provisioning.ProvisioningError):
            provisioning.build_create_spec(
                {"operation_id": "op", "email": "x@example.invalid", "gb": 20,
                 "days": days, "inbound_ids": (1,), "prepared_at": 1})
        assert conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE email='bad-days@example.invalid'"
        ).fetchone()[0] == 0


def test_new_posting_requires_canonical_source_and_historical_replay_is_stable(db):
    from financial_service import FinancialSourceError, LedgerConflict
    from identity_service import ensure_personal_identity

    with database.get_db() as conn:
        pseudo = ensure_personal_identity(conn, ROOT)["root_rep_id"]
        _tree(conn)
        conn.execute(
            "INSERT INTO financial_ledger(user_id,transaction_type,amount,balance_after,"
            "description,actor_id,business_key,merchant_key,ledger_scope) "
            "VALUES(?,'credit',50,50,'synthetic history',?,'source-history','user','wallet')",
            (OWNER, ROOT),
        )
        historical = conn.execute("SELECT id FROM financial_ledger WHERE business_key='source-history'").fetchone()[0]
        valid = dict(rep_id=None, user_id=OWNER, transaction_type="credit", amount=50,
                     balance_after=50, description="synthetic history", actor_id=ROOT,
                     merchant_key="root", ledger_scope="wallet")
        before = list(conn.iterdump())
        assert post_entry(conn, **{**valid, "merchant_key": "user"}, business_key="source-history") == historical
        with pytest.raises(LedgerConflict):
            post_entry(conn, **valid, business_key="source-history")
        for changes in (
            {"merchant_key": "user"}, {"merchant_key": f"rep:{pseudo}"},
            {"merchant_key": "rep:998877"}, {"merchant_key": f"rep:{REP1}", "rep_id": REP2},
            {"rep_id": REP1}, {"user_id": None}, {"edge_id": EDGE1}, {"actor_id": 0},
            {"ledger_scope": "edge", "edge_id": EDGE1, "rep_id": REP2, "user_id": None},
            {"ledger_scope": "edge", "edge_id": EDGE2, "rep_id": REP2, "user_id": None},
        ):
            with pytest.raises(ValueError):
                post_entry(conn, **{**valid, **changes}, business_key="source-rejected")
        assert list(conn.iterdump()) == before

        post_entry(conn, **valid, business_key="source-root")
        post_entry(conn, **{**valid, "merchant_key": f"rep:{REP1}", "rep_id": REP1},
                   business_key="source-rep-wallet")
        conn.execute("UPDATE rep_edges SET active=0 WHERE id=?", (EDGE2,))
        post_entry(conn, **{**valid, "ledger_scope": "edge", "edge_id": EDGE2, "rep_id": REP2,
                           "merchant_key": f"rep:{REP1}", "user_id": None},
                   business_key="source-inactive-edge")
