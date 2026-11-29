"""Seal reservation activation before its first panel effect; consume dispatch once."""
from __future__ import annotations
import asyncio
import json
import time
import uuid
from collections.abc import Mapping

import database
import config
from crypto_store import encrypt_secret
from operation_service import _atomic
from operation_worker import claim_prepared, dispatch_claimed
from panel_effects import account_projection, exact_effect
from runtime_workers import run_in_thread
from v52_models import MutationResult


def authorize_manual(conn, ctx, reservation, account):
    from access_service import _actor, _authorize_row
    actor=_actor(ctx)
    if not actor['root']:
        user=conn.execute('SELECT is_blocked FROM bot_users WHERE telegram_id=?',(actor['id'],)).fetchone()
        if user is not None and user[0]: return False
    if not _authorize_row(conn,actor,account,'renew'): return False
    if int(ctx['actor_tg_id'])==int(config.ADMIN_TELEGRAM_ID): return True
    rep_id=ctx.get('rep_id')
    if not rep_id or reservation['rep_id']!=rep_id: return False
    return conn.execute('SELECT 1 FROM representatives WHERE id=? AND telegram_id=? AND is_active=1 AND deleted_at IS NULL',
                        (rep_id,int(ctx['actor_tg_id']))).fetchone() is not None


def prepare(conn, ticket, binding, target, *, now):
    key = f"reservation:{ticket['reservation_id']}:{ticket['locks'][1]['token']}"
    with _atomic(conn):
        for lock in ticket['locks']:
            stored = conn.execute('SELECT token FROM operation_locks WHERE lock_key=?', (lock['key'],)).fetchone()
            if stored is None or stored[0] != lock['token']:
                raise ValueError('activation lock ownership changed')
        account = conn.execute('SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL', (ticket['account_id'],)).fetchone()
        panel = conn.execute('SELECT lifecycle,revision FROM panels WHERE id=?', (binding['panel_id'],)).fetchone()
        reservation=conn.execute("SELECT * FROM reserved_packages WHERE id=? AND status='pending'",(ticket['reservation_id'],)).fetchone()
        if reservation is None or (ticket.get('requester') and not authorize_manual(conn,ticket['requester'],reservation,account)):
            raise PermissionError('reservation activation authorization changed')
        if (account is None or account['panel_id'] != binding['panel_id'] or account['email'] != binding['email']
                or panel is None or panel[0] != 'active'
                or panel['revision'] != binding.get('panel_revision',panel['revision'])
                or account['revision'] != binding.get('revision',account['revision'])
                or account['acl_revision'] != binding.get('acl_revision',account['acl_revision'])):
            raise ValueError('activation account or panel changed')
        prior = conn.execute('SELECT operation_id FROM panel_operations WHERE idempotency_key=?', (key,)).fetchone()
        if prior:
            return prior[0]
        bot = conn.execute("SELECT bot_id FROM bot_registry WHERE is_primary=1 AND status='active' ORDER BY bot_id LIMIT 1").fetchone()
        if bot is None: raise ValueError('primary bot unavailable')
        operation_id = str(uuid.uuid4())
        effect = {k: target[k] for k in ('quota_bytes','expires_at','used_bytes')}
        request = {'candidate_id': binding['email'], 'account_id': account['id'], 'panel_id': binding['panel_id'],
                   'request': {'binding': {'email': binding['email']}, 'params': dict(target)}}
        expected = {'snapshot': {'account_id': account['id'], 'panel_id': binding['panel_id']}, 'target': effect}
        conn.execute("INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,generation,created_at,updated_at) VALUES(?,?,?,?,?,'renew_client',?,?,'prepared',?,?,?,0,?,?)",
                     (operation_id,int((ticket.get('requester') or {}).get('actor_tg_id') or config.ADMIN_TELEGRAM_ID),bot[0],account['id'],binding['panel_id'],
                      encrypt_secret(json.dumps(request,sort_keys=True),'hstagent/columns/v1'),json.dumps(expected,sort_keys=True),
                      ticket['locks'][0]['key'],ticket['locks'][0]['token'],key,now,now))
        return operation_id


def _dispatch(ticket, binding, target, send, clock):
    with database.get_db() as conn:
        op_id=prepare(conn,ticket,binding,target,now=int(clock()))
        claim=claim_prepared(conn,operation_id=op_id,clock=clock,lease_seconds=120,dispatch_origin='reservation_watchdog')
        ticket['operation_id']=op_id
        if not claim or claim.get('state') != 'claimed': return 'unknown'
        ticket['generation']=claim['generation']
        expected=claim['expected_effect']['target']
        def dispatch(payload):
            # Revalidate the durable lock pair and lifecycle at the send boundary.
            panel=conn.execute('SELECT lifecycle,revision FROM panels WHERE id=?',(binding['panel_id'],)).fetchone()
            owned=all(conn.execute('SELECT 1 FROM operation_locks WHERE lock_key=? AND token=?',(l['key'],l['token'])).fetchone() for l in ticket['locks'])
            if ticket.get('requester'):
                account=conn.execute('SELECT * FROM accounts WHERE id=?',(ticket['account_id'],)).fetchone()
                reservation=conn.execute('SELECT * FROM reserved_packages WHERE id=?',(ticket['reservation_id'],)).fetchone()
                owned=owned and authorize_manual(conn,ticket['requester'],reservation,account)
            if not owned or panel is None or panel[0]!='active' or panel['revision']!=binding.get('panel_revision',panel['revision']):
                return MutationResult('definite_failure',{'not_applied_proven':True})
            result=send(binding['email'],payload['request']['params'],op_id)
            state=getattr(result,'state','unknown')
            actual=getattr(result,'expected_effect',None)
            if state=='success':
                matched=exact_effect(expected,actual)
                if matched is None: return MutationResult('unknown',{'reason':'reservation_effect_unverified'})
                return MutationResult('success',{},matched)
            return MutationResult(state if state in {'unknown','definite_failure'} else 'unknown',{})
        result=dispatch_claimed(conn,claim=claim,dispatch=dispatch,clock=clock)
        return result['dispatch_outcome']


