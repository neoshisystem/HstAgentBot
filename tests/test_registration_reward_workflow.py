"""Registration, queue snapshots and durable referral entitlement acceptance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

import admin_panel
import checkout_promotions
import database
import registration_service as reg
import rep_bot
import user_portal
from quote_service import create_quote
from test_v52_bugfix_s51 import (
    s51, BOT_ID, REP_BOT_ID, ROOT_TG_ID, JOINER_TG_ID, REFERRER_TG_ID, NOW,
    FakeBot, make_context, make_update, _set_setting, _code_of, _status_of, _callbacks,
)
from test_callback_confirmations import db, OWNER, ROOT
from test_paid_renewal_worker import panel, _approve
from test_paid_goods_worker import product


def purchase(conn, oid, *, user=JOINER_TG_ID, amount=101, status="completed",
             purpose="digital_product_buy", test=False, actor=None):
    quote = create_quote(conn, actor_tg_id=actor or user, bot_id=BOT_ID, merchant_key="root",
                         purpose=purpose, amount_toman=amount,
                         spec={"payer_tg_id": user, "is_test": test}, price_edges=[], now=NOW)
    conn.execute("INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
                 "payment_rail,amount_toman,status,received_toman,created_at,expires_at) "
                 "VALUES(?,?,?,?,'root',?,'card_to_card',?,?,?, ?,?)",
                 (oid, quote["quote_id"], actor or user, BOT_ID, purpose, amount, status, amount, NOW, NOW+1800))


def referred(*, mode="open", signup=0, first=0, percent=0):
    for key, value in (("registration_mode",mode),("referral_signup_bonus",signup),
                       ("referral_first_purchase_bonus",first),("referral_purchase_reward_percent",percent),
                       ("referral_budget_toman",1000000),("referral_reward_cap_toman",100000)):
        _set_setting(key,str(value))
    code = _code_of(REFERRER_TG_ID)
    with database.get_db() as conn:
        reg.register(conn,user_id=JOINER_TG_ID,bot_id=BOT_ID,invite_code=code,now=NOW)


def queue_users(count, *, rep_id=None, start=710000):
    with database.get_db() as conn:
        for i in range(count):
            conn.execute("INSERT INTO bot_users(telegram_id,full_name,registration_status,origin_bot_id,assigned_rep_id) "
                         "VALUES(?,?,'pending_approval',?,?)",(start+i,f"Applicant{i}",REP_BOT_ID if rep_id else BOT_ID,rep_id))
    return list(range(start,start+count))


def admin(action, *, actor=ROOT_TG_ID, bot=None, context=None, scope="admin"):
    update, query, _ = make_update(data=f"{scope}:{action}",user_id=actor)
    context = context or make_context(bot=bot)
    parts=action.split(":",1)
    asyncio.run(rep_bot._handle_registration_admin(update,context,scope=scope,action=parts[0],
                                                  sub_action=parts[1] if len(parts)>1 else ""))
    return query,context


def draft():
    return {"bot_id":BOT_ID,"actor_id":JOINER_TG_ID,"chat_id":JOINER_TG_ID,"expires_at":int(time.time())+60}


def test_open_admission_is_decided_once_before_policy_changes(s51):
    with database.get_db() as conn:
        reg.register(conn,user_id=JOINER_TG_ID,bot_id=BOT_ID)
        stamp=conn.execute("SELECT registration_decided_at FROM bot_users WHERE telegram_id=?",(JOINER_TG_ID,)).fetchone()[0]
    assert stamp is not None
    _set_setting("registration_mode","referral_only")
    with database.get_db() as conn:
        assert reg.register(conn,user_id=JOINER_TG_ID,bot_id=BOT_ID)["status"]=="approved"
        assert conn.execute("SELECT registration_decided_at FROM bot_users WHERE telegram_id=?",(JOINER_TG_ID,)).fetchone()[0]==stamp


def test_dedicated_bot_uses_owner_policy_assignment_and_notice(s51):
    with database.get_db() as conn:
        reg.set_mode(conn,mode="approval_required",rep_id=s51["rep_id"])
    update,_,_=make_update(text="/start",user_id=JOINER_TG_ID)
    context=make_context(bot=FakeBot(REP_BOT_ID))
    asyncio.run(rep_bot.start_cmd(update,context))
    assert _status_of(JOINER_TG_ID)=="pending_approval"
    with database.get_db() as conn:
        row=conn.execute("SELECT assigned_rep_id,origin_bot_id FROM bot_users WHERE telegram_id=?",(JOINER_TG_ID,)).fetchone()
        assert tuple(row)==(s51["rep_id"],REP_BOT_ID)
    assert any(item["chat_id"]==ROOT_TG_ID+5 for item in context.bot.sent)


def test_rep_approval_switch_does_not_modify_global_or_other_rep(s51):
    _set_setting("referral_requires_approval","0")
    admin("reg_toggle_approval",actor=ROOT_TG_ID+5,bot=FakeBot(REP_BOT_ID),scope="rep")
    with database.get_db() as conn:
        assert reg._setting(conn,"referral_requires_approval")=="0"
        assert reg.requires_approval(conn,rep_id=s51["rep_id"])
        assert not reg.requires_approval(conn,bot_id=BOT_ID)


def test_signup_amount_is_frozen_at_approval_not_notification(s51):
    referred(mode="approval_required",signup=101)
    with database.get_db() as conn:
        reg.approve(conn,user_id=JOINER_TG_ID,actor_id=ROOT_TG_ID)
    _set_setting("referral_signup_bonus","999")
    assert reg.pay_signup_bonus(JOINER_TG_ID)["amount_toman"]==101


def test_fabricated_purchase_cannot_grant_reward(s51):
    referred(first=500)
    with pytest.raises(reg.RegistrationError):
        reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="not-a-purchase",order_amount=101)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0


def test_real_prior_purchase_prevents_later_first_purchase_reward(s51):
    referred(first=500)
    with database.get_db() as conn:
        purchase(conn,"old")
        purchase(conn,"new")
    result=reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="new",order_amount=101)
    assert result["status"]=="not_first_purchase"
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0


def test_disabled_first_purchase_does_not_pay_second_after_enabling(s51):
    referred(first=0)
    with database.get_db() as conn:
        purchase(conn,"first")
    assert reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="first",order_amount=101)["status"]=="disabled"
    _set_setting("referral_first_purchase_bonus","500")
    with database.get_db() as conn:
        purchase(conn,"second")
    assert reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="second",order_amount=101)["status"]=="not_first_purchase"


@pytest.mark.parametrize("bad",["0invalid","ZZZZZZZZ",""])
def test_invalid_referral_input_preserves_original_deadline(s51,bad):
    _set_setting("registration_mode","referral_only")
    context=make_context({"referral_pending":draft()})
    deadline=context.user_data["referral_pending"]["expires_at"]
    update,_,message=make_update(text=bad,user_id=JOINER_TG_ID)
    asyncio.run(rep_bot.handle_message(update,context))
    assert context.user_data["referral_pending"]["expires_at"]==deadline
    assert "نامعتبر" in message.replies[-1][0]
    update,_,_=make_update(text=_code_of(REFERRER_TG_ID),user_id=JOINER_TG_ID)
    asyncio.run(rep_bot.handle_message(update,context))
    assert _status_of(JOINER_TG_ID)=="approved"
    assert "referral_pending" not in context.user_data


@pytest.mark.parametrize("change",[{"expires_at":0},{"bot_id":777},{"actor_id":777},{"chat_id":777}])
def test_expired_or_foreign_referral_draft_cannot_be_used(s51,change):
    _set_setting("registration_mode","referral_only")
    state=draft();state.update(change)
    context=make_context({"referral_pending":state})
    update,_,_=make_update(text=_code_of(REFERRER_TG_ID),user_id=JOINER_TG_ID)
    asyncio.run(rep_bot.handle_message(update,context))
    assert "referral_pending" not in context.user_data
    with database.get_db() as conn:
        assert conn.execute("SELECT referred_by_user_id FROM bot_users WHERE telegram_id=?",(JOINER_TG_ID,)).fetchone()[0] is None


def test_pending_queue_can_reach_the_fifty_first_request(s51):
    targets=queue_users(51)
    query,_=admin("pending_reg:6")
    callbacks=_callbacks(query.edits[-1][1]["reply_markup"])
    assert f"admin:reg_approve:{targets[0]}" in callbacks
    assert "admin:pending_reg:5" in callbacks
    assert len(query.edits[-1][0])<4096


def test_bulk_approval_is_bound_to_displayed_page_and_skips_moved_rows(s51):
    targets=queue_users(12)
    query,_=admin("pending_reg")
    callback=next(c for c in _callbacks(query.edits[-1][1]["reply_markup"]) if ":reg_approve_all" in c)
    assert len(callback.split(":"))==3
    newcomer=queue_users(1,start=800000)[0]
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET assigned_rep_id=? WHERE telegram_id=?",(s51["rep_id"],targets[-1]))
    admin(callback.split(":",1)[1])
    assert _status_of(newcomer)=="pending_approval"
    assert _status_of(targets[0])=="pending_approval"
    assert _status_of(targets[-1])=="pending_approval"
    assert sum(_status_of(t)=="approved" for t in targets)==9
    admin(callback.split(":",1)[1])
    assert sum(_status_of(t)=="approved" for t in targets)==9


def test_invitee_list_reaches_page_three_and_never_other_referrers(s51):
    targets=queue_users(21)
    with database.get_db() as conn:
        conn.executemany("UPDATE bot_users SET referred_by_user_id=? WHERE telegram_id=?",[(REFERRER_TG_ID,t) for t in targets])
    update,query,_=make_update(data="user:referral_list:3",user_id=REFERRER_TG_ID)
    asyncio.run(user_portal.handle_user_callbacks(update,make_context()))
    text,kwargs=query.edits[-1]
    assert "Applicant0" in text and "Applicant20" not in text
    assert "user:referral_list:2" in _callbacks(kwargs["reply_markup"])


def test_approval_and_entitlement_roll_back_together(s51,monkeypatch):
    import referral_reward_pipeline as rewards
    referred(mode="approval_required",signup=100)
    def fail(*args,**kwargs):
        raise RuntimeError("interrupted before staging")
    monkeypatch.setattr(rewards,"stage_signup",fail)
    with pytest.raises(RuntimeError),database.get_db() as conn:
        reg.approve(conn,user_id=JOINER_TG_ID,actor_id=ROOT_TG_ID)
    assert _status_of(JOINER_TG_ID)=="pending_approval"


def test_worker_recovers_after_reopen_and_concurrent_replay(s51):
    import referral_reward_pipeline as rewards
    referred(mode="approval_required",signup=101)
    with database.get_db() as conn:
        reg.approve(conn,user_id=JOINER_TG_ID,actor_id=ROOT_TG_ID)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _:rewards.process_pending(),range(2)))
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==101
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM referral_rewards").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger WHERE user_id=?",(REFERRER_TG_ID,)).fetchone()[0]==1


def test_partial_reward_posting_rolls_back_and_worker_retries(s51):
    import referral_reward_pipeline as rewards
    referred(signup=101)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_reward BEFORE INSERT ON referral_rewards BEGIN SELECT RAISE(ABORT,'cut'); END")
    rewards.process_pending(now=NOW)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger WHERE user_id=?",(REFERRER_TG_ID,)).fetchone()[0]==0
        conn.execute("DROP TRIGGER fail_reward")
    rewards.process_pending(now=NOW+61)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==101


@pytest.mark.parametrize("purpose,test",[("wallet_topup",False),("vpn_buy",True)])
def test_nonpurchase_or_test_does_not_consume_first_reward(s51,purpose,test):
    import referral_reward_pipeline as rewards
    referred(first=100,percent=50)
    with database.get_db() as conn:
        purchase(conn,"ignored",purpose=purpose,test=test)
        conn.execute("BEGIN IMMEDIATE") if not conn.in_transaction else None
        checkout_promotions.complete_promotions(conn,"ignored",now=NOW)
        purchase(conn,"real",actor=ROOT_TG_ID)
        checkout_promotions.complete_promotions(conn,"real",now=NOW)
    rewards.process_pending()
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==151


def test_completed_reward_reversed_after_refund_without_a_second_reward(s51):
    import referral_reward_pipeline as rewards
    referred(first=100)
    with database.get_db() as conn:
        purchase(conn,"earned")
        checkout_promotions.complete_promotions(conn,"earned",now=NOW)
        conn.execute("UPDATE payment_orders SET status='closed_refunded' WHERE order_id='earned'")
    _set_setting("referral_first_purchase_bonus","900")
    rewards.process_pending()
    # SVC-51: refund of the earning purchase reverses the reward once;
    # the first-purchase marker prevents earning it again.
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0


@pytest.mark.parametrize("attack",["actor","bot","expiry","scope"])
def test_queue_preview_rejects_wrong_context_without_decision(s51,attack):
    import registration_queue as queue
    from confirmation_service import ConfirmationError
    target=queue_users(1,rep_id=s51["rep_id"])[0]
    identity=dict(actor_id=ROOT_TG_ID,bot_id=BOT_ID,scope="admin",rep_id=None)
    with database.get_db() as conn:
        *_,nonce=queue.page(conn,**identity,now=NOW)
    args={**identity,"nonce":nonce,"now":NOW+1}
    if attack=="actor": args["actor_id"]=REFERRER_TG_ID
    if attack=="bot": args["bot_id"]=REP_BOT_ID
    if attack=="expiry": args["now"]=NOW+300
    if attack=="scope": args.update(actor_id=ROOT_TG_ID+5,scope="rep",rep_id=s51["rep_id"])
    with pytest.raises((reg.RegistrationError,ConfirmationError)),database.get_db() as conn:
        queue.approve_page(conn,**args)
    assert _status_of(target)=="pending_approval"


def test_rep_cannot_decide_foreign_or_reassigned_applicant(s51):
    target=queue_users(1)[0]
    query,_=admin(f"reg_approve:{target}",actor=ROOT_TG_ID+5,bot=FakeBot(REP_BOT_ID),scope="rep")
    assert _status_of(target)=="pending_approval"
    assert query.answers[-1][1]


def test_callback_cancel_discards_referral_input(s51):
    context=make_context({"referral_pending":draft()})
    update,_,_=make_update(data="user:reg_status",user_id=JOINER_TG_ID)
    asyncio.run(user_portal.handle_user_callbacks(update,context))
    assert "referral_pending" not in context.user_data


def test_actual_paid_renewal_stages_reward_without_ui_continuation(panel):
    import paid_renewal
    import referral_reward_pipeline as rewards
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET referred_by_user_id=? WHERE telegram_id=?",(ROOT,OWNER))
    _set_setting("referral_first_purchase_bonus","900")
    _set_setting("referral_budget_toman","1000000")
    _set_setting("referral_reward_cap_toman","100000")
    _,now=_approve()
    paid_renewal.process_pending(clock=lambda:now)
    with database.get_db() as conn:
        assert conn.execute("SELECT status FROM payment_orders").fetchone()[0]=="completed"
        assert conn.execute("SELECT state FROM referral_reward_intents WHERE reward_type='first_purchase'").fetchone()[0]=="pending"
    writes=panel.writes
    rewards.process_pending()
    paid_renewal.process_pending(clock=lambda:now+1)
    rewards.process_pending()
    assert panel.writes==writes
    assert database.get_user_wallet_balance(ROOT)==900


@pytest.mark.parametrize("resolution",[False,True])
@pytest.mark.parametrize("action",["buy","renew"])
def test_successful_legacy_completion_freezes_first_reward(s51,resolution,action,monkeypatch):
    import referral_reward_pipeline as rewards
    referred(first=100)
    database.record_user_payment(JOINER_TG_ID,500000,"fixture",ROOT_TG_ID,"Root")
    with database.get_db() as conn:
        conn.execute("INSERT INTO pricing_plans(plan_code,name,gb,days,user_price,rep_price,is_active) VALUES('REF','Referral',1,30,101,100,1)")
        conn.execute("INSERT INTO accounts(account_code,email,owner_tg_id,is_test) VALUES('REFACC','ref@example.invalid',?,0)",(JOINER_TG_ID,))
    intent=database.create_user_action_intent(user_id=JOINER_TG_ID,action_type=action,
        account_code="REFACC" if action=="renew" else None,
        account_email="ref@example.invalid" if action=="renew" else None,
        plan_code="REF",plan_name="Referral",gb=1,days=30,amount=101)
    started=database.begin_user_action_intent(intent,JOINER_TG_ID,action)
    assert started["status"]=="started"
    binding={"account_code":"REFACC","account_email":"ref@example.invalid"}
    if resolution:
        stage=rewards.stage_purchase
        def interrupted(*args,**kwargs):
            raise RuntimeError("cut before staging reward")
        monkeypatch.setattr(rewards,"stage_purchase",interrupted)
        with pytest.raises(RuntimeError):
            database.complete_user_action_intent(intent,JOINER_TG_ID,started["lock_key"],started["lock_token"],**binding)
        assert database.get_user_action_intent(intent,JOINER_TG_ID)["status"]=="processing"
        monkeypatch.setattr(rewards,"stage_purchase",stage)
        database.mark_user_action_intent_for_reconciliation(intent,JOINER_TG_ID,started["lock_key"],started["lock_token"],"uncertain external result",**binding)
        database.resolve_user_action_intent(intent,ROOT_TG_ID,"Root","APPLIED","APPLIED: exact offline client was verified successfully")
    else:
        database.complete_user_action_intent(intent,JOINER_TG_ID,started["lock_key"],started["lock_token"],**binding)
    rewards.process_pending()
    # SVC-51: refund of the earning purchase reverses the reward once;
    # the first-purchase marker prevents earning it again.
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0


def test_first_program_credit_preserves_existing_legacy_balance(s51):
    referred(signup=100)
    database.record_user_payment(REFERRER_TG_ID,1000,"fixture prior funds",ROOT_TG_ID,"Root")
    reg.pay_signup_bonus(JOINER_TG_ID)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==1100


def test_rep_policy_and_pending_scope_survive_other_bot_owner(s51):
    with database.get_db() as conn:
        reg.set_mode(conn,mode="approval_required",rep_id=s51["rep_id"])
        reg.register(conn,user_id=JOINER_TG_ID,bot_id=REP_BOT_ID,rep_id=s51["rep_id"])
        result=reg.register(conn,user_id=JOINER_TG_ID,bot_id=BOT_ID)
        assert result["status"]=="pending_approval"
        assert result["rep_id"]==s51["rep_id"]
        conn.execute("INSERT INTO representatives(rep_code,name,telegram_id,scope_filter,is_active) VALUES('OTHER','Other',9999,'all',1)")
        other=conn.execute("SELECT id FROM representatives WHERE rep_code='OTHER'").fetchone()[0]
        reg.set_requires_approval(conn,False,rep_id=other)
        reg.set_requires_approval(conn,True,rep_id=s51["rep_id"])
        conn.execute("UPDATE bot_registry SET rep_id=? WHERE bot_id=?",(other,REP_BOT_ID))
        assert reg.list_pending(conn,rep_id=other)==[]
        assert reg.requires_approval(conn,rep_id=s51["rep_id"])
        assert not reg.requires_approval(conn,rep_id=other)


def test_two_bulk_consumers_apply_one_snapshot(s51):
    import registration_queue as queue
    targets=queue_users(4)
    identity=dict(actor_id=ROOT_TG_ID,bot_id=BOT_ID,scope="admin",rep_id=None)
    with database.get_db() as conn:
        *_,nonce=queue.page(conn,**identity,now=NOW)
    def consume(_):
        with database.get_db() as conn:
            return queue.approve_page(conn,**identity,nonce=nonce,now=NOW+1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        changes=list(pool.map(consume,range(2)))
    assert sorted(map(len,changes))==[0,4]
    assert all(_status_of(target)=="approved" for target in targets)


def test_root_queue_includes_dedicated_bot_but_rep_only_sees_own(s51):
    own=queue_users(1,rep_id=s51["rep_id"])[0]
    root_target=queue_users(1,start=810000)[0]
    query,_=admin("pending_reg")
    callbacks=_callbacks(query.edits[-1][1]["reply_markup"])
    assert f"admin:reg_approve:{own}" in callbacks
    assert f"admin:reg_approve:{root_target}" in callbacks
    query,_=admin("pending_reg",scope="rep",actor=ROOT_TG_ID+5,bot=FakeBot(REP_BOT_ID))
    callbacks=_callbacks(query.edits[-1][1]["reply_markup"])
    assert f"rep:reg_approve:{own}" in callbacks
    assert f"rep:reg_approve:{root_target}" not in callbacks


def test_legacy_test_debit_does_not_take_first_real_purchase_reward(s51):
    referred(first=100)
    with database.get_db() as conn:
        conn.execute("INSERT INTO accounts(account_code,email,owner_tg_id,is_test) VALUES('TEST','test@example.invalid',?,1)",(JOINER_TG_ID,))
        conn.execute("INSERT INTO financial_ledger(user_id,account_code,email,transaction_type,amount,balance_after,description,actor_id) "
                     "VALUES(?,'TEST','test@example.invalid','debit',10,0,'test fixture',?)",(JOINER_TG_ID,ROOT_TG_ID))
        purchase(conn,"first-real")
    assert reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="first-real",order_amount=101)["amount_toman"]==100


def test_first_purchase_amount_cannot_be_forged(s51):
    referred(first=100,percent=10)
    with database.get_db() as conn:
        purchase(conn,"actual",amount=1000)
    with pytest.raises(reg.RegistrationError):
        reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="actual",order_amount=1000000)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==0


def test_text_cancel_and_exact_ttl_leave_no_referral(s51,monkeypatch):
    for text,expire in (("cancel",False),(_code_of(REFERRER_TG_ID),True)):
        state=draft()
        if expire:
            monkeypatch.setattr(time,"time",lambda:state["expires_at"])
        context=make_context({"referral_pending":state})
        update,_,_=make_update(text=text,user_id=JOINER_TG_ID)
        asyncio.run(rep_bot.handle_message(update,context))
        assert "referral_pending" not in context.user_data
    with database.get_db() as conn:
        assert reg.referral_of(conn,JOINER_TG_ID) is None


def test_failed_reward_does_not_starve_the_next_pending_recipient(s51,monkeypatch):
    import referral_reward_pipeline as rewards
    referred(signup=100)
    second=JOINER_TG_ID+5
    database.ensure_bot_user(second,"second","Second")
    with database.get_db() as conn:
        reg.register(conn,user_id=second,bot_id=BOT_ID,invite_code=_code_of(REFERRER_TG_ID))
    credit=database.credit_referral_reward
    def selective_failure(referrer,referred,*args,**kwargs):
        if referred==JOINER_TG_ID:
            raise RuntimeError("recipient needs repair")
        return credit(referrer,referred,*args,**kwargs)
    monkeypatch.setattr(database,"credit_referral_reward",selective_failure)
    rewards.process_pending(limit=1,now=NOW)
    rewards.process_pending(limit=1,now=NOW+1)
    assert database.get_user_wallet_balance(REFERRER_TG_ID)==100
    with database.get_db() as conn:
        assert tuple(conn.execute("SELECT state,attempts,next_attempt_at FROM referral_reward_intents WHERE referred_user_id=?",(JOINER_TG_ID,)).fetchone())==("pending",1,NOW+60)


def test_definitely_unapplied_legacy_attempt_does_not_count_as_purchase(s51):
    referred(first=100)
    database.record_user_payment(JOINER_TG_ID,1000,"fixture",ROOT_TG_ID,"Root")
    with database.get_db() as conn:
        conn.execute("INSERT INTO pricing_plans(plan_code,name,gb,days,user_price,rep_price,is_active) VALUES('FAIL','Failure',1,30,101,100,1)")
    intent=database.create_user_action_intent(user_id=JOINER_TG_ID,action_type="buy",
        plan_code="FAIL",plan_name="Failure",gb=1,days=30,amount=101)
    started=database.begin_user_action_intent(intent,JOINER_TG_ID,"buy")
    database.mark_user_action_intent_for_reconciliation(intent,JOINER_TG_ID,started["lock_key"],started["lock_token"],"inspect no-write evidence")
    database.resolve_user_action_intent(intent,ROOT_TG_ID,"Root","REFUND_NOT_APPLIED",
        "REFUND_NOT_APPLIED: exact offline client was absent and no write was applied")
    with database.get_db() as conn:
        purchase(conn,"real-after-failure")
    assert reg.pay_first_purchase_reward(JOINER_TG_ID,order_id="real-after-failure",order_amount=101)["amount_toman"]==100


def _membership_dump():
    with database.get_db() as conn:
        return list(conn.iterdump())


@pytest.mark.parametrize("state", ["missing", "deleted", "undecided", "blocked", "pending_approval", "rejected"])
@pytest.mark.parametrize("entry", ["callback", "text"])
def test_restricted_customer_entry(s51, state, entry):
    uid = JOINER_TG_ID
    _set_setting("registration_mode", "approval_required")
    if state == "missing":
        uid += 345
    elif state == "deleted":
        assert database.delete_bot_user(uid)
    elif state != "undecided":
        with database.get_db() as conn:
            if state == "blocked":
                conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (uid,))
            else:
                conn.execute("UPDATE bot_users SET registration_status=? WHERE telegram_id=?", (state, uid))
    update, query, message = make_update(data="user:receipts" if entry == "callback" else "",
                                         text="1234", user_id=uid)
    ctx = make_context()
    before = _membership_dump()
    if entry == "callback":
        asyncio.run(rep_bot.handle_callback(update, ctx))
        assert not query.edits and query.answers[-1][1]
    else:
        update.callback_query = None
        ctx.user_data["user_state"] = {"action": "awaiting_link_code", "ts": time.time(),
                                       "bot_id": BOT_ID, "actor_tg_id": uid}
        asyncio.run(rep_bot.handle_message(update, ctx))
        assert "/start" in message.replies[-1][0]
    assert before == _membership_dump()


def test_registration_restart_does_not_admit_new_row(s51):
    _set_setting("registration_mode", "approval_required")
    database.init_db()
    with database.get_db() as conn:
        assert reg.register(conn, user_id=JOINER_TG_ID, bot_id=BOT_ID)["status"] == reg.STATUS_PENDING


def test_restricted_rep_bot_and_undecided_origin(s51):
    import authorization_policy as policy
    with database.get_db() as conn:
        reg.set_mode(conn, mode="approval_required", rep_id=s51["rep_id"])
        with pytest.raises(PermissionError):
            policy.current(conn, JOINER_TG_ID, bot_id=REP_BOT_ID)
        conn.execute("UPDATE bot_users SET origin_bot_id=?,assigned_rep_id=? WHERE telegram_id=?",
                     (REP_BOT_ID, s51["rep_id"], JOINER_TG_ID))
        result = reg.register(conn, user_id=JOINER_TG_ID, bot_id=BOT_ID)
        assert result["status"] == reg.STATUS_PENDING


def test_legacy_restricted_entry_and_staff(s51):
    import authorization_policy as policy
    _set_setting("registration_mode", "referral_only")
    with database.get_db() as conn:
        policy.current(conn, ROOT_TG_ID, bot_id=BOT_ID)
        policy.current(conn, ROOT_TG_ID+5, bot_id=REP_BOT_ID)
        conn.execute("UPDATE bot_users SET role='rep' WHERE telegram_id=?", (JOINER_TG_ID,))
        with pytest.raises(PermissionError):
            policy.current(conn, JOINER_TG_ID, bot_id=BOT_ID)
        assert reg.register(conn, user_id=JOINER_TG_ID, bot_id=BOT_ID)["status"] == reg.STATUS_AWAITING_REFERRAL
    assert database.is_user_blocked(998877)
    update, q, _ = make_update(data="user:reg_status", user_id=JOINER_TG_ID)
    asyncio.run(rep_bot.handle_callback(update, make_context()))
    assert q.edits


@pytest.mark.parametrize("state", ["approved", "pending_approval", "rejected", "blocked"])
def test_delete_requires_fresh_start_without_erasing_restrictions(s51, state):
    import authorization_policy as policy
    uid = JOINER_TG_ID
    with database.get_db() as conn:
        reg.set_mode(conn, mode="approval_required", rep_id=s51["rep_id"])
        reg.register(conn, user_id=uid, bot_id=REP_BOT_ID, rep_id=s51["rep_id"])
        if state == "rejected":
            reg.reject(conn, user_id=uid, actor_id=ROOT_TG_ID)
        if state == "approved":
            reg.approve(conn, user_id=uid, actor_id=ROOT_TG_ID)
        if state == "blocked":
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (uid,))
    assert database.delete_bot_user(uid)
    with database.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM bot_users WHERE telegram_id=?", (uid,)).fetchone()
    assert database.is_user_blocked(uid)
    database.ensure_bot_user(uid)
    with database.get_db() as conn:
        with pytest.raises(PermissionError):
            policy.current(conn, uid, bot_id=BOT_ID)
        if state == "blocked":
            assert database.is_user_blocked(uid, onboarding=True)
            return
        result = reg.register(conn, user_id=uid, bot_id=BOT_ID)
        assert result["status"] == ("rejected" if state == "rejected" else "pending_approval")
        assert conn.execute("SELECT origin_bot_id FROM bot_users WHERE telegram_id=?", (uid,)).fetchone()[0] == REP_BOT_ID


def test_rejoin_does_not_duplicate_signup_reward(s51):
    referred(signup=100)
    reg.pay_signup_bonus(JOINER_TG_ID)
    def history():
        with database.get_db() as conn:
            return [list(map(tuple, conn.execute("SELECT * FROM " + table))) for table in
                    ("financial_ledger", "referral_rewards", "referral_reward_intents", "user_wallets", "audit_logs")]
    before = history()
    assert before[1] and before[2]
    assert database.delete_bot_user(JOINER_TG_ID)
    database.ensure_bot_user(JOINER_TG_ID)
    with database.get_db() as conn:
        reg.register(conn, user_id=JOINER_TG_ID, bot_id=BOT_ID, invite_code=_code_of(REFERRER_TG_ID))
    reg.pay_signup_bonus(JOINER_TG_ID)
    assert before == history()



@pytest.mark.parametrize("phase", ["pending", "completed", "worker_during_absence"])
def test_membership_delete_preserves_paid_history(product, phase):
    from types import SimpleNamespace
    from test_wallet_checkout_worker import _press, _quote_amount, _fund, _confirm_button, _now, _capture_count
    from test_paid_goods_worker import _stage, _deliver, _state
    from test_support_workflow import ticket
    from test_callback_confirmations import BOT
    ticket(rep=False)
    pricing = _press(f"v52:goods:{product['id']}")
    _fund(_quote_amount())
    _press(_confirm_button(pricing))
    now = _now()
    _stage(now)
    calls = []

    async def send(**kwargs):
        calls.append(kwargs["chat_id"])
        return SimpleNamespace(message_id=90)

    if phase == "completed":
        _deliver(send, now)
        assert _state()[0] == "completed" and calls == [OWNER]
    else:
        assert _state()[:3] == ("accepted", "ready", "pending")

    def history():
        with database.get_db() as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0]
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            return {table: list(map(tuple, conn.execute("SELECT * FROM " + table))) for table in
                    ("financial_ledger", "user_wallets", "financial_holds", "payment_orders",
                     "goods_fulfillments", "delivery_outbox", "scheduled_jobs", "digital_inventory",
                     "support_tickets", "audit_logs")}

    before = history()
    assert before["support_tickets"] and before["financial_ledger"]
    assert database.delete_bot_user(OWNER)
    assert history() == before
    if phase == "worker_during_absence":
        _deliver(send, now+10)
        assert not calls
        assert _state() == ("accepted", "exception", "delivery_blocked", "operator_review")
    database.ensure_bot_user(OWNER)
    with database.get_db() as conn:
        reg.register(conn, user_id=OWNER, bot_id=BOT)
    _stage(now+60)
    _deliver(send, now+60)
    _deliver(send, now+120)
    assert _capture_count() == 1
    if phase == "worker_during_absence":
        assert not calls and _state()[-1] == "operator_review"
    else:
        assert calls == [OWNER] and _state()[0] == "completed"


def test_registration_migration_preserves_only_preexisting_rows(s51):
    import authorization_policy as policy
    _set_setting("registration_mode", "approval_required")
    with database.get_db() as conn:
        conn.execute("ALTER TABLE bot_users DROP COLUMN registration_decided_at")
    database.init_db()
    database.ensure_bot_user(890001)
    database.init_db()
    with database.get_db() as conn:
        policy.current(conn, JOINER_TG_ID, bot_id=BOT_ID)
        with pytest.raises(PermissionError):
            policy.current(conn, 890001, bot_id=BOT_ID)


def test_private_admission_entry_and_origin_scope(s51):
    uid = JOINER_TG_ID
    with database.get_db() as conn:
        reg.set_mode(conn, mode="approval_required", rep_id=s51["rep_id"])
    ctx = make_context(bot=FakeBot(REP_BOT_ID))
    update, query, _ = make_update(data="user:receipts", user_id=uid)
    before = _membership_dump()
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert not query.edits and before == _membership_dump()
    start, _, _ = make_update(text="/start", user_id=uid)
    asyncio.run(rep_bot.start_cmd(start, ctx))
    assert _status_of(uid) == reg.STATUS_PENDING
    for chat_id in (-777, uid + 1):
        invalid, q, _ = make_update(data="user:referral_code", user_id=uid)
        invalid.effective_chat.id = chat_id
        invalid.effective_chat.type = "supergroup" if chat_id < 0 else "private"
        before = _membership_dump()
        asyncio.run(rep_bot.handle_callback(invalid, ctx))
        assert not q.edits and before == _membership_dump()
    with database.get_db() as conn:
        reg.approve(conn, user_id=uid, actor_id=ROOT_TG_ID)
    foreign, q, _ = make_update(data="user:receipts", user_id=uid)
    asyncio.run(rep_bot.handle_callback(foreign, make_context()))
    # CP0166 SVC-48: a decided, approved customer is not locked to the
    # origin bot; the primary bot serves the same private receipts page.
    assert "سوابق پرداخت" in q.edits[-1][0]
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert "سوابق پرداخت" in query.edits[-1][0]


def test_repeated_removal_and_explicit_unblock(s51):
    uid = JOINER_TG_ID
    database.set_user_block_status(uid, True)
    assert database.delete_bot_user(uid)
    database.ensure_bot_user(uid)
    assert database.delete_bot_user(uid)
    assert database.is_user_blocked(uid, onboarding=True)
    database.set_user_block_status(uid, False)
    assert not database.is_user_blocked(uid, onboarding=True)
    assert database.is_user_blocked(uid)
    update, _, _ = make_update(text="/start", user_id=uid)
    asyncio.run(rep_bot.start_cmd(update, make_context()))
    assert not database.is_user_blocked(uid)


@pytest.mark.parametrize("operation", ["create", "submit", "attach"])
def test_legacy_receipt_entry_rechecks_admission(s51, operation):
    uid = JOINER_TG_ID
    draft = database.create_payment_receipt(uid, "end_user", 100)
    _set_setting("registration_mode", "approval_required")
    before = _membership_dump()
    with pytest.raises(PermissionError):
        if operation == "create":
            database.create_payment_receipt(uid, "end_user", 100)
        else:
            database.submit_payment_receipt(uid, "end_user", 100, "fixture-photo", source_bot_id=BOT_ID,
                                            receipt_id_or_code=draft if operation == "attach" else None)
    assert before == _membership_dump()


def test_origin_owner_resolved_when_rep_hint_is_missing(s51):
    with database.get_db() as conn:
        reg.set_mode(conn, mode="approval_required", rep_id=s51["rep_id"])
        conn.execute("UPDATE bot_users SET origin_bot_id=? WHERE telegram_id=?", (REP_BOT_ID, JOINER_TG_ID))
        assert reg.register(conn, user_id=JOINER_TG_ID, bot_id=BOT_ID)["status"] == reg.STATUS_PENDING


def test_admin_delete_and_customer_reentry(s51):
    uid = JOINER_TG_ID
    ctx = make_context()
    _set_setting("registration_mode", "approval_required")
    foreign, _, _ = make_update(data=f"admin:do_del_user:{uid}", user_id=REFERRER_TG_ID)
    before = _membership_dump()
    asyncio.run(rep_bot.handle_callback(foreign, make_context()))
    assert before == _membership_dump()
    update, query, _ = make_update(data=f"admin:confirm_del_user:{uid}", user_id=ROOT_TG_ID)
    asyncio.run(rep_bot.handle_callback(update, ctx))
    buttons = _callbacks(query.edits[-1][1]["reply_markup"])
    query.data = next(cb for cb in buttons if cb.startswith("admin:do_del_user:"))
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert not _status_of(uid)
    start, _, _ = make_update(text="/start", user_id=uid)
    asyncio.run(rep_bot.start_cmd(start, make_context()))
    assert _status_of(uid) == reg.STATUS_PENDING


def test_global_profile_still_requires_secondary_admission(db):
    import authorization_policy as policy
    from test_callback_confirmations import OTHER_BOT
    with database.get_db() as conn:
        policy.current(conn, OWNER, bot_id=OTHER_BOT, global_profile=True)
        with pytest.raises(PermissionError):
            policy.current(conn, OWNER, bot_id=OTHER_BOT)
        reg.set_mode(conn, mode="approval_required", bot_id=OTHER_BOT)
        with pytest.raises(PermissionError):
            policy.current(conn, OWNER, bot_id=OTHER_BOT, global_profile=True)
        with pytest.raises(PermissionError):
            policy.current(conn, 987651, bot_id=OTHER_BOT, global_profile=True)
