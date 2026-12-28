"""Refund acceptance from verified order credit through final bank/claim decisions."""
import asyncio
import hashlib
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import database
import finance_admin_ui
import financial_service as finance
import refund_service as refunds
import refund_workflows as ui
import rep_bot
import v52_router
from crypto_store import encrypt_secret
from test_callback_confirmations import db, BOT, OTHER_BOT, ROOT, OWNER, _select
from test_paid_renewal_worker import panel
from test_receipt_review_workflow import _receipt,_confirm
from test_user_callback_routing import make_update,patch_role


def _ctx(actor=ROOT,bot=BOT):
    return dict(actor_tg_id=actor,bot_id=bot,chat_id=actor,chat_type="private",is_root=actor==ROOT)


def _paid():
    receipt,order,_=_receipt(photo=secrets.token_hex(8))
    _confirm(receipt)
    return order


def _request(order=None,*,key="fixture-refund",amount=100,merchant="root",destination="BANK-FIXTURE-DEST"):
    with database.get_db() as conn:
        return refunds.request_bank_refund(conn,refund_id=key,order_id=order["order_id"] if order else None,
            merchant_key=merchant,user_tg_id=OWNER,requester_tg_id=ROOT,amount_toman=amount,
            bank_details={"destination":destination},now=int(time.time()))


def _nonce(refund_id,decision,*,reference=None,note="Verified fresh bank evidence",destination=None,amount=None):
    # Independent issuer for the service-level protocol, including historical-state checks.
    now=int(time.time())
    data=dict(decision=decision,review_note=note.strip(),bank_reference=reference.strip() if reference else None,
              destination=destination.strip() if destination else None,amount_toman=amount)
    digest=hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode()).hexdigest()
    with database.get_db() as conn:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE name='financial_review_targets'").fetchone()
        row=conn.execute("SELECT revision FROM financial_review_targets WHERE kind='refund' AND resource_key=?",(refund_id,)).fetchone() if exists else None
        nonce=secrets.token_urlsafe(18)
        conn.execute("INSERT INTO action_confirmations(nonce,actor_tg_id,bot_id,action,target_type,target_id,expected_revision,payload_json,expires_at) "
                     "VALUES(?,?,?,'refund.finalize','refund_request',?,?,?,?)",
                     (nonce,ROOT,BOT,refund_id,row[0] if row else 1,json.dumps({"decision_digest":digest}),now+300))
    return nonce


def _decide(refund_id,decision,*,reference=None,note="Verified fresh bank evidence",amount=None,destination=None,nonce=None):
    nonce=nonce or _nonce(refund_id,decision,reference=reference,note=note,amount=amount,destination=destination)
    with database.get_db() as conn:
        return refunds.finalize_bank_refund(conn,refund_id=refund_id,reviewer_tg_id=ROOT,bot_id=BOT,nonce=nonce,
            decision=decision,review_note=note,bank_reference=reference,destination=destination,amount_toman=amount,now=int(time.time()))


def _token(refund_id):
    with database.get_db() as conn:
        return refunds.review_target(conn,"refund",refund_id)["token"]


def test_unverified_order_cannot_reserve_an_unrelated_wallet_balance(panel):
    order=_paid()
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET status='exception',received_toman=999 WHERE order_id=?",(order["order_id"],))
        # No approved money or posted credit belongs to this new unpaid order.
        from test_v52_receipts import _new_attempt
    other,_=_new_attempt(database,actor=OWNER,bot=BOT,merchant="root",card_id=1,now=int(time.time())+121)
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET status='exception',received_toman=999 WHERE order_id=?",(other["order_id"],))
    with pytest.raises(refunds.RefundFundsUnavailable):
        _request(other,amount=150)
    assert _select("SELECT COUNT(*) FROM wallet_refund_holds")[0]==0


def test_order_refund_is_capped_cumulatively_to_its_verified_credit(panel):
    order=_paid()
    _request(order,key="first",amount=150)
    with pytest.raises(refunds.RefundFundsUnavailable):
        _request(order,key="second",amount=51)
    _request(order,key="second",amount=50)
    assert _select("SELECT SUM(amount_toman) FROM wallet_refund_holds WHERE state='active'")[0]==200


