"""Remaining CSV acceptance criteria through isolated service boundaries."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
import database
import rep_bot
import ui_v52
import v52_router
import order_service
import access_service
from test_callback_confirmations import db,BOT,OWNER,ROOT,_select,_press,_button


def test_l011_legacy_deleted_account_is_not_owned(db):
    code = _select("SELECT account_code FROM accounts WHERE id=303")[0]
    with database.get_db() as c:c.execute("UPDATE accounts SET deleted_at=1 WHERE id=303")
    assert database.get_user_owned_account(OWNER,code) is None
    assert database.get_account_by_code_or_email(code) is None
    assert database.get_user_linked_accounts(OWNER)==[]


def test_l007_ambiguous_owned_lookup_is_explicit(db):
    with database.get_db() as c:
        c.executemany("INSERT INTO panels(id,panel_code,name,panel_type,lifecycle) VALUES(?,?,?,'3x-ui','active')",[(31,'fake31','Fake31'),(32,'fake32','Fake32')])
        c.execute("UPDATE accounts SET panel_id=31 WHERE id=303")
        row=c.execute("SELECT account_code FROM accounts WHERE id=303").fetchone()
        c.execute("INSERT INTO accounts(account_code,email,owner_tg_id,panel_id) VALUES(?,?,?,32)",(row[0],"second@example.invalid",OWNER))
    with pytest.raises(ValueError,match="ambiguous"):
        database.get_user_owned_account(OWNER,row[0])
    with pytest.raises(ValueError,match="ambiguous"):
        database.get_account_by_code_or_email(row[0])
    assert database.link_user_to_account(row[0],OWNER)["status"]=="ambiguous"


def test_l007_legacy_service_list_uses_exact_account_callbacks(db,monkeypatch):
    import user_portal
    code=_select("SELECT account_code FROM accounts WHERE id=303")[0]
    with database.get_db() as c:
        c.execute("INSERT INTO accounts(id,account_code,email,owner_tg_id) VALUES(304,?,'second@example.invalid',?)",(code,OWNER))
    message=SimpleNamespace(message_thread_id=None)
    query=SimpleNamespace(data="user:services",message=message,answer=AsyncMock(),edit_message_text=AsyncMock())
    update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=OWNER),effective_chat=SimpleNamespace(id=OWNER,type="private"),effective_message=message)
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={},bot_data={})
    asyncio.run(user_portal.handle_user_callbacks(update,ctx))
    markup=query.edit_message_text.call_args.kwargs["reply_markup"]
    callbacks=[b.callback_data for row in markup.inline_keyboard for b in row]
    for aid in (303, 304):
        assert callbacks.count(f"v52:account:{aid}:summary") == 1
    import account_card_service
    seen=[]
    async def card(ctx,aid,**kw):
        seen.append(aid)
        return ui_v52.render_page("Synthetic",parent_callback="user:services")
    monkeypatch.setattr(account_card_service,"build_account_card",card)
    monkeypatch.setattr(rep_bot.admin_panel,"_get_admin_panel_adapter_factory",lambda _:None)
    for aid in (303, 304):
        query.data=callbacks[callbacks.index(f"v52:account:{aid}:summary")]
        assert asyncio.run(rep_bot._dispatch_v52_callback(update,ctx,role="user"))
    assert seen==[303,304]


def test_r022_order_acl_matches_viewer_and_manager(db):
    with database.get_db() as c:
        c.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at) VALUES(303,102,'viewer',?,1)",(OWNER,))
        q={"account_id":303,"purpose":"vpn_renew"}
        assert not access_service._authorize_row(c,{"id":102,"root":False,"blocked":False,"rep_id":None},c.execute("SELECT * FROM accounts WHERE id=303").fetchone(),"renew")
        with pytest.raises(ValueError):order_service._validate_account(c,q,102,"root")


def test_v024_sweep_without_lookup_preserves_live_and_scope():
    f=v52_router.DraftFSM(ttl_seconds=10)
    a={"bot_id":1,"actor_tg_id":2,"chat_id":3}
    b={**a,"chat_id":4}
    c={**a,"bot_id":5}
    f.set(a,"support_reply",now=0);f.set(b,"support_reply",now=5);f.set(c,"support_reply",now=0)
    assert f.sweep(now=10,bot_id=1)==1
    assert len(f._entries)==2 and f.peek(b,now=10) is not None
    assert f.sweep(now=10)==1


def _type(value, actor=OWNER):
    pages=[]
    async def reply(text, **kw):pages.append(SimpleNamespace(text=text,markup=kw.get("reply_markup")))
    message=SimpleNamespace(text=value,reply_text=reply,message_thread_id=None)
    update=SimpleNamespace(message=message,effective_user=SimpleNamespace(id=actor),
                           effective_chat=SimpleNamespace(id=actor,type="private"))
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={},bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update,context))
    return pages[-1]


def test_r021_grant_and_revoke_real_form_replay(db):
    _press("v52:gset:303:manager")
    page=_type("102")
    ok=_button(page,"v52:ok:")
    assert _select("SELECT COUNT(*) FROM account_access_grants")[0]==0
    _press(ok);_press(ok)
    assert tuple(_select("SELECT grantee_tg_id,revision FROM account_access_grants"))==(102,1)
    page=_press("v52:grevoke:303:102")
    ok=_button(page,"v52:ok:")
    _press(ok);_press(ok)
    row=_select("SELECT revoked_at,revision FROM account_access_grants")
    assert row[0] is not None and row[1]==2


def test_r060_create_and_rename_through_callback_text(db):
    _press("v52:pnew:303")
    preview=_type("پروفایل تست")
    ok=_button(preview,"v52:ok:");_press(ok);_press(ok)
    row=_select("SELECT profile_id,name FROM subscription_profiles WHERE is_default=0")
    assert row is not None and row[1]=="پروفایل تست"
    pid=row[0]
    _press(f"v52:prename:{pid}")
    preview=_type("نام تازه")
    ok=_button(preview,"v52:ok:");_press(ok);_press(ok)
    assert _select("SELECT name FROM subscription_profiles WHERE profile_id=?",(pid,))[0]=="نام تازه"


def test_r066_private_link_uses_uniform_support_and_preserves_existing_access(db):
    from account_link_service import EXISTING_NOTICE, SUPPORT_NOTICE
    from test_callback_confirmations import OTHER_BOT
    from test_root_admin_return import _event

    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET account_code='owned-fixture' WHERE id=303")
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter) "
                     "VALUES(42,'fixture-link','Fixture',451,'all')")
        conn.execute("UPDATE bot_registry SET rep_id=42 WHERE bot_id=?", (OTHER_BOT,))
        conn.execute("INSERT INTO panels(id,panel_code,name,panel_type,lifecycle) "
                     "VALUES(42,'fixture-link','Fixture','3x-ui','active')")
        conn.execute("INSERT INTO accounts(id,account_code,email,panel_id,seller_key) "
                     "VALUES(304,'duplicate','a@fixture.invalid',NULL,'root'),"
                     "(305,'duplicate','b@fixture.invalid',42,'rep:42')")

    def command(identifier, actor=OWNER, bot=BOT, chat_type="private"):
        update, context = _event("/link", actor=actor, chat_type=chat_type)
        update.message = update.effective_message
        update.message.reply_text = AsyncMock()
        context.args = [identifier]
        context.bot.id = bot
        asyncio.run(rep_bot.link_cmd(update, context))
        return [call.args[0] for call in update.message.reply_text.call_args_list]

    assert command("duplicate") == command("unknown")
    assert SUPPORT_NOTICE in command("duplicate")[0]
    assert command("duplicate", chat_type="group") == []
    assert EXISTING_NOTICE in command("owned-fixture")[0]
    assert command("owned-fixture", actor=102) == command("unknown", actor=102)
    assert command("owned-fixture", bot=OTHER_BOT) == command("unknown", bot=OTHER_BOT)
    assert SUPPORT_NOTICE in _press("v52:link:304").text
    assert _press("v52:link:304").text == _press("v52:link:999").text
    assert EXISTING_NOTICE in _press("v52:link:303").text
    import user_portal

    update, context = _event("user:prompt_link", actor=OWNER)
    asyncio.run(user_portal.handle_user_callbacks(update, context))
    assert context.user_data["user_state"]["bot_id"] == BOT
    update.message = update.effective_message
    update.message.text = "duplicate"
    update.message.reply_text = AsyncMock()
    asyncio.run(user_portal.process_user_text_input(update, context))
    assert SUPPORT_NOTICE in update.message.reply_text.call_args.args[0]
    assert "fixture.invalid" not in update.message.reply_text.call_args.args[0]
    assert _select("SELECT COUNT(*) FROM accounts WHERE id IN (304,305) AND owner_tg_id IS NULL")[0] == 2


def test_r029_rep_returns_from_customer_workspace(db,monkeypatch):
    with database.get_db() as c:
        c.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,is_active,scope_filter) VALUES(66,'REP66','Synthetic',?,1,'')",(OWNER,))
        c.execute("UPDATE bot_users SET role='rep',rep_id=66 WHERE telegram_id=?",(OWNER,))
        c.execute("INSERT INTO user_settings(user_id,active_persona) VALUES(?,'end_user') ON CONFLICT(user_id) DO UPDATE SET active_persona='end_user'",(OWNER,))
    dashboard=AsyncMock();monkeypatch.setattr(rep_bot.rep_panel,"show_rep_dashboard",dashboard)
    query=SimpleNamespace(answer=AsyncMock(),edit_message_text=AsyncMock())
    update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=OWNER),effective_chat=SimpleNamespace(id=OWNER,type="private"))
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={})
    asyncio.run(rep_bot._switch_v52_persona(update,context,"rep","end_user",None))
    assert _select("SELECT active_persona FROM user_settings WHERE user_id=?",(OWNER,))[0]=="rep"
    dashboard.assert_awaited_once()
    query.data="v52:persona:rep"
    assert asyncio.run(rep_bot._dispatch_v52_callback(update,context,role="end_user"))
    assert dashboard.await_count==2


@pytest.mark.parametrize("flow_key",["r051-test"])
@pytest.mark.parametrize("same_message",[False,True])
def test_r051_old_preview_cannot_confirm_new_form(monkeypatch,flow_key,same_message):
    writes=[]
    monkeypatch.setitem(ui_v52.WIZARD_FLOWS,flow_key,ui_v52.WizardFlow(flow_key,"Test",(),lambda v:"Preview",lambda v,a:writes.append(v) or "Done"))
    data={}
    old=ui_v52.start_wizard(data,flow_key,return_callback="v52:home:admin",message_id=11,chat_id=ROOT)
    page=ui_v52.render_wizard_preview(old)
    callback=next(b.callback_data for row in page.reply_markup.inline_keyboard for b in row if ":confirm" in b.callback_data)
    fresh=ui_v52.start_wizard(data,flow_key,return_callback="v52:home:admin",message_id=11 if same_message else 12,chat_id=ROOT)
    query=SimpleNamespace(answer=AsyncMock(),edit_message_text=AsyncMock(),message=SimpleNamespace(message_id=11,chat_id=ROOT))
    update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=ROOT))
    ctx=SimpleNamespace(user_data=data)
    action,args=ui_v52.wizard_parse_callback(callback)
    asyncio.run(ui_v52.wizard_handle_callback(update,ctx,action,args))
    assert writes==[] and data[ui_v52.WIZARD_STATE_KEY] is fresh
    query.message.message_id=fresh["prompt_message_id"]
    page=ui_v52.render_wizard_preview(fresh)
    callback=next(b.callback_data for row in page.reply_markup.inline_keyboard for b in row if ":confirm" in b.callback_data)
    action,args=ui_v52.wizard_parse_callback(callback)
    assert asyncio.run(ui_v52.wizard_handle_callback(update,ctx,action,args))
    assert writes==[{}]
    assert not asyncio.run(ui_v52.wizard_handle_callback(update,ctx,action,args))


def test_e008_replaced_form_retires_old_markup(monkeypatch):
    key="e008-test"
    monkeypatch.setitem(ui_v52.WIZARD_FLOWS,key,ui_v52.WizardFlow(key,"Test",(),lambda v:"Preview",lambda v,a:"Done"))
    data={};ui_v52.start_wizard(data,key,return_callback="v52:home:admin",message_id=11,chat_id=ROOT)
    fresh=ui_v52.start_wizard(data,key,return_callback="v52:home:admin",message_id=12,chat_id=ROOT)
    bot=SimpleNamespace(edit_message_reply_markup=AsyncMock(),edit_message_text=AsyncMock())
    asyncio.run(ui_v52.wizard_render(SimpleNamespace(),SimpleNamespace(user_data=data,bot=bot),fresh))
    bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=ROOT,message_id=11,reply_markup=None)


def test_r059_navigation_drops_both_receipt_bindings(db):
    data={"active_receipt_code":"synthetic-old","fsm_state":"awaiting_receipt",
          "v52_payment_attempt_id":"old-attempt","v52_payment_order_id":"old-order",
          "v52_payment_amount":100,"v52_payment_pending":True}
    rep_bot._reset_all_conversation_states(OWNER,BOT,SimpleNamespace(user_data=data))
    assert not data


def test_r059_real_navigation_then_photo_does_not_touch_old_receipt(db,monkeypatch):
    context=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={
        "active_receipt_code":"old-receipt","deposit_amount":100,"deposit_role":"end_user",
        "fsm_state":"awaiting_receipt","v52_payment_attempt_id":"old-attempt",
        "v52_payment_order_id":"old-order","v52_payment_amount":100,"v52_payment_pending":True})
    message=SimpleNamespace(message_thread_id=None,document=None,caption=None,photo=[SimpleNamespace(file_id="fake")],reply_text=AsyncMock())
    query=SimpleNamespace(data="v52:home:user",message=message,answer=AsyncMock(),edit_message_text=AsyncMock())
    update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=OWNER),effective_chat=SimpleNamespace(id=OWNER,type="private"),effective_message=message,message=message)
    monkeypatch.setattr(rep_bot.user_portal,"show_user_portal",AsyncMock())
    old_writer=AsyncMock(side_effect=AssertionError("must not submit an old receipt"))
    monkeypatch.setattr(database,"submit_payment_receipt",old_writer)
    import payment_service
    order_writer=AsyncMock(side_effect=AssertionError("must not submit an old order"))
    monkeypatch.setattr(payment_service,"submit_receipt",order_writer)
    asyncio.run(rep_bot.handle_callback(update,context))
    asyncio.run(rep_bot.handle_photo(update,context))
    old_writer.assert_not_called();order_writer.assert_not_called()
    assert not context.user_data.get("active_receipt_code") and not context.user_data.get("v52_payment_pending")


@pytest.mark.parametrize("method",["show_configs","deliver_config_qr","deliver_all_configs"])
def test_r031_no_configuration_to_group_or_other_private_chat(method):
    import config_delivery_ui as delivery
    factory=SimpleNamespace(resolve_account_adapter=AsyncMock(return_value=SimpleNamespace(get_client_configs=AsyncMock(return_value=[SimpleNamespace(uri="vless://synthetic@example.invalid")]))))
    message=SimpleNamespace(chat=SimpleNamespace(id=-10,type="group"),reply_text=AsyncMock(),reply_photo=AsyncMock(),reply_document=AsyncMock())
    kw={"adapter_factory":factory,"account_loader":lambda _: {"email":"fake"},"authorizer":lambda *a:True,"message":message}
    if method=="deliver_config_qr":kw["index"]=0
    with pytest.raises(PermissionError):
        asyncio.run(getattr(delivery,method)({"actor_tg_id":OWNER,"chat_id":OWNER,"chat_type":"private"},303,**kw))
    factory.resolve_account_adapter.assert_not_called()


@pytest.mark.parametrize("mode,status,expected",[("empty",200,"healthy_empty"),("partial",503,"partial_failure_retryable"),("partial_empty",503,"partial_failure_retryable"),("failed",503,"all_sources_failed")])
def test_r042_http_outcome_distinguishes_empty_partial_and_total(mode,status,expected,caplog):
    from test_v52_gateway_http import _database,_connection,TOKEN_OK
    from aiohttp.test_utils import TestClient,TestServer
    import sub_gateway
    import logging
    async def scenario():
        conn=_database()
        conn.execute("INSERT INTO accounts VALUES(12,NULL,101,NULL,1,'cred-2',1,'other@example.invalid')")
        conn.execute("INSERT INTO subscription_profile_accounts VALUES(1,12,1,1800000001)")
        class Factory:
            def resolve_account_adapter(self,aid):
                async def read(_):
                    if mode=="failed" or (mode.startswith("partial") and aid==12):raise RuntimeError("synthetic failure")
                    return [] if mode in {"empty","partial_empty"} else [SimpleNamespace(uri="vless://synthetic@example.invalid")]
                return SimpleNamespace(get_client_configs=read)
        app=sub_gateway.create_app(db_factory=lambda:_connection(conn),adapter_factory=Factory(),canonical_host="canonical.example")
        client=TestClient(TestServer(app));await client.start_server()
        try:
            with caplog.at_level(logging.INFO,logger="hstagentbot.subscription_gateway"):
                response=await client.get(f"/s/{TOKEN_OK}?format=raw",headers={"Host":"canonical.example"})
                assert response.status==status
                assert response.headers["X-Subscription-Status"]==expected
                body=await response.read()
                if mode!="partial":assert body==b""
                assert any(f"outcome={expected}" in r.getMessage() for r in caplog.records)
                assert all(TOKEN_OK not in r.getMessage() for r in caplog.records)
        finally:await client.close();conn.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("principal,permitted",[("owner",True),("seller",True),("viewer",False),("manager",True),("blocked",False),("inactive_seller",False)])
@pytest.mark.parametrize("purpose",["vpn_renew","vpn_addon"])
def test_r022_order_and_current_acl_matrix(db,principal,permitted,purpose):
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(303,'rep',202)")
        actor=OWNER if principal=="owner" else 303 if "seller" in principal else 102
        if principal in {"viewer","manager"}:
            conn.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at) VALUES(303,102,?,?,1)",(principal,OWNER))
        if principal=="inactive_seller":conn.execute("UPDATE representatives SET is_active=0 WHERE id=202")
        if principal=="blocked":conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=102")
        conn.execute("INSERT OR IGNORE INTO panels(id,panel_code,name,panel_type,revision) VALUES(9,'r022','R022','3x-ui',1)")
        conn.execute("UPDATE accounts SET panel_id=9 WHERE id=303")
        account=conn.execute("SELECT * FROM accounts WHERE id=303").fetchone()
        ctx={"actor_tg_id":actor,"is_blocked":principal=="blocked"}
        assert access_service._authorize_row(conn,access_service._actor(ctx),account,"renew")==permitted
        # SVC-19: a renew/addon quote must carry its bound revisions.
        quote={"account_id":303,"purpose":purpose,"spec":{
            "account_revision":account["revision"],"acl_revision":account["acl_revision"],
            "panel_revision":1}}
        if permitted:order_service._validate_account(conn,quote,actor,"root")
        else:
            with pytest.raises(order_service.OrderError):order_service._validate_account(conn,quote,actor,"root")


def test_r021_concurrent_confirmation_and_rollback_retry(db):
    import account_forms
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    _press("v52:gset:303:viewer");page=_type("102");nonce=_button(page,"v52:ok:").split(":")[-1]
    ctx={"actor_tg_id":OWNER,"bot_id":BOT,"chat_id":OWNER,"chat_type":"private"}
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER reject_test_grant BEFORE INSERT ON account_access_grants BEGIN SELECT RAISE(ABORT,'synthetic write failure'); END")
    with pytest.raises(Exception,match="synthetic write failure"):account_forms.confirm(ctx,nonce)
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?",(nonce,))[0] is None
    with database.get_db() as conn:conn.execute("DROP TRIGGER reject_test_grant")
    barrier=Barrier(2)
    def run():barrier.wait();return account_forms.confirm(ctx,nonce)
    with ThreadPoolExecutor(2) as pool:list(pool.map(lambda _:run(),range(2)))
    assert _select("SELECT revision FROM account_access_grants")[0]==1


@pytest.mark.parametrize("change",["blocked","ownership","new_form","other_bot","other_actor","group","expired"])
def test_r021_confirmation_current_authority_and_binding(db,change):
    import account_forms
    _press("v52:gset:303:manager");page=_type("102");nonce=_button(page,"v52:ok:").split(":")[-1]
    ctx={"actor_tg_id":OWNER,"bot_id":BOT,"chat_id":OWNER,"chat_type":"private"}
    if change=="blocked":
        with database.get_db() as c:c.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?",(OWNER,))
    if change=="ownership":
        with database.get_db() as c:c.execute("UPDATE accounts SET owner_tg_id=102 WHERE id=303")
    if change=="new_form":account_forms.begin(ctx,"profile.create",0)
    if change=="other_bot":ctx["bot_id"]=9003
    if change=="other_actor":ctx.update(actor_tg_id=102,chat_id=102)
    if change=="group":ctx.update(chat_id=-5,chat_type="group")
    if change=="expired":
        with database.get_db() as c:c.execute("UPDATE action_confirmations SET expires_at=1 WHERE nonce=?",(nonce,))
    with pytest.raises((ValueError,PermissionError)):account_forms.confirm(ctx,nonce)
    assert _select("SELECT COUNT(*) FROM account_access_grants")[0]==0


def test_r060_invalid_name_retry_and_stale_rename(db):
    _press("v52:pnew:303")
    page=_type("x"*65)
    assert not any(b.callback_data.startswith("v52:ok:") for row in page.markup.inline_keyboard for b in row)
    page=_type("نام درست");_press(_button(page,"v52:ok:"))
    pid=_select("SELECT profile_id FROM subscription_profiles WHERE is_default=0")[0]
    _press(f"v52:prename:{pid}");page=_type("نام قدیمی")
    with database.get_db() as c:c.execute("UPDATE subscription_profiles SET name='Concurrent',revision=revision+1 WHERE profile_id=?",(pid,))
    _press(_button(page,"v52:ok:"))
    assert _select("SELECT name FROM subscription_profiles WHERE profile_id=?",(pid,))[0]=="Concurrent"


def test_v024_runtime_worker_sweeps_unvisited_forms_and_wizards(monkeypatch):
    fsm=v52_router.DraftFSM(ttl_seconds=10);monkeypatch.setattr(v52_router,"DEFAULT_FSM",fsm)
    old={"bot_id":BOT,"actor_tg_id":OWNER,"chat_id":OWNER}
    live={**old,"actor_tg_id":102,"chat_id":102}
    other={**old,"bot_id":9003}
    fsm.set(old,"support_reply",now=0);fsm.set(live,"support_reply",now=5);fsm.set(other,"support_reply",now=0)
    stale={"v52_wizard":{"touched_at":10-ui_v52.WIZARD_TTL_SECONDS},"unrelated":"preserved"}
    fresh={"v52_wizard":{"touched_at":9}}
    app=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={OWNER:stale,102:fresh})
    monkeypatch.setattr(rep_bot.time,"time",lambda:10)
    async def stop(_):raise asyncio.CancelledError
    monkeypatch.setattr(rep_bot.asyncio,"sleep",stop)
    with pytest.raises(asyncio.CancelledError):asyncio.run(rep_bot.draft_cleanup_worker(app))
    assert len(fsm._entries)==2 and old["bot_id"]!=other["bot_id"]
    assert fsm.peek(live,now=10) and fsm.peek(other,now=9)
    assert stale=={"unrelated":"preserved"} and "v52_wizard" in fresh


@pytest.mark.parametrize("actor,allowed",[(OWNER,True),(102,True),(103,True),(303,True),(ROOT,True),(555,False)])
def test_r031_real_acl_private_delivery_and_revocation(db,actor,allowed):
    import config_delivery_ui as delivery
    with database.get_db() as c:
        c.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at) VALUES(303,102,'viewer',?,1)",(OWNER,))
    with database.get_db() as c:
        c.execute("INSERT INTO bot_users(telegram_id,role) VALUES(103,'end_user')")
        c.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at) VALUES(303,103,'manager',?,1)",(OWNER,))
    message=SimpleNamespace(chat=SimpleNamespace(id=actor,type="private"),reply_photo=AsyncMock(),reply_text=AsyncMock())
    async def read(_):return [SimpleNamespace(uri="vless://synthetic@example.invalid")]
    factory=SimpleNamespace(resolve_account_adapter=lambda _:SimpleNamespace(get_client_configs=read))
    ctx={"actor_tg_id":actor,"chat_id":actor,"chat_type":"private","bot_id":BOT}
    if allowed:
        result=asyncio.run(delivery.deliver_config_qr(ctx,303,0,adapter_factory=factory,message=message))
        assert result.image.startswith(b"\x89PNG")
        message.reply_photo.assert_awaited_once()
    else:
        with pytest.raises(PermissionError):asyncio.run(delivery.show_configs(ctx,303,adapter_factory=factory,message=message))
        message.reply_text.assert_not_called()

    if actor==102:
        async def revoke(_):
            with database.get_db() as c:c.execute("UPDATE account_access_grants SET revoked_at=2")
            return [SimpleNamespace(uri="vless://synthetic@example.invalid")]
        factory.resolve_account_adapter=lambda _:SimpleNamespace(get_client_configs=revoke)
        with pytest.raises(PermissionError):asyncio.run(delivery.show_configs(ctx,303,adapter_factory=factory,message=message))
        message.reply_text.assert_not_called()


@pytest.mark.parametrize("callback",["v52:cfg:303","v52:qr:303:0","v52:allcfg:303","v52:direct:303"])
def test_r031_callback_group_denied_before_panel_factory(db,monkeypatch,callback):
    factory=AsyncMock(side_effect=AssertionError("panel factory must not be used"))
    monkeypatch.setattr(rep_bot.admin_panel,"_get_admin_panel_adapter_factory",factory)
    query=SimpleNamespace(data=callback,answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(id=-5,type="group")))
    update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=OWNER),effective_chat=SimpleNamespace(id=-5,type="group"))
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),bot_data={},user_data={})
    assert asyncio.run(rep_bot._dispatch_v52_callback(update,ctx,role="user"))
    assert query.answer.call_args.kwargs["show_alert"] is True
    factory.assert_not_called()
