"""Actual async support consumer: routing, revocation, retry and uncertain sends."""
import asyncio
from types import SimpleNamespace

import pytest
import database
import support_delivery as delivery
import support_service as support
import abuse_service
from crypto_store import encrypt_secret
from test_support_workflow import db, support_env, ctx, ticket
from test_callback_confirmations import BOT, OTHER_BOT, ROOT, OWNER, _select


@pytest.fixture
def env(support_env, monkeypatch):
    with database.get_db() as conn:
        conn.execute('UPDATE bot_registry SET token_cipher=?', (encrypt_secret('TEST-TOKEN','hstagent/columns/v1'),))
    monkeypatch.setattr('outbox_worker._default_rate_delay', lambda *a: 0)
    return FakeBot()


class FakeBot:
    id = BOT
    token = 'TEST-TOKEN'
    def __init__(self): self.sent=[]; self.error=None
    async def send_message(self, **kw):
        self.sent.append(kw)
        if self.error: raise self.error
        return SimpleNamespace(message_id=len(self.sent))
    async def send_photo(self, **kw): return await self.send_message(**kw)


def run(bot, now=1800000000): asyncio.run(delivery.deliver_pending(bot,clock=lambda:now))
def state(d): return _select('SELECT state FROM delivery_outbox WHERE id=?',(d['delivery_id'],))[0]
def setting(key,value):
    with database.get_db() as conn:
        conn.execute("INSERT INTO system_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,value))

def forum(monkeypatch):
    monkeypatch.setattr(delivery.forum_manager,'resolve_topic_destination',lambda *a,**kw:(-100123,55))


def test_seller_notice_is_delivered_once_without_private_body(env):
    item=ticket('PRIVATE-BODY')
    run(env); run(env)
    assert state(item['delivery'])=='sent' and len(env.sent)==1
    assert env.sent[0]['chat_id']==303 and 'PRIVATE-BODY' not in str(env.sent)
    assert env.sent[0]['reply_markup'].inline_keyboard[0][0].callback_data=='v52:ticket:'+item['ticket_id']


@pytest.mark.parametrize('revoke',['assignment','inactive','deleted','identity'])
def test_seller_revocation_blocks_before_send(env,revoke):
    item=ticket()
    with database.get_db() as conn:
        if revoke=='assignment': conn.execute("UPDATE support_tickets SET assigned_key='root'")
        elif revoke=='inactive': conn.execute('UPDATE representatives SET is_active=0 WHERE id=202')
        elif revoke=='deleted': conn.execute("UPDATE representatives SET deleted_at='2026-01-01' WHERE id=202")
        else: conn.execute('UPDATE representatives SET telegram_id=999 WHERE id=202')
    run(env)
    assert not env.sent and state(item['delivery'])=='delivery_blocked'


@pytest.mark.parametrize('dm',[False,True])
def test_root_forum_and_opt_in_dm_are_distinct_idempotent_routes(env,monkeypatch,dm):
    forum(monkeypatch); setting('dm_alert_new_ticket','1' if dm else '0')
    item=ticket(rep=False)
    run(env);run(env)
    assert state(item['delivery'])=='sent'
    assert {(r['chat_id'],r.get('message_thread_id')) for r in env.sent}==({(-100123,55),(ROOT,None)} if dm else {(-100123,55)})
    assert len(env.sent)==(2 if dm else 1)


def test_missing_forum_preserves_pending_work_without_private_fallback(env,monkeypatch):
    monkeypatch.setattr(delivery.forum_manager,'resolve_topic_destination',lambda *a,**kw:(None,None))
    item=ticket(rep=False);run(env)
    assert not env.sent and state(item['delivery'])=='pending'
    forum(monkeypatch);run(env,1800000040)
    assert state(item['delivery'])=='sent'


def test_abuse_from_other_bot_only_goes_to_primary_root_dm(env):
    report=abuse_service.create_abuse_report(ctx(bot=OTHER_BOT),'ABUSE-SECRET',attachment_file_id='PRIVATE-FILE')
    env.id=OTHER_BOT;run(env);assert not env.sent
    env.id=BOT;run(env)
    assert state(report['delivery'])=='sent' and len(env.sent)==1
    assert env.sent[0]['chat_id']==ROOT and 'message_thread_id' not in env.sent[0]
    assert 'ABUSE-SECRET' not in str(env.sent) and 'PRIVATE-FILE' not in str(env.sent)
    assert env.sent[0]['reply_markup'].inline_keyboard[0][0].callback_data.startswith('v52:abuse:view:')


@pytest.mark.parametrize('damage',['root','thread','primary'])
def test_abuse_corrupt_route_never_falls_back(env,damage):
    report=abuse_service.create_abuse_report(ctx(),'SECRET')
    with database.get_db() as conn:
        if damage=='root': conn.execute('UPDATE delivery_outbox SET chat_id=303')
        elif damage=='thread': conn.execute('UPDATE delivery_outbox SET thread_id=55')
        else: conn.execute('UPDATE delivery_outbox SET bot_id=?',(OTHER_BOT,));env.id=OTHER_BOT
    run(env);assert not env.sent and state(report['delivery'])=='delivery_blocked'


@pytest.mark.parametrize('photo_bot',[None,BOT,OTHER_BOT])
def test_customer_reply_delivers_text_and_only_source_bot_photo(env,photo_bot):
    item=ticket()
    reply=support.reply_ticket(ctx(303,rep=202),item['ticket_id'],'ANSWER',attachment_file_id='PHOTO' if photo_bot else None,attachment_bot_id=photo_bot)
    run(env)
    sent=next(r for r in env.sent if r['chat_id']==OWNER)
    assert state(reply['delivery'])=='sent'
    if photo_bot==BOT: assert sent['photo']=='PHOTO' and 'ANSWER' in sent['caption']
    else:
        assert 'photo' not in sent and 'ANSWER' in sent['text']
        if photo_bot: assert 'بارگذاری' in sent['text']


@pytest.mark.parametrize('damage',['internal','wrong_customer','revoked_operator','blocked_customer','wrong_bot',
                                   'blocked_operator','message_changed','legacy_reference'])
def test_reply_revocation_and_route_tampering_prevent_disclosure(env,damage):
    item=ticket(); reply=support.reply_ticket(ctx(303,rep=202),item['ticket_id'],'PRIVATE-ANSWER')
    did=reply['delivery']['delivery_id']
    with database.get_db() as conn:
        if damage=='internal': conn.execute("UPDATE support_messages SET visibility='root_only' WHERE id=?",(reply['message_id'],))
        elif damage=='wrong_customer': conn.execute('UPDATE delivery_outbox SET chat_id=102 WHERE id=?',(did,))
        elif damage=='revoked_operator': conn.execute('UPDATE representatives SET is_active=0 WHERE id=202')
        elif damage=='blocked_customer': conn.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?',(OWNER,))
        elif damage=='blocked_operator': conn.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=303')
        elif damage=='message_changed':
            conn.execute('UPDATE support_messages SET body_cipher=? WHERE id=?',
                         (encrypt_secret('CHANGED', 'hstagent/columns/v1'), reply['message_id']))
        elif damage=='legacy_reference':
            conn.execute('UPDATE delivery_outbox SET resource_id=? WHERE id=?',
                         (encrypt_secret(str(reply['message_id']), 'hstagent/columns/v1'), did))
        else: conn.execute('UPDATE delivery_outbox SET bot_id=? WHERE id=?',(OTHER_BOT,did));env.id=OTHER_BOT
    run(env)
    assert state(reply['delivery'])=='delivery_blocked' and all(r['chat_id'] != OWNER for r in env.sent)


def test_authorized_seller_reply_survives_escalation(env, monkeypatch):
    from test_callback_confirmations import _press

    forum(monkeypatch)
    item = ticket()
    answer = support.reply_ticket(ctx(303, rep=202), item["ticket_id"], "RECORDED-REPLY")
    support.escalate_ticket(ctx(303, rep=202), item["ticket_id"])
    run(env)
    run(env)
    assert state(answer["delivery"]) == "sent"
    assert len([m for m in env.sent if m["chat_id"] == OWNER and "RECORDED-REPLY" in m["text"]]) == 1
    assert all("RECORDED-REPLY" not in m["text"] for m in env.sent if m["chat_id"] != OWNER)
    assert "RECORDED-REPLY" in _press(f"v52:ticket:{item['ticket_id']}").text


@pytest.mark.parametrize("attached", [False, True])
def test_long_reply_has_explicit_excerpt_and_complete_private_pages(env, attached):
    import html
    import rep_bot
    from test_root_admin_return import _event
    from test_callback_confirmations import _press

    item = ticket()
    body = "پ🚀<&" * 1980 + "پایان"
    answer = support.reply_ticket(ctx(303, rep=202), item["ticket_id"], body,
                                  attachment_file_id="PHOTO" if attached else None,
                                  attachment_bot_id=BOT)
    run(env)
    notice = next(m for m in env.sent if m["chat_id"] == OWNER)
    excerpt = notice["caption" if attached else "text"]
    assert "گزیده" in excerpt and len(excerpt.encode("utf-16-le")) // 2 <= (900 if attached else 3300)
    key = notice["reply_markup"].inline_keyboard[0][0].callback_data
    card = _press(f"v52:ticket:{item['ticket_id']}")
    assert key in [b.callback_data for row in card.markup.inline_keyboard for b in row]
    entry = key
    parts = []
    mid = answer["message_id"]
    for expected in range(2, 10):
        page = _press(key)
        parts.append(html.unescape(page.text.split("\n\n", 2)[2]))
        nxt = f"v52:tickettext:{mid}:{expected}"
        if nxt not in [b.callback_data for row in page.markup.inline_keyboard for b in row]:
            break
        key = nxt
    assert "".join(parts) == body

    for actor, chat_type, bot in [(102, "private", BOT), (OWNER, "group", BOT), (OWNER, "private", OTHER_BOT)]:
        update, context = _event(entry, actor=actor, chat_type=chat_type)
        context.bot.id = bot
        asyncio.run(rep_bot.handle_callback(update, context))
        assert not any("پ🚀" in str(call) for call in update.callback_query.edit_message_text.call_args_list)
    assert state(answer["delivery"]) == "sent"


def test_uncertain_reply_is_not_replayed_and_operator_can_review(env):
    from test_callback_confirmations import _press

    item = ticket()
    run(env)
    reply = support.reply_ticket(ctx(303, rep=202), item["ticket_id"], "UNKNOWN-REPLY")
    env.error = TimeoutError()
    run(env)
    env.error = None
    run(env, 1800009999)
    assert state(reply["delivery"]) == "delivery_unknown"
    assert len([m for m in env.sent if m["chat_id"] == OWNER]) == 1
    card = _press(f"v52:ticket:{item['ticket_id']}", actor=ROOT, role="super_admin")
    assert "نتیجهٔ ارسال" in card.text



@pytest.mark.parametrize('kind',['retry','forbidden','timeout','badrequest'])
def test_transport_outcomes_do_not_duplicate_or_leak_errors(env,kind):
    from telegram.error import RetryAfter,Forbidden,BadRequest
    item=ticket()
    env.error={'retry':RetryAfter(17),'forbidden':Forbidden('PRIVATE'),'timeout':TimeoutError('PRIVATE'),'badrequest':BadRequest('PRIVATE')}[kind]
    run(env)
    expected={'retry':'pending','forbidden':'delivery_blocked','timeout':'delivery_unknown','badrequest':'delivery_blocked'}[kind]
    assert state(item['delivery'])==expected
    env.error=None;run(env,1800000001)
    assert len([msg for msg in env.sent if msg['chat_id'] != ROOT]) == 1
    if kind=='retry': run(env,1800000018);assert len(env.sent)==2 and state(item['delivery'])=='sent'
    else: assert len([msg for msg in env.sent if msg['chat_id'] == ROOT]) == 1
    assert 'PRIVATE' not in str(tuple(_select('SELECT last_error_code FROM delivery_outbox WHERE id=?',(item['delivery']['delivery_id'],))))


def test_expired_send_lease_becomes_unknown_without_replay(env):
    item=ticket()
    with database.get_db() as conn:
        conn.execute("UPDATE delivery_outbox SET state='sending',lease_until=1,lease_token='old'")
    run(env)
    assert not env.sent and state(item['delivery'])=='delivery_unknown'


def test_running_token_mismatch_blocks_send(env):
    item=ticket();env.token='DIFFERENT';run(env)
    assert not env.sent and state(item['delivery'])=='delivery_blocked'


def test_abuse_customer_answer_is_private_and_active_rep_cannot_receive_it(env):
    report=abuse_service.create_abuse_report(ctx(),'REPORT')
    answer=abuse_service.reply_abuse_report(ctx(ROOT),report['ticket_id'],'PRIVATE ANSWER')
    run(env)
    customer=next(r for r in env.sent if r['chat_id']==OWNER)
    assert 'PRIVATE ANSWER' in customer['text'] and 'reply_markup' not in customer
    assert state(answer['delivery'])=='sent'
    report=abuse_service.create_abuse_report(ctx(303,rep=202),'REP REPORT')
    answer=abuse_service.reply_abuse_report(ctx(ROOT),report['ticket_id'],'REP ANSWER')
    env.sent.clear();run(env)
    assert state(answer['delivery'])=='delivery_blocked' and all(r['chat_id']==ROOT for r in env.sent)


def test_root_waiting_for_configuration_does_not_starve_later_seller_notices(env,monkeypatch):
    monkeypatch.setattr(delivery.forum_manager,'resolve_topic_destination',lambda *a,**kw:(None,None))
    for _ in range(12): ticket(rep=False)
    item=ticket()
    for _ in range(4): run(env)
    assert state(item['delivery'])=='sent'


def test_dm_setting_is_rechecked_after_staging(env,monkeypatch):
    forum(monkeypatch);setting('dm_alert_new_ticket','1');ticket(rep=False)
    with database.get_db() as conn: delivery._prepare_root_routes(conn,10,1800000000)
    setting('dm_alert_new_ticket','0');run(env)
    assert len(env.sent)==1 and env.sent[0]['chat_id']==-100123
    assert _select("SELECT state FROM delivery_outbox WHERE purpose='support_root_dm'")[0]=='delivery_blocked'


def test_forum_destination_change_blocks_prepared_old_route(env,monkeypatch):
    forum(monkeypatch);ticket(rep=False)
    with database.get_db() as conn: delivery._prepare_root_routes(conn,10,1800000000)
    monkeypatch.setattr(delivery.forum_manager,'resolve_topic_destination',lambda *a,**kw:(-100999,77))
    run(env)
    assert not env.sent and _select("SELECT state FROM delivery_outbox WHERE purpose='support_root_forum'")[0]=='delivery_blocked'


def test_runtime_worker_includes_support_consumer(env,monkeypatch):
    import rep_bot,paid_renewal_delivery,goods_delivery,expiry_delivery
    calls=[]
    async def noop(bot): pass
    async def observed(bot): calls.append(bot)
    async def end_cycle(seconds): raise asyncio.CancelledError()
    for module in (paid_renewal_delivery,goods_delivery,expiry_delivery): monkeypatch.setattr(module,'deliver_pending',noop)
    monkeypatch.setattr(delivery,'deliver_pending',observed)
    monkeypatch.setattr(rep_bot.asyncio,'sleep',end_cycle)
    with pytest.raises(asyncio.CancelledError): asyncio.run(rep_bot.paid_renewal_notice_worker(SimpleNamespace(bot=env)))
    assert calls==[env]


def test_customer_followup_and_escalation_reach_current_operator(env,monkeypatch):
    forum(monkeypatch)
    item=ticket();run(env);env.sent.clear()
    reply=support.reply_ticket(ctx(),item['ticket_id'],'CUSTOMER FOLLOWUP')
    run(env);assert state(reply['delivery'])=='sent' and env.sent[-1]['chat_id']==303
    escalated=support.escalate_ticket(ctx(303,rep=202),item['ticket_id'])
    run(env);assert _select("SELECT state FROM delivery_outbox WHERE event_key=?",('support-escalated:'+item['ticket_id'],))[0]=='sent' and env.sent[-1]['chat_id']==-100123
    followup=support.reply_ticket(ctx(),item['ticket_id'],'AFTER ESCALATION')
    run(env);assert state(followup['delivery'])=='sent' and env.sent[-1]['chat_id']==-100123
    assert 'CUSTOMER FOLLOWUP' not in str(env.sent) and 'AFTER ESCALATION' not in str(env.sent)


def test_operator_update_failure_rolls_back_customer_message(env):
    item=ticket()
    with database.get_db() as conn:
        before=conn.execute('SELECT COUNT(*) FROM support_messages').fetchone()[0]
        conn.execute("CREATE TRIGGER fail_update BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'cut'); END")
    with pytest.raises(Exception): support.reply_ticket(ctx(),item['ticket_id'],'ROLL BACK')
    assert _select('SELECT COUNT(*) FROM support_messages')[0]==before


def test_root_fanout_failure_preserves_original_event_for_retry(env,monkeypatch):
    forum(monkeypatch);setting('dm_alert_new_ticket','1');item=ticket(rep=False)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_fanout BEFORE INSERT ON delivery_outbox WHEN NEW.purpose='support_root_dm' BEGIN SELECT RAISE(ABORT,'cut'); END")
    with pytest.raises(Exception): run(env)
    assert not env.sent and state(item['delivery'])=='pending'
    assert _select('SELECT COUNT(*) FROM delivery_outbox')[0]==1
    with database.get_db() as conn: conn.execute('DROP TRIGGER fail_fanout')
    run(env);run(env)
    assert len(env.sent)==2 and state(item['delivery'])=='sent'


def test_opted_in_dm_is_independent_of_unconfigured_forum(env,monkeypatch):
    monkeypatch.setattr(delivery.forum_manager,'resolve_topic_destination',lambda *a,**kw:(None,None))
    setting('dm_alert_new_ticket','1');item=ticket(rep=False)
    run(env);run(env)
    assert state(item['delivery'])=='pending' and len(env.sent)==1
    assert env.sent[0]['chat_id']==ROOT
    forum(monkeypatch);run(env,1800000040)
    assert state(item['delivery'])=='sent' and len(env.sent)==2


def test_real_forum_registry_routes_root_notice(env):
    setting('main_group_id','-100123')
    with database.get_db() as conn:
        conn.execute("INSERT INTO forum_topics(owner_key,bot_id,group_chat_id,generation,topic_key,title_fa,state,thread_id,updated_at) VALUES('root',?,-100123,1,'supportreport','Support','active',55,1)",(BOT,))
    item=ticket(rep=False);run(env)
    assert state(item['delivery'])=='sent'
    assert env.sent[0]['chat_id']==-100123 and env.sent[0]['message_thread_id']==55


@pytest.mark.parametrize("source", ["expired", "bad_reference", "preexisting"])
def test_terminal_support_alert_is_durable_private_and_deduplicated(env, source):
    item = ticket("PRIVATE-CUSTOMER-BODY")
    delivery_id = item["delivery"]["delivery_id"]
    with database.get_db() as conn:
        if source == "expired":
            conn.execute("UPDATE delivery_outbox SET state='sending',lease_until=1,lease_token='expired' WHERE id=?",
                         (delivery_id,))
        elif source == "bad_reference":
            conn.execute("UPDATE delivery_outbox SET resource_id='PRIVATE-CORRUPT' WHERE id=?", (delivery_id,))
        else:
            conn.execute("UPDATE delivery_outbox SET state='delivery_blocked',last_error_code='PRIVATE-FREE-TEXT' WHERE id=?",
                         (delivery_id,))
    run(env)
    assert state(item["delivery"]) == ("delivery_unknown" if source == "expired" else "delivery_blocked")
    restarted = FakeBot()
    run(restarted, 1800000001)
    run(restarted, 1800000002)
    notices = env.sent + restarted.sent
    assert len(notices) == 1
    assert notices[0]["chat_id"] == ROOT and "message_thread_id" not in notices[0]
    assert f"#{delivery_id}" in notices[0]["text"] and "زمان مشاهده:" in notices[0]["text"]
    assert "PRIVATE" not in str(notices[0])
    assert _select("SELECT count(*) FROM delivery_outbox WHERE purpose='support_terminal_alert'")[0] == 1


def test_uncertain_support_alert_never_replays_or_creates_another_alert(env):
    item = ticket()
    with database.get_db() as conn:
        conn.execute("UPDATE delivery_outbox SET state='delivery_blocked' WHERE id=?",
                     (item["delivery"]["delivery_id"],))
    env.error = TimeoutError("PRIVATE")
    run(env)
    env.error = None
    run(env, 1800000120)
    assert len(env.sent) == 1 and env.sent[0]["chat_id"] == ROOT
    assert _select("SELECT state FROM delivery_outbox WHERE purpose='support_terminal_alert'")[0] == "delivery_unknown"
    assert _select("SELECT count(*) FROM delivery_outbox WHERE purpose='support_terminal_alert'")[0] == 1