def test_disabled_seller_keeps_historical_wallet_refund_available(panel):
    from test_v52_receipts import _new_attempt
    now=int(time.time())
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?",(OTHER_BOT,))
        conn.execute("UPDATE bank_cards SET merchant_key='rep:202' WHERE id=1")
    order,attempt=_new_attempt(database,actor=OWNER,bot=OTHER_BOT,merchant="rep:202",card_id=1,now=now)
    with database.get_db() as conn:
        receipt=__import__('payment_service').submit_receipt(conn,attempt_id=attempt["attempt_id"],actor_tg_id=OWNER,
            bot_id=OTHER_BOT,amount_toman=200,receipt_photo_id="seller-historical-proof",now=now)
    import receipt_review
    nonce=receipt_review.preview(receipt["receipt_id"],ROOT,OTHER_BOT,"approve")["nonce"]
    receipt_review.confirm(nonce,ROOT,OTHER_BOT)
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=0,deleted_at=CURRENT_TIMESTAMP WHERE id=202")
    _request(order,merchant="rep:202",amount=200)
    with database.get_db() as conn,pytest.raises(finance.FinancialSourceError):
        finance.available_balance(conn,f"wallet:rep:202:{OWNER}")
    _decide("fixture-refund","settled",reference="BANK-HISTORICAL",destination="BANK-FIXTURE-DEST",amount=200)
    assert _select("SELECT balance_toman FROM merchant_wallets WHERE merchant_key='rep:202'")[0]==0


@pytest.mark.parametrize("decision",["settled","rejected"])
def test_unknown_resolves_only_with_fresh_confirmed_evidence(panel,decision):
    order=_paid()
    _request(order)
    _decide("fixture-refund","unknown",note="Earlier bank response was ambiguous")
    assert _select("SELECT state FROM wallet_refund_holds")[0]=="active"
    kwargs=dict(reference="BANK-FRESH-STATEMENT",note="Fresh statement proves the final bank result")
    if decision=="settled":
        kwargs.update(destination="BANK-FIXTURE-DEST",amount=100)
    result=_decide("fixture-refund",decision,**kwargs)
    assert result["state"]==decision
    assert _select("SELECT state FROM wallet_refund_holds")[0]==("captured" if decision=="settled" else "released")


def test_unknown_cannot_release_funds_without_new_bank_evidence(panel):
    _request(_paid())
    _decide("fixture-refund","unknown",note="Earlier bank response was ambiguous")
    with pytest.raises(refunds.RefundConflict):
        _decide("fixture-refund","rejected",note="An opinion without a bank proof")
    assert _select("SELECT state FROM wallet_refund_holds")[0]=="active"


def test_one_bank_reference_cannot_settle_two_refunds(panel):
    order=_paid()
    for key in ("first","second"):
        _request(order,key=key)
    _decide("first","settled",reference="BANK-SAME-REF",destination="BANK-FIXTURE-DEST",amount=100)
    with pytest.raises(refunds.RefundConflict):
        _decide("second","settled",reference=" bank-same-ref ",destination="BANK-FIXTURE-DEST",amount=100)
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key LIKE 'refund:%:wallet-debit'")[0]==1
    assert _select("SELECT state FROM refund_requests WHERE refund_id='second'")[0]=="processing"


def test_refund_audit_failure_rolls_back_reference_hold_nonce_and_debit(panel):
    _request(_paid())
    nonce=_nonce("fixture-refund","settled",reference="BANK-ROLLBACK",destination="BANK-FIXTURE-DEST",amount=100)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception):
        _decide("fixture-refund","settled",reference="BANK-ROLLBACK",destination="BANK-FIXTURE-DEST",amount=100,nonce=nonce)
    assert _select("SELECT COUNT(*) FROM refund_bank_references")[0]==0
    assert _select("SELECT state FROM wallet_refund_holds")[0]=="active"
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(nonce,))[0] is None
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?",(OWNER,))[0]==200
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_audit")
    _decide("fixture-refund","settled",reference="BANK-ROLLBACK",destination="BANK-FIXTURE-DEST",amount=100,nonce=nonce)


