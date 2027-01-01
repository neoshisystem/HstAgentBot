"""Quote -> promotion reservations -> actual panel/digital completion acceptance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace

import pytest
from telegram.error import TimedOut

import checkout_promotions
import database
import goods_delivery
import paid_goods
import paid_renewal
import rep_bot
import v52_router
from financial_service import available_balance, post_entry, reverse_order, wallet_available_for_refund
from order_service import create_order, expire_unpaid_orders
from pricing_service import PricingError, price_chain
from quote_service import load_quote_for_actor
from tier_service import is_first_purchase, set_tier_plan_price
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _button, _press, _select, db
from test_paid_goods_worker import _bot, product
from test_paid_purchase_worker import purchase_panel
from test_paid_renewal_worker import _approve_card, panel
from test_v52_tiers import _insert_order
from test_wallet_checkout_worker import _confirm_button, _fund


@pytest.fixture(autouse=True)
def promotion_catalog(db):
    from policy_registry import seed_tier_defaults
    with database.get_db() as conn:
        database.ensure_plan_catalog_schema(conn)
        database.ensure_tier_plan_prices_table(conn)
        seed_tier_defaults(conn)
    for actor in (OWNER,102,ROOT):
        for bot in (BOT,OTHER_BOT):
            v52_router.DEFAULT_FSM.clear({"actor_tg_id":actor,"bot_id":bot,"chat_id":actor})


def _revisions(conn):
    """Live binding revisions a vpn_renew quote must freeze (CP0166 SVC-19)."""
    account = conn.execute(
        "SELECT revision,acl_revision,panel_id FROM accounts WHERE id=303").fetchone()
    panel = conn.execute("SELECT revision FROM panels WHERE id=?", (account[2],)).fetchone()
    return {"account_revision": int(account[0]), "acl_revision": int(account[1]),
            "panel_revision": int(panel[0])}


def _coupon(*, amount=1000, percent=0, budget=1000000, uses=50, issuer="root"):
    with database.get_db() as conn:
        conn.execute("INSERT INTO coupons(code,issuer_key,discount_toman,discount_percent,budget_toman,"
                     "used_toman,max_uses,expires_at,is_active) VALUES('SAVE',?,?,?,?,0,?,?,1)",
                     (issuer, amount, percent, budget, uses, int(time.time())+90000))


def _fund_issuer(amount=100000):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        post_entry(conn, rep_id=None, user_id=ROOT, transaction_type="credit", amount=amount,
                   balance_after=amount, description="offline promotion budget", actor_id=ROOT,
                   business_key="promotion-budget", merchant_key="root", ledger_scope="wallet")


def _policy(rate=1000):
    with database.get_db() as conn:
        conn.execute("UPDATE tier_policies SET cashback_bps=? WHERE actor_type='end_user' AND tier_code='normal'", (rate,))


def _type(value, *, actor=OWNER, bot=BOT, private=True):
    pages = []
    async def reply(text, **kwargs):
        pages.append(SimpleNamespace(text=text, markup=kwargs["reply_markup"]))
    update = SimpleNamespace(message=SimpleNamespace(text=value, reply_text=reply),
                             effective_user=SimpleNamespace(id=actor),
                             effective_chat=SimpleNamespace(id=actor, type="private" if private else "group"))
    context = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data={}, bot_data={})
    handled = asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    return pages[-1] if handled else None


def _apply(preview):
    page = _press(_button(preview, "v52:coupon:"))
    assert "کد کوپن" in page.text, page.text
    page = _type("save")
    assert "کد تخفیف: SAVE" in page.text, page.text
    return page


def _quote_from(preview):
    callback = _button(preview, "v52:order:")
    with database.get_db() as conn:
        return load_quote_for_actor(conn, callback.rsplit(":", 1)[1], OWNER, BOT, now=int(time.time()))


@pytest.mark.parametrize("price,percent,expected", [(101,50,51), (103,50,52), (999,1,10), (101,1,1)])
def test_coupon_math_rounds_once_and_updates_final_edge(panel, price, percent, expected):
    _coupon(amount=1000, percent=percent)
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET user_price=? WHERE plan_code='20gb_30d'", (price,))
        result = price_chain(conn, plan_code="20gb_30d", seller_key="root", buyer_tg_id=OWNER,
                             coupon_code="SAVE")
        assert result["amount_toman"] == price-expected
        assert result["price_edges"][-1]["price_toman"] == result["amount_toman"]
        assert result["coupon"]["discount_toman"] == expected


@pytest.mark.parametrize("scope,tier,buyer", [("end_user","normal",{"buyer_tg_id":OWNER}),
                                            ("rep","normal",{"buyer_rep_id":202})])
def test_fixed_tier_price_reaches_real_order_engine(panel, scope, tier, buyer):
    with database.get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO rep_edges(id,parent_key,child_rep_id,billing_mode,active,started_at) "
                     "VALUES(601,'root',202,'credit',1,1)")
        conn.execute("UPDATE representatives SET tier='normal' WHERE id=202")
        conn.execute("UPDATE tier_policies SET discount_bps=1234 WHERE actor_type=? AND tier_code=?", (scope,tier))
        set_tier_plan_price(conn, scope, tier, "20gb_30d", 77777)
        result = price_chain(conn, plan_code="20gb_30d", seller_key="root", **buyer)
        assert result["amount_toman"] == 77777
        assert result["price_edges"][-1]["price_toman"] == 77777


def test_coupon_never_debits_upstream_margin(panel):
    _coupon(amount=500, issuer="rep:202")
    with database.get_db() as conn:
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,active,started_at) "
                     "VALUES(601,'root',202,'credit',1,1)")
        conn.execute("UPDATE representatives SET markup_bps=1000,tier='normal' WHERE id=202")
        conn.execute("UPDATE pricing_plans SET rep_price=10000 WHERE plan_code='20gb_30d'")
        pricing = price_chain(conn, plan_code="20gb_30d", seller_key="rep:202", buyer_tg_id=OWNER, coupon_code="SAVE")
        assert [edge["price_toman"] for edge in pricing["price_edges"]] == [10000,10500]
        conn.execute("UPDATE coupons SET discount_toman=1001 WHERE code='SAVE'")
        with pytest.raises(PricingError):
            price_chain(conn, plan_code="20gb_30d", seller_key="rep:202", buyer_tg_id=OWNER, coupon_code="SAVE")


@pytest.mark.parametrize("kind", ["purchase","renewal","goods"])
def test_private_coupon_entry_works_for_all_checkout_kinds(product, purchase_panel, kind):
    _coupon()
    callback = {"purchase":"v52:buy:20gb_30d", "renewal":"v52:renew:303:20gb_30d",
                "goods":f"v52:goods:{product['id']}"}[kind]
    preview = _press(callback)
    before = _quote_from(preview)
    entry = _button(preview, "v52:coupon:")
    _press(entry, actor=102)
    assert v52_router.DEFAULT_FSM.peek({"actor_tg_id":102,"bot_id":BOT,"chat_id":102}, now=int(time.time())) is None
    _press(entry)
    assert _type("SAVE", bot=OTHER_BOT) is None
    assert _type("SAVE", actor=102) is None
    failure = _type("MISSING")
    assert "تخفیف" not in failure.text or "پیش‌فاکتور با تخفیف" not in failure.text
    discounted = _type("save")
    assert "کد تخفیف: SAVE" in discounted.text, discounted.text
    after = _quote_from(discounted)
    assert after["quote_id"] != before["quote_id"]
    assert after["amount_toman"] == before["amount_toman"]-1000
    assert after["expires_at"] == before["expires_at"]
    for key in ("account_id","plan_code","panel_id","product_id"):
        assert after[key] == before[key]
    for key, value in before["spec"].items():
        assert after["spec"][key] == value
    assert _quote_from(preview)["amount_toman"] == before["amount_toman"]
    page = _press(_button(discounted, "v52:order:"))
    assert "انتخاب روش پرداخت" in page.text, page.text
    assert tuple(_select("SELECT amount_toman,state FROM coupon_uses")) == (1000,"held")


def test_frozen_percentage_reservation_survives_catalog_edit(panel):
    _coupon(amount=100000, percent=10)
    original = _press("v52:renew:303:20gb_30d")
    gross = _quote_from(original)["amount_toman"]
    discounted = _apply(original)
    frozen = _quote_from(discounted)
    with database.get_db() as conn:
        conn.execute("UPDATE coupons SET discount_percent=90,discount_toman=1 WHERE code='SAVE'")
    selection = _press(_button(discounted,"v52:order:"))
    assert "انتخاب روش پرداخت" in selection.text, selection.text
    assert _select("SELECT amount_toman FROM coupon_uses")[0] == gross-frozen["amount_toman"]
    _press(_button(discounted,"v52:order:"))
    assert _select("SELECT COUNT(*) FROM coupon_uses")[0] == 1


def test_coupon_budget_race_and_expiry_release(panel):
    _coupon(budget=1000, uses=1)
    quotes = [_quote_from(_apply(_press("v52:renew:303:20gb_30d"))) for _ in range(2)]
    def reserve(quote):
        try:
            with database.get_db() as conn:
                return create_order(conn, quote_id=quote["quote_id"], actor_tg_id=OWNER, bot_id=BOT,
                                    payment_rail="card_to_card", now=int(time.time()))
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(reserve, quotes))
    assert sum(result is not None for result in results) == 1
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    with database.get_db() as conn:
        expire_unpaid_orders(conn, now=max(q["expires_at"] for q in quotes))
    assert _select("SELECT state FROM coupon_uses")[0] == "released"
    assert _select("SELECT used_toman FROM coupons")[0] == 0


def test_actual_panel_completion_consumes_coupon_and_posts_frozen_cashback_once(purchase_panel):
    _coupon()
    _policy()
    _fund_issuer()
    discounted = _apply(_press("v52:buy:20gb_30d"))
    frozen = _quote_from(discounted)
    reward = frozen["spec"]["cashback"]["amount_toman"]
    selection = _press(_button(discounted,"v52:order:"))
    assert tuple(_select("SELECT amount_toman,state FROM cashback_budget_holds")) == (reward,"active")
    assert _select("SELECT state FROM coupon_uses")[0] == "held"
    with database.get_db() as conn:
        assert wallet_available_for_refund(conn,"root",ROOT) == 100000-reward
        assert is_first_purchase(conn, OWNER)
    _, now = _approve_card(selection)
    assert _select("SELECT state FROM coupon_uses")[0] == "held"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 0
    _policy(9000)
    paid_renewal.process_pending(clock=lambda:now)
    paid_renewal.process_pending(clock=lambda:now+1)
    assert purchase_panel.writes == 1
    assert _select("SELECT status FROM payment_orders")[0] == "completed"
    assert _select("SELECT state FROM coupon_uses")[0] == "used"
    assert _select("SELECT used_toman FROM coupons")[0] == 1000
    assert tuple(_select("SELECT state,amount_toman FROM cashback_budget_holds")) == ("captured",reward)
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 2
    with database.get_db() as conn:
        assert available_balance(conn,f"wallet:root:{OWNER}") == reward
        assert available_balance(conn,f"wallet:root:{ROOT}") == 100000-reward
        assert not is_first_purchase(conn, OWNER)


@pytest.mark.parametrize("ambiguous", [False,True])
def test_goods_reward_waits_for_delivery_ack(product, ambiguous):
    _coupon()
    _policy()
    _fund_issuer()
    selection = _press(_button(_apply(_press(f"v52:goods:{product['id']}")),"v52:order:"))
    _, now = _approve_card(selection)
    paid_goods.process_pending(clock=lambda:now)
    assert _select("SELECT status FROM payment_orders")[0] == "accepted"
    assert _select("SELECT state FROM coupon_uses")[0] == "held"
    messages = []
    async def send(**kwargs):
        messages.append(kwargs)
        if ambiguous:
            raise TimedOut("offline ambiguous acknowledgment")
        return SimpleNamespace(message_id=81)
    for _ in range(2):
        asyncio.run(goods_delivery.deliver_pending(_bot(send), clock=lambda:now))
    assert len(messages) == 1
    assert _select("SELECT status FROM payment_orders")[0] == ("accepted" if ambiguous else "completed")
    assert _select("SELECT state FROM coupon_uses")[0] == ("held" if ambiguous else "used")
    assert _select("SELECT state FROM cashback_budget_holds")[0] == ("active" if ambiguous else "captured")
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == (0 if ambiguous else 2)


def test_unfunded_cashback_rejects_order_before_payment_and_releases_expired_budget(panel):
    _policy()
    preview = _press("v52:renew:303:20gb_30d")
    assert "انتخاب روش پرداخت" not in _press(_button(preview,"v52:order:")).text
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    _fund_issuer()
    selection = _press(_button(preview,"v52:order:"))
    assert "انتخاب روش پرداخت" in selection.text
    with database.get_db() as conn:
        order = conn.execute("SELECT expires_at FROM payment_orders").fetchone()
        expire_unpaid_orders(conn, now=int(order[0]))
        assert available_balance(conn,f"wallet:root:{ROOT}") == 100000
    assert _select("SELECT state FROM cashback_budget_holds")[0] == "released"


def test_first_purchase_uses_real_payer_nested_test_marker_and_qualified_legacy_debit(panel):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        post_entry(conn, rep_id=None, user_id=OWNER, transaction_type="debit", amount=3,
                   balance_after=0, description="administrative adjustment", actor_id=ROOT,
                   business_key="adjustment", merchant_key="root", ledger_scope="wallet")
        assert is_first_purchase(conn,OWNER)
        _insert_order(conn, actor_tg_id=OWNER,order_id="test-nested",quote_id="test-nested",merchant_key="root",
                      spec_json=json.dumps({"spec":{"payer_tg_id":OWNER,"is_test":True}}))
        assert is_first_purchase(conn,OWNER)
        _insert_order(conn, actor_tg_id=ROOT,order_id="payer-real",quote_id="payer-real",merchant_key="root",
                      spec_json=json.dumps({"spec":{"payer_tg_id":OWNER,"is_test":False}}))
        assert not is_first_purchase(conn,OWNER)
        assert is_first_purchase(conn,ROOT)


def test_first_purchase_claim_is_serialized_and_failed_order_can_retry(panel):
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET first_purchase_only=1 WHERE plan_code='20gb_30d'")
    quotes = [_quote_from(_press("v52:renew:303:20gb_30d")) for _ in range(2)]
    assert all(quote["spec"]["first_purchase_only"] for quote in quotes)
    def reserve(quote):
        try:
            with database.get_db() as conn:
                return create_order(conn,quote_id=quote["quote_id"],actor_tg_id=OWNER,bot_id=BOT,
                                    payment_rail="card_to_card",now=int(time.time()))
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(reserve,quotes))
    assert sum(result is not None for result in results) == 1
    assert _select("SELECT COUNT(*) FROM first_purchase_claims")[0] == 1
    with database.get_db() as conn:
        expire_unpaid_orders(conn,now=max(q["expires_at"] for q in quotes))
    assert _select("SELECT COUNT(*) FROM first_purchase_claims")[0] == 0
    assert reserve(_quote_from(_press("v52:renew:303:20gb_30d"))) is not None


def test_wallet_completion_and_reversal_keep_both_cashback_legs_balanced(panel):
    _policy()
    _fund_issuer()
    _fund(1000000)
    preview = _press("v52:renew:303:20gb_30d")
    quote = _quote_from(preview)
    reward = quote["spec"]["cashback"]["amount_toman"]
    _press(_confirm_button(preview))
    now = int(time.time())+20
    paid_renewal.process_pending(clock=lambda:now)
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    with database.get_db() as conn:
        assert available_balance(conn,f"wallet:root:{OWNER}") == 1000000-quote["amount_toman"]+reward
        conn.execute("BEGIN IMMEDIATE")
        result = reverse_order(conn,order_id=order_id,actor_id=ROOT,now=now+1)
        assert result["status"] == "refunded"
        assert available_balance(conn,f"wallet:root:{OWNER}") == 1000000
        assert available_balance(conn,f"wallet:root:{ROOT}") == 100000


def test_failure_in_reward_posting_rolls_back_completion_then_recovers_once(purchase_panel):
    _policy()
    _fund_issuer()
    _coupon()
    selection = _press(_button(_apply(_press("v52:buy:20gb_30d")),"v52:order:"))
    _, now = _approve_card(selection)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER reward_fault BEFORE INSERT ON financial_ledger "
                     "WHEN NEW.business_key LIKE '%:cashback:wallet:%' BEGIN SELECT RAISE(ABORT,'offline reward fault'); END")
    paid_renewal.process_pending(clock=lambda:now)
    assert purchase_panel.writes == 1
    assert _select("SELECT status FROM payment_orders")[0] == "accepted"
    assert _select("SELECT state FROM coupon_uses")[0] == "held"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 0
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER reward_fault")
    paid_renewal.process_pending(clock=lambda:now+200)
    paid_renewal.process_pending(clock=lambda:now+400)
    assert purchase_panel.writes == 1
    assert _select("SELECT status FROM payment_orders")[0] == "completed"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 2


def test_acknowledged_goods_delivery_keeps_durable_reward_retry_without_resend(product):
    _policy()
    _fund_issuer()
    _coupon()
    selection = _press(_button(_apply(_press(f"v52:goods:{product['id']}")),"v52:order:"))
    _, now = _approve_card(selection)
    paid_goods.process_pending(clock=lambda:now)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER reward_fault BEFORE INSERT ON financial_ledger "
                     "WHEN NEW.business_key LIKE '%:cashback:wallet:%' BEGIN SELECT RAISE(ABORT,'offline reward fault'); END")
    sent = []
    async def send(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(message_id=82)
    asyncio.run(goods_delivery.deliver_pending(_bot(send), clock=lambda:now))
    assert _select("SELECT state FROM delivery_outbox WHERE purpose='digital_goods'")[0] == "sent"
    assert _select("SELECT status FROM payment_orders")[0] == "completed"
    assert _select("SELECT state FROM coupon_uses")[0] == "held"
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='finalize_promotions'")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 0
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order_id = conn.execute("SELECT order_id FROM payment_orders").fetchone()[0]
        result = reverse_order(conn,order_id=order_id,actor_id=ROOT,now=now)
        assert result["reason"] == "promotion_finalization_pending"
    checkout_promotions.process_pending(clock=lambda:now+30)
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER reward_fault")
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _:checkout_promotions.process_pending(clock=lambda:now+120), range(2)))
    asyncio.run(goods_delivery.deliver_pending(_bot(send), clock=lambda:now+120))
    assert len(sent) == 1
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='finalize_promotions'")[0] == "complete"
    assert _select("SELECT state FROM coupon_uses")[0] == "used"
    assert _select("SELECT used_toman FROM coupons")[0] == 1000
    assert _select("SELECT state FROM cashback_budget_holds")[0] == "captured"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL")[0] == 2


@pytest.mark.parametrize("mutation", ["issuer","budget","active","expiry"])
def test_coupon_live_eligibility_can_reject_but_cannot_reprice_frozen_quote(panel, mutation):
    _coupon()
    preview = _apply(_press("v52:renew:303:20gb_30d"))
    assignments = {"issuer":"issuer_key='rep:202'","budget":"budget_toman=999",
                   "active":"is_active=0","expiry":"expires_at=1"}
    with database.get_db() as conn:
        conn.execute("UPDATE coupons SET " + assignments[mutation] + " WHERE code='SAVE'")
    assert "انتخاب روش پرداخت" not in _press(_button(preview,"v52:order:")).text
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    assert _select("SELECT COUNT(*) FROM coupon_uses")[0] == 0


def test_first_purchase_completed_history_blocks_order_creation(panel):
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET first_purchase_only=1 WHERE plan_code='20gb_30d'")
        _insert_order(conn,actor_tg_id=OWNER,order_id="earlier",quote_id="earlier",merchant_key="root",
                      spec_json=json.dumps({"spec":{"payer_tg_id":OWNER,"is_test":False}}))
    preview = _press("v52:renew:303:20gb_30d")
    page = _press(_button(preview,"v52:order:"))
    assert "اولین خرید" in page.text
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1


def test_admin_order_cashback_belongs_to_actual_payer(panel):
    _policy()
    _fund_issuer()
    from quote_service import create_quote
    from promotion_service import post_cashback
    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at) "
                     "VALUES(303,?,'manager',?,?)", (ROOT,OWNER,now))
        quote = create_quote(conn,actor_tg_id=ROOT,bot_id=BOT,merchant_key="root",purpose="vpn_renew",
                             amount_toman=1000,spec={"payer_tg_id":OWNER,"is_test":False,**_revisions(conn)},price_edges=[],account_id=303,now=now)
        order = create_order(conn,quote_id=quote["quote_id"],actor_tg_id=ROOT,bot_id=BOT,payment_rail="card_to_card",now=now)
        conn.execute("UPDATE payment_orders SET status='completed' WHERE order_id=?",(order["order_id"],))
        checkout_promotions.complete_promotions(conn,order["order_id"],now=now)
        assert available_balance(conn,f"wallet:root:{OWNER}") == 100
        assert available_balance(conn,f"wallet:root:{ROOT}") == 99900
        assert not is_first_purchase(conn,OWNER)
        assert is_first_purchase(conn,ROOT)


def test_old_code_only_coupon_quote_requires_new_preview(panel):
    from quote_service import create_quote
    _coupon()
    now = int(time.time())
    with database.get_db() as conn:
        quote = create_quote(conn,actor_tg_id=OWNER,bot_id=BOT,merchant_key="root",purpose="vpn_renew",
                             amount_toman=1000,spec={"coupon":"SAVE",**_revisions(conn)},price_edges=[],account_id=303,now=now)
        with pytest.raises(ValueError,match="کوپن قدیمی"):
            create_order(conn,quote_id=quote["quote_id"],actor_tg_id=OWNER,bot_id=BOT,payment_rail="card_to_card",now=now)
        assert conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0


def test_cashback_reservation_cannot_be_spent_as_an_issuer_wallet_purchase(panel):
    _policy()
    _fund_issuer(45000)
    preview = _press("v52:renew:303:20gb_30d")
    assert "انتخاب روش پرداخت" in _press(_button(preview,"v52:order:")).text
    with database.get_db() as conn:
        assert available_balance(conn,f"wallet:root:{ROOT}") == 0
        assert wallet_available_for_refund(conn,"root",ROOT) == 0
        from financial_service import _available_excluding_own_hold
        assert _available_excluding_own_hold(conn,f"wallet:root:{ROOT}","different-order",1) == 0


def test_definite_panel_failure_releases_first_purchase_coupon_and_reward_budget(purchase_panel):
    _policy()
    _fund_issuer()
    _coupon()
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET first_purchase_only=1 WHERE plan_code='20gb_30d'")
    selection = _press(_button(_apply(_press("v52:buy:20gb_30d")),"v52:order:"))
    _, now = _approve_card(selection)
    purchase_panel.inbound_enabled = False
    paid_renewal.process_pending(clock=lambda:now)
    assert purchase_panel.writes == 0
    assert _select("SELECT status FROM payment_orders")[0] == "closed_refunded"
    assert _select("SELECT state FROM coupon_uses")[0] == "released"
    assert _select("SELECT state FROM cashback_budget_holds")[0] == "released"
    assert _select("SELECT COUNT(*) FROM first_purchase_claims")[0] == 0
    with database.get_db() as conn:
        assert is_first_purchase(conn,OWNER)
        assert available_balance(conn,f"wallet:root:{ROOT}") == 100000


@pytest.mark.parametrize("marker", [{"is_test":True},{"test":1}])
def test_test_order_does_not_reserve_first_purchase_or_cashback(panel, marker):
    from quote_service import create_quote
    _policy()
    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET first_purchase_only=1 WHERE plan_code='20gb_30d'")
        quote = create_quote(conn,actor_tg_id=OWNER,bot_id=BOT,merchant_key="root",purpose="vpn_renew",
                             amount_toman=1000,spec={**marker,**_revisions(conn)},price_edges=[],account_id=303,plan_code="20gb_30d",now=now)
        assert not quote["snapshot"]["spec"].get("cashback")
        create_order(conn,quote_id=quote["quote_id"],actor_tg_id=OWNER,bot_id=BOT,payment_rail="card_to_card",now=now)
        assert conn.execute("SELECT COUNT(*) FROM first_purchase_claims").fetchone()[0] == 0