async def activate(adapter, ticket, binding, target, *, clock=time.time):
    loop=asyncio.get_running_loop()
    def send(email, sealed, operation_id):
        def may_write():
            with database.get_db() as conn:
                row=conn.execute('SELECT a.revision,a.acl_revision,p.revision AS panel_revision,p.lifecycle FROM accounts a JOIN panels p ON p.id=a.panel_id WHERE a.id=? AND a.panel_id=? AND a.email=? AND a.deleted_at IS NULL', (ticket['account_id'],binding['panel_id'],email)).fetchone()
                allowed=True
                if ticket.get('requester'):
                    account=conn.execute('SELECT * FROM accounts WHERE id=?',(ticket['account_id'],)).fetchone()
                    reservation=conn.execute('SELECT * FROM reserved_packages WHERE id=?',(ticket['reservation_id'],)).fetchone()
                    allowed=authorize_manual(conn,ticket['requester'],reservation,account)
                return (allowed and row is not None and row['lifecycle']=='active'
                        and all(row[k]==binding.get(k,row[k]) for k in ('revision','acl_revision','panel_revision'))
                        and all(conn.execute('SELECT 1 FROM operation_locks WHERE lock_key=? AND token=?',(l['key'],l['token'])).fetchone() for l in ticket['locks']))
        extend=getattr(adapter,'extend_client',None)
        coro=extend(email,sealed,operation_id,before_write=may_write) if callable(extend) else adapter.renew_client(email,sealed,operation_id)
        future=asyncio.run_coroutine_threadsafe(coro,loop)
        try: return future.result(timeout=90)
        except BaseException:
            future.cancel()
            raise
    return await run_in_thread(_dispatch,ticket,binding,target,send,clock)


def finish_operation(conn,ticket,outcome):
    if not ticket.get('operation_id') or outcome=='unknown': return
    row=conn.execute('SELECT * FROM panel_operations WHERE operation_id=?',(ticket['operation_id'],)).fetchone()
    if row is None or row['account_id']!=ticket['account_id'] or row['generation']!=ticket.get('generation'):
        raise ValueError('reservation operation generation changed')
    if row['state'] in {'succeeded','definite_failure'}:
        if row['state'] != ('succeeded' if outcome=='success' else 'definite_failure'):
            raise ValueError('reservation outcome contradicts its terminal operation')
        return
    evidence=json.loads(row['evidence_json'] or '{}')
    if row['lease_until'] is not None or evidence.get('outcome')!=outcome:
        raise ValueError('reservation has no recorded definitive dispatch result')
    if outcome=='success':
        target=json.loads(row['expected_effect_json'])['target']
        if exact_effect(target,evidence.get('expected_effect')) is None:
            raise ValueError('reservation target was not verified')
        mapping=account_projection(target)
        for column,value in mapping.items():
            conn.execute(f'UPDATE accounts SET {column}=?,revision=revision+1 WHERE id=?',(value,ticket['account_id']))
    conn.execute('UPDATE panel_operations SET state=?,updated_at=? WHERE operation_id=? AND generation=?',
                 ('succeeded' if outcome=='success' else 'definite_failure',int(time.time()),row['operation_id'],row['generation']))


async def activate_manual(reservation_id, ctx):
    from renewal_calculator import calculate_renewal
    import reservation_service
    reservation=database.get_reservation_by_id(int(reservation_id))
    if not reservation or reservation['status']!='pending': return {'state':'busy'}
    binding=database.get_account_panel_binding(account_id=reservation.get('account_id'),email=reservation['email'],account_code=reservation['account_code'])
    if not binding: raise ValueError('reservation has no canonical account binding')
    with database.get_db() as conn:
        account=conn.execute('SELECT * FROM accounts WHERE id=?',(binding['id'],)).fetchone()
        if not authorize_manual(conn,ctx,reservation,account): raise PermissionError('reservation is outside operator scope')
    if reservation.get('on_first_connect'): return {'state':'definite_failure'}
    adapter=database.get_panel_adapter_for_account(binding['id'])
    lookup=await adapter.get_client(binding['email'])
    if getattr(lookup,'state',None)!='found' or lookup.client is None: return {'state':'unknown'}
    client=lookup.client
    if tuple(client.ref)!=(binding['id'],binding['panel_id'],binding['email']): raise ValueError('panel returned another account')
    target=calculate_renewal(client,{'quota_bytes':int(round(float(reservation['gb'])*1024**3)),'days':int(reservation['days'])},'reset_volume_time',int(time.time()))
    with database.get_db() as conn:
        ticket=reservation_service.prepare_activation(conn,binding['id'],int(reservation_id),requester=ctx)
    if ticket is None: return {'state':'busy'}
    outcome=None
    try:
        outcome=await activate(adapter,ticket,binding,target)
        with database.get_db() as conn:
            return reservation_service.finish_activation(conn,ticket,outcome=outcome)
    except Exception:
        # A committed operation or effect may already exist; keep exact locks.
        return {'state':'unknown','reason':'local_finalization_failed' if outcome=='success' else 'dispatch_unknown'}
