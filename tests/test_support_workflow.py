"""Private support flow from real callbacks and photos to durable case records."""
import asyncio
from types import SimpleNamespace

import pytest

import abuse_service
import database
import profile_360
import rep_bot
import support_service as support
import support_ui
import ticket_status_service as statuses
import v52_router
from crypto_store import decrypt_secret
from test_callback_confirmations import db, BOT, OTHER_BOT, OWNER, ROOT, _press, _select
from test_paid_renewal_worker import panel


def ctx(actor=OWNER, *, bot=BOT, rep=None):
    return dict(actor_tg_id=actor, bot_id=bot, chat_id=actor, chat_type="private",
                rep_id=rep, persona="admin" if actor==ROOT else "rep" if rep else "user")


@pytest.fixture
def support_env(db, monkeypatch):
    database.ensure_bot_user(ROOT,"root","Root",role="super_admin")
    database.ensure_bot_user(303,"seller","Seller",role="rep")
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
        conn.execute("UPDATE bot_users SET assigned_rep_id=202 WHERE telegram_id=?",(OWNER,))
    monkeypatch.setattr(rep_bot,"_legacy_only_runtime",lambda context:False)
    monkeypatch.setattr(rep_bot,"_v52_route_is_blocked",lambda *a:False)
    monkeypatch.setattr(rep_bot,"_v52_feature_is_blocked",lambda *a:False)
    yield
    for actor in (OWNER,ROOT,303,102):
        v52_router.DEFAULT_FSM.clear(ctx(actor))


def send(*, actor=OWNER, text=None, photo=None, bot=BOT, caption="", chat_type="private"):
    pages=[]
    async def reply(body,**kwargs):
        pages.append(SimpleNamespace(text=body,markup=kwargs.get("reply_markup")))
    message=SimpleNamespace(text=text,photo=[SimpleNamespace(file_id=photo)] if photo else [],
                            caption=caption,message_thread_id=None,reply_text=reply)
    update=SimpleNamespace(message=message,effective_user=SimpleNamespace(id=actor,full_name="Actor",username="actor"),
                           effective_chat=SimpleNamespace(id=actor,type=chat_type))
    context=SimpleNamespace(bot=SimpleNamespace(id=bot),user_data={},bot_data={})
    handled=asyncio.run((rep_bot._route_v52_fsm_photo if photo else rep_bot._route_v52_fsm_text)(update,context))
    return handled,pages


def callbacks(page):
    return [b.callback_data for row in page.markup.inline_keyboard for b in row if b.callback_data]


def ticket(body="customer", *, rep=True):
    return support.create_ticket(ctx(),303 if rep else 0,body,ticket_type="general")


@pytest.mark.parametrize("surface",["messages","export","page"])
def test_root_only_note_never_reaches_seller(support_env,surface):
    item=ticket()
    support.reply_ticket(ctx(ROOT),item["ticket_id"],"ROOT-PRIVATE",visibility="root_only")
    support.reply_ticket(ctx(303,rep=202),item["ticket_id"],"SELLER-INTERNAL",visibility="internal")
    viewer=ctx(303,rep=202)
    if surface=="messages": result=support.list_ticket_messages(viewer,item["ticket_id"])
    elif surface=="export": result=support.export_ticket(viewer,item["ticket_id"])
    else: result=rep_bot._v52_ticket_page(viewer,"rep",item["ticket_id"]).text
    assert "ROOT-PRIVATE" not in str(result)
    assert "SELLER-INTERNAL" in str(result)
    assert "ROOT-PRIVATE" in str(support.export_ticket(ctx(ROOT),item["ticket_id"]))
    assert "SELLER-INTERNAL" not in str(support.export_ticket(ctx(),item["ticket_id"]))


def test_rep_profile_has_no_abuse_count_or_link(support_env):
    abuse_service.create_abuse_report(ctx(),"CONFIDENTIAL REPORT")
    text,rows=profile_360.build_profile_page(OWNER,allow_management=False,viewer_rep_id=202)
    assert "تخلف" not in text
    assert all(":abuse:" not in str(b.callback_data) for row in rows for b in row)
    _,rootrows=profile_360.build_profile_page(OWNER,allow_management=True)
    assert any("تخلف (1)" in b.text for row in rootrows for b in row)