def test_rejected_request_replays_the_actual_amount_and_reopens_with_new_destination(panel):
    order=_paid()
    _request(order)
    _decide("fixture-refund","rejected")
    replay=_request(order)
    assert replay["state"]=="rejected" and replay["amount_toman"]==100 and replay["hold_state"]=="released"
    token=_token("fixture-refund")
    ui.begin_reopen(_ctx(),token)
    payload=v52_router.DEFAULT_FSM.peek(_ctx(),now=int(time.time())).payload
    page=ui.reopen(_ctx(),payload,"100 | BANK-CORRECTED-DEST")
    assert "در حال بررسی" in page.text
    assert _select("SELECT state FROM refund_requests")[0] == "processing"
    assert _select("SELECT state FROM wallet_refund_holds")[0]=="active"
    _decide("fixture-refund","settled",reference="BANK-CORRECTED-PAYMENT",destination="BANK-CORRECTED-DEST",amount=100)


def test_previous_confirmation_cannot_settle_a_reopened_request(panel):
    _request(_paid())
    nonce=_nonce("fixture-refund","settled",reference="OLD-PROOF",destination="BANK-FIXTURE-DEST",amount=100)
    _decide("fixture-refund","rejected")
    with database.get_db() as conn:
        refunds.request_bank_refund(conn,refund_id="fixture-refund",order_id=_select("SELECT order_id FROM payment_orders")[0],
            merchant_key="root",user_tg_id=OWNER,requester_tg_id=ROOT,amount_toman=100,
            bank_details={"destination":"BANK-FIXTURE-DEST"},now=int(time.time()),reopen_rejected=True)
    with pytest.raises(refunds.RefundUnauthorized):
        _decide("fixture-refund","settled",reference="OLD-PROOF",destination="BANK-FIXTURE-DEST",amount=100,nonce=nonce)


def test_old_long_refund_ids_are_reachable_beyond_the_first_page(panel):
    _paid()
    old="admin-refund:00000000-0000-0000-0000-000000000000"
    for i in range(12):
        _request(key=old if i==0 else f"later-{i}",amount=1)
        with database.get_db() as conn:
            conn.execute("UPDATE refund_requests SET created_at=? WHERE refund_id=?",(100+i,old if i==0 else f"later-{i}"))
    first=finance_admin_ui.refunds_page(_ctx())
    assert any(b.callback_data=="v52:refundpage:1" for row in first.reply_markup.inline_keyboard for b in row)
    second=finance_admin_ui.refunds_page(_ctx(),page=1)
    assert old not in second.text and "مرجع خرید ثبت نشده" in second.text
    assert isinstance(v52_router.route_callback("v52:refund:"+old),v52_router.Route)
    token=_token(old)
    detail = ui.detail(_ctx(), token=token)
    assert old not in detail.text and "مرجع خرید ثبت نشده" in detail.text
    assert any(b.callback_data == "v52:rf:" + token for row in second.reply_markup.inline_keyboard for b in row)
    assert all(len(b.callback_data.encode()) <= 64 for row in second.reply_markup.inline_keyboard for b in row if b.callback_data)


def test_real_callback_text_and_second_confirmation_finalize_a_refund(panel,monkeypatch):
    _request(_paid())
    token=_token("fixture-refund")
    patch_role(monkeypatch,"super_admin")
    update,query,message=make_update(f"v52:rfdec:{token}:settled",role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,context))
    message.text="BANK-CALLBACK-PROOF | Verified final bank statement"
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,context))
    query.data=next(b.callback_data for row in message.replies[-1][1]["reply_markup"].inline_keyboard for b in row if b.callback_data.startswith("v52:rfok:"))
    nonce=query.data.split(":")[-1]
    assert "BANK-CALLBACK-PROOF" not in _select("SELECT payload_json FROM action_confirmations WHERE nonce=?",(nonce,))[0]
    asyncio.run(rep_bot.handle_callback(update,context))
    asyncio.run(rep_bot.handle_callback(update,context))
    assert _select("SELECT state FROM refund_requests")[0]=="settled"
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key LIKE 'refund:%:wallet-debit'")[0]==1


