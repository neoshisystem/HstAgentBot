import json
from concurrent.futures import ThreadPoolExecutor
import pytest
import database,registration_queue as queue,registration_service as reg,ticket_status_ui as ui,internal_reporting as reporting
from test_callback_confirmations import db,ROOT,BOT,OWNER,_select,_press
from test_support_workflow import support_env,ticket,ctx


def applicant():
    database.ensure_bot_user(303,role='rep')
    with database.get_db() as c:
        c.execute("UPDATE bot_users SET assigned_rep_id=202,registration_status='pending_approval' WHERE telegram_id=?",(OWNER,))
    return dict(actor_id=303,bot_id=BOT,scope='rep',rep_id=202,user_id=OWNER,approved=False)


def test_registration_current_assignment_and_block(db):
    args=applicant()
    with database.get_db() as c: queue.page(c,**{k:v for k,v in args.items() if k not in ('user_id','approved')})
    with database.get_db() as c:c.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=303')
    with database.get_db() as c:
        with pytest.raises(reg.RegistrationError):queue.decide(c,**args)
    assert _select('SELECT registration_status FROM bot_users WHERE telegram_id=?',(OWNER,))[0]=='pending_approval'


def test_registration_assignment_preserved(db):
    args=applicant()
    with database.get_db() as c: queue.decide(c,**args)
    assert _select('SELECT assigned_rep_id FROM bot_users WHERE telegram_id=?',(OWNER,))[0]==202