def test_forged_profile_abuse_section_is_denied_to_rep(support_env):
    from test_v52_bugfix_s51 import make_update,make_context
    report=abuse_service.create_abuse_report(ctx(),"PRIVATE-METADATA")
    update,query,_=make_update(user_id=303,data=profile_360.profile_callback("abuse",OWNER))
    asyncio.run(profile_360.handle_profile_callback(update,make_context(),role="rep",rep=database.get_rep_by_id(202)))
    assert query.answers[-1][1]
    assert "PRIVATE-METADATA" not in str(query.edits)


@pytest.mark.parametrize("kind",["ticket","abuse","reply","abuse_reply"])
def test_photo_reaches_case_with_origin_bot_and_encrypted_reference(support_env,kind):
    if kind=="ticket": _press("v52:newticket")
    elif kind=="abuse": _press("v52:abuse")
    elif kind=="abuse_reply":
        item=abuse_service.create_abuse_report(ctx(),"initial report")
        _press("v52:abuse:view:"+item["ticket_id"],actor=ROOT,role="super_admin")
    else:
        item=ticket()
        _press("v52:ticket:"+item["ticket_id"])
    handled,pages=send(actor=ROOT if kind=="abuse_reply" else OWNER,photo="PRIVATE-PHOTO",caption="Photo detail")
    assert handled and "ثبت" in pages[-1].text
    row=_select("SELECT * FROM support_messages ORDER BY id DESC LIMIT 1")
    assert row["attachment_bot_id"]==BOT
    assert row["attachment_file_id"]!="PRIVATE-PHOTO"
    assert decrypt_secret(row["attachment_file_id"],"hstagent/columns/v1")=="PRIVATE-PHOTO"
    assert decrypt_secret(row["body_cipher"],"hstagent/columns/v1")=="Photo detail"
    if kind=="abuse":
        assert _select("SELECT ticket_type FROM support_tickets WHERE ticket_id=?",(row["ticket_id"],))[0]=="abuse_report"
    assert v52_router.DEFAULT_FSM.peek(ctx(),now=int(__import__('time').time())) is None


def test_abuse_queue_opens_abuse_detail_and_can_reply(support_env):
    report=abuse_service.create_abuse_report(ctx(),"DISTINCT-ABUSE-BODY")
    page=_press("v52:abuse:list",actor=ROOT,role="super_admin")
    callback=next(c for c in callbacks(page) if c.startswith("v52:abuse:view:"))
    detail=_press(callback,actor=ROOT,role="super_admin")
    assert "DISTINCT-ABUSE-BODY" in detail.text
    handled,pages=send(actor=ROOT,text="ROOT-RESPONSE")
    assert handled and "ثبت" in pages[-1].text
    assert "ROOT-RESPONSE" in str(abuse_service.export_abuse_report(ctx(),report["ticket_id"]))
    assert "DISTINCT-ABUSE-BODY" not in _press(callback).text


def test_legacy_abuse_detail_link_is_safely_dispatched_for_root(support_env):
    report=abuse_service.create_abuse_report(ctx(),"OLD-LINK-ABUSE")
    assert "OLD-LINK-ABUSE" in _press("v52:ticket:"+report["ticket_id"],actor=ROOT,role="super_admin").text
    assert "OLD-LINK-ABUSE" not in _press("v52:ticket:"+report["ticket_id"],actor=303,role="user").text