@pytest.mark.parametrize("ctx",[_ctx(actor=OWNER),_ctx(bot=OTHER_BOT),{**_ctx(),"chat_type":"supergroup"}])
def test_review_confirmation_rejects_actor_bot_or_group_mismatch(panel,ctx):
    _request(_paid())
    token=_token("fixture-refund")
    ui.begin(_ctx(),token,"rejected")
    payload=v52_router.DEFAULT_FSM.peek(_ctx(),now=int(time.time())).payload
    page=ui.preview(_ctx(),payload,"- | Verified rejection before bank payment")
    nonce=page.reply_markup.inline_keyboard[0][0].callback_data.split(":")[-1]
    with pytest.raises((ValueError,PermissionError)):
        ui.confirm(ctx,nonce)
    assert _select("SELECT state FROM refund_requests")[0]=="processing"


def _purchase():
    from test_v52_review import _create_attempt
    import payment_service
    now=int(time.time())
    order=_create_attempt(database,actor=OWNER,bot=BOT,merchant="root",purpose="vpn_buy",amount=200,now=now,
                          panel={"panel_id":9,"active_count":0,"snapshot_at":now})
    with database.get_db() as conn:
        attempt=payment_service.create_card_attempt(conn,order_id=order["order_id"],actor_tg_id=OWNER,bot_id=BOT,now=now)
        receipt=payment_service.submit_receipt(conn,attempt_id=attempt["attempt_id"],actor_tg_id=OWNER,bot_id=BOT,
                        amount_toman=200,receipt_photo_id="purchase-bank-proof",now=now)
    _confirm(receipt["receipt_id"])
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET status='completed' WHERE order_id=?",(order["order_id"],))
        conn.execute("UPDATE scheduled_jobs SET state='complete' WHERE kind='fulfill_order'")
        finance.post_entry(conn,rep_id=None,user_id=OWNER,transaction_type="credit",amount=50,balance_after=50,
            description="Fixture cashback",actor_id=ROOT,business_key=f"order:{order['order_id']}:cashback:buyer",merchant_key="root",ledger_scope="wallet",order_id=order["order_id"])
        finance.post_entry(conn,rep_id=None,user_id=OWNER,transaction_type="debit",amount=35,balance_after=15,
            description="Fixture spent cashback",actor_id=ROOT,business_key="fixture-spent",merchant_key="root",ledger_scope="wallet")
    return order


def _unknown_panel(order_id):
    with database.get_db() as conn:
        conn.execute("INSERT INTO panel_operations(operation_id,order_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,generation,created_at,updated_at) "
                     "VALUES('fixture-unknown',?,?,?,303,9,'renew','fixture','{}','needs_reconciliation','account:303','held','fixture-unknown',1,?,?)",
                     (order_id,OWNER,BOT,int(time.time()),int(time.time())))


def _claim():
    order=_purchase()
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert finance.reverse_order(conn,order_id=order["order_id"],actor_id=ROOT,now=int(time.time()))["status"]=="operator_exception"
        job=conn.execute("SELECT job_key FROM scheduled_jobs WHERE kind='financial_debt_claim'").fetchone()[0]
        token=refunds.review_target(conn,"claim",job)["token"]
    return order,job,token


def _claim_nonce(token,decision):
    ui.begin(_ctx(),token,decision,kind="claim")
    payload=v52_router.DEFAULT_FSM.peek(_ctx(),now=int(time.time())).payload
    page=ui.preview(_ctx(),payload,"Documented operator decision on the claim")
    return page.reply_markup.inline_keyboard[0][0].callback_data.split(":")[-1]


def _fund(amount=35):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        balance=finance._wallet_balance(conn,"root",OWNER)
        finance.post_entry(conn,rep_id=None,user_id=OWNER,transaction_type="credit",amount=amount,balance_after=balance+amount,
            description="Fixture new wallet funds",actor_id=ROOT,business_key="fixture-new-funds",merchant_key="root",ledger_scope="wallet")


def test_reversal_contract_blocks_independent_unknown_panel_state(panel):
    order=_purchase()
    _unknown_panel(order["order_id"])
    before=_select("SELECT COUNT(*) FROM financial_ledger")[0]
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        result=finance.reverse_order(conn,order_id=order["order_id"],actor_id=ROOT,now=int(time.time()))
    assert result["status"]=="blocked"
    assert _select("SELECT status FROM payment_orders")[0]=="completed"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0]==before


