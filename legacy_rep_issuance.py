"""Durable local pool claim for the existing representative confirmation flow."""
from __future__ import annotations
import json
import time
import database
from crypto_store import decrypt_secret
from operation_service import _atomic
from panel_adapters.manual_pool import validate_manual_configs
from panel_provisioning_service import eligible_panels


def ensure_customer_column(conn):
    """Additive customer-identity column for rep intents (SVC-04)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(rep_action_intents)")}
    if columns and "customer_tg_id" not in columns:
        conn.execute("ALTER TABLE rep_action_intents ADD COLUMN customer_tg_id INTEGER")


def legacy_issuance_allowed():
    """New legacy issuance is permanently closed (SVC-02, fail-closed).

    Readiness being False, unavailable or raising must never reopen a path
    that bypasses price_chain/quote/order, edge debt and credit/prepaid.
    This gate only governs starting a NEW legacy intent: already-accepted
    pre-cutover intents still drain through claim_pool/provisioning, and
    canonical/manual-pool sales remain available through their authorized
    quote/order paths, independent of this legacy gate.
    """
    return False


def resolve_customer(conn, rep_id, text):
    """Resolve ``name | telegram_id`` / ``@username`` / id to an assigned customer.

    Returns (customer_tg_id|None, display_name).  A bare name keeps the
    legacy display-only behaviour; an explicit identity must be an
    approved, unblocked customer assigned to this rep (SVC-04).
    """
    raw = str(text or "").strip()
    name, identity = raw, None
    if "|" in raw:
        name, identity = (part.strip() for part in raw.split("|", 1))
    elif raw.startswith("@") or raw.isdigit():
        name, identity = "", raw
    if not identity:
        return None, name[:100]
    ensure_customer_column(conn)
    if identity.startswith("@"):
        row = conn.execute(
            "SELECT telegram_id,full_name FROM bot_users WHERE lower(username)=lower(?) "
            "AND assigned_rep_id=? AND is_blocked=0 AND registration_status='approved'",
            (identity[1:], rep_id)).fetchone()
    elif identity.isdigit():
        row = conn.execute(
            "SELECT telegram_id,full_name FROM bot_users WHERE telegram_id=? "
            "AND assigned_rep_id=? AND is_blocked=0 AND registration_status='approved'",
            (int(identity), rep_id)).fetchone()
    else:
        raise ValueError("شناسه مشتری باید عددی یا @username باشد.")
    if row is None:
        raise ValueError("مشتری منتسب و تأییدشدهٔ این نماینده یافت نشد.")
    return int(row[0]), (name or str(row[1] or ""))[:100]


def set_intent_customer(conn, intent_id, rep_id, actor_id, customer_tg_id):
    ensure_customer_column(conn)
    cur = conn.execute(
        "UPDATE rep_action_intents SET customer_tg_id=? WHERE intent_id=? AND rep_id=? "
        "AND actor_tg_id=? AND status='pending'",
        (customer_tg_id, intent_id, rep_id, actor_id))
    return cur.rowcount == 1


def claim_pool(intent_id, rep_id, actor_id):
    key = f'rep-issue:{intent_id}'
    with database.get_db() as conn, _atomic(conn):
        ensure_customer_column(conn)
        intent = conn.execute("SELECT * FROM rep_action_intents WHERE intent_id=? AND rep_id=? AND actor_tg_id=? AND status='processing'",
                              (intent_id,rep_id,actor_id)).fetchone()
        rep = conn.execute(
            'SELECT * FROM representatives WHERE id=? AND telegram_id=? AND is_active=1'
            + database.representative_not_deleted_clause(conn),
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
        panels = eligible_panels(conn,for_role='rep',rep_id=rep_id,plan_code=intent['plan_code'],chosen_amount=True)
        for panel in panels:
            rows=conn.execute("SELECT * FROM manual_pool_clients WHERE panel_id=? AND status='available' AND account_id IS NULL ORDER BY id",(panel['id'],)).fetchall()
            for pool in rows:
                # Existing pool inventory must satisfy the purchased package;
                # unknown metadata is never presented as a paid service.
                quota=int(float(intent['gb'])*1024**3)
                quota_ok = (pool['quota_mode']=='unlimited' and quota==0) or (
                    pool['quota_mode']=='finite' and pool['quota_bytes']==quota)
                if not pool['enabled'] or not quota_ok or pool['used_bytes']!=0:
                    continue
                # SVC-11: no free extra time beyond a one-day grace window.
                required_expiry=int(time.time())+int(intent['days'])*86400
                if pool['time_mode']!='dated' or not required_expiry<=(pool['expires_at'] or 0)<=required_expiry+86400:
                    continue
                configs=_configs(pool)
                owner_tg_id=intent['customer_tg_id'] or actor_id
                account_id=conn.execute('INSERT INTO accounts(rep_id,account_code,email,customer_name,enable,total_gb,expiry_time,owner_tg_id,panel_id,seller_key) VALUES(?,?,?,?,1,?,?,?,?,?)',
                    (rep_id,pool['external_identifier'],pool['external_identifier'],intent['customer_name'] or '',intent['gb'],pool['expires_at']*1000,owner_tg_id,panel['id'],f'rep:{rep_id}')).lastrowid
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
    customer_tg_id=None
    with database.get_db() as conn:
        ensure_customer_column(conn)
        row=conn.execute("SELECT customer_tg_id,customer_name FROM rep_action_intents WHERE intent_id=?",
                         (intent_id,)).fetchone()
        if row is not None:
            customer_tg_id=row[0]
            comment=row[1] or comment
    from user_portal import _provision_on_panel
    return await _provision_on_panel(user,context,plan_code=plan_code,gb=gb,days=days,comment=comment,
                                     order_id=intent_id,for_role='rep',rep_id=rep_id,
                                     owner_tg_id=customer_tg_id,customer_name=comment)