@pytest.mark.parametrize("abuse",[False,True])
def test_case_queues_reach_the_thirteenth_case(support_env,abuse):
    items=[(abuse_service.create_abuse_report(ctx(),"report") if abuse else ticket(rep=False)) for _ in range(13)]
    route="v52:abuse:list" if abuse else "v52:tickets:all"
    first=_press(route,actor=ROOT,role="super_admin")
    assert route+":2" in callbacks(first)
    second=_press(route+":2",actor=ROOT,role="super_admin")
    prefix="v52:abuse:view:" if abuse else "v52:ticket:"
    def ticket_links(page):
        return {":".join(c.split(":")[:3]) for c in callbacks(page) if c.startswith(prefix)}

    first_ids={c for c in callbacks(first) if c.startswith(prefix)} if abuse else ticket_links(first)
    second_ids={c for c in callbacks(second) if c.startswith(prefix)} if abuse else ticket_links(second)
    assert first_ids | second_ids == {prefix+item["ticket_id"] for item in items}
    assert not first_ids & second_ids
    assert len(second.text)<4096


@pytest.mark.parametrize("group",["open","answered","closed"])
def test_retired_custom_status_keeps_cases_in_original_queue(support_env,group):
    item=ticket()
    with database.get_db() as conn:
        statuses.create_status(conn,code="custom_state",title_fa="سفارشی",group_key=group)
        conn.execute("UPDATE support_tickets SET status='custom_state' WHERE ticket_id=?",(item["ticket_id"],))
        statuses.delete_status(conn,"custom_state")
        assert not statuses.is_active_code(conn,"custom_state")
    assert any(row["ticket_id"]==item["ticket_id"] for row in support.list_tickets(ctx(ROOT),status=group))
    assert f"v52:ticket:{item['ticket_id']}:{group}:1" in callbacks(_press("v52:tickets:"+group,actor=ROOT,role="super_admin"))


def test_creation_records_responsible_operator_event_in_same_transaction(support_env):
    own=ticket()
    root=ticket(rep=False)
    with database.get_db() as conn:
        rows=conn.execute("SELECT * FROM delivery_outbox WHERE purpose='support_ticket_created' ORDER BY id").fetchall()
    assert len(rows)==2
    assert [row["chat_id"] for row in rows]==[303,ROOT]
    assert all(row["thread_id"] is None and row["state"]=="pending" for row in rows)
    assert [decrypt_secret(row["resource_id"],"hstagent/columns/v1") for row in rows]==[own["ticket_id"],root["ticket_id"]]
    assert all("customer" not in row["resource_id"] for row in rows)


def test_creation_and_notice_both_roll_back_on_outbox_failure(support_env):
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_support_notice BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'cut'); END")
    with pytest.raises(Exception): ticket()
    assert _select("SELECT COUNT(*) FROM support_tickets")[0]==0
    assert _select("SELECT COUNT(*) FROM support_messages")[0]==0
    with database.get_db() as conn: conn.execute("DROP TRIGGER fail_support_notice")
    assert ticket()["ticket_id"]=="10001"


def test_attachment_is_authorized_again_and_bound_to_source_bot(support_env):
    import support_workflows
    item=support.create_ticket(ctx(),303,"photo",attachment_file_id="FILE",attachment_bot_id=BOT)
    mid=item["initial_message_id"]
    assert support_workflows.attachment(ctx(ROOT),mid)=="FILE"
    assert support_workflows.attachment(ctx(303,rep=202),mid)=="FILE"
    with pytest.raises(PermissionError): support_workflows.attachment(ctx(102),mid)
    with pytest.raises(support.SupportError): support_workflows.attachment(ctx(ROOT,bot=OTHER_BOT),mid)
    root=support.reply_ticket(ctx(ROOT),item["ticket_id"],"private",visibility="root_only",attachment_file_id="ROOTFILE")
    with pytest.raises(support.SupportError): support_workflows.attachment(ctx(303,rep=202),root["message_id"])


def test_old_deleted_catalog_status_is_visible_in_open_queue(support_env):
    item=ticket()
    with database.get_db() as conn:
        conn.execute("UPDATE support_tickets SET status='already_deleted' WHERE ticket_id=?",(item["ticket_id"],))
    assert item["ticket_id"] in [r["ticket_id"] for r in support.list_tickets(ctx(ROOT),status="open")]


