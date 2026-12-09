"""Session45 tier UI, confirmation, wizard and matrix regression."""
import asyncio,json,time
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import pytest
import database,tier_admin_ui as ui,tier_service as svc,ui_v52
from test_callback_confirmations import db,ROOT,BOT,_press,_button,_select
CTX={'actor_tg_id':ROOT,'is_root':True,'bot_id':BOT,'chat_type':'private','chat_id':ROOT,'persona':'admin','user_data':{}}

@pytest.fixture(autouse=True)
def policies(db):
    with database.get_db() as conn:
        for role in ('rep','end_user'):
            for code in ('normal','gold'):
                if svc.get_tier(conn,role,code) is None:
                    svc.create_tier(conn,actor_type=role,tier_code=code,title_fa=code)


def callbacks(page):return [b.callback_data for row in page.reply_markup.inline_keyboard for b in row]

def test_r206_matrix_button_and_permission(db):
    p=ui.list_tiers(dict(CTX))
    assert 'v52:tierprices:rep:gold' in callbacks(p)
    assert 'v52:tierprices:end_user:gold' in callbacks(p)
    assert ui.tier_price_matrix({**CTX,'is_root':False},'rep','gold').kind=='error'


def test_r204_wizard_all_fields(db):
    c={**CTX,'user_data':{}};ui.begin_tier_new(c);s=ui_v52.wizard_state(c['user_data'])
    answers=['rep','جدید | new_tier','۲٫۵','۳','۱٫۲۵','۰','۰','۱۲۳۴']
    for value in answers:
        result=ui_v52.wizard_apply_text(s,value)
        assert result[0] in ('step','preview'),result
    assert result[0]=='preview'
    ui_v52.wizard_confirm(s,{'id':ROOT})
    with database.get_db() as conn:r=svc.get_tier(conn,'rep','new_tier')
    assert tuple(r[k] for k in ('rank','discount_bps','cashback_bps','daily_test_quota','default_credit_limit','min_monthly_sales_toman'))==(3,250,125,0,0,1234)


def test_r205_long_matrix(db):
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET plan_code=? WHERE plan_code='20gb_30d'",('p'*48,))
        svc.create_tier(conn,actor_type='rep',tier_code='t'*30,title_fa='بلند')
    p=ui.tier_price_matrix(dict(CTX),'rep','t'*30)
    assert p.kind=='page',p.text
    assert all(len(x.encode())<=64 for x in callbacks(p))
    edit=next(x for x in callbacks(p) if x.startswith('v52:tpl:edit:'))
    form=_press(edit,actor=ROOT,role='super_admin')
    assert 'تعیین قیمت' in form.text


def test_r100_profile_selection_is_preview(db,monkeypatch):
    import profile_360
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET tier='normal',is_active=1 WHERE id=202")
    pages=[]
    async def render(*args,**kw):pages.append(kw)
    async def answer(*a,**kw):pass
    monkeypatch.setattr(profile_360.message_edit,'render_page',render)
    u=SimpleNamespace(effective_user=SimpleNamespace(id=ROOT),effective_chat=SimpleNamespace(id=ROOT,type='private'),callback_query=SimpleNamespace(answer=answer))
    asyncio.run(profile_360._apply_tier(u,SimpleNamespace(bot=SimpleNamespace(id=BOT)),303,'gold','',''))
    assert _select('SELECT tier FROM representatives WHERE id=202')[0]=='normal'
    assert pages and 'تأیید' in pages[-1]['text']


def nonce_of(page):return next(x.split(':')[-1] for x in callbacks(page) if x.startswith('v52:tassign:'))

@pytest.mark.parametrize('damage',['expired','cancel','stale','inactive','policy','wrong_bot','wrong_actor','group'])
def test_r100_invalid_confirmation(damage):
    import tier_assignment as a
    from confirmation_service import cancel_confirmation
    p=a.preview(CTX,202,'gold',now=100);nonce=nonce_of(p);ctx=dict(CTX)
    with database.get_db() as c:
        if damage=='cancel':
            c.execute('BEGIN IMMEDIATE');cancel_confirmation(c,nonce=nonce,actor_tg_id=ROOT,bot_id=BOT,now=101)
        if damage=='stale':c.execute("UPDATE representatives SET name='changed' WHERE id=202")
        if damage=='inactive':c.execute('UPDATE representatives SET is_active=0 WHERE id=202')
        if damage=='policy':c.execute("UPDATE tier_policies SET rank=rank+1 WHERE actor_type='rep' AND tier_code='gold'")
    if damage=='wrong_bot':ctx['bot_id']=9003
    if damage=='wrong_actor':ctx['actor_tg_id']=101
    if damage=='group':ctx['chat_type']='group'
    with pytest.raises((ValueError,PermissionError)):
        a.confirm(ctx,nonce,now=500 if damage=='expired' else 102)
    assert _select('SELECT tier FROM representatives WHERE id=202')[0]=='normal'


def test_r100_concurrent_confirm_and_replay():
    import tier_assignment as a
    nonce=nonce_of(a.preview(CTX,202,'gold',now=100))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _:a.confirm(CTX,nonce,now=101),range(2)))
    a.confirm(CTX,nonce,now=102)
    assert _select('SELECT tier FROM representatives WHERE id=202')[0]=='gold'
    assert _select("SELECT count(*) FROM audit_logs WHERE action='representative_tier_changed'")[0]==1


def edit_state():
    c={**CTX,'user_data':{}};ui.begin_tier_edit(c,'rep','gold')
    state=ui_v52.wizard_state(c['user_data'])
    state['step']=len(ui_v52.flow_by_key(state['flow']).steps)
    return state


