"""Subtree obligations, financial edge changes and real private management routes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace

import pytest

import admin_panel
import database
import rep_bot
import rep_tree_service as tree
import ui_v52
import v52_router
from financial_service import available_balance, post_entry, reserve_holds
from order_service import create_order
from quote_service import create_quote
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _button, _press, _select, db
from test_paid_renewal_worker import panel


@pytest.fixture
def family(panel):
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET can_create_sub_reps=1,max_sub_reps=8,credit_limit_toman=1000 WHERE id=202")
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,credit_limit_toman,active,started_at) "
                     "VALUES(601,'root',202,'credit',1000,1,1)")
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?",(OTHER_BOT,))
    target=tree.create_sub_rep({"actor_tg_id":ROOT},None,rep_code="new-parent",name="new parent",telegram_id=405,
                               can_create_sub_reps=True,max_sub_reps=8)
    return target["rep_id"]


def _move(parent):
    rep=database.get_rep_by_id(202)
    return tree.promote_actor({"actor_tg_id":ROOT},303,rep_code=rep["rep_code"],name=rep["name"],parent_rep_id=parent)


def _root_order(*,merchant="root",status="completed"):
    now=int(time.time())
    bot=BOT if merchant=="root" else OTHER_BOT
    with database.get_db() as conn:
        quote=create_quote(conn,actor_tg_id=OWNER,bot_id=bot,merchant_key=merchant,purpose="wallet_topup",
                           amount_toman=1000,spec={},price_edges=[],now=now)
        order=create_order(conn,quote_id=quote["quote_id"],actor_tg_id=OWNER,bot_id=bot,payment_rail="card_to_card",now=now)
        conn.execute("UPDATE payment_orders SET status=? WHERE order_id=?",(status,order["order_id"]))
    return order


def _post_edge(amount,*,edge=601,credit=False):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        owner=conn.execute("SELECT parent_key,child_rep_id FROM rep_edges WHERE id=?",(edge,)).fetchone()
        post_entry(conn,rep_id=owner[1],user_id=None,transaction_type="credit" if credit else "debit",amount=amount,
                   balance_after=-amount if credit else amount,description="fixture edge balance",actor_id=ROOT,
                   business_key=f"fixture:edge:{edge}",merchant_key=owner[0],ledger_scope="edge",edge_id=edge)
        conn.execute("UPDATE rep_edges SET debt_toman=? WHERE id=?",(-amount if credit else amount,edge))


def _state():
    with database.get_db() as conn:
        return tree._financial_state(conn,202)


@pytest.mark.parametrize("obligation",["wallet_hold","inactive_debt","refund","cashback","prepared","dispatching","needs_reconciliation","legacy_reservation","legacy_intent","wallet_balance"])
def test_move_checks_each_previously_missed_obligation(family,obligation):
    order=_root_order()
    with database.get_db() as conn:
        if obligation=="wallet_hold":
            conn.execute("INSERT INTO financial_holds(hold_id,order_id,source_key,amount_toman,state,created_at,expires_at) "
                         "VALUES('held',?,'wallet:rep:202:101',10,'active',1,9999999999)",(order["order_id"],))
        elif obligation=="inactive_debt":
            conn.execute("UPDATE rep_edges SET active=0 WHERE id=601")
        elif obligation=="refund":
            conn.execute("INSERT INTO wallet_refund_holds VALUES('refund','rep:202',101,10,'active',1)")
        elif obligation=="cashback":
            conn.execute("INSERT INTO cashback_budget_holds VALUES(?,'wallet:rep:202:303',10,'active')",(order["order_id"],))
        elif obligation in {"prepared","dispatching","needs_reconciliation"}:
            conn.execute("INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,"
                         "expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
                         "VALUES('uncertain',777,9001,303,9,'vpn_renew','fixture','{}',?,'lock','fixture','idem',1,1)",(obligation,))
        elif obligation=="legacy_reservation":
            conn.execute("INSERT INTO reserved_packages(rep_id,account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id,status) "
                         "VALUES(202,'legacy','legacy@example.invalid','20gb_30d','fixture',1,1,0,777,'pending')")
        elif obligation=="legacy_intent":
            conn.execute("INSERT INTO rep_action_intents(intent_id,rep_id,actor_tg_id,action_type,plan_code,plan_name,gb,days,amount,expires_at) "
                         "VALUES('legacy',202,303,'issue','20gb_30d','fixture',1,1,0,9999999999)")
        elif obligation=="wallet_balance":
            conn.execute("BEGIN IMMEDIATE")
            post_entry(conn,rep_id=None,user_id=OWNER,transaction_type="credit",amount=20,balance_after=20,
                       description="customer liability",actor_id=ROOT,business_key="wallet-liability",merchant_key="rep:202",ledger_scope="wallet")
    if obligation=="inactive_debt":
        _post_edge(50)
    state=_state()
    assert state["requires_reconciliation"],state
    with pytest.raises(tree.ReparentBlocked):
        _move(family)
    assert _select("SELECT parent_rep_id FROM representatives WHERE id=202")[0] is None
    assert _select("SELECT parent_key FROM rep_edges WHERE id=601")[0]=="root"


@pytest.mark.parametrize("status",["awaiting_payment","pending_review","accepted","exception"])
def test_move_blocks_open_merchant_order_without_any_financial_hold(family,status):
    _root_order(merchant="rep:202",status=status)
    assert _state()["open_order_count"]==1
    with pytest.raises(tree.ReparentBlocked):
        _move(family)


def test_offsetting_balances_and_stale_projection_cannot_hide_debt(family):
    child=tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code="child",name="child",telegram_id=406)
    _post_edge(50)
    _post_edge(50,edge=child["edge_id"],credit=True)
    state=_state()
    assert state["edge_debt_toman"]==0 and state["edge_balance_exposure_toman"]==100
    with pytest.raises(tree.ReparentBlocked):
        _move(family)
    with database.get_db() as conn:
        conn.execute("UPDATE rep_edges SET debt_toman=0")
    assert _state()["projection_discrepancy_count"]==2
    with pytest.raises(tree.ReparentBlocked):
        _move(family)


@pytest.mark.parametrize("constraint",["quota","depth","cycle"])
def test_promote_checks_quota_full_subtree_depth_and_cycle_before_any_change(family,constraint):
    if constraint=="quota":
        with database.get_db() as conn:
            conn.execute("UPDATE representatives SET max_sub_reps=0 WHERE id=?",(family,))
        parent=family
    else:
        child=tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code="sub",name="sub",telegram_id=407,
                                  can_create_sub_reps=True,max_sub_reps=5)
        if constraint=="cycle":
            parent=child["rep_id"]
        else:
            grand=tree.create_sub_rep({"actor_tg_id":ROOT},family,rep_code="target-child",name="target child",telegram_id=408,
                                      can_create_sub_reps=True,max_sub_reps=5)
            parent=grand["rep_id"]
    with pytest.raises((tree.TreeValidationError,tree.RepQuotaExceeded)):
        _move(parent)
    assert _select("SELECT parent_rep_id FROM representatives WHERE id=202")[0] is None


def test_clean_move_keeps_one_edge_and_financial_rows_unchanged(family):
    before=_select("SELECT COUNT(*) FROM financial_ledger")[0]
    result=_move(family)
    assert result["edge_id"]==601
    assert _select("SELECT parent_rep_id FROM representatives WHERE id=202")[0]==family
    assert tuple(_select("SELECT COUNT(*),parent_key FROM rep_edges WHERE child_rep_id=202 AND active=1"))==(1,f"rep:{family}")
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0]==before
    assert not _move(family)["created"]


def test_forged_parent_identity_is_not_an_authorization(family):
    with pytest.raises(PermissionError):
        tree.create_sub_rep({"actor_tg_id":OWNER,"rep_id":202},202,rep_code="forged",name="forged",telegram_id=555)
    with pytest.raises(PermissionError):
        tree.promote_actor({"actor_tg_id":OWNER,"rep_id":202},555,rep_code="forged",name="forged",parent_rep_id=202)


def test_credit_change_updates_the_source_used_for_reservation_and_preserves_holds(family):
    order=_root_order(status="awaiting_payment")
    with database.get_db() as conn:
        reserve_holds(conn,order_id=order["order_id"],holds={"edge:601":200},now=int(time.time()))
    with pytest.raises(tree.ReparentBlocked):
        database.update_rep_credit_limit(202,100)
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE id=601")[0]==1000
    database.update_rep_credit_limit(202,2000)
    assert _select("SELECT credit_limit_toman FROM representatives WHERE id=202")[0]==2000
    with database.get_db() as conn:
        assert available_balance(conn,"edge:601")==1800


def test_admin_wizard_rolls_back_rep_role_edge_and_audit_together(family):
    admin_panel._register_rep_wizards()
    flow=ui_v52.flow_by_key("admin_add_rep")
    values={"rep_code":"atomic","name":"Atomic","telegram_id":555,"tier":"normal","credit_limit":5000}
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(555,'end_user')")
        conn.execute("CREATE TRIGGER edge_fault BEFORE INSERT ON rep_edges BEGIN SELECT RAISE(ABORT,'fixture edge fault'); END")
    with pytest.raises(Exception,match="fixture edge fault"):
        flow.commit(values,{"id":ROOT})
    assert _select("SELECT COUNT(*) FROM representatives WHERE telegram_id=555")[0]==0
    assert _select("SELECT role FROM bot_users WHERE telegram_id=555")[0]=="end_user"
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER edge_fault")
    flow.commit(values,{"id":ROOT})
    flow.commit(values,{"id":ROOT})
    rep=_select("SELECT id FROM representatives WHERE telegram_id=555")[0]
    assert _select("SELECT COUNT(*) FROM rep_edges WHERE child_rep_id=? AND active=1",(rep,))[0]==1
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE child_rep_id=?",(rep,))[0]==5000


def test_legacy_create_rep_also_rolls_back_when_edge_fails(family):
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER edge_fault BEFORE INSERT ON rep_edges BEGIN SELECT RAISE(ABORT,'fixture edge fault'); END")
    with pytest.raises(Exception):
        database.add_or_update_rep("legacy-atomic","Legacy",556,0,0,"")
    assert _select("SELECT COUNT(*) FROM representatives WHERE rep_code='legacy-atomic'")[0]==0


def _type(text):
    pages=[]
    async def reply(body,**kwargs):
        pages.append(SimpleNamespace(text=body,markup=kwargs["reply_markup"]))
    update=SimpleNamespace(message=SimpleNamespace(text=text,reply_text=reply),effective_user=SimpleNamespace(id=ROOT),
                           effective_chat=SimpleNamespace(id=ROOT,type="private"))
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={},bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,context))
    return pages[-1]


def test_tree_create_form_preview_confirm_cancel_and_replay(family):
    page=_press("v52:subreps:202",actor=ROOT,role="super_admin")
    page=_press(_button(page,"v52:repnew:202"),actor=ROOT,role="super_admin")
    _press(_button(page,"v52:repnew:202:credit"),actor=ROOT,role="super_admin")
    _type("invalid")
    preview=_type("ui-child | UI Child | 557 | 1000")
    assert _select("SELECT COUNT(*) FROM representatives WHERE telegram_id=557")[0]==0
    callback=_button(preview,"v52:repcf:")
    assert "مجاز نیست" in _press(callback,actor=OWNER).text
    assert "مجاز نیست" in _press(callback,actor=ROOT,role="super_admin",bot=OTHER_BOT).text
    with ThreadPoolExecutor(max_workers=2) as workers:
        pages=list(workers.map(lambda _: _press(callback,actor=ROOT,role="super_admin"),range(2)))
    assert all("ثبت" in p.text for p in pages)
    rep=_select("SELECT id,parent_rep_id FROM representatives WHERE telegram_id=557")
    assert rep[1]==202
    assert _select("SELECT COUNT(*) FROM rep_edges WHERE child_rep_id=?",(rep[0],))[0]==1
    _press("v52:repcredit:202",actor=ROOT,role="super_admin")
    preview=_type("3000")
    _press(_button(preview,"v52:no:"),actor=ROOT,role="super_admin")
    _press(_button(preview,"v52:repcf:"),actor=ROOT,role="super_admin")
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE id=601")[0]==1000


def test_tree_credit_parent_and_archive_routes_preserve_obligations(family):
    edit=_press("v52:repedit:202",actor=ROOT,role="super_admin")
    _press(_button(edit,"v52:repcredit:202"),actor=ROOT,role="super_admin")
    preview=_type("4000")
    _press(_button(preview,"v52:repcf:"),actor=ROOT,role="super_admin")
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE id=601")[0]==4000
    _press("v52:reppar:202",actor=ROOT,role="super_admin")
    preview=_type(str(family))
    _press(_button(preview,"v52:repcf:"),actor=ROOT,role="super_admin")
    assert _select("SELECT parent_rep_id FROM representatives WHERE id=202")[0]==family
    _post_edge(20)
    preview=_press("v52:reparch:202",actor=ROOT,role="super_admin")
    result=_press(_button(preview,"v52:repcf:"),actor=ROOT,role="super_admin")
    assert "تعهد نیازمند بررسی: بله" in result.text,result.text
    rep=_select("SELECT is_active,deleted_at FROM representatives WHERE id=202")
    assert rep[0]==0 and rep[1] is not None
    assert _select("SELECT status FROM bot_registry WHERE bot_id=?",(OTHER_BOT,))[0]=="disabled"
    assert _select("SELECT debt_toman FROM rep_edges WHERE id=601")[0]==20
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0]==1


def test_quota_race_has_one_winner_and_no_orphan_edge(family):
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET max_sub_reps=1 WHERE id=202")
    def create(i):
        try:
            return tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code=f"race-{i}",name="Race",telegram_id=600+i)
        except tree.RepQuotaExceeded:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results=list(workers.map(create,range(2)))
    assert sum(r is not None for r in results)==1
    assert _select("SELECT COUNT(*) FROM representatives WHERE parent_rep_id=202")[0]==1


def test_archive_audit_failure_rolls_back_soft_delete_and_bot_disable(family):
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER audit_fault BEFORE INSERT ON audit_logs BEGIN SELECT RAISE(ABORT,'fixture audit fault'); END")
    with pytest.raises(Exception):
        tree.soft_delete_rep({"actor_tg_id":ROOT},202)
    assert tuple(_select("SELECT is_active,deleted_at FROM representatives WHERE id=202"))==(1,None)
    assert _select("SELECT status FROM bot_registry WHERE bot_id=?",(OTHER_BOT,))[0]=="active"


def test_legacy_archive_records_soft_delete_and_remaining_commitments(family):
    _post_edge(30)
    assert database.delete_rep(202)
    assert _select("SELECT deleted_at FROM representatives WHERE id=202")[0] is not None
    assert _select("SELECT status FROM bot_registry WHERE bot_id=?",(OTHER_BOT,))[0]=="disabled"
    assert _select("SELECT debt_toman FROM rep_edges WHERE id=601")[0]==30
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE rep_id=202 AND action='representative_soft_deleted'")[0]==1
    assert database.delete_rep(202)
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE rep_id=202 AND action='representative_soft_deleted'")[0]==1


def test_nonce_stale_preview_rolls_back_consumption_and_preserves_new_credit(family):
    _press("v52:repcredit:202",actor=ROOT,role="super_admin")
    preview=_type("3000")
    callback=_button(preview,"v52:repcf:")
    database.update_rep_credit_limit(202,2000)
    result=_press(callback,actor=ROOT,role="super_admin")
    assert "تغییر کرده" in result.text,result.text
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE id=601")[0]==2000
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(callback.rsplit(':',1)[1],))[0] is None


def test_legacy_unanchored_balance_and_deferred_financial_job_block_move(family):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO financial_ledger(rep_id,transaction_type,amount,balance_after,description,actor_id,business_key,merchant_key,ledger_scope) "
                     "VALUES(202,'debit',15,15,'old unanchored debt',777,'legacy:debt','root','legacy')")
    assert _state()["legacy_balance_exposure_toman"]==15
    with pytest.raises(tree.ReparentBlocked):
        _move(family)
    order=_root_order(merchant="rep:202")
    with database.get_db() as conn:
        conn.execute("INSERT INTO scheduled_jobs(job_key,kind,due_at,state,result_json) VALUES('deferred','finalize_promotions',1,'pending',?)",
                     (json.dumps({"order_id":order["order_id"]}),))
    assert _state()["pending_financial_job_count"]==1


def test_verified_parent_can_create_own_child_and_duplicate_identity_is_rejected(family):
    ctx={"actor_tg_id":303,"rep_id":202}
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role,assigned_rep_id,registration_status) VALUES(601,'end_user',202,'approved')")
    with pytest.raises(tree.RootApprovalRequired):
        tree.create_sub_rep(ctx,202,rep_code="onward",name="Denied",telegram_id=601,
                            can_create_sub_reps=True,max_sub_reps=1)
    result=tree.create_sub_rep(ctx,202,rep_code="owned",name="Owned",telegram_id=601)
    assert result["parent_rep_id"]==202
    with pytest.raises(tree.TreeValidationError):
        tree.create_sub_rep(ctx,202,rep_code="duplicate",name="Duplicate",telegram_id=601)


def test_disabled_issuing_bot_cannot_consume_a_previously_valid_confirmation(family):
    _press("v52:repcredit:202",actor=ROOT,role="super_admin")
    preview=_type("3000")
    callback=_button(preview,"v52:repcf:")
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id=?",(BOT,))
    result=_press(callback,actor=ROOT,role="super_admin")
    assert "مجاز نیست" in result.text,result.text
    assert _select("SELECT credit_limit_toman FROM rep_edges WHERE id=601")[0]==1000
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(callback.rsplit(':',1)[1],))[0] is None


def test_root_quota_grant_revoke_preserves_children_and_rejects_stale_draft(family):
    def root(action):
        return _press(action, actor=ROOT, role="super_admin")
    def draft(value):
        edit=root("v52:repedit:202")
        root(_button(edit,"v52:repquota:"))
        return _button(_type(str(value)),"v52:repcf:")
    revoke=draft(0)
    stale=draft(5)
    assert "مجاز نیست" in _press(revoke, actor=OWNER).text
    root(revoke)
    root(revoke)
    root(stale)
    assert tuple(_select("SELECT can_create_sub_reps,max_sub_reps FROM representatives WHERE id=202"))==(0,0)
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='sub_rep_quota_changed'")[0]==1
    with pytest.raises(tree.TreeValidationError):
        tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code="denied",name="denied",telegram_id=721)
    root(draft(1))
    child=tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code="one",name="one",telegram_id=721)
    with pytest.raises(tree.RepQuotaExceeded):
        tree.create_sub_rep({"actor_tg_id":ROOT},202,rep_code="two",name="two",telegram_id=722)
    root(draft(0))
    assert tuple(_select("SELECT parent_key,active FROM rep_edges WHERE child_rep_id=?",(child["rep_id"],)))==("rep:202",1)