@pytest.mark.parametrize("available",[True,False])
def test_account_card_records_live_panel_snapshot_and_outage_is_nonblocking(panel,monkeypatch,available):
    # Real adapter and HTTP contract, with the fixture's in-memory panel transport.
    monkeypatch.setattr(rep_bot,"_legacy_only_runtime",lambda c:False)
    monkeypatch.setattr(rep_bot,"_v52_route_is_blocked",lambda *a:False)
    if not available:
        def unavailable(*args,**kwargs): raise TimeoutError("PRIVATE-TRANSPORT")
        monkeypatch.setattr(rep_bot.xui_manager,"get_panel_adapter",unavailable)
    _press("v52:support:303")
    handled,pages=send(text="connection problem")
    assert handled and "ثبت شد" in pages[-1].text
    row=_select("SELECT snapshot_cipher,ticket_type FROM support_tickets")
    import json
    snapshot=json.loads(decrypt_secret(row[0],"hstagent/columns/v1"))
    assert snapshot["state"]==("available" if available else "unavailable")
    assert snapshot["observed_at"]>0 and row[1]=="disorder"
    assert "PRIVATE-TRANSPORT" not in str(snapshot)
    assert "subscription_id" not in snapshot


def test_representative_reporter_cannot_read_abuse_via_reporter_exception(support_env):
    report=abuse_service.create_abuse_report(ctx(303,rep=202),"seller report")
    disguised=ctx(303)
    assert abuse_service.list_abuse_reports(disguised)==[]
    assert abuse_service.count_abuse_reports(disguised)==0
    assert abuse_service.search_abuse_reports(disguised,report["ticket_id"])==[]
    with pytest.raises(PermissionError): abuse_service.export_abuse_report(disguised,report["ticket_id"])
    assert "seller report" in str(abuse_service.export_abuse_report(ctx(ROOT),report["ticket_id"]))


def test_queue_pages_do_not_mix_two_sellers(support_env):
    from v52_helpers import seed_actor,seed_account
    seed_actor(database,actor_tg_id=102,rep_id=205,rep_tg_id=404)
    seed_account(database,account_id=304,owner_tg_id=102,rep_id=205)
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET seller_key='rep:205' WHERE id=304")
    own=ticket()
    other=support.create_ticket(ctx(102),304,"other seller")
    viewer=_press("v52:tickets:all",actor=303,role="user")
    assert f"v52:ticket:{own['ticket_id']}:all:1" in callbacks(viewer)
    assert f"v52:ticket:{other['ticket_id']}:all:1" not in callbacks(viewer)
    root=_press("v52:tickets:all",actor=ROOT,role="super_admin")
    assert f"v52:ticket:{other['ticket_id']}:all:1" in callbacks(root)


def test_revoked_operator_cannot_download_an_old_attachment(support_env):
    import support_workflows
    item=support.create_ticket(ctx(),303,"photo",attachment_file_id="PRIVATE-REFERENCE")
    with database.get_db() as conn:
        conn.execute("UPDATE support_tickets SET assigned_key='root' WHERE ticket_id=?",(item["ticket_id"],))
    with pytest.raises(PermissionError): support_workflows.attachment(ctx(303,rep=202),item["initial_message_id"])


def test_failed_photo_keeps_same_deadline_and_retry_creates_one_case(support_env):
    import time
    _press("v52:newticket")
    original=v52_router.DEFAULT_FSM.peek(ctx(),now=int(time.time()))
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_photo BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'cut'); END")
    _,pages=send(photo="RECOVERABLE-PHOTO")
    assert "ذخیره نشد" in pages[-1].text
    assert v52_router.DEFAULT_FSM.peek(ctx(),now=int(time.time())).expires_at==original.expires_at
    assert _select("SELECT COUNT(*) FROM support_tickets")[0]==0
    with database.get_db() as conn: conn.execute("DROP TRIGGER fail_photo")
    _,pages=send(photo="RECOVERABLE-PHOTO")
    assert "ثبت شد" in pages[-1].text
    assert _select("SELECT COUNT(*) FROM support_tickets")[0]==1
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0]==1


