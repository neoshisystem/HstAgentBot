"""End-to-end wallet checkout with synthetic funds, panel and Telegram."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import database
import goods_delivery
import paid_goods
import paid_renewal
from financial_service import available_balance, post_entry
from checkout_ui import public_reference
from test_account_rotation_worker import ProcessInterrupted
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _button, _press, _select, db
from test_paid_goods_worker import product
from test_paid_purchase_worker import purchase_panel
from test_paid_renewal_worker import _addon_preview, _state, panel


RENEW = "v52:renew:303:20gb_30d"


def _fund(amount, *, merchant="root"):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        post_entry(
            conn, rep_id=None if merchant == "root" else int(merchant[4:]), user_id=OWNER,
            transaction_type="credit", amount=amount, balance_after=amount,
            description="Offline wallet opening credit", actor_id=ROOT,
            business_key=f"fixture-wallet:{merchant}:{OWNER}", merchant_key=merchant, ledger_scope="wallet",
        )


def _confirm_button(page, *, bot=BOT):
    preview = _press(_button(page, "v52:wallet:"), bot=bot)
    return _button(preview, "v52:ok:")


def _quote_amount():
    return _select("SELECT amount_toman FROM quotes ORDER BY rowid DESC LIMIT 1")[0]


def _now():
    return _select("SELECT expires_at FROM payment_orders")[0] + 1


def _order_status():
    return _select("SELECT status FROM payment_orders")[0]


def _capture_count():
    return _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id IS NOT NULL AND transaction_type='debit'")[0]


def test_confirm_is_private_idempotent_and_reserves_without_debit(panel):
    pricing = _press(RENEW)
    amount = _quote_amount()
    _fund(amount)
    confirm = _confirm_button(pricing)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    for wrong_scope in ({"actor": 102}, {"bot": OTHER_BOT}, {"chat_type": "group"}):
        assert "مجاز نیست" in _press(confirm, **wrong_scope).text
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    with ThreadPoolExecutor(max_workers=2) as workers:
        pages = list(workers.map(_press, [confirm, confirm]))
    order = _select("SELECT order_id,status,payment_rail FROM payment_orders")
    assert order["status"] == "accepted" and order["payment_rail"] == "wallet"
    assert all(public_reference("S", order["order_id"]) in page.text for page in pages)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    assert tuple(_select("SELECT amount_toman,state FROM financial_holds")) == (amount, "active")
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == 1
    assert _capture_count() == 0
    assert _select("SELECT COUNT(*) FROM payment_attempts")[0] == 0
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    assert panel.writes == 0


def test_two_orders_cannot_reserve_one_wallet_balance(panel):
    pages = [_press(RENEW), _press(RENEW)]
    amount = _quote_amount()
    _fund(amount)
    confirmations = [_confirm_button(page) for page in pages]
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(_press, confirmations))
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    assert tuple(_select("SELECT COUNT(*),SUM(amount_toman) FROM financial_holds")) == (1, amount)
    assert _select("SELECT COUNT(*) FROM action_confirmations WHERE action='wallet.checkout' AND consumed_at IS NOT NULL")[0] == 1
    with database.get_db() as conn:
        assert available_balance(conn, f"wallet:root:{OWNER}") == 0
    assert _capture_count() == 0


def test_wallet_and_card_choices_never_share_one_quote_or_reserve_twice(panel):
    preview = _press(RENEW)
    _fund(_quote_amount())
    confirm = _confirm_button(preview)
    card = _button(preview, "v52:order:")
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(_press, [confirm, card]))
    order = _select("SELECT order_id,payment_rail,status FROM payment_orders")
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    if order["payment_rail"] == "wallet":
        _press(f"v52:pay:{order['order_id']}:card")
        assert _select("SELECT COUNT(*) FROM payment_attempts")[0] == 0
        assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 1
    else:
        assert order["status"] == "awaiting_payment"
        assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 0
    assert _capture_count() == 0


@pytest.mark.parametrize("fail_before_write", [False, True])
def test_wallet_renewal_finalization_rolls_back_and_replays_once(panel, fail_before_write):
    preview = _press(RENEW)
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(preview))
    now = _now()
    if fail_before_write:
        # CP0166 directional semantics: used-traffic growth alone is
        # legitimate and must not fail a renewal. Drift the quota itself so
        # the pre-write snapshot genuinely no longer matches the quote.
        panel.client["totalGB"] += 1
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER wallet_notice_fault BEFORE INSERT ON delivery_outbox "
            "WHEN NEW.purpose='panel_operation_result' BEGIN SELECT RAISE(ABORT,'notice fault'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _capture_count() == 0
    assert _select("SELECT state FROM financial_holds")[0] == "active"
    assert _select("SELECT revision FROM accounts WHERE id=303")[0] == 1
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER wallet_notice_fault")
    reads = panel.reads
    paid_renewal.process_pending(clock=lambda: now + 1)
    paid_renewal.process_pending(clock=lambda: now + 2)
    assert panel.reads == reads
    if fail_before_write:
        assert _state() == ("complete", "cancelled", "definite_failure")
        assert _select("SELECT state FROM financial_holds")[0] == "released"
        assert _capture_count() == panel.writes == 0
    else:
        assert _state() == ("complete", "completed", "succeeded")
        assert _select("SELECT state FROM financial_holds")[0] == "captured"
        assert _capture_count() == panel.writes == 1
        assert _select("SELECT amount FROM financial_ledger WHERE order_id IS NOT NULL")[0] == amount


def test_wallet_unknown_retains_hold_beyond_expiry(panel):
    preview = _press(RENEW)
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(preview))
    now = _now()
    panel.interrupt_reset = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 120)
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert _capture_count() == panel.writes == 0
    assert _select("SELECT state FROM financial_holds")[0] == "active"
    with database.get_db() as conn:
        assert available_balance(conn, f"wallet:root:{OWNER}") == 0


def test_wallet_addon_uses_tenant_customer_hold_and_preserves_usage(panel):
    pricing = _addon_preview("gib", 2)
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(pricing))
    assert tuple(_select("SELECT source_key,amount_toman FROM financial_holds")) == (f"wallet:root:{OWNER}", amount)
    before = dict(panel.client["traffic"])
    paid_renewal.process_pending(clock=_now)
    assert _state() == ("complete", "completed", "succeeded")
    assert _capture_count() == 1
    assert panel.client["traffic"] == before and panel.writes == 1


def test_wallet_purchase_captures_seller_chain_and_assigns_capacity(purchase_panel):
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (OTHER_BOT,))
        conn.execute(
            "INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,started_at) VALUES(81,'root',202,'credit',0)"
        )
    pricing = _press("v52:buy:20gb_30d", bot=OTHER_BOT)
    amount = _quote_amount()
    _fund(amount, merchant="rep:202")
    _press(_confirm_button(pricing, bot=OTHER_BOT), bot=OTHER_BOT)
    assert _order_status() == "accepted"
    assert _select("SELECT COUNT(*) FROM financial_holds WHERE state='active'")[0] == 2
    assert _select("SELECT state FROM capacity_reservations")[0] == "active"
    assert _capture_count() == 0
    paid_renewal.process_pending(clock=lambda: _now() - 2)
    assert _state() == ("complete", "completed", "succeeded")
    assert _select("SELECT state FROM capacity_reservations")[0] == "allocated"
    assert purchase_panel.writes == 1 and _capture_count() == 2
    assert tuple(_select("SELECT merchant_key,user_id,amount FROM financial_ledger WHERE ledger_scope='wallet' "
                         "AND transaction_type='debit'")) == ("rep:202", OWNER, amount)
    assert _select("SELECT debt_toman FROM rep_edges WHERE id=81")[0] > 0


@pytest.mark.parametrize("timeout", [False, True])
def test_wallet_goods_capture_and_exposure_are_atomic_before_send(product, timeout):
    pricing = _press(f"v52:goods:{product['id']}")
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(pricing))
    now = _now()
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER wallet_goods_fault BEFORE INSERT ON delivery_outbox "
            "WHEN NEW.purpose='digital_goods' BEGIN SELECT RAISE(ABORT,'queue fault'); END"
        )
    paid_goods.process_pending(clock=lambda: now)
    assert tuple(_select("SELECT status,exposed_at FROM digital_inventory")) == ("reserved", None)
    assert _capture_count() == 0 and _order_status() == "accepted"
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER wallet_goods_fault")
    paid_goods.process_pending(clock=lambda: now + 1)
    assert _capture_count() == 1 and _order_status() == "accepted"
    assert _select("SELECT state FROM financial_holds")[0] == "captured"
    assert _select("SELECT status FROM digital_inventory")[0] == "sold"
    seen = []

    async def send(**message):
        seen.append(message)
        assert _capture_count() == 1
        if timeout:
            raise TimeoutError
        return SimpleNamespace(message_id=90)

    sender = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send)
    asyncio.run(goods_delivery.deliver_pending(sender, clock=lambda: now + 2))
    asyncio.run(goods_delivery.deliver_pending(sender, clock=lambda: now + 120))
    assert len(seen) == 1 and seen[0]["chat_id"] == OWNER
    assert _order_status() == ("accepted" if timeout else "completed")
    assert _select("SELECT state FROM delivery_outbox")[0] == ("delivery_unknown" if timeout else "sent")
    assert _capture_count() == 1


def test_wallet_confirmation_and_holds_rollback_when_job_insert_fails(panel):
    pricing = _press(RENEW)
    _fund(_quote_amount())
    confirm = _confirm_button(pricing)
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER wallet_job_fault BEFORE INSERT ON scheduled_jobs "
            "WHEN NEW.kind='fulfill_order' BEGIN SELECT RAISE(ABORT,'job fault'); END"
        )
    _press(confirm)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 0
    assert _select("SELECT consumed_at FROM action_confirmations WHERE action='wallet.checkout'")[0] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER wallet_job_fault")
    _press(confirm)
    assert _order_status() == "accepted"
    assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 1
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == 1


def test_wallet_cancellation_never_reserves_balance(panel):
    pricing = _press(RENEW)
    amount = _quote_amount()
    _fund(amount)
    preview = _press(_button(pricing, "v52:wallet:"))
    _press(_button(preview, "v52:no:"))
    _press(_button(preview, "v52:ok:"))
    with database.get_db() as conn:
        assert available_balance(conn, f"wallet:root:{OWNER}") == amount
        assert conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0


def test_wallet_purchase_recovers_single_panel_write_from_readback(purchase_panel):
    pricing = _press("v52:buy:20gb_30d")
    _fund(_quote_amount())
    _press(_confirm_button(pricing))
    now = _now() - 2
    purchase_panel.interrupt = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 120)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert _capture_count() == 0 and purchase_panel.writes == 1
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("complete", "completed", "succeeded")
    assert _capture_count() == purchase_panel.writes == 1


def test_wallet_paid_but_unstarted_order_can_cancel_after_binding_changes(panel):
    pricing = _press(RENEW)
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(pricing))
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
    paid_renewal.process_pending(clock=_now)
    assert _order_status() == "cancelled"
    assert _select("SELECT state FROM financial_holds")[0] == "released"
    assert panel.writes == 0 and _capture_count() == 0
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0


@pytest.mark.parametrize("closed", ["digital", "corefinance", "worker"])
def test_digital_admission_denies_stale_buttons(product, monkeypatch, closed):
    import runtime_workers
    pricing = _press(f"v52:goods:{product['id']}")
    _fund(_quote_amount())
    confirm = _confirm_button(pricing)
    card = _button(pricing, "v52:order:")
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature != closed)
    if closed == "worker":
        monkeypatch.setattr(runtime_workers, "digital_ready", lambda bot: False, raising=False)
    with database.get_db() as conn:
        before = list(conn.iterdump())
    _press(confirm)
    _press(card)
    with database.get_db() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("fault", ["missing", "wrong", "closed"])
def test_digital_accepted_recovery(product, monkeypatch, fault, caplog):
    import base64
    from test_paid_goods_worker import ITEM
    pricing = _press(f"v52:goods:{product['id']}")
    _fund(_quote_amount())
    confirm = _confirm_button(pricing)
    _press(confirm)
    now = _now()
    assert _order_status() == "accepted"
    monkeypatch.setattr(paid_goods, "_next_warning", 0.0)
    with monkeypatch.context() as env:
        if fault == "missing":
            env.delenv("BACKUP_ENCRYPTION_KEY")
        elif fault == "wrong":
            env.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(bytes(32)).decode())
        else:
            env.setattr(database, "v52_feature_available", lambda feature=None: False)
            assert public_reference("S", _select("SELECT order_id FROM payment_orders")[0]) in _press(confirm).text
        paid_goods.process_pending(clock=lambda: now)
        paid_goods.process_pending(clock=lambda: now + 1)
    assert ITEM not in caplog.text
    assert sum("Digital fulfillment backlog" in r.message for r in caplog.records) == int(fault != "closed")
    assert _order_status() == "accepted"
    if fault != "closed":
        assert _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == "operator_review"
        assert _capture_count() == 0
        assert tuple(_select("SELECT status,exposed_at FROM digital_inventory")) == ("reserved", None)
        assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='digital_goods'")[0] == 0
        paid_goods.process_pending(clock=lambda: now + 2)
        assert _capture_count() == 0
        return
    assert _capture_count() == 1
    assert _select("SELECT status FROM digital_inventory")[0] == "sold"
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='digital_goods'")[0] == 1


def test_escalated_purchase_requires_exact_normalized_readback_without_second_write(purchase_panel):
    import json
    from operation_service import unknown_policy
    from reconciliation_service import ReconciliationError, decision_binding, operator_decide

    purchase_panel.normalized_record = True
    purchase_panel.readback_changes = {"uuid": "wrong-synthetic-identity"}
    pricing = _press("v52:buy:20gb_30d")
    amount = _quote_amount()
    _fund(amount)
    _press(_confirm_button(pricing))
    now = _now() - 2
    paid_renewal.process_pending(clock=lambda: now)
    operation = _select("SELECT * FROM panel_operations WHERE kind='vpn_buy'")
    operation_id = operation["operation_id"]
    evidence = json.loads(_select("SELECT evidence_json FROM operation_attempts")[0])
    assert evidence["stage"] == "create_readback" and evidence["http_status"] == 200
    assert evidence["connection_mismatch"] is True
    assert "wrong-synthetic-identity" not in str(evidence)

    later = now + unknown_policy().escalate_after_seconds + 31
    paid_renewal.process_pending(clock=lambda: later)
    assert _state() == ("operator_review", "accepted", "needs_reconciliation")
    from radar_incidents import purchase_readback_detail
    from financial_service import read_wallet_display

    assert read_wallet_display(BOT, OWNER) == {"total": amount, "available": 0, "held": amount}
    with database.get_db() as conn:
        radar = purchase_readback_detail(conn, BOT, operation_id=operation_id)
        assert radar[1] == public_reference("S", operation["order_id"], conn=conn)
        assert radar[2]["connection_mismatch"] is True and radar[2]["http_status"] == 200
        assert purchase_readback_detail(conn, OTHER_BOT, operation_id=operation_id) is None
    assert _capture_count() == 0
    assert _select("SELECT state FROM financial_holds")[0] == "active"
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE event_key LIKE 'panel-operation:%:succeeded'")[0] == 0
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        args = dict(operation_id=operation_id, decision="requeue", now=later+1,
                    actor_id=ROOT, bot_id=BOT, chat_id=ROOT, chat_type="private")
        stamp = decision_binding(conn, **args)
        with pytest.raises((ReconciliationError, PermissionError)):
            operator_decide(conn, **{**args, "bot_id": OTHER_BOT}, **stamp, reason="Synthetic exact readback")
        with pytest.raises(PermissionError):
            operator_decide(conn, **{**args, "actor_id": OWNER, "chat_id": OWNER}, **stamp,
                            reason="Synthetic exact readback")
        operator_decide(conn, **args, **stamp, reason="Synthetic exact readback")

    purchase_panel.readback_changes = {}
    for offset in (1, 60, 120):
        paid_renewal.process_pending(clock=lambda: later + offset)
    assert _state() == ("complete", "completed", "succeeded")
    terminal = _select("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,))
    assert terminal["request_cipher"] == operation["request_cipher"]
    assert terminal["generation"] == operation["generation"]
    assert tuple(_select("SELECT owner_tg_id,enable FROM accounts WHERE id=?", (terminal["account_id"],))) == (OWNER, 1)
    assert _select("SELECT state FROM financial_holds")[0] == "captured"
    assert _capture_count() == purchase_panel.writes == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE event_key LIKE 'panel-operation:%:succeeded'")[0] == 1


def test_representative_renewal_charges_its_own_edge_and_preserves_customer(panel):
    from test_cp0166_auth_finance import EDGE1, EDGE2, REP2, REP2_TG, _tree
    from checkout_ui import public_reference

    with database.get_db() as conn:
        _tree(conn)
        conn.execute("UPDATE accounts SET seller_key=?,rep_id=? WHERE id=303", (f"rep:{REP2}", REP2))
        conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000 WHERE id IN (?,?)", (EDGE1, EDGE2))
    preview = _press(RENEW, actor=REP2_TG, role="rep")
    wallet = _press(_button(preview, "v52:wallet:"), actor=REP2_TG, role="rep")
    confirm = _button(wallet, "v52:ok:")
    assert "مجاز نیست" in _press(confirm, actor=OWNER).text
    page = _press(confirm, actor=REP2_TG, role="rep")
    order = _select("SELECT * FROM payment_orders")
    assert public_reference("S", order["order_id"]) in page.text
    assert (order["actor_tg_id"], order["merchant_key"], order["status"]) == (REP2_TG, "root", "accepted")
    paid_renewal.process_pending(clock=lambda: order["created_at"] + 3)
    paid_renewal.process_pending(clock=lambda: order["created_at"] + 4)
    assert _state() == ("complete", "completed", "succeeded")
    assert tuple(_select("SELECT owner_tg_id,rep_id,seller_key FROM accounts WHERE id=303")) == (
        OWNER, REP2, f"rep:{REP2}")
    assert _select("SELECT COUNT(*) FROM financial_holds WHERE source_key LIKE 'wallet:%'")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id=? AND ledger_scope='edge' AND transaction_type='debit'",
                   (order["order_id"],))[0] == 2
    assert panel.writes == 1


@pytest.mark.parametrize("desk", ["user", "rep"])
def test_rep_own_personal_wallet_never_becomes_edge(panel, desk):
    import json
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) "
                     "VALUES(205,'SELF','Test',?,'self',1)", (OWNER,))
        conn.execute("UPDATE bot_users SET role='rep',rep_id=205 WHERE telegram_id=?", (OWNER,))
        conn.execute("UPDATE accounts SET rep_id=NULL,seller_key='root' WHERE id=303")
    page = _press(RENEW, role=desk)
    scope = json.loads(_select("SELECT spec_json FROM quotes")[0])["spec"]["account_checkout"]
    assert scope["buyer_rep"] is None and scope["payer"] == scope["owner"] == OWNER
    import addon_checkout
    with database.get_db() as conn:
        assert addon_checkout._scope(conn, {"actor_tg_id": OWNER, "bot_id": BOT, "persona": desk}, 303)[1] == scope
    _fund(_quote_amount())
    preview = _press(_button(page, "v52:wallet:"), role=desk)
    _press(_button(preview, "v52:ok:"), role=desk)
    assert tuple(_select("SELECT source_key,amount_toman FROM financial_holds")) == (f"wallet:root:{OWNER}", _quote_amount())
    assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 1


def _healthy(panel):
    import time
    now = int(time.time())
    database.set_setting("reserve_lead_sec", 600)
    panel.client.update(totalGB=10*1024**3, traffic={"up": 8*1024**3, "down": 0},
                        expiryTime=(now+15*86400)*1000, enable=True)
    return now


def _cycle(now):
    import rep_bot
    return asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=SimpleNamespace(id=BOT)),
                                               now=now, reservations_only=True))


@pytest.mark.parametrize("trigger", ["time", "volume", "crash", "card"])
def test_reservation_from_dispatch_to_owner_notice(panel, monkeypatch, trigger):
    import paid_renewal_delivery
    from test_paid_renewal_worker import _approve_card
    from telegram.error import RetryAfter
    now = _healthy(panel)
    before = (panel.client["id"], panel.client["subId"])
    page = _press(RENEW)
    assert "رزرو اجباری" in page.text, page.text
    if trigger == "card":
        _approve_card(_press(_button(page, "v52:order:")))
        debits = 0
    else:
        _fund(_quote_amount()*2)
        confirm = _confirm_button(page)
        other = _confirm_button(_press(RENEW))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(_press, (confirm, other)))
        _press(confirm)
        debits = 1
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    assert _order_status() == "accepted" and _capture_count() == debits
    assert _select("SELECT COUNT(*) FROM reserved_packages WHERE status='pending' AND order_id IS NOT NULL")[0] == 1
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == 0
    card = _press("v52:account:303")
    assert "رزرو در انتظار" in card.text
    queue = _press(_button(card, "v52:account:reserved:"))
    assert "در انتظار (1)" in queue.text and queue.markup.inline_keyboard[0][0].callback_data == f"v52:rq:303:1:1:{_select('SELECT id FROM reserved_packages')[0]}"
    detail = _press(_button(queue, "v52:rq:303:1:1:"))
    assert "جزئیات رزرو" in detail.text and _button(detail,"v52:rq:303:1:1") == "v52:rq:303:1:1"
    assert database.cancel_reservation(_select("SELECT id FROM reserved_packages")[0], actor_id=ROOT) is None
    paid_renewal.process_pending(clock=lambda: now+2)
    panel.client["traffic"]["up"] = 10*1024**3-int(.15*1024**3)-1
    panel.client["expiryTime"] = (now+601)*1000
    _cycle(now)
    panel.client["enable"] = False
    panel.client["expiryTime"] = (now+120)*1000
    _cycle(now)
    assert panel.writes == panel.resets == 0
    panel.client["enable"] = True
    if trigger != "time":
        panel.client["expiryTime"] = (now+86400)*1000
        panel.client["traffic"]["up"] = 10*1024**3-100*1024**2
    if trigger == "crash":
        panel.interrupt = True
        with pytest.raises(ProcessInterrupted):
            _cycle(now)
        assert _order_status() == "accepted"
        panel.interrupt = False
        panel.client["subId"] = "wrong"
        _cycle(now+121)
        assert _order_status() == "accepted"
        panel.client["subId"] = before[1]
        _cycle(now+122)
    else:
        assert _cycle(now)["activated"] == 1
    _cycle(now+400)
    assert panel.writes == panel.resets == 1
    assert (panel.client["id"], panel.client["subId"]) == before
    assert panel.client["traffic"] == {"up": 0, "down": 0}
    assert panel.client["totalGB"] == 20*1024**3 and panel.client["expiryTime"] == (now+30*86400)*1000
    assert _capture_count() == debits and _order_status() == "completed"
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT status FROM reserved_packages")[0] == "activated"
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    messages = []
    async def send(**msg):
        assert msg["chat_id"] == OWNER
        messages.append(msg)
        if len(messages) == 1:
            raise RetryAfter(1)
        return SimpleNamespace(message_id=77)
    bot = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send)
    for offset in (500, 900, 1200):
        asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now+offset))
    assert len(messages) == 2 and "رزرو فعال" in messages[-1]["text"]
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state='sent' AND chat_id=?", (OWNER,))[0] == 1


def test_exempt_reservation_needs_bound_root_confirmation(panel):
    now = _healthy(panel)
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET owner_tg_id=?,is_personal_use=1,seller_key='root' WHERE id=303", (ROOT,))
    menu = _press("v52:renew:303", actor=ROOT, role="super_admin")
    assert any(b.callback_data == RENEW and "· 0 تومان" in b.text
               for line in menu.markup.inline_keyboard for b in line), menu.text
    page = _press(RENEW, actor=ROOT, role="super_admin")
    assert "رزرو" in page.text, page.text
    confirm = _button(page, "v52:ok:")
    _press(confirm)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    for _ in range(2):
        _press(confirm, actor=ROOT, role="super_admin")
    assert tuple(_select("SELECT payment_rail,status,amount_toman FROM payment_orders")) == ("exempt","accepted",0)
    assert _select("SELECT COUNT(*) FROM reserved_packages")[0] == 1
    assert _capture_count() == panel.writes == 0
    panel.client["expiryTime"] = (now+20)*1000
    assert _cycle(now)["activated"] == 1
    assert _order_status() == "completed" and _capture_count() == 0


def test_watchdog_runtime_and_threshold_validation(panel, monkeypatch):
    import rep_bot
    import runtime_workers
    _healthy(panel)
    for key, value in [("reserve_lead_sec", 299), ("reserve_trigger_gb", "nan"), ("watchdog_interval_sec", 601)]:
        with pytest.raises(ValueError):
            database.set_setting(key, value)
    assert database.get_setting("watchdog_interval_sec", cast_type=int) == 300
    app = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={})
    async def run():
        ctx = {"require_service_workers": True}
        with pytest.raises(ValueError):
            runtime_workers.require_watchdog(ctx)
        factories = [("watchdog", lambda: rep_bot.watchdog_worker(app, reservations_only=True))]
        state = runtime_workers.start(app, factories, stage_contract=True)
        try:
            assert runtime_workers.start(app, factories) is state and len(state["tasks"]) == 1
            for _ in range(100):
                await asyncio.sleep(.005)
                if "watchdog" in state["stages"]:
                    break
            runtime_workers.require_watchdog(ctx)
            assert app.bot_data["scheduler"]["watchdog_last_success_at"]
            assert runtime_workers.health(app)["watchdog"]["checks"]["watchdog"]["ok"]
            assert runtime_workers.workers_ready(app, ["watchdog"])
            state["stages"]["watchdog"] = (True, -99999)
            assert not runtime_workers.workers_ready(app, ["watchdog"])
            with pytest.raises(ValueError):
                runtime_workers.require_watchdog(ctx)
        finally:
            await runtime_workers.stop(app)
    asyncio.run(run())


@pytest.mark.parametrize("change", ["suspend", "foreign", "subscription", "missing", "hold", "blocked"])
def test_reservation_waits_on_changed_or_unverified_scope(panel, change, monkeypatch):
    now = _healthy(panel)
    page = _press(RENEW)
    _fund(_quote_amount())
    _press(_confirm_button(page))
    panel.client["expiryTime"] = (now+60)*1000
    if change == "suspend":
        import access_service
        monkeypatch.setattr(access_service, "connection_block", lambda *a, **kw: ("suspend", ROOT, BOT))
    elif change == "foreign":
        with database.get_db() as conn:
            conn.execute("UPDATE accounts SET owner_tg_id=102 WHERE id=303")
    elif change == "subscription":
        panel.client["subId"] = ""
    elif change == "missing":
        panel.client["traffic"] = {"up": 1}
    elif change == "hold":
        panel.client["expiryTime"] = -60000
    else:
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (OWNER,))
    _cycle(now)
    assert panel.writes == panel.resets == 0
    assert _order_status() == "accepted" and _capture_count() == 1
    assert _select("SELECT status FROM reserved_packages")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0

@pytest.mark.parametrize("partial", [False, True])
def test_reserve_timely_receipt_reviewed_after_deadline(panel, partial):
    from test_paid_renewal_worker import submit_receipt, create_confirmation, approve_order_receipt
    _healthy(panel)
    checkout = _press(_button(_press(RENEW), "v52:order:"))
    _press(_button(checkout, "v52:pay:"))
    order = _select("SELECT * FROM payment_orders")
    attempt = _select("SELECT attempt_id FROM payment_attempts")[0]
    later = order["expires_at"] + 40
    with database.get_db() as conn:
        receipt = submit_receipt(conn, attempt_id=attempt, actor_tg_id=OWNER, bot_id=BOT,
                                 amount_toman=order["amount_toman"]-int(partial),
                                 receipt_photo_id="offline-receipt", now=order["created_at"]+1)
        conn.execute("BEGIN IMMEDIATE")
        nonce = create_confirmation(conn, actor_tg_id=ROOT, bot_id=BOT, action="receipt.approve",
                                    target_type="receipt", target_id=receipt["receipt_id"],
                                    expected_revision=1, payload={}, now=later)
    with database.get_db() as conn:
        result = approve_order_receipt(conn, receipt_id=receipt["receipt_id"], reviewer_tg_id=ROOT,
                                       bot_id=BOT, nonce=nonce["nonce"], now=later+1)
    assert result["status"] == ("exception" if partial else "accepted")
    assert _select("SELECT COUNT(*) FROM reserved_packages WHERE status='pending'")[0] == int(not partial)
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == 0
    assert _capture_count() == panel.writes == 0


def test_reserve_rep_dedicated_scope_owner_notice(panel):
    from test_cp0166_auth_finance import EDGE1, EDGE2, REP2, REP2_TG, _tree
    from crypto_store import encrypt_secret
    now = _healthy(panel)
    with database.get_db() as conn:
        _tree(conn)
        conn.execute("UPDATE accounts SET seller_key=?,rep_id=? WHERE id=303", (f"rep:{REP2}", REP2))
        conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000 WHERE id IN (?,?)", (EDGE1, EDGE2))
        conn.execute("UPDATE bot_registry SET rep_id=?,token_cipher=? WHERE bot_id=?",
                     (REP2, encrypt_secret("dedicated-offline", "hstagent/columns/v1"), OTHER_BOT))
    kwargs = dict(actor=REP2_TG, role="rep", bot=OTHER_BOT)
    page = _press(RENEW, **kwargs)
    confirm = _button(_press(_button(page, "v52:wallet:"), **kwargs), "v52:ok:")
    _press(confirm, actor=REP2_TG, role="rep", bot=BOT)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    _press(confirm, **kwargs)
    assert _order_status() == "accepted" and panel.writes == 0
    panel.client["expiryTime"] = (now+120)*1000
    assert _cycle(now)["activated"] == 1
    assert tuple(_select("SELECT bot_id,actor_tg_id FROM panel_operations")) == (OTHER_BOT, REP2_TG)
    assert tuple(_select("SELECT bot_id,chat_id FROM delivery_outbox WHERE event_key LIKE '%:reservation_owner'")) == (OTHER_BOT, OWNER)
    assert _select("SELECT COUNT(*) FROM financial_holds WHERE source_key LIKE 'wallet:%'")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_holds WHERE state='captured'")[0] == 2

def test_reservation_manual_checks_scope_threshold_and_locks(panel):
    import reservation_dispatch
    now = _healthy(panel)
    page = _press(RENEW)
    _fund(_quote_amount())
    _press(_confirm_button(page))
    rid = _select("SELECT id FROM reserved_packages")[0]
    ctx = dict(actor_tg_id=ROOT, chat_id=ROOT, chat_type="private", bot_id=BOT)
    for change in (dict(bot_id=OTHER_BOT), dict(chat_type="group"), dict(actor_tg_id=OWNER, chat_id=OWNER)):
        with pytest.raises(PermissionError):
            asyncio.run(reservation_dispatch.activate_manual(rid, {**ctx, **change}))
    assert asyncio.run(reservation_dispatch.activate_manual(rid, ctx))["state"] == "waiting"
    assert panel.writes == 0
    panel.client["expiryTime"] = (now+120)*1000
    assert asyncio.run(reservation_dispatch.activate_manual(rid, ctx))["state"] == "success"
    _cycle(now+301)
    assert panel.writes == _capture_count() == 1 and _order_status() == "completed"


def test_watchdog_knobs_are_independent_and_validated(panel):
    import reservation_service
    _healthy(panel)
    for key, value in (("reserve_lead_sec", 299), ("reserve_trigger_gb", "NaN"), ("watchdog_interval_sec", 601)):
        with pytest.raises(ValueError):
            database.set_setting(key, value)
    with database.get_db() as conn:
        assert reservation_service.thresholds(conn) == (int(.15*1024**3), 600, 300)
    database.set_setting("watchdog_interval_sec", 120)
    database.set_setting("reserve_lead_sec", 120)
    database.set_setting("reserve_trigger_gb", "0.25")
    with database.get_db() as conn:
        assert reservation_service.thresholds(conn) == (256*1024**2, 120, 120)


@pytest.mark.parametrize("rail", ["wallet", "card", "exempt", "edge", "mixed"])
def test_cancel_accepted_reservation(panel, rail):
    from test_paid_renewal_worker import _approve_card
    from test_cp0166_auth_finance import EDGE1, EDGE2, REP1, REP2, REP2_TG, _tree
    _healthy(panel)
    kwargs = {}
    with database.get_db() as conn:
        if rail == "exempt":
            conn.execute("UPDATE accounts SET owner_tg_id=?,is_personal_use=1,seller_key='root' WHERE id=303", (ROOT,))
            kwargs = dict(actor=ROOT, role="super_admin")
        if rail in ("edge","mixed"):
            _tree(conn)
            conn.execute("UPDATE accounts SET seller_key=?,rep_id=? WHERE id=303", (f"rep:{REP2}", REP2))
            conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000 WHERE id IN (?,?)", (EDGE1, EDGE2))
            if rail == "mixed":
                conn.execute("UPDATE rep_edges SET billing_mode='prepaid_wallet' WHERE id=?", (EDGE2,))
                post_entry(conn, rep_id=REP2, user_id=None, transaction_type="credit", amount=200000,
                           balance_after=-200000, description="fixture", actor_id=ROOT, business_key="fixture:prepaid",
                           merchant_key=f"rep:{REP1}", ledger_scope="edge", edge_id=EDGE2)
                from financial_service import _sync_projection_cache
                _sync_projection_cache(conn, ledger_scope="edge", merchant_key=f"rep:{REP1}", edge_id=EDGE2)
            kwargs = dict(actor=REP2_TG, role="rep")
    page = _press(RENEW, **kwargs)
    amount = _quote_amount()
    if rail == "card":
        _approve_card(_press(_button(page, "v52:order:")))
    elif rail == "exempt":
        _press(_button(page, "v52:ok:"), **kwargs)
    else:
        if rail == "wallet":
            _fund(amount)
        _press(_button(_press(_button(page, "v52:wallet:"), **kwargs), "v52:ok:"), **kwargs)
    assert _order_status() == "accepted"
    card = _press("v52:account:303", **kwargs)
    queue = _press(_button(card,"v52:account:reserved:"), **kwargs)
    detail = _press(_button(queue,"v52:rq:303:1:1:"), **kwargs)
    if rail == "wallet":
        declined = _press(_button(detail, "v52:cancelres:"))
        back = _press(_button(declined, "v52:no:"))
        assert _button(back, "v52:rq:303:1:1:") == _button(queue,"v52:rq:303:1:1:")
        with database.get_db() as conn:
            for i in range(304,313):
                conn.execute("INSERT INTO accounts(id,account_code,email,owner_tg_id,panel_id,seller_key) VALUES(?,?,?,?,9,'root')",
                             (i, str(i), f"{i}@example.invalid", OWNER if i < 312 else 102))
                conn.execute("INSERT INTO reserved_packages(account_id,account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id)"
                             " VALUES(?,?,?,'test','Second',20,30,0,?)", (i,str(i),f"{i}@example.invalid",OWNER))
        listing = _press("v52:rq:u:2:1")
        assert "در انتظار (9)" in listing.text and "312" not in listing.text
        last = _press(_button(listing, "v52:rq:u:2:2"))
        assert "311" in last.text and _button(last, "user:services:2")
        assert "در انتظار (1)" in _press("v52:rq:303:1:1").text
        other = _button(last,"v52:rq:u:2:2:")
        assert "Second" not in _press(other.replace(":u:", ":303:")).text
        assert "Second" not in _press(other, actor=102).text
    preview = _press(_button(detail, "v52:cancelres:"), **kwargs)
    ok = _button(preview, "v52:ok:")
    _press(ok, actor=102)
    _press(ok, bot=OTHER_BOT, **kwargs)
    assert _order_status() == "accepted"
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: _press(ok, **kwargs), range(2)))
    assert _order_status() == ("cancelled" if rail == "exempt" else "closed_refunded")
    assert _select("SELECT status FROM reserved_packages")[0] == "cancelled"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE reversal_of IS NOT NULL")[0] == {"mixed":2,"edge":2,"wallet":1}.get(rail,0)
    if rail in ("wallet", "card"):
        assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?", (OWNER,))[0] == amount
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE event_key LIKE 'reservation-cancel:%'")[0] == (2 if rail in ("edge","mixed") else 1)
    if rail in ("edge","mixed"):
        assert _select("SELECT debt_toman FROM rep_edges WHERE id=?", (EDGE1,))[0] == 0
        assert _select("SELECT debt_toman FROM rep_edges WHERE id=?", (EDGE2,))[0] == (-200000 if rail == "mixed" else 0)
    assert panel.writes == 0

@pytest.mark.parametrize("block", ["claim", "unknown", "source", "replay", "abort", "stale", "race"])
def test_cancel_reserve_conflict(panel, block):
    import reservation_service
    now = _healthy(panel)
    page = _press(RENEW)
    _fund(_quote_amount())
    _press(_confirm_button(page))
    rid = _select("SELECT id FROM reserved_packages")[0]
    ok = _button(_press(f"v52:cancelres:{rid}"), "v52:ok:")
    if block == "race":
        from threading import Barrier
        barrier = Barrier(2)
        def compete(cancel):
            barrier.wait()
            if cancel:
                return _press(ok)
            with database.get_db() as conn:
                return reservation_service.prepare_activation(conn, 303, rid, now=now)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claim, _ = pool.map(compete, (False, True))
        assert _order_status() == ("accepted" if claim else "closed_refunded")
        assert _select("SELECT COUNT(*) FROM financial_ledger WHERE reversal_of IS NOT NULL")[0] == int(not claim)
        assert panel.writes == 0
        return
    if block == "stale":
        with database.get_db() as conn:
            conn.execute("UPDATE accounts SET acl_revision=acl_revision+1 WHERE id=303")
    elif block == "claim":
        with database.get_db() as conn:
            assert reservation_service.prepare_activation(conn, 303, rid, now=now)
    elif block == "unknown":
        panel.client["expiryTime"] = (now+120)*1000
        panel.interrupt = True
        with pytest.raises(ProcessInterrupted):
            _cycle(now)
    elif block == "source":
        with database.get_db() as conn:
            conn.execute("UPDATE financial_holds SET captured_ledger_id=NULL")
    elif block == "abort":
        with database.get_db() as conn:
            conn.execute("CREATE TRIGGER fail_notice BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'failure'); END")
    else:
        import paid_renewal_delivery
        _press(ok)
        with database.get_db() as conn:
            assert not reservation_service.prepare_activation(conn, 303, rid, now=now)
        sent = []
        async def send(**msg):
            sent.append(msg)
            return SimpleNamespace(message_id=50)
        bot = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send)
        for n in (100, 200):
            asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now+n))
        assert len(sent) == 1 and "لغو شد" in sent[0]["text"] and sent[0]["chat_id"] == OWNER
        return
    before = panel.writes
    _press(ok)
    assert panel.writes == before and _order_status() == "accepted"
    assert _select("SELECT status FROM reserved_packages")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE reversal_of IS NOT NULL")[0] == 0
    assert _select("SELECT consumed_at FROM action_confirmations WHERE action='reservation.cancel'")[0] is None


def test_cancel_customer_card_reverses_both_edges_in_issuing_bot(panel):
    from test_cp0166_auth_finance import _tree, _card, REP2, EDGE1, EDGE2
    from test_paid_renewal_worker import _approve_card
    from crypto_store import encrypt_secret
    _healthy(panel)
    merchant = f"rep:{REP2}"
    with database.get_db() as conn:
        _tree(conn)
        _card(conn, 42, merchant)
        conn.execute("UPDATE accounts SET seller_key=?,rep_id=? WHERE id=303", (merchant, REP2))
        conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000 WHERE id IN (?,?)", (EDGE1, EDGE2))
        conn.execute("UPDATE bot_registry SET rep_id=?,token_cipher=? WHERE bot_id=?",
                     (REP2, encrypt_secret("dedicated-offline", "hstagent/columns/v1"), OTHER_BOT))
    page = _press(RENEW, bot=OTHER_BOT)
    _approve_card(_press(_button(page, "v52:order:"), bot=OTHER_BOT), bot=OTHER_BOT)
    assert _order_status() == "accepted"
    card = _press("v52:account:303", bot=OTHER_BOT)
    queue = _press(_button(card,"v52:account:reserved:"), bot=OTHER_BOT)
    detail = _press(_button(queue,"v52:rq:303:1:1:"), bot=OTHER_BOT)
    ok = _button(_press(_button(detail, "v52:cancelres:"), bot=OTHER_BOT), "v52:ok:")
    _press(ok, bot=BOT)
    assert _order_status() == "accepted"
    _press(ok, bot=OTHER_BOT)
    assert _order_status() == "closed_refunded"
    assert _select("SELECT balance_toman FROM merchant_wallets WHERE merchant_key=? AND user_tg_id=?", (merchant, OWNER))[0] == _quote_amount()
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE reversal_of IS NOT NULL AND ledger_scope='edge'")[0] == 2
    assert _select("SELECT COUNT(*) FROM rep_edges WHERE id IN (?,?) AND debt_toman=0", (EDGE1, EDGE2))[0] == 2
    assert panel.writes == 0


@pytest.mark.parametrize("reserve", [True, False])
@pytest.mark.parametrize("version", ["3.13.0", "v3.13.5"])
def test_first_usage_reset(panel, reserve, version):
    panel.version = version
    now = _healthy(panel)
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET start_policy='first_usage'")
    if not reserve:
        panel.client["expiryTime"] = (now+120)*1000
    page = _press(RENEW)
    assert "اولین مصرف" in page.text, page.text
    _fund(_quote_amount()*2)
    _press(_confirm_button(page))
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET start_policy='immediate',days=90")
    if reserve:
        assert _select("SELECT on_first_connect FROM reserved_packages")[0] == 1
        panel.client["expiryTime"] = (now+120)*1000
        _cycle(now)
    else:
        paid_renewal.process_pending(clock=lambda: now+1)
    assert panel.client["expiryTime"] == -30 * 86400000
    assert _order_status() == "completed" and _capture_count() == 1


def test_first_usage_version_changed_before_payment(panel):
    _healthy(panel)
    database.update_plan_specs("20gb_30d", "Delayed", 20, 30, start_policy="first_usage")
    page = _press(RENEW)
    _fund(_quote_amount()*2)
    confirm = _confirm_button(page)
    panel.version = "unknown"
    _press(confirm)
    _press(_button(page, "v52:order:"))
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    assert _capture_count() == panel.writes == panel.resets == 0


@pytest.mark.parametrize("level,tier", [(0,"normal"), (0,"vip"), (1,"silver"), (2,"gold"), (3,"custom")])
def test_renewal_tier_menu_quote_debit(panel, level, tier):
    from test_cp0166_auth_finance import REP1, REP1_TG, REP2, REP2_TG, _tree
    from tier_service import set_tier_plan_price
    rep = {1: REP1, 2: REP2}.get(level)
    actor = {0: OWNER, 1: REP1_TG, 2: REP2_TG, 3: ROOT}[level]
    role = "rep" if rep else "super_admin" if actor == ROOT else "user"
    scope = "rep" if rep else "end_user"
    with database.get_db() as conn:
        database.ensure_tier_plan_prices_table(conn)
        if rep:
            _tree(conn)
            conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000")
            conn.execute("UPDATE representatives SET tier=? WHERE id=?", (tier,rep))
            conn.execute("UPDATE bot_users SET assigned_rep_id=? WHERE telegram_id=?", (rep,OWNER))
            conn.execute("UPDATE accounts SET seller_key=?,rep_id=? WHERE id=303", (f"rep:{rep}",rep))
        else:
            conn.execute("UPDATE bot_users SET tier=? WHERE telegram_id=?", (tier,OWNER))
            post_entry(conn, rep_id=None, user_id=actor, transaction_type="credit", amount=200000,
                       balance_after=200000, description="Offline", actor_id=ROOT,
                       business_key=f"fixture-wallet:root:{actor}", merchant_key="root", ledger_scope="wallet")
        conn.execute("UPDATE pricing_plans SET is_quick=1 WHERE plan_code='20gb_30d'")
        conn.execute("INSERT INTO tier_policies(actor_type,tier_code,title_fa,rank,discount_bps) "
                     "VALUES(?,?,'Fixture',0,1500) ON CONFLICT(actor_type,tier_code) DO UPDATE SET discount_bps=1500",
                     (scope,tier))
        set_tier_plan_price(conn, scope, tier, "20gb_30d", 166777)
    def press(cb):
        return _press(cb, actor=actor, role=role)
    menu = press("v52:renew:303")
    choice = next(b for row in menu.markup.inline_keyboard for b in row if b.callback_data == RENEW)
    assert "166,777" in choice.text
    preview = press(choice.callback_data)
    assert "166,777" in preview.text and _quote_amount() == 166777
    press(_button(press(_button(preview, "v52:wallet:")), "v52:ok:"))
    order = _select("SELECT * FROM payment_orders")
    assert order["actor_tg_id"] == actor and order["amount_toman"] == 166777
    paid_renewal.process_pending(clock=lambda: order["created_at"] + 1)
    assert _order_status() == "completed"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE transaction_type='debit' "
                   "AND order_id=? AND amount=166777 AND ledger_scope=?",
                   (order["order_id"], "edge" if rep else "wallet"))[0] == 1
