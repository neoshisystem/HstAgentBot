"""Private root approval for representative tier assignments, atomic with audit."""
import json,time
import database,rep_tree_service as tree,tier_service
from confirmation_service import create_confirmation,consume_confirmation
from ui_v52 import button,render_page


def _authorize(ctx,conn):
    actor=tree._actor(ctx);tree._require_root(actor)
    if ctx.get('chat_type')!='private' or ctx.get('chat_id')!=actor['id']:
        raise PermissionError('تأیید سطح فقط در گفت‌وگوی خصوصی مدیر کل مجاز است.')
    if conn.execute("SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'",(ctx.get('bot_id'),)).fetchone() is None:
        raise PermissionError('بات جاری فعال نیست.')


def _snapshot(conn,rep_id,code):
    rep=conn.execute('SELECT * FROM representatives WHERE id=?',(rep_id,)).fetchone()
    policy=tier_service.get_tier(conn,'rep',code)
    if rep is None or not rep['is_active'] or rep['deleted_at'] is not None or rep['rep_code']=='root_admin_rep':
        raise ValueError('نماینده فعال قابل تغییر یافت نشد.')
    if policy is None:raise ValueError('سطح نمایندگی معتبر نیست.')
    return {'rep':dict(rep),'policy':policy}


def preview(ctx,rep_id,code,*,now=None):
    now=int(time.time()) if now is None else now
    with database.get_db() as conn,tree._atomic(conn):
        _authorize(ctx,conn)
        snapshot=_snapshot(conn,rep_id,code)
        c=create_confirmation(conn,actor_tg_id=ctx['actor_tg_id'],bot_id=ctx['bot_id'],
            action='representative.tier',target_type='representative',target_id=rep_id,expected_revision=1,
            payload={'rep_id':rep_id,'code':code,'snapshot':snapshot},now=now)
    return render_page('تأیید تغییر سطح',f"نماینده: {rep_id}\nسطح انتخابی: {code}\nتغییر فقط پس از تأیید ثبت می‌شود.",
        persona='admin',page_kind='preview',rows=[[button('تأیید',f"v52:tassign:{c['nonce']}"),button('لغو',c['callback_no'])]],parent_callback='v52:tiers')


def confirm(ctx,nonce,*,now=None):
    now=int(time.time()) if now is None else now
    with database.get_db() as conn,tree._atomic(conn):
        _authorize(ctx,conn)
        row=conn.execute("SELECT payload_json,target_id FROM action_confirmations WHERE nonce=? AND action='representative.tier'",(nonce,)).fetchone()
        if row is None:raise ValueError('تأیید یافت نشد.')
        p=json.loads(row[0])
        used=consume_confirmation(conn,nonce=nonce,actor_tg_id=ctx['actor_tg_id'],bot_id=ctx['bot_id'],
            action='representative.tier',target_type='representative',target_id=p['rep_id'],expected_revision=1,now=now)
        if not used['replayed']:
            if str(p['rep_id'])!=row[1] or _snapshot(conn,p['rep_id'],p['code'])!=p['snapshot']:
                raise ValueError('انتخاب یا اطلاعات نماینده تغییر کرده است؛ پیش‌نمایش تازه بگیرید.')
            before=p['snapshot']['rep']['tier']
            if before!=p['code']:
                conn.execute('UPDATE representatives SET tier=? WHERE id=?',(p['code'],p['rep_id']))
                tree._audit(conn,p['rep_id'],ctx['actor_tg_id'],'representative_tier_changed',{'from':before,'to':p['code'],'changed_at':now})
    return render_page('تغییر سطح ثبت شد','این تأیید ثبت شده است؛ تکرار آن تغییر تازه‌ای ایجاد نمی‌کند.',persona='admin',parent_callback='v52:tiers')
