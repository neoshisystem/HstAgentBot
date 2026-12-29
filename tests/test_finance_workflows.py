"""Offline acceptance through representative, operator and card entry points."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import admin_panel
import database
import finance_admin_ui
import finance_manager
import finance_workflows
import payment_service
import quote_service
import receipt_review
import rep_bot
import settlement_service
import ui_v52
import v52_router
from crypto_store import encrypt_secret, decrypt_secret
from financial_service import post_entry, _edge_debt, available_balance
from order_service import create_order
from test_callback_confirmations import db, BOT, OTHER_BOT, ROOT, OWNER, _select
from test_paid_renewal_worker import panel
from test_receipt_review_workflow import _receipt, _confirm
from test_user_callback_routing import make_update, patch_role

REP = 303
EDGE = 701


def _debt(conn, edge_id, parent, amount, key):
    post_entry(conn, rep_id=202, user_id=None, transaction_type="debit", amount=amount,
               balance_after=amount, description="Fixture edge invoice", actor_id=ROOT,
               business_key=key, merchant_key=parent, ledger_scope="edge", edge_id=edge_id)


@pytest.fixture
def finance(panel):
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(?,'rep',202)", (REP,))
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (OTHER_BOT,))
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,debt_toman,active,started_at) "
                     "VALUES(?,'root',202,'credit',1000,0,1,?)", (EDGE,int(time.time())))
        _debt(conn, EDGE, "root", 500, "fixture-edge-invoice")
    yield panel
    v52_router.DEFAULT_FSM._entries.clear()


def _ctx(actor=ROOT, bot=BOT):
    return dict(actor_tg_id=actor, bot_id=bot, chat_id=actor, chat_type="private", rep_id=202)


def _reparent():
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter) VALUES(204,'new-parent','New Parent',505,'fixture')")
        conn.execute("UPDATE rep_edges SET active=0,ended_at=? WHERE id=?", (int(time.time()), EDGE))
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,debt_toman,active,started_at) "
                     "VALUES(702,'rep:204',202,'credit',1000,0,1,?)", (int(time.time()),))
        _debt(conn,702,"rep:204",600,"fixture-new-parent-debt")
        conn.execute("INSERT INTO bank_cards(merchant_key,card_number_cipher,card_holder,bank_name,target_scope,priority) "
                     "VALUES('rep:204',?,'New Parent','Fixture','all',1)",
                     (encrypt_secret("4222222222222222", "hstagent/columns/v1"),))


def _settlement_quote(*, bot=OTHER_BOT, amount=200):
    now = int(time.time())
    with database.get_db() as conn:
        quote = quote_service.create_quote(conn,actor_tg_id=REP,bot_id=bot,
                    merchant_key="root" if bot==BOT else "rep:202", purpose="rep_settlement",
                    amount_toman=amount, spec={"settlement":{"edge_id":EDGE}},price_edges=[],now=now)
        order = create_order(conn,quote_id=quote["quote_id"],actor_tg_id=REP,bot_id=bot,payment_rail="card_to_card",now=now)
    return quote,order


def test_manual_payment_updates_the_actual_edge_and_available_credit(finance):
    result = database.register_rep_payment(202, 200, "Bank payment", ROOT, "Root")
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==300
        assert available_balance(conn,f"edge:{EDGE}")==700
    assert result==300
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='representative_settlement'")[0]==1


def test_manual_payment_replay_race_posts_once(finance):
    def pay(_):
        return database.register_rep_payment(202,200,"Bank payment",ROOT,"Root",edge_id=EDGE,
                                              business_key="manual-settlement:fixture-same")
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(pay,range(2)))==[300,300]
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key='manual-settlement:fixture-same'")[0]==1


def test_manual_audit_failure_rolls_back_the_edge(finance):
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception):
        database.register_rep_payment(202,200,"Bank payment",ROOT,"Root",business_key="manual-settlement:rollback")
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==500
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key='manual-settlement:rollback'")[0]==0


def test_manual_payment_rejects_overpayment_and_another_actor(finance):
    with pytest.raises(ValueError):
        database.register_rep_payment(202,501,"Overpayment",ROOT,"Root")
    with pytest.raises(PermissionError):
        database.register_rep_payment(202,100,"Unauthorized",REP,"Representative")


@pytest.mark.parametrize("bot",[BOT,OTHER_BOT])
def test_settlement_order_preserves_parent_at_quote_time(finance, bot):
    quote,order = _settlement_quote(bot=bot)
    _reparent()
    now = int(time.time())
    with database.get_db() as conn:
        attempt = payment_service.create_card_attempt(conn,order_id=order["order_id"],actor_tg_id=REP,bot_id=bot,now=now)
        assert attempt["bank_card_id"]==1
        receipt = payment_service.submit_receipt(conn,attempt_id=attempt["attempt_id"],actor_tg_id=REP,bot_id=bot,
                                                 amount_toman=200,receipt_photo_id="fixture-settlement",now=now)
    nonce = receipt_review.preview(receipt["receipt_id"],ROOT,bot,"approve")["nonce"]
    receipt_review.confirm(nonce,ROOT,bot)
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==300
        assert _edge_debt(conn,702)==600
    row = _select("SELECT edge_id,merchant_key FROM financial_ledger WHERE business_key LIKE 'receipt:%:rep-settlement'")
    assert tuple(row)==(EDGE,"root")


def test_settlement_callback_reaches_a_real_payment_quote(finance,monkeypatch):
    patch_role(monkeypatch,"rep",rep={"id":202,"telegram_id":REP})
    update,query,_=make_update(f"v52:settle:{EDGE}",role="rep",user_id=REP)
    update.effective_chat.id=REP
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,ctx))
    callbacks=[b.callback_data for row in query.edits[-1][1]["reply_markup"].inline_keyboard for b in row]
    order_button=next(c for c in callbacks if c.startswith("v52:order:"))
    query.data=order_button
    asyncio.run(rep_bot.handle_callback(update,ctx))
    assert _select("SELECT purpose FROM payment_orders")[0]=="rep_settlement"
    query.data=next(b.callback_data for row in query.edits[-1][1]["reply_markup"].inline_keyboard for b in row if b.callback_data.endswith(":card"))
    asyncio.run(rep_bot.handle_callback(update,ctx))
    update.message.photo=[SimpleNamespace(file_id="fixture-full-settlement")]
    update.message.media_group_id=None
    assert asyncio.run(rep_bot._submit_v52_order_receipt(update,ctx,"rep"))
    receipt_id=_select("SELECT id FROM payment_receipts")[0]
    _confirm(receipt_id)
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==0


def test_root_settlement_callback_opens_the_manual_wizard(finance,monkeypatch):
    patch_role(monkeypatch,"super_admin")
    update,query,_=make_update(f"v52:settle:{EDGE}",role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,ctx))
    query.data=f"v52:edgepay:{EDGE}"
    asyncio.run(rep_bot.handle_callback(update,ctx))
    state=ui_v52.wizard_state(ctx.user_data)
    assert state["values"]["edge_id"]==EDGE
    ui_v52.wizard_apply_text(state,"200 Bank payment")
    _reparent()
    ui_v52.wizard_confirm(state,{"id":ROOT,"name":"Root"})
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==300 and _edge_debt(conn,702)==600


def test_add_card_wizard_keeps_the_existing_card(finance):
    before=dict(_select("SELECT * FROM bank_cards WHERE id=1"))
    state=ui_v52.start_wizard({},finance_admin_ui.BANK_CARD_WIZARD_KEY,return_callback="v52:cards")
    for value in ("4333333333333333","Second Holder","Second Bank"):
        ui_v52.wizard_apply_text(state,value)
    ui_v52.wizard_confirm(state,{"id":ROOT})
    assert dict(_select("SELECT * FROM bank_cards WHERE id=1"))==before
    row=_select("SELECT card_number_cipher FROM bank_cards WHERE id<>1")
    assert decrypt_secret(row[0],"hstagent/columns/v1")=="4333333333333333"
    assert _select("SELECT COUNT(*) FROM bank_cards")[0]==2


def _accepted_order():
    receipt_id,order,_=_receipt(photo="fixture-original-payment")
    _confirm(receipt_id)
    return receipt_id,order


def test_additional_payment_from_callback_text_confirmation_and_replay(finance,monkeypatch):
    receipt_id,order=_accepted_order()
    patch_role(monkeypatch,"super_admin")
    update,query,message=make_update("v52:extra:"+order["order_id"],role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,ctx))
    message.text="75 | BANK-SECOND-FIXTURE | 4111111111111111 | Verified separate bank transfer"
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,ctx))
    from checkout_ui import public_reference

    preview, kwargs = message.replies[-1]
    code = public_reference("S", order["order_id"])
    assert code in preview and order["order_id"] not in preview and "4111111111111111" not in preview
    assert [b.copy_text.text for row in kwargs["reply_markup"].inline_keyboard for b in row
            if getattr(b, "copy_text", None)] == [code]
    query.data=next(b.callback_data for row in message.replies[-1][1]["reply_markup"].inline_keyboard for b in row if b.callback_data.startswith("v52:extraok:"))
    asyncio.run(rep_bot.handle_callback(update,ctx))
    asyncio.run(rep_bot.handle_callback(update,ctx))
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?",(OWNER,))[0]==275
    assert _select("SELECT COUNT(*) FROM payment_attempts WHERE external_payment_key='BANK-SECOND-FIXTURE'")[0]==1
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE job_key LIKE 'fulfill:%'")[0]==0
    assert _select("SELECT received_toman FROM payment_orders WHERE order_id=?",(order["order_id"],))[0]==275


def test_additional_payment_is_bound_to_amount_and_bank_evidence(finance):
    _,order=_accepted_order()
    page=finance_workflows.preview_additional(_ctx(),order["order_id"],"75 | BANK-BOUND-FIXTURE | 4111111111111111 | Verified separate transfer")
    nonce=page.reply_markup.inline_keyboard[0][0].callback_data.split(":")[-1]
    stored=_select("SELECT payload_json FROM action_confirmations WHERE nonce=?",(nonce,))[0]
    sealed=_select("SELECT evidence_cipher FROM additional_payment_drafts WHERE nonce=?",(nonce,))[0]
    assert "BANK-BOUND-FIXTURE" not in stored+sealed and "4111111111111111" not in stored+sealed
    with database.get_db() as conn,pytest.raises(payment_service.ReviewConflict,match="match"):
        payment_service.handle_additional_received_payment(conn,order_id=order["order_id"],reviewer_tg_id=ROOT,
            bot_id=BOT,nonce=nonce,external_payment_key="BANK-BOUND-FIXTURE",destination="4111111111111111",
            amount_toman=76,evidence_note="Verified separate transfer",now=int(time.time()))
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(nonce,))[0] is None
    finance_workflows.confirm_additional(_ctx(),nonce)
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?",(OWNER,))[0]==275


def test_additional_audit_failure_preserves_confirmation_for_retry(finance):
    _,order=_accepted_order()
    page=finance_workflows.preview_additional(_ctx(),order["order_id"],"75 | BANK-ROLLBACK-FIXTURE | 4111111111111111 | Verified separate transfer")
    nonce=page.reply_markup.inline_keyboard[0][0].callback_data.split(":")[-1]
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    with pytest.raises(Exception):
        finance_workflows.confirm_additional(_ctx(),nonce)
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(nonce,))[0] is None
    assert _select("SELECT received_toman FROM payment_orders")[0]==200
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_audit")
    finance_workflows.confirm_additional(_ctx(),nonce)
    assert _select("SELECT received_toman FROM payment_orders")[0]==275


@pytest.mark.parametrize("ctx",[_ctx(actor=REP),_ctx(bot=OTHER_BOT),{**_ctx(),"chat_type":"supergroup"}])
def test_additional_payment_rejects_actor_bot_and_group_mismatch(finance,ctx):
    _,order=_accepted_order()
    with pytest.raises((ValueError,PermissionError)):
        finance_workflows.begin_additional(ctx,order["order_id"])


def test_summary_and_history_keep_opening_wallet_and_settlement_distinct(finance):
    with database.get_db() as conn:
        conn.execute("INSERT INTO financial_ledger(rep_id,transaction_type,amount,balance_after,description,actor_id,"
                     "business_key,merchant_key,ledger_scope,edge_id) VALUES(202,'opening_anchor',0,1000,'Fixture opening',?,"
                     "'fixture-opening','root','edge',?)",(ROOT,EDGE))
        post_entry(conn,rep_id=202,user_id=OWNER,transaction_type="credit",amount=700,balance_after=700,
                    description="Customer wallet",actor_id=ROOT,business_key="fixture-wallet-credit",merchant_key="rep:202",ledger_scope="wallet")
    database.register_rep_payment(202,200,"Bank payment",ROOT,"Root")
    summary=database.get_rep_financial_summary(202)
    assert summary["total_credits"]==200 and summary["opening_debt"]==1000 and summary["balance_toman"]==800
    labels={row["business_key"]:finance_manager.ledger_entry_label(row) for row in database.get_recent_ledger_entries(rep_id=202)}
    assert labels["fixture-opening"]=="مبنای افتتاحیهٔ یال"
    assert labels["fixture-wallet-credit"]=="بستانکاری کیف پول"
    assert "تسویه" in next(label for key,label in labels.items() if key.startswith("manual-settlement:"))


def test_pay_command_replay_credits_the_edge_once(finance,monkeypatch):
    monkeypatch.setattr(rep_bot,"send_admin_log",lambda *a,**kw:None)
    update,_,message=make_update(role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    message.message_id=40
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),args=["V52-REP-202","200","Bank payment"],user_data={})
    asyncio.run(rep_bot.pay_cmd(update,ctx))
    asyncio.run(rep_bot.pay_cmd(update,ctx))
    with database.get_db() as conn:
        assert _edge_debt(conn,EDGE)==300
    assert _select("SELECT COUNT(*) FROM financial_ledger WHERE business_key LIKE 'manual-settlement:%'")[0]==1


def test_stale_additional_confirmation_cannot_credit(finance):
    _,order=_accepted_order()
    page=finance_workflows.preview_additional(_ctx(),order["order_id"],"75 | BANK-STALE-FIXTURE | 4111111111111111 | Verified separate transfer")
    nonce=page.reply_markup.inline_keyboard[0][0].callback_data.split(":")[-1]
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET revision=revision+1 WHERE order_id=?",(order["order_id"],))
    with pytest.raises(payment_service.ReviewConflict,match="stale"):
        finance_workflows.confirm_additional(_ctx(),nonce)
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?",(OWNER,))[0]==200


def test_bad_additional_text_retains_the_operator_form(finance,monkeypatch):
    _,order=_accepted_order()
    patch_role(monkeypatch,"super_admin")
    update,query,message=make_update("v52:extra:"+order["order_id"],role="super_admin",user_id=ROOT)
    update.effective_chat.id=ROOT
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    asyncio.run(rep_bot.handle_callback(update,ctx))
    message.text="75 | incomplete"
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,ctx))
    assert v52_router.DEFAULT_FSM.peek(_ctx(),now=int(time.time())).state=="additional_payment"
    assert _select("SELECT COUNT(*) FROM action_confirmations WHERE action='payment.additional_received'")[0]==0


def test_receipt_status_card_exposes_the_additional_entry_point(finance):
    receipt_id,order=_accepted_order()
    markup=finance_manager.build_admin_reviewed_keyboard("approved",OWNER,receipt_id,order_id=order["order_id"])
    callbacks=[b.callback_data for row in markup.inline_keyboard for b in row]
    assert "v52:extra:"+order["order_id"] in callbacks
    assert all(len(c.encode())<=64 for c in callbacks)


def test_representative_finance_view_labels_wallet_rows(finance,monkeypatch):
    import rep_panel
    rep=database.get_rep_by_id(202)
    update,query,_=make_update("rep:wallet",role="rep",user_id=REP)
    update.effective_chat.id=REP
    asyncio.run(rep_panel.handle_rep_callbacks(update,SimpleNamespace(user_data={}),rep))
    assert "افتتاحیه" in query.edits[-1][0]
    callbacks=[b.callback_data for row in query.edits[-1][1]["reply_markup"].inline_keyboard for b in row]
    assert f"v52:settle:{EDGE}" in callbacks


def test_historical_settlement_keeps_root_projection_for_all_root_edges(finance):
    with database.get_db() as conn:
        conn.execute("UPDATE rep_edges SET active=0 WHERE id=?",(EDGE,))
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,active,started_at) "
                     "VALUES(702,'root',202,'credit',1000,1,?)",(int(time.time()),))
        _debt(conn,702,"root",600,"fixture-root-new-debt")
    database.register_rep_payment(202,200,"Historical bank payment",ROOT,"Root",edge_id=EDGE)
    assert _select("SELECT balance_toman FROM representatives WHERE id=202")[0]==900
    with database.get_db() as conn:
        assert _edge_debt(conn,702)==600


def test_changed_quote_binding_cannot_retarget_a_settlement(finance):
    quote,order=_settlement_quote()
    with database.get_db() as conn:
        snapshot=json.loads(conn.execute("SELECT spec_json FROM quotes WHERE quote_id=?",(quote["quote_id"],)).fetchone()[0])
        snapshot["spec"]["settlement"]["parent_key"]="rep:999"
        # Simulate damaged storage beyond the normal immutable-quote SQL guard.
        conn.execute("DROP TRIGGER quote_immutable_update")
        conn.execute("UPDATE quotes SET spec_json=? WHERE quote_id=?",(json.dumps(snapshot),quote["quote_id"]))
    with database.get_db() as conn,pytest.raises(ValueError,match="انگشت"):
        payment_service.create_card_attempt(conn,order_id=order["order_id"],actor_tg_id=REP,bot_id=OTHER_BOT,now=int(time.time()))


def test_root_card_list_and_detail_mask_actual_encrypted_destination(db):
    import database
    from crypto_store import encrypt_secret
    from test_callback_confirmations import BOT, OWNER, ROOT, _button, _press
    with database.get_db() as conn:
        conn.execute("INSERT INTO bank_cards(merchant_key,card_number_cipher,card_holder,bank_name) "
                     "VALUES('root',?,'Fixture','Test'),('rep:202',?,'Other','Test')",
                     (encrypt_secret("4111111111124421", "hstagent/columns/v1"),
                      encrypt_secret("4111111111127788", "hstagent/columns/v1")))
    listing = _press("v52:cards", actor=ROOT, role="super_admin")
    detail = _press(_button(listing, "v52:card:1:"), actor=ROOT, role="super_admin")
    assert "4421" in detail.text and "4111111111124421" not in detail.text
    assert "7788" not in listing.text
    assert _button(detail, "v52:cardcfg:")
    denied = _press("v52:card:2", actor=ROOT, role="super_admin").text
    assert "7788" not in denied and "در دسترس نیست" in denied
    query = SimpleNamespace(data="v52:cards", answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=OWNER),
                             effective_chat=SimpleNamespace(id=OWNER, type="private"))
    ctx = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._dispatch_v52_callback(update, ctx, role="user"))
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_not_awaited()
    assert "4421" not in str(query.answer.call_args.args)

