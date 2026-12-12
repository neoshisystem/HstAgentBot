"""Durable local pool claim for the existing representative confirmation flow."""
from __future__ import annotations
import json
import time
import database
from crypto_store import decrypt_secret
from operation_service import _atomic
from panel_adapters.manual_pool import validate_manual_configs
from panel_provisioning_service import eligible_panels


def claim_pool(intent_id, rep_id, actor_id):
    key = f'rep-issue:{intent_id}'
    with database.get_db() as conn, _atomic(conn):
        intent = conn.execute("SELECT * FROM rep_action_intents WHERE intent_id=? AND rep_id=? AND actor_tg_id=? AND status='processing'",
                              (intent_id,rep_id,actor_id)).fetchone()
        rep = conn.execute('SELECT * FROM representatives WHERE id=? AND telegram_id=? AND is_active=1 AND deleted_at IS NULL',
                           (rep_id,actor_id)).fetchone()
        if intent is None or rep is None:
            raise ValueError('issuance actor or intent is no longer authorized')
        lock = conn.execute('SELECT token FROM operation_locks WHERE lock_key=?', (intent['operation_lock_key'],)).fetchone()
        if lock is None or lock[0] != intent['operation_lock_token']:
            raise ValueError('issuance lock ownership changed')
        prior = conn.execute("SELECT * FROM manual_pool_clients WHERE allocation_key=? AND status='allocated'", (key,)).fetchone()
        if prior is not None:
            account=conn.execute('SELECT * FROM accounts WHERE id=? AND rep_id=? AND deleted_at IS NULL', (prior['account_id'],rep_id)).fetchone()
            if account is None: raise ValueError('pool replay account binding changed')
            return _result(prior,account)
        panels = eligible_panels(conn,for_role='rep',rep_id=rep_id,plan_code=intent['plan_code'])
        for panel in panels:
            rows=conn.execute("SELECT * FROM manual_pool_clients WHERE panel_id=? AND status='available' AND account_id IS NULL ORDER BY id",(panel['id'],)).fetchall()
            for pool in rows:
                # Existing pool inventory must satisfy the purchased package;
                # unknown metadata is never presented as a paid service.
                quota=int(float(intent['gb'])*1024**3)
                if not pool['enabled'] or pool['quota_mode']!='finite' or pool['quota_bytes']!=quota or pool['used_bytes']!=0:
                    continue
                if pool['time_mode']!='dated' or (pool['expires_at'] or 0)<int(time.time())+int(intent['days'])*86400:
                    continue
                configs=_configs(pool)
                account_id=conn.execute('INSERT INTO accounts(rep_id,account_code,email,customer_name,enable,total_gb,expiry_time,owner_tg_id,panel_id,seller_key) VALUES(?,?,?,?,1,?,?,?,?,?)',
                    (rep_id,pool['external_identifier'],pool['external_identifier'],intent['customer_name'] or '',intent['gb'],pool['expires_at']*1000,actor_id,panel['id'],f'rep:{rep_id}')).lastrowid
                changed=conn.execute("UPDATE manual_pool_clients SET status='allocated',account_id=?,allocation_key=?,revision=revision+1 WHERE id=? AND status='available' AND account_id IS NULL",(account_id,key,pool['id']))
                if changed.rowcount!=1: raise ValueError('pool claim changed')
                conn.execute('UPDATE rep_action_intents SET account_code=?,account_email=? WHERE intent_id=?',
                             (pool['external_identifier'],pool['external_identifier'],intent_id))
                account=conn.execute('SELECT * FROM accounts WHERE id=?',(account_id,)).fetchone()
                return _result(pool,account,configs)
    return None


def _configs(pool):
    configs=json.loads(decrypt_secret(pool['config_cipher'],'hstagent/columns/v1'))
    validate_manual_configs(configs)
    return configs


def _result(pool,account,configs=None):
    return {'status':'ok','state':'success','allocation_source':'manual_pool','local_committed':True,'account_id':account['id'],
            'panel_id':account['panel_id'],'email':account['email'],'account_code':account['account_code'],'sub_id':None,
            'deliverable':'\n'.join(configs or _configs(pool)),
            'data':{'expiry_time':account['expiry_time']}}


async def issue(user, context, *, intent_id, rep_id, gb, days, comment, plan_code):
    result=claim_pool(intent_id,rep_id,int(user.id))
    if result is not None: return result
    from user_portal import _provision_on_panel
    return await _provision_on_panel(user,context,plan_code=plan_code,gb=gb,days=days,comment=comment,
                                     order_id=intent_id,for_role='rep',rep_id=rep_id)
