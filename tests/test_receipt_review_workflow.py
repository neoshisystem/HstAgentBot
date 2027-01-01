"""Review receipts through callback, amount evidence and durable card copies."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import database
import payment_service
import receipt_review
import receipt_cards
import receipt_notifications
import rep_bot
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _select, db
from test_paid_renewal_worker import panel
from test_v52_receipts import _new_attempt
from test_user_callback_routing import make_update, patch_role


def _receipt(*, actor=OWNER, amount=200, photo="fixture-receipt"):
    now = int(time.time())
    order, attempt = _new_attempt(database, actor=actor, bot=BOT, merchant="root", card_id=1, now=now)
    with database.get_db() as conn:
        receipt = payment_service.submit_receipt(conn, attempt_id=attempt["attempt_id"], actor_tg_id=actor,
            bot_id=BOT, amount_toman=amount, receipt_photo_id=photo, now=now)
    return receipt["receipt_id"], order, attempt


def _nonce(receipt_id, action="approve", **options):
    return receipt_review.preview(receipt_id, ROOT, BOT, action, **options)["nonce"]


def _confirm(receipt_id, **options):
    return receipt_review.confirm(_nonce(receipt_id, **options), ROOT, BOT)


def test_callback_issues_one_use_decision_and_uses_the_order_service(panel, monkeypatch):
    receipt_id, order, _ = _receipt()
    patch_role(monkeypatch, "super_admin")
    update, query, _ = make_update(f"admin_approve_rcp_{receipt_id}", role="super_admin", user_id=ROOT)
    ctx = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"
    markup = query.edits[-1][1]["reply_markup"]
    confirm = markup.inline_keyboard[0][0].callback_data
    assert confirm.startswith("rreview:") and len(confirm.encode()) <= 64
    query.data = confirm
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT status FROM payment_orders WHERE order_id=?", (order["order_id"],))[0] == "accepted"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1


def test_confirm_is_bound_to_reviewer_and_bot(panel):
    receipt_id, _, _ = _receipt()
    nonce = _nonce(receipt_id)
    with pytest.raises(PermissionError):
        receipt_review.confirm(nonce, ROOT, OTHER_BOT)
    with pytest.raises(PermissionError):
        receipt_review.confirm(nonce, 102, BOT)
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (nonce,))[0] is None


def test_audit_failure_rolls_back_money_status_and_nonce(panel):
    receipt_id, order, _ = _receipt()
    nonce = _nonce(receipt_id)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs "
                     "BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception, match="audit event"):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (nonce,))[0] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_audit")
    receipt_review.confirm(nonce, ROOT, BOT)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1


def test_reject_after_expiry_uses_order_service(panel, monkeypatch):
    receipt_id, order, attempt = _receipt()
    now = order["expires_at"] + 1
    monkeypatch.setattr(receipt_review, "time", SimpleNamespace(time=lambda: now))
    receipt, result = _confirm(receipt_id, action="reject")
    assert receipt["status"] == "rejected"
    assert _select("SELECT status FROM payment_orders WHERE order_id=?", (order["order_id"],))[0] == "expired"
    assert _select("SELECT state FROM payment_attempts WHERE attempt_id=?", (attempt["attempt_id"],))[0] == "failed"


def test_open_attempt_reserves_card_capacity_against_concurrent_attempt(panel):
    # CP0166 SVC-37: an open attempt reserves daily card capacity, so the
    # second 200 attempt cannot be promised the same remaining 300 limit.
    with database.get_db() as conn:
        conn.execute("UPDATE bank_cards SET daily_limit_toman=300 WHERE id=1")
    first, a = _new_attempt(database, actor=OWNER, bot=BOT, merchant="root", card_id=1, now=int(time.time()))
    with pytest.raises(payment_service.NoEligibleCard):
        _new_attempt(database, actor=102, bot=BOT, merchant="root", card_id=1, now=int(time.time()))
    with database.get_db() as conn:
        payment_service.submit_receipt(conn, attempt_id=a["attempt_id"], actor_tg_id=OWNER,
            bot_id=BOT, amount_toman=200, receipt_photo_id=f"photo-{OWNER}", now=int(time.time()))
    assert _select("SELECT COUNT(*) FROM payment_receipts")[0] == 1
    assert _select("SELECT status FROM payment_orders WHERE order_id=?", (first["order_id"],))[0] == "pending_review"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


@pytest.mark.parametrize("verified", [150, 200, 250])
def test_amount_exception_has_a_bounded_bank_evidence_resolution(panel, verified):
    receipt_id, order, _ = _receipt(amount=150)
    _, result = _confirm(receipt_id)
    assert result["status"] == "exception"
    if verified != 200:
        before = _snapshot()
        with pytest.raises(ValueError):
            _confirm(receipt_id, verified_amount=verified, bank_evidence="BANK-FIXTURE-REFERENCE",
                     destination_suffix="1111")
        assert before == _snapshot()
        return
    receipt, result = _confirm(receipt_id, verified_amount=verified, bank_evidence="BANK-FIXTURE-REFERENCE",
                               destination_suffix="1111")
    assert receipt["status"] == "approved"
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?", (OWNER,))[0] == verified
    expected = "accepted"
    assert _select("SELECT status FROM payment_orders WHERE order_id=?", (order["order_id"],))[0] == expected
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='payment_amount_exception'")[0] == "complete"


def test_bank_reference_is_unique_independently_of_the_receipt_image(panel):
    first, _, _ = _receipt(amount=150)
    _confirm(first)
    _confirm(first, verified_amount=200, destination_suffix="1111", bank_evidence="BANK-SAME-REFERENCE")
    second, _, _ = _receipt(actor=102, photo="fixture-receipt")
    nonce = _nonce(second, verified_amount=200, destination_suffix="1111", bank_evidence="bank-same-reference")
    before = _snapshot()
    with pytest.raises(payment_service.ReviewConflict, match="duplicate"):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert before == _snapshot()
    assert _select("SELECT status FROM payment_receipts WHERE id=?", (second,))[0] == "pending"
    _confirm(second, verified_amount=200, destination_suffix="1111", bank_evidence="BANK-INDEPENDENT-REFERENCE")
    assert _select("SELECT status FROM payment_receipts WHERE id=?", (second,))[0] == "approved"


def test_all_recorded_card_copies_are_refreshed_and_failed_edit_is_retried(panel):
    receipt_id, _, _ = _receipt()
    bot = SimpleNamespace(id=BOT, edit_message_caption=AsyncMock(), edit_message_text=AsyncMock())
    for chat, message, photo in ((ROOT, 31, True), (-1009000, 32, False)):
        receipt_cards.track(bot, receipt_id, SimpleNamespace(message_id=message, chat_id=chat), is_photo=photo)
    _confirm(receipt_id)
    bot.edit_message_text.side_effect = RuntimeError("fixture no permission")
    asyncio.run(receipt_cards.refresh(bot))
    assert _select("SELECT COUNT(*) FROM receipt_message_copies WHERE displayed_status='approved'")[0] == 1
    bot.edit_message_text.side_effect = None
    asyncio.run(receipt_cards.refresh(bot))
    assert bot.edit_message_caption.await_count == 1
    assert bot.edit_message_text.await_count == 2
    assert _select("SELECT COUNT(*) FROM receipt_message_copies WHERE displayed_status='approved'")[0] == 2
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1


def test_delivery_records_the_photo_copy_with_its_issuing_bot(panel):
    receipt_id, _, _ = _receipt()
    bot = SimpleNamespace(id=BOT, send_photo=AsyncMock(return_value=SimpleNamespace(message_id=45, chat_id=-1009000)))
    receipt = database.get_payment_receipt(receipt_id)
    item = dict(receipt, receipt_id=receipt_id)
    asyncio.run(receipt_notifications._send_card(bot, item, (-1009000, 77)))
    assert tuple(_select("SELECT receipt_id,bot_id,chat_id,message_id FROM receipt_message_copies")) == (
        receipt_id, BOT, -1009000, 45,
    )


def test_failed_card_edits_do_not_starve_later_copies(panel):
    receipt_id, _, _ = _receipt()
    bot = SimpleNamespace(id=BOT, edit_message_text=AsyncMock(side_effect=RuntimeError("fixture no permission")))
    for message_id in range(1, 4):
        receipt_cards.track(bot, receipt_id, SimpleNamespace(message_id=message_id, chat_id=ROOT), is_photo=False)
    _confirm(receipt_id)
    for _ in range(3):
        asyncio.run(receipt_cards.refresh(bot, limit=1))
    assert [call.kwargs["message_id"] for call in bot.edit_message_text.await_args_list] == [1, 2, 3]


def test_amount_resolution_form_works_from_the_admin_text_entry(panel, monkeypatch):
    import admin_panel
    receipt_id, _, _ = _receipt(amount=150)
    _confirm(receipt_id)
    patch_role(monkeypatch, "super_admin")
    update, query, message = make_update(f"admin_resolve_rcp_{receipt_id}", role="super_admin", user_id=ROOT)
    ctx = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert ctx.user_data["admin_state"]["ts"] > 0
    message.text = "200 BANK-TEXT-REFERENCE"
    assert asyncio.run(admin_panel.process_admin_text_input(update, ctx))
    assert _select("SELECT COUNT(*) FROM receipt_bank_evidence")[0] == 0
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"
    message.text = "200 1111 BANK-TEXT-REFERENCE"
    assert asyncio.run(admin_panel.process_admin_text_input(update, ctx))
    query.data = message.replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    assert query.data.startswith("rreview:") and "BANK-TEXT-REFERENCE" not in str(message.replies)
    asyncio.run(rep_bot.handle_callback(update, ctx))
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
    assert "BANK-TEXT-REFERENCE" not in str(_snapshot())
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"


def test_reject_expired_purchase_releases_its_capacity(panel, monkeypatch):
    from test_v52_review import _create_attempt
    now = int(time.time())
    order = _create_attempt(database, actor=OWNER, bot=BOT, merchant="root", purpose="vpn_buy",
                            amount=200, now=now, panel={"panel_id":9,"active_count":0,"snapshot_at":now})
    with database.get_db() as conn:
        attempt = payment_service.create_card_attempt(conn, order_id=order["order_id"],
                                                       actor_tg_id=OWNER, bot_id=BOT, now=now)
        receipt = payment_service.submit_receipt(conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER,
                                                 bot_id=BOT, amount_toman=200, receipt_photo_id="purchase-photo", now=now)
    monkeypatch.setattr(receipt_review, "time", SimpleNamespace(time=lambda: order["expires_at"]+1))
    _confirm(receipt["receipt_id"], action="reject")
    assert _select("SELECT state FROM capacity_reservations")[0] == "released"


@pytest.mark.parametrize("late", [False, True])
def test_reject_amount_exception_finishes_review_and_order(panel, monkeypatch, late):
    receipt_id, order, _ = _receipt(amount=150)
    _confirm(receipt_id)
    if late:
        monkeypatch.setattr(receipt_review, "time", SimpleNamespace(time=lambda: order["expires_at"]+1))
    receipt, _ = _confirm(receipt_id, action="reject")
    assert receipt["status"] == "rejected"
    assert _select("SELECT status FROM payment_orders")[0] == ("expired" if late else "awaiting_payment")
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='payment_amount_exception'")[0] == "complete"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


def test_bank_resolution_audit_failure_rolls_back_evidence_and_money(panel):
    receipt_id, _, _ = _receipt(amount=150)
    _confirm(receipt_id)
    nonce = _nonce(receipt_id, verified_amount=200, bank_evidence="BANK-ROLLBACK-REFERENCE", destination_suffix="1111")
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs "
                     "BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception, match="audit event"):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert _select("SELECT COUNT(*) FROM receipt_bank_evidence")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT amount_toman FROM payment_receipts")[0] == 150
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (nonce,))[0] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_audit")
    receipt_review.confirm(nonce, ROOT, BOT)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1


def test_timely_purchase_bank_resolution_after_expiry_fulfills(panel, monkeypatch):
    from test_v52_review import _create_attempt
    now = int(time.time())
    order = _create_attempt(database, actor=OWNER, bot=BOT, merchant="root", purpose="vpn_buy",
                            amount=200, now=now, panel={"panel_id":9,"active_count":0,"snapshot_at":now})
    with database.get_db() as conn:
        attempt = payment_service.create_card_attempt(conn, order_id=order["order_id"],
                                                       actor_tg_id=OWNER, bot_id=BOT, now=now)
        receipt = payment_service.submit_receipt(conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER,
                                                 bot_id=BOT, amount_toman=150, receipt_photo_id="late-proof", now=now)
    _confirm(receipt["receipt_id"])
    monkeypatch.setattr(receipt_review, "time", SimpleNamespace(time=lambda: order["expires_at"]+1))
    _, result = _confirm(receipt["receipt_id"], verified_amount=200, destination_suffix="1111", bank_evidence="BANK-LATE-PURCHASE")
    # CP0166 SVC-28: timeliness is receipt submission, not review time; the
    # timely receipt fulfills instead of refunding to the wallet.
    assert result["status"] == "accepted" and result["wallet_credit"] == 0
    assert _select("SELECT state FROM capacity_reservations")[0] == "active"
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?", (OWNER,))[0] == 0
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == 1


def test_reject_button_uses_the_confirmation_callback(panel, monkeypatch):
    receipt_id, _, _ = _receipt()
    patch_role(monkeypatch, "super_admin")
    update, query, _ = make_update(f"admin_reject_rcp_{receipt_id}", role="super_admin", user_id=ROOT)
    ctx = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    query.data = query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT status FROM payment_receipts")[0] == "rejected"
    assert _select("SELECT status FROM payment_orders")[0] == "awaiting_payment"


def test_card_edit_failure_does_not_report_the_committed_decision_as_failed(panel, monkeypatch):
    import message_edit
    receipt_id, _, _ = _receipt()
    query = SimpleNamespace(data="rreview:"+_nonce(receipt_id), answer=AsyncMock())
    monkeypatch.setattr(message_edit, "update_body", AsyncMock(side_effect=RuntimeError("fixture edit failure")))
    asyncio.run(receipt_review.handle_callback(query, SimpleNamespace(id=ROOT),
                SimpleNamespace(id=BOT), SimpleNamespace(user_data={})))
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"
    query.answer.assert_awaited_once_with("تصمیم ثبت شد.")


@pytest.mark.parametrize("seller", ["root", "rep:202"])
def test_late_purchase_credits_only_its_seller_wallet_once(panel, monkeypatch, seller):
    from test_v52_review import _create_attempt
    from order_service import expire_unpaid_orders
    bot = BOT if seller == "root" else OTHER_BOT
    now = int(time.time())
    if seller != "root":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (bot,))
            conn.execute("UPDATE bank_cards SET merchant_key=? WHERE id=1", (seller,))
    order = _create_attempt(database, actor=OWNER, bot=bot, merchant=seller, purpose="vpn_buy",
                            amount=200, now=now, panel={"panel_id":9,"active_count":0,"snapshot_at":now})
    with database.get_db() as conn:
        # An attempt created near invoice expiry is still live when the invoice expires.
        attempt = payment_service.create_card_attempt(conn, order_id=order["order_id"], actor_tg_id=OWNER, bot_id=bot, now=now+1500)
        expire_unpaid_orders(conn, now=order["expires_at"]+1)
        receipt = payment_service.submit_receipt(conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER,
                        bot_id=bot, amount_toman=200, receipt_photo_id="late-purchase-proof", now=order["expires_at"]+2)
    monkeypatch.setattr(receipt_review, "time", SimpleNamespace(time=lambda: order["expires_at"]+3))
    nonce = receipt_review.preview(receipt["receipt_id"], ROOT, bot, "approve")["nonce"]
    _, result = receipt_review.confirm(nonce, ROOT, bot)
    assert result["status"] == "closed_refunded" and result["wallet_credit"] == 200
    assert _select("SELECT status FROM payment_orders")[0] == "closed_refunded"
    assert _select("SELECT state FROM capacity_reservations")[0] == "released"
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE job_key LIKE 'fulfill:%'")[0] == 0
    assert tuple(_select("SELECT merchant_key,user_id,amount FROM financial_ledger")) == (seller, OWNER, 200)
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?", (OWNER,))[0] == (200 if seller == "root" else 0)
    if seller != "root":
        assert _select("SELECT balance_toman FROM merchant_wallets WHERE merchant_key=? AND user_tg_id=?", (seller, OWNER))[0] == 200
    with pytest.raises(payment_service.ReviewConflict):
        receipt_review.confirm(nonce, ROOT, bot)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1


def test_payer_cannot_review_own_receipt(panel):
    receipt_id, _, _ = _receipt()
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET role='admin' WHERE telegram_id=?", (OWNER,))
    with pytest.raises(PermissionError):
        receipt_review.preview(receipt_id, OWNER, BOT, "approve")
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"
    assert _select("SELECT count(*) FROM financial_ledger")[0] == 0


@pytest.mark.parametrize("reviewer,evidence", [(102, "BANK-FIXTURE-OVERRIDE"), (ROOT, "--------")])
def test_unverified_amount_cannot_consume_confirmation_or_credit(panel, reviewer, evidence):
    receipt_id, _, _ = _receipt(amount=150)
    _confirm(receipt_id)
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET role='admin' WHERE telegram_id=?", (reviewer,))
    before = _snapshot()
    with pytest.raises((PermissionError, ValueError)):
        receipt_review.preview(receipt_id, reviewer, BOT, "approve",
                               verified_amount=200, bank_evidence=evidence, destination_suffix="1111")
    with database.get_db() as conn:
        assert list(conn.iterdump()) == before


def _snapshot():
    with database.get_db() as conn:
        return list(conn.iterdump())


def test_free_text_cannot_authorize_reconciliation(panel):
    rid, _, _ = _receipt(amount=150)
    _confirm(rid)
    before = _snapshot()
    with pytest.raises((ValueError, PermissionError)):
        _confirm(rid, verified_amount=200, bank_evidence="BANK-UNBOUND-REFERENCE")
    assert before == _snapshot()


@pytest.mark.parametrize("change", [
    "UPDATE bank_cards SET daily_limit_toman=199",
    "UPDATE payment_receipts SET merchant_key='rep:202'",
    "UPDATE bank_cards SET merchant_key='rep:202'",
])
def test_commit_rechecks_scope_and_limit(panel, change):
    rid, _, _ = _receipt()
    nonce = _nonce(rid)
    with database.get_db() as conn:
        conn.execute(change)
    before = _snapshot()
    with pytest.raises((ValueError, PermissionError)):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert before == _snapshot()


@pytest.mark.parametrize("change", ["expiry", "demotion", "revision"])
def test_stale_manual_decision_leaves_no_trace(panel, change):
    rid, _, _ = _receipt()
    database.ensure_bot_user(982, role="admin")
    nonce = receipt_review.preview(rid, 982, BOT, "approve")["nonce"]
    with database.get_db() as conn:
        if change == "expiry":
            conn.execute("UPDATE action_confirmations SET expires_at=1 WHERE nonce=?", (nonce,))
        elif change == "revision":
            conn.execute("UPDATE payment_orders SET revision=revision+1")
        else:
            conn.execute("UPDATE bot_users SET role='end_user' WHERE telegram_id=982")
    before = _snapshot()
    with pytest.raises((ValueError, PermissionError)):
        receipt_review.confirm(nonce, 982, BOT)
    assert before == _snapshot()


def test_correction_checks_destination_and_projected_submission_day_total(panel):
    rid, _, _ = _receipt(amount=150)
    _confirm(rid)
    _receipt(actor=102, photo="another")
    before = _snapshot()
    with pytest.raises(ValueError):
        _nonce(rid, verified_amount=200, destination_suffix="2222", bank_evidence="BANK-CAPACITY")
    assert before == _snapshot()
    nonce = _nonce(rid, verified_amount=200, destination_suffix="1111", bank_evidence="BANK-CAPACITY")
    with database.get_db() as conn:
        conn.execute("UPDATE bank_cards SET daily_limit_toman=399")
    before = _snapshot()
    with pytest.raises(payment_service.ReviewConflict):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert before == _snapshot()
    with database.get_db() as conn:
        conn.execute("UPDATE bank_cards SET daily_limit_toman=400")
    receipt_review.confirm(nonce, ROOT, BOT)
    assert _select("SELECT SUM(amount) FROM financial_ledger")[0] == 200
    assert _select("SELECT count(*) FROM receipt_bank_evidence")[0] == 1


def test_settlement_posts_partial_to_current_debt_and_excess_to_wallet(panel):
    from test_finance_workflows import REP, EDGE, _debt, _settlement_quote
    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(?,'rep',202)", (REP,))
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,"
                     "debt_toman,active,started_at) VALUES(?,'root',202,'credit',1000,0,1,?)", (EDGE, now))
        _debt(conn, EDGE, "root", 200, "review-debt")
    _, order = _settlement_quote(bot=BOT)
    with database.get_db() as conn:
        attempt = payment_service.create_card_attempt(conn, order_id=order["order_id"],
                                                      actor_tg_id=REP, bot_id=BOT, now=now)
        rid = payment_service.submit_receipt(conn, attempt_id=attempt["attempt_id"], actor_tg_id=REP,
                    bot_id=BOT, amount_toman=200, receipt_photo_id="settlement", now=now)["receipt_id"]
    nonce = _nonce(rid)
    database.register_rep_payment(202, 100, "Synthetic partial payment", ROOT, "Root")
    # CP0166 SVC-46: received money is never stranded because debt shrank;
    # 100 posts to the remaining debt and 100 excess to the tenant wallet.
    _, result = receipt_review.confirm(nonce, ROOT, BOT)
    assert result["status"] == "accepted"
    assert result["settlement_applied_toman"] == 100
    assert result["settlement_excess_toman"] == 100
    assert result["wallet_credit"] == 100
    with database.get_db() as conn:
        from financial_service import _edge_debt
        assert _edge_debt(conn, EDGE) == 0
        rows = conn.execute(
            "SELECT ledger_scope,amount FROM financial_ledger WHERE order_id=? "
            "ORDER BY ledger_scope", (order["order_id"],)).fetchall()
    assert [tuple(row) for row in rows] == [("edge", 100), ("wallet", 100)]


@pytest.mark.parametrize("decision,credit", [("approve", 200), ("reject", 0)])
def test_decision_note_from_private_controls_keeps_exact_wallet_snapshot(panel, monkeypatch, decision, credit):
    from crypto_store import decrypt_secret
    from receipt_decision_notice import resolve

    receipt_id, _, _ = _receipt()
    patch_role(monkeypatch, "super_admin")
    update, query, message = make_update(f"admin_{decision}_rcp_{receipt_id}", role="super_admin", user_id=ROOT)
    update.effective_chat.id = ROOT
    ctx = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    markup = query.edits[-1][1]["reply_markup"]
    query.data = next(button.callback_data for row in markup.inline_keyboard for button in row
                      if (button.callback_data or "").startswith("rreview:note:"))
    asyncio.run(rep_bot.handle_callback(update, ctx))
    update.callback_query = None
    message.text = "یادداشت آزمایشی <متن>"
    asyncio.run(rep_bot.handle_message(update, ctx))
    confirm = message.replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    update.callback_query = query
    query.data = confirm
    asyncio.run(rep_bot.handle_callback(update, ctx))
    asyncio.run(rep_bot.handle_callback(update, ctx))
    with database.get_db() as conn:
        events = conn.execute("SELECT * FROM delivery_outbox WHERE purpose='receipt_decision'").fetchall()
        assert len(events) == 1
        row = dict(events[0])
        row["resource_id"] = decrypt_secret(row["resource_id"], "hstagent/columns/v1")
        notice = resolve(conn, row)["text"]
        assert f"واریز به کیف پول: {credit} تومان" in notice
        assert f"ماندهٔ کیف پول پس از تصمیم: {credit} تومان" in notice
        assert "یادداشت آزمایشی <متن>" in notice
        assert resolve(conn, {**row, "chat_id": 102}) is None
        assert resolve(conn, {**row, "bot_id": OTHER_BOT}) is None
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0] == int(credit > 0)


def test_receipt_support_button_uses_owned_receipt_context(panel):
    from test_callback_confirmations import _press, _button
    receipt_id, order, _ = _receipt()
    detail = _press(f"v52:orders:1:{order['order_id']}")
    route = _button(detail, "v52:sreceipt:")
    assert route.endswith(f":{receipt_id}")
    assert "نوع: شارژ کیف پول" in _press(route).text
    assert "مجاز نیست" in _press(route, actor=102).text
    assert _select("SELECT COUNT(*) FROM support_tickets")[0] == 0


def _legacy_topup():
    return database.submit_payment_receipt(
        user_id=OWNER, role="end_user", amount_toman=200, photo_id="offline-topup-photo",
        recipient_chat_id=ROOT, source_bot_id=BOT,
    )["id"]


def _decision_button(markup, prefix):
    return next(button.callback_data for row in markup.inline_keyboard for button in row
                if (button.callback_data or "").startswith(prefix))


@pytest.mark.parametrize("decision,credit", [("approve", 200), ("reject", 0)])
@pytest.mark.parametrize("with_note", [True, False])
def test_legacy_topup_from_receipt_topic_to_private_notice(panel, monkeypatch, decision, credit, with_note):
    import admin_panel
    import outbox_worker
    from bootstrap_v52 import prepare_financial_activation
    from identity_service import ensure_personal_identity
    from paid_renewal_delivery import deliver_pending

    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setattr(outbox_worker, "_LAST_SEND", {})
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_personal_identity(conn, ROOT)
        prepare_financial_activation(conn, offline_cutover=True, now=int(time.time()))
        conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (ROOT,))
    receipt_id = _legacy_topup()
    patch_role(monkeypatch, "super_admin")
    monkeypatch.setattr(rep_bot, "_is_receipt_topic_context",
                        lambda chat, thread: chat.type == "supergroup" and thread == 21)
    update, query, message = make_update(f"admin_{decision}_rcp_{receipt_id}",
                                         role="super_admin", user_id=ROOT, chat_type="supergroup")
    update.effective_message.message_thread_id = 21
    bot = SimpleNamespace(id=BOT, token="offline-telegram-token",
                          send_message=AsyncMock(return_value=SimpleNamespace(message_id=52)))
    ctx = SimpleNamespace(bot=bot, bot_data={}, user_data={})

    async def press(value):
        update.callback_query = query
        query.data = value
        await rep_bot.handle_callback(update, ctx)

    async def review():
        await press(query.data)
        assert not query.edits
        assert bot.send_message.await_count == 1
        private = bot.send_message.await_args.kwargs
        assert private["chat_id"] == ROOT
        markup = private["reply_markup"]
        assert _select("SELECT status FROM payment_receipts")[0] == "pending"

        update.effective_chat.type = "private"
        update.effective_chat.id = ROOT
        update.effective_message.message_thread_id = None
        if decision == "reject":
            update.callback_query = None
            message.text = "دلیل داخلی آزمایشی"
            assert await admin_panel.process_admin_text_input(update, ctx)
            markup = message.replies[-1][1]["reply_markup"]

        await press(_decision_button(markup, "rreview:note:"))
        confirm = _decision_button(query.edits[-1][1]["reply_markup"], "rreview:l.")
        if with_note:
            update.callback_query = None
            message.text = "یادداشت مشتری <آزمایشی>"
            await rep_bot.handle_message(update, ctx)
            assert "یادداشت مشتری <آزمایشی>" in message.replies[-1][0]
            confirm = _decision_button(message.replies[-1][1]["reply_markup"], "rreview:l.")

        nonce = confirm.removeprefix("rreview:")
        assert len(confirm.encode()) <= 64
        for wrong_actor, wrong_bot in ((OWNER, BOT), (ROOT, OTHER_BOT)):
            with pytest.raises(PermissionError):
                receipt_review.confirm(nonce, wrong_actor, wrong_bot)
        assert _select("SELECT status FROM payment_receipts")[0] == "pending"
        await press(confirm)
        await press(confirm)

        receipt = database.get_payment_receipt(receipt_id)
        assert receipt["status"] == ("approved" if credit else "rejected")
        if not credit:
            assert receipt["rejection_reason"] == "دلیل داخلی آزمایشی"
        with database.get_db() as conn:
            entries = conn.execute(
                "SELECT merchant_key,user_id,amount FROM financial_ledger "
                "WHERE business_key=?", (f"legacy-receipt:{receipt_id}:wallet-credit",),
            ).fetchall()
            assert [tuple(row) for row in entries] == ([("root", OWNER, credit)] if credit else [])
            assert conn.execute("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='receipt_decision'").fetchone()[0] == 1
        assert database.update_user_wallet_manual(
            OWNER, 300, "Fixture later credit", ROOT, bot_id=BOT,
            confirmation_version="fixtureLater1234", expected_balance=credit,
        ) == credit + 300

        assert bot.send_message.await_count == 1
        await deliver_pending(bot)
        await deliver_pending(bot)
        assert bot.send_message.await_count == 2
        notice = bot.send_message.await_args.kwargs
        assert notice["chat_id"] == OWNER
        assert f"واریز به کیف پول: {credit} تومان" in notice["text"]
        assert f"ماندهٔ کیف پول پس از تصمیم: {credit} تومان" in notice["text"]
        assert ("یادداشت مشتری <آزمایشی>" in notice["text"]) is with_note
        assert "دلیل داخلی آزمایشی" not in notice["text"]
        assert _select("SELECT state FROM delivery_outbox WHERE purpose='receipt_decision'")[0] == "sent"

    asyncio.run(review())


@pytest.mark.parametrize("end", ["expire", "cancel"])
def test_legacy_topup_draft_cannot_post_or_notify_after_expiry_or_cancel(panel, end):
    receipt_id = _legacy_topup()
    nonce = _nonce(receipt_id)
    if end == "expire":
        with database.get_db() as conn:
            conn.execute("UPDATE legacy_receipt_confirmations SET expires_at=1 WHERE nonce=?", (nonce,))
    else:
        receipt_review._cancel_decision(nonce, ROOT, BOT)
    before = _snapshot()
    with pytest.raises(payment_service.ReviewConflict):
        receipt_review.confirm(nonce, ROOT, BOT)
    assert _snapshot() == before
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0


def test_reference_copy_uses_native_button_with_plain_text_fallback(monkeypatch):
    import telegram
    from checkout_ui import reference_copy_row

    reference = "RCP-01234567"
    if getattr(telegram, "CopyTextButton", None) is not None:
        button, = reference_copy_row("کپی کد رسید", reference)
        assert button.copy_text.text == reference
        assert button.callback_data is None
    monkeypatch.delattr(telegram, "CopyTextButton", raising=False)
    assert reference_copy_row("کپی کد رسید", reference) == []