@pytest.mark.parametrize("decision",["collect","waive"])
def test_spent_credit_claim_has_an_audited_resolution_without_double_reversal(panel,decision):
    order,job,token=_claim()
    assert json.loads(_select("SELECT result_json FROM scheduled_jobs WHERE job_key=?",(job,))[0])["amount_toman"]==35
    if decision=="collect":
        _fund()
    nonce=_claim_nonce(token,decision)
    ui.confirm(_ctx(),nonce)
    ui.confirm(_ctx(),nonce)
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?",(job,))[0]=="complete"
    assert _select("SELECT status FROM payment_orders")[0]=="closed_refunded"
    total=_select("SELECT COALESCE(SUM(amount),0) FROM financial_ledger WHERE reversal_of IS NOT NULL")[0]
    assert total==(50 if decision=="collect" else 15)
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='reversal_claim_resolved'")[0]==1


def test_claim_failure_and_audit_failure_leave_it_retryable(panel):
    _,job,token=_claim()
    nonce=_claim_nonce(token,"collect")
    with pytest.raises(finance.InsufficientFunds):
        ui.confirm(_ctx(),nonce)
    _fund()
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception):
        ui.confirm(_ctx(),nonce)
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?",(job,))[0]=="operator_review"
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(nonce,))[0] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_audit")
    ui.confirm(_ctx(),nonce)
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?",(job,))[0]=="complete"


def test_claim_cannot_bypass_a_related_unknown_operation(panel):
    order,job,token=_claim()
    _fund()
    _unknown_panel(order["order_id"])
    nonce=_claim_nonce(token,"collect")
    with pytest.raises(finance.FinancialError):
        ui.confirm(_ctx(),nonce)
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?",(job,))[0]=="operator_review"


def test_competing_confirmations_finalize_the_refund_once(panel):
    _request(_paid())
    def execute(i):
        try:
            return _decide("fixture-refund","settled",reference="BANK-ONE-PAYMENT",destination="BANK-FIXTURE-DEST",amount=100)
        except refunds.RefundError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(execute,range(2)))
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key LIKE 'refund:%:wallet-debit'")[0]==1


def test_historical_settled_proof_is_checked_even_before_the_reference_index(panel):
    order=_paid()
    _request(order,key="legacy")
    _request(order,key="new")
    _decide("legacy","settled",reference="BANK-HISTORICAL-UNINDEXED",destination="BANK-FIXTURE-DEST",amount=100)
    with database.get_db() as conn:
        conn.execute("DELETE FROM refund_bank_references")
    with pytest.raises(refunds.RefundConflict):
        _decide("new","settled",reference="BANK-HISTORICAL-UNINDEXED",destination="BANK-FIXTURE-DEST",amount=100)
    assert _select("SELECT state FROM refund_requests WHERE refund_id='new'")[0]=="processing"


def test_concurrent_requests_cannot_exceed_one_orders_paid_credit(panel):
    order=_paid()
    def request(i):
        try:
            return _request(order,key=f"concurrent-{i}",amount=150)
        except refunds.RefundFundsUnavailable:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(request,range(2)))
    assert sum(result is not None for result in results)==1
    assert _select("SELECT SUM(amount_toman) FROM wallet_refund_holds WHERE state='active'")[0]==150


def test_claim_is_actionable_through_callback_and_operator_text(panel,monkeypatch):
    _,job,token=_claim()
    _fund()
    patch_role(monkeypatch,"super_admin")
    update,query,message=make_update("v52:claim:"+token,role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,context))
    query.data=f"v52:claimdec:{token}:collect"
    asyncio.run(rep_bot.handle_callback(update,context))
    message.text="Bank and ledger review authorize recovery from free funds"
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,context))
    query.data=next(b.callback_data for row in message.replies[-1][1]["reply_markup"].inline_keyboard for b in row if b.callback_data.startswith("v52:rfok:"))
    asyncio.run(rep_bot.handle_callback(update,context))
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?",(job,))[0]=="complete"