def test_atomic_user_wallet_rollback(db):
    with database.get_db() as c:c.execute("CREATE TRIGGER fail_wallet BEFORE INSERT ON user_wallets WHEN NEW.user_id=80001 BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(Exception):database.ensure_bot_user(80001)
    assert _select('SELECT COUNT(*) FROM bot_users WHERE telegram_id=80001')[0]==0


def test_users_page_snapshot(db):
    for i in range(23):database.ensure_bot_user(80000+i)
    with database.get_db() as c:c.execute("UPDATE bot_users SET created_at='2026-01-01'")
    pages=[database.get_bot_users_page(p,10) for p in (1,2,3)]
    ids=[r['telegram_id'] for result in pages for r in result[0]]
    assert ids==sorted(ids,reverse=True) and len(ids)==len(set(ids))
    assert all(len(p[0])<=10 for p in pages)


def test_ticket_forged_root_and_block(support_env):
    t=ticket();tid=t['ticket_id']
    ui.set_ticket_status(dict(ctx(102),is_root=True),tid,'answered')
    assert _select('SELECT status FROM support_tickets WHERE ticket_id=?',(tid,))[0]=='unseen'
    with database.get_db() as c:c.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=303')
    ui.set_ticket_status(ctx(303,rep=202),tid,'answered')
    assert _select('SELECT status FROM support_tickets WHERE ticket_id=?',(tid,))[0]=='unseen'


def test_href_fallback(monkeypatch):
    rows=[]
    monkeypatch.setattr(reporting,'_queue',lambda *a,**kw:rows.append(json.loads(kw['resource_id'])) or {'ok':True})
    url='https://example.invalid/'+('long'*100)
    reporting.send_telegram_message(None,f'<a href="{url}"><b>برچسب فارسی</b></a>',parse_mode='HTML')
    assert rows and all(r['parse_mode'] is None for r in rows)
    text=''.join(r['text'] for r in rows)
    assert url in text and 'برچسب فارسی' in text


def test_concurrent_login_and_portal_reuse(db,monkeypatch):
    import user_portal
    from types import SimpleNamespace
    with ThreadPoolExecutor(6) as pool:list(pool.map(lambda _:database.ensure_bot_user(80002,role='super_admin'),range(12)))
    assert _select('SELECT COUNT(*) FROM bot_users WHERE telegram_id=80002')[0]==1
    assert _select('SELECT COUNT(*) FROM user_wallets WHERE user_id=80002')[0]==1
    with database.get_db() as c:c.execute('UPDATE user_wallets SET balance_toman=321 WHERE user_id=80002')
    writer=database.ensure_bot_user;calls=[]
    def wrapped(*a,**kw):calls.append(1);return writer(*a,**kw)
    monkeypatch.setattr(database,'ensure_bot_user',wrapped)
    user_portal.ensure_portal_customer_rows(SimpleNamespace(id=80002,username='again',full_name='Again'))
    assert calls==[1]
    assert _select('SELECT role FROM bot_users WHERE telegram_id=80002')[0]=='super_admin'
    assert _select('SELECT balance_toman FROM user_wallets WHERE user_id=80002')[0]==321


def test_users_real_callback_bounded_snapshot(db,monkeypatch):
    import asyncio,admin_panel
    from contextlib import contextmanager
    from types import SimpleNamespace
    from test_admin_callback_routing import make_update
    trace=[];get_db=database.get_db
    @contextmanager
    def traced():
        with get_db() as c:
            c.set_trace_callback(trace.append)
            yield c
    monkeypatch.setattr(database,'get_db',traced)
    monkeypatch.setattr(database,'get_all_bot_users',lambda:pytest.fail('unbounded reader'))
    monkeypatch.setattr(database,'get_user_role',lambda *a:('super_admin',None))
    update,query,_=make_update('admin:users:2',user_id=ROOT)
    asyncio.run(admin_panel.handle_admin_callbacks(update,SimpleNamespace(user_data={},bot_data={})))
    assert query.edits
    count=next(i for i,s in enumerate(trace) if 'SELECT COUNT(*) FROM bot_users' in s)
    select=next(i for i,s in enumerate(trace) if 'WITH page AS' in s)
    assert any(s=='BEGIN' for s in trace[:count]) and count<select
    assert not any(s=='COMMIT' for s in trace[count:select])
    assert 'LIMIT 10 OFFSET' in trace[select]


@pytest.mark.parametrize('mutation',['assigned','inactive','blocked','abuse'])
def test_ticket_actual_callback_rechecks(support_env,mutation):
    t=ticket();tid=t['ticket_id']
    with database.get_db() as c:
        if mutation=='assigned':c.execute("UPDATE support_tickets SET assigned_key='root' WHERE ticket_id=?",(tid,))
        if mutation=='inactive':c.execute('UPDATE representatives SET is_active=0 WHERE id=202')
        if mutation=='blocked':c.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=303')
        if mutation=='abuse':c.execute("UPDATE support_tickets SET ticket_type='abuse_report' WHERE ticket_id=?",(tid,))
    _press(f'v52:ticketstatus:set:{tid}:answered',actor=303,role='super_admin')
    assert _select('SELECT status FROM support_tickets WHERE ticket_id=?',(tid,))[0]=='unseen'


def test_ticket_valid_current_operator_and_root(support_env):
    t=ticket();tid=t['ticket_id']
    _press(f'v52:ticketstatus:set:{tid}:answered',actor=303,role='super_admin')
    assert _select('SELECT status FROM support_tickets WHERE ticket_id=?',(tid,))[0]=='answered'
    ui.set_ticket_status(dict(ctx(ROOT),is_root=False),tid,'closed')
    assert _select('SELECT status FROM support_tickets WHERE ticket_id=?',(tid,))[0]=='closed'


def test_registration_reassignment_and_inactive(db):
    args=applicant()
    with database.get_db() as c:c.execute('UPDATE bot_users SET assigned_rep_id=NULL WHERE telegram_id=?',(OWNER,))
    with database.get_db() as c:
        with pytest.raises(reg.RegistrationError):queue.decide(c,**args)
    with database.get_db() as c:
        c.execute('UPDATE bot_users SET assigned_rep_id=202 WHERE telegram_id=?',(OWNER,))
        c.execute('UPDATE representatives SET is_active=0 WHERE id=202')
    with database.get_db() as c:
        with pytest.raises(reg.RegistrationError):queue.decide(c,**args)


def test_html_href_preserved(monkeypatch):
    from html.parser import HTMLParser
    rows=[]
    monkeypatch.setattr(reporting,'_queue',lambda *a,**kw:rows.append(json.loads(kw['resource_id'])) or {'ok':True})
    url='https://example.invalid/مسیر?q=الف&x=2'
    reporting.send_telegram_message(None,f'<a href="{url.replace("&","&amp;")}"><b>'+('برچسب '*60)+'</b></a>',parse_mode='HTML')
    class Links(HTMLParser):
        def __init__(self):super().__init__();self.urls=[];self.text=''
        def handle_starttag(self,t,a):
            if t=='a':self.urls.append(dict(a)['href'])
        def handle_data(self,d):self.text+=d
    combined=''
    for row in rows:
        p=Links();p.feed(row['text']);assert set(p.urls)=={url};combined+=p.text
        assert row['parse_mode']=='HTML'
    assert combined=='برچسب '*60