def test_r204_stale_and_failed_write_retry():
    a,b=edit_state(),edit_state();a['values']['rank']=9
    ui_v52.wizard_confirm(a,{'id':ROOT})
    b['values']['rank']=10
    with pytest.raises(ValueError):ui_v52.wizard_confirm(b,{'id':ROOT})
    s=edit_state();s['values'].update(rank=12,daily_test_quota=0,default_credit_limit=0)
    with database.get_db() as c:
        c.executescript("CREATE TRIGGER fail_tier BEFORE UPDATE ON tier_policies BEGIN SELECT RAISE(ABORT,'synthetic write failure'); END;")
    with pytest.raises(Exception,match='synthetic write failure'):ui_v52.wizard_confirm(s,{'id':ROOT})
    assert _select("SELECT rank FROM tier_policies WHERE actor_type='rep' AND tier_code='gold'")[0]==9
    with database.get_db() as c:c.execute('DROP TRIGGER fail_tier')
    ui_v52.wizard_confirm(s,{'id':ROOT})
    assert _select("SELECT rank FROM tier_policies WHERE actor_type='rep' AND tier_code='gold'")[0]==12

@pytest.mark.parametrize('raw',['-1','NaN','101','hello'])
def test_r204_invalid_percent(raw):
    state=edit_state();state['step']=2
    assert ui_v52.wizard_apply_text(state,raw)[0]=='error'


def test_r204_keep_unchanged():
    s=edit_state();original=s['values']['_original']
    for i in range(1,len(ui_v52.flow_by_key(s['flow']).steps)):
        s['step']=i
        assert ui_v52.wizard_apply_text(s,'.')[0] in ('step','preview')
    ui_v52.wizard_confirm(s,{'id':ROOT})
    with database.get_db() as c:assert svc.get_tier(c,'rep','gold')==original


def test_r205_link_write_clear_role_and_invalid_plan():
    import v52_router
    code='p'*48
    with database.get_db() as c:
        c.execute("UPDATE pricing_plans SET plan_code=? WHERE plan_code='20gb_30d'",(code,))
        svc.create_tier(c,actor_type='rep',tier_code='t'*30,title_fa='same')
        svc.create_tier(c,actor_type='end_user',tier_code='t'*30,title_fa='same')
    p=ui.tier_price_matrix(CTX,'rep','t'*30)
    link=next(x for x in callbacks(p) if x.startswith('v52:tpl:edit:'))
    _press(link,actor=ROOT,role='super_admin')
    payload={'actor_type':'rep','tier_code':'t'*30,'plan_code':code}
    assert ui.apply_tier_plan_price(CTX,payload,'۰').kind=='result'
    with database.get_db() as c:
        assert svc.get_tier_plan_price(c,'rep','t'*30,code)==0
        assert svc.get_tier_plan_price(c,'end_user','t'*30,code) is None
    p=ui.tier_price_matrix(CTX,'rep','t'*30)
    clear=next(x for x in callbacks(p) if x.startswith('v52:tpl:clear:'))
    assert 'مجاز' in _press(clear,actor=101,role='user').text or 'فقط' in _press(clear,actor=101,role='user').text
    _press(clear,actor=ROOT,role='super_admin')
    with database.get_db() as c:assert svc.get_tier_plan_price(c,'rep','t'*30,code) is None
    with database.get_db() as c:c.execute('DELETE FROM pricing_plans WHERE plan_code=?',(code,))
    assert 'does not exist' in _press(link,actor=ROOT,role='super_admin').text


def test_r204_competing_edits():
    from threading import Barrier
    a,b=edit_state(),edit_state();a['values']['rank']=20;b['values']['rank']=21
    gate=Barrier(2)
    def commit(s):
        gate.wait(timeout=5)
        try:ui_v52.wizard_confirm(s,{'id':ROOT});return 'ok'
        except ValueError:return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(commit,[a,b]))
    assert sorted(results)==['ok','stale']


def test_r205_link_expiry_and_old_short_route():
    with database.get_db() as c:
        tier=svc.get_tier(c,'rep','gold')
        plan=c.execute('SELECT plan_code FROM pricing_plans LIMIT 1').fetchone()[0]
        assert ui.matrix_link(CTX,'edit',tier,plan).startswith('v52:tierprice:rep:gold:')
    # Force a long but valid code to exercise the stored reference's expiry.
    with database.get_db() as c:
        c.execute('UPDATE pricing_plans SET plan_code=? WHERE plan_code=?',('x'*48,plan))
    link=ui.matrix_link(CTX,'edit',tier,'x'*48)
    with database.get_db() as c:c.execute('UPDATE action_confirmations SET expires_at=0 WHERE nonce=?',(link.split(':')[-1],))
    with pytest.raises(ValueError):ui.follow_matrix_link(CTX,'edit',link.split(':')[-1])


def test_r100_legacy_service_is_preview_only():
    import rep_tree_service
    page=rep_tree_service.set_actor_tier(CTX,202,'gold',now=100)
    assert page.kind=='preview'
    assert _select('SELECT tier FROM representatives WHERE id=202')[0]=='normal'


def test_r204_preview_preserves_unchanged_values():
    with database.get_db() as c:svc.update_tier(c,'rep','gold',discount_bps=750,cashback_bps=125)
    s=edit_state();s['values'].update(discount_bps=None,cashback_bps=None,tier_code='different',actor_type='end_user')
    p=ui_v52.render_wizard_preview(s)
    assert '7.5%' in p.text and '1.25%' in p.text
    assert 'different' not in p.text