def test_finance_pages_show_scoped_purchase_code_and_current_refundable_amount(panel, monkeypatch):
    from uuid import UUID
    from finance_manager import financial_order_code
    from profile_360 import profile_callback
    from test_order_history_workflow import seed

    patch_role(monkeypatch, "super_admin")
    order = _paid()
    order_id = order["order_id"]
    historical_id = str(UUID(int=196))
    _request(order, key="fixture-prior-1", amount=40)
    _request(order, key="fixture-prior-2", amount=110)
    with database.get_db() as conn:
        code = financial_order_code(conn, order_id)
        seed(conn, historical_id, OWNER)
        conn.execute("UPDATE payment_orders SET status='completed' WHERE order_id=?", (historical_id,))
        conn.execute(
            "INSERT INTO financial_ledger(user_id,transaction_type,amount,balance_after,description,actor_id,"
            "ledger_scope,merchant_key,order_id,business_key) VALUES(?,'debit',10,190,?,?,'wallet','root',?,?)",
            (OWNER, f"Order {order_id} captured from wallet:root:fixture", ROOT, order_id,
             f"order:{order_id}:capture:fixture"),
        )
        conn.execute(
            "INSERT INTO financial_ledger(user_id,transaction_type,amount,balance_after,description,actor_id) "
            "VALUES(?,'credit',1,191,'یادداشت آزاد مدیر',?)", (OWNER, ROOT),
        )
        conn.execute("INSERT INTO scheduled_jobs(job_key,kind,due_at,state,result_json) "
                     "VALUES('claim-fixture','financial_debt_claim',100,'operator_review',?)",
                     (json.dumps({"order_id": order_id, "amount_toman": 11}),))
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={}, user_data={})

    def financial_snapshot():
        with database.get_db() as conn:
            return {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY rowid")]
                    for name in ("financial_ledger", "payment_orders", "refund_requests",
                                 "wallet_refund_holds", "delivery_outbox")}

    def press(data):
        update, query, _ = make_update(data, user_id=ROOT)
        update.effective_chat.id = ROOT
        asyncio.run(rep_bot.handle_callback(update, context))
        text, options = query.edits[-1]
        buttons = [b for row in options["reply_markup"].inline_keyboard for b in row]
        assert all(len(b.callback_data.encode()) <= 64 for b in buttons if b.callback_data)
        assert order_id not in text and historical_id not in text
        return text, buttons

    before = financial_snapshot()
    for callback in ("admin:recent_tx:all", profile_callback("tx", OWNER)):
        text, buttons = press(callback)
        assert code in text and "برداشت برای خرید" in text and "یادداشت آزاد مدیر" in text
        assert "مرجع خرید ثبت نشده" in text and "captured from" not in text
        assert [b.copy_text.text for b in buttons if getattr(b, "copy_text", None)] == [code]

    text, buttons = press("v52:refunds")
    assert code in text and "مرجع خرید ثبت نشده" in text
    case_routes = [b.callback_data for b in buttons if (b.callback_data or "").startswith("v52:rf:")]
    assert len(case_routes) == len(set(case_routes)) == 2
    assert all("در حال بررسی" in press(callback)[0] for callback in case_routes)
    assert code in press(next(b.callback_data for b in buttons if (b.callback_data or "").startswith("v52:claim:")))[0]

    preview, buttons = press(f"v52:refundorder:{order_id}")
    assert code in preview and "50 تومان" in preview and "مبلغ کامل سفارش" not in preview
    destination, buttons = press(next(b.callback_data for b in buttons if (b.callback_data or "").startswith("v52:refundstart:")))
    assert code in destination and "50 تومان" in destination and "هنوز مبلغی محفوظ نشده" in destination
    assert any(b.callback_data == f"v52:refundorder:{order_id}" for b in buttons)

    historical, buttons = press(f"v52:refundorder:{historical_id}")
    assert "مرجع خرید ثبت نشده" in historical and "اعتبار تازه" in historical
    assert not any((b.callback_data or "").startswith("v52:refundstart:") for b in buttons)
    for actor, chat_type in ((OWNER, "private"), (ROOT, "supergroup")):
        denied, query, _ = make_update(f"v52:refundorder:{order_id}", user_id=actor, chat_type=chat_type)
        if chat_type == "private":
            denied.effective_chat.id = actor
        asyncio.run(rep_bot.handle_callback(denied, context))
        assert code not in str(query.edits + query.answers)
        assert query.answers[-1][1]
    assert financial_snapshot() == before
