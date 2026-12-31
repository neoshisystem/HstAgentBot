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