def test_invalid_text_can_be_corrected_without_a_new_form(support_env):
    _press("v52:newticket")
    send(text="x"*8001)
    _,pages=send(text="corrected description")
    assert "ثبت شد" in pages[-1].text
    assert _select("SELECT COUNT(*) FROM support_tickets")[0]==1


def test_new_support_form_is_not_overwritten_by_failed_old_submission(support_env):
    fsm=v52_router.DraftFSM(ttl_seconds=60)
    old=fsm.set(ctx(),"support_ticket_body",now=100)
    fsm.consume(ctx(),event="photo",now=101)
    new=fsm.set(ctx(),"support_ticket_body",payload={"kind":"abuse"},now=102)
    assert not fsm.restore(ctx(),old,now=103)
    assert fsm.peek(ctx(),now=103)==new
    fsm.clear(ctx())
    assert not fsm.restore(ctx(),old,now=160)


def test_unauthorized_account_does_not_trigger_panel_probe(support_env,monkeypatch):
    calls=[]
    monkeypatch.setattr(rep_bot.xui_manager,"get_panel_adapter",lambda *a:calls.append(a))
    _press("v52:support:303",actor=102)
    send(actor=102,text="not my account")
    assert calls==[]
    assert _select("SELECT COUNT(*) FROM support_tickets")[0]==0



def test_ticket_portal_keeps_status_catalog_filter_and_page(db, monkeypatch):
    import user_portal
    from test_root_admin_return import _event

    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature in {None, "support"})
    open_item = ticket("fixture open", rep=False)
    items = [ticket("fixture closed", rep=False) for _ in range(13)]
    custom_id = items[-1]["ticket_id"]
    with database.get_db() as conn:
        conn.executemany("UPDATE support_tickets SET status='closed' WHERE ticket_id=?",
                         [(row["ticket_id"],) for row in items])
        statuses.create_status(conn, code="review_done", title_fa="بررسی سفارشی", group_key="closed")
        conn.execute("UPDATE support_tickets SET status='review_done' WHERE ticket_id=?", (custom_id,))
        statuses.delete_status(conn, "review_done")

    def navigate(route, actor=OWNER, chat_type="private"):
        update, context = _event(route, actor=actor, chat_type=chat_type,
                                 bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        query = update.callback_query
        if not query.edit_message_text.called:
            assert query.answer.called
            return "", {}
        call = query.edit_message_text.call_args
        buttons = {b.callback_data: b.text for row in call.kwargs["reply_markup"].inline_keyboard
                   for b in row if b.callback_data}
        assert all(0 < len(key.encode("utf-8")) <= 64 for key in buttons)
        return str(call.args), buttons

    routes = {b.callback_data for row in user_portal.build_user_portal_keyboard().inline_keyboard for b in row}
    _, support_menu = navigate(next(route for route in routes if route == "user:support_hub"))
    _, opened = navigate(next(route for route in support_menu if route == "v52:tickets"))
    assert support.ticket_status_label(open_item["status"]) in opened[f"v52:ticket:{open_item['ticket_id']}:open:1"]
    _, first = navigate(next(route for route in opened if route == "v52:tickets:closed"))
    _, second = navigate(next(route for route in first if route == "v52:tickets:closed:2"))
    combined = {**first, **second}
    custom = next(route for route in combined if route.startswith(f"v52:ticket:{custom_id}:"))
    assert "بررسی سفارشی" in combined[custom]
    for page_no, buttons in ((1, first), (2, second)):
        detail = next(route for route in buttons if route.startswith("v52:ticket:"))
        _, card = navigate(detail)
        back = f"v52:tickets:closed:{page_no}"
        assert back in card and "v52:tickets" not in card
        assert detail in navigate(next(route for route in card if route == back))[1]
        assert "fixture closed" not in navigate(detail, 102)[0]
        assert "fixture closed" not in navigate(detail, OWNER, "group")[0]
    assert "v52:tickets" in navigate(f"v52:ticket:{open_item['ticket_id']}")[1]
