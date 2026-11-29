"""Real SQLite acceptance for panel observation and external-effect boundaries."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
import pytest
import database
import internal_panel_compat as compat
import panel_admin_ui
import rep_bot
from panel_adapters.models import CanonicalClient
from test_callback_confirmations import db, BOT, ROOT, OWNER, _press, _select
from test_paid_renewal_worker import panel


def client(*, observed=200, quota='finite', expiry='dated', used=0):
    return CanonicalClient((303,9,'fixture@example.invalid'),True,quota,20*1024**3 if quota=='finite' else None,
                           used,expiry,2000000000 if expiry=='dated' else None,None,None,None,
                           subscription_id=None,credential_revision=None,observed_at=observed)


def sync(monkeypatch, item, during=None):
    class Adapter:
        async def list_clients(self):
            if during: during()
            return [item]
    monkeypatch.setattr(database,'_get_panel_adapter',lambda pid:Adapter())
    return database._sync_panel_rows([])


@pytest.mark.parametrize('change',['quota','owner','tombstone','panel'])
def test_sync_does_not_overwrite_changes_made_while_panel_is_read(panel,monkeypatch,change):
    email=_select('SELECT email FROM accounts WHERE id=303')[0]
    item=replace(client(),ref=(303,9,email))
    def update():
        with database.get_db() as conn:
            if change=='quota': conn.execute('UPDATE accounts SET total_gb=99,revision=revision+1 WHERE id=303')
            elif change=='owner': conn.execute('UPDATE accounts SET owner_tg_id=999,acl_revision=acl_revision+1 WHERE id=303')
            elif change=='tombstone': conn.execute("UPDATE accounts SET deleted_at='2026-01-01' WHERE id=303")
            else: conn.execute('UPDATE panels SET revision=revision+1 WHERE id=9')
    assert sync(monkeypatch,item,update)['count']==0
    if change=='quota': assert _select('SELECT total_gb FROM accounts WHERE id=303')[0]==99


def test_older_observation_cannot_replace_a_newer_completed_sync(panel,monkeypatch):
    email=_select('SELECT email FROM accounts WHERE id=303')[0]
    item=replace(client(),ref=(303,9,email))
    assert sync(monkeypatch,item)['count']==1
    assert sync(monkeypatch,replace(item,observed_at=100,quota_bytes=10*1024**3))['count']==0
    assert _select('SELECT total_gb FROM accounts WHERE id=303')[0]==20


def test_deleted_identity_is_not_counted_as_a_new_import(panel,monkeypatch):
    email=_select('SELECT email FROM accounts WHERE id=303')[0]
    with database.get_db() as conn: conn.execute("UPDATE accounts SET deleted_at='2026-01-01' WHERE id=303")
    assert sync(monkeypatch,replace(client(),ref=(0,9,email)))['count']==0
    assert _select('SELECT deleted_at FROM accounts WHERE id=303')[0]


@pytest.mark.parametrize('quota,expiry,used',[('unknown','unknown',None),('finite','unknown',None),('unknown','dated',0)])
def test_legacy_status_keeps_unknown_values_explicit(quota,expiry,used):
    info=compat._canonical_to_legacy(client(quota=quota,expiry=expiry,used=used))
    if quota=='unknown': assert info['total_gb'] is None and info['remaining_gb'] is None
    if used is None: assert info['used_gb'] is None and info['traffic']['total'] is None
    if expiry=='unknown': assert info['expiryTime'] is None and info['expiry_str']=='نامعلوم'
    assert 'Unlimited' not in str(info) if quota!='unlimited' else True
    assert 'نامعلوم' in compat.format_status_report(info) or 'نامشخص' in compat.format_status_report(info)


@pytest.mark.parametrize('lifecycle,renewals',[('maintenance',False),('drain',False),('active',True),('capacity',True)])
def test_hidden_preview_preserves_the_underlying_renewal_policy(panel,lifecycle,renewals):
    with database.get_db() as conn: conn.execute('UPDATE panels SET lifecycle=? WHERE id=9',(lifecycle,))
    page=panel_admin_ui.preview_lifecycle({'actor_tg_id':ROOT},9,'hidden')
    assert ('تمدید: مجاز' if renewals else 'تمدید: مسدود') in page.text
    assert 'فروش جدید: مسدود' in page.text
    database.set_panel_lifecycle(9,'hidden')
    assert _select('SELECT lifecycle,is_hidden FROM panels WHERE id=9')[:]==(lifecycle,1)


@pytest.mark.parametrize('route',['v52:panelauto:9','v52:life-confirm:9:active'])
def test_connection_change_during_probe_cannot_activate_new_configuration(panel,monkeypatch,route):
    with database.get_db() as conn: conn.execute("UPDATE panels SET lifecycle='maintenance' WHERE id=9")
    calls=[]
    async def probe(self):
        calls.append(1)
        with database.get_db() as conn: conn.execute('UPDATE panels SET revision=revision+1 WHERE id=9')
        return SimpleNamespace(reachable=True)
    monkeypatch.setattr('panel_adapters.xui_openapi.XUIOpenAPIAdapter.verify_connection',probe)
    monkeypatch.setattr(rep_bot,'_v52_route_is_blocked',lambda *a:False)
    page=_press(route,actor=ROOT,role='super_admin')
    assert _select('SELECT lifecycle FROM panels WHERE id=9')[0]=='maintenance'
    assert calls==[1]


def test_shared_claim_cannot_dispatch_twice_concurrently(db,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import sqlite3
    from test_v52_dispatch import _database
    from operation_worker import claim_prepared,dispatch_claimed,StaleDispatchResult
    from v52_models import MutationResult
    path=tmp_path/'dispatch-race.sqlite'
    first=_database(path,100)
    claim=claim_prepared(first,operation_id='operation-crash',now=100,lease_seconds=120);first.close()
    entered=Event();second_observed=Event();release=Event();sent=[]
    def attempt(second=False):
        conn=sqlite3.connect(path,timeout=5);conn.row_factory=sqlite3.Row
        def send(payload):
            sent.append(1)
            (second_observed if second else entered).set()
            release.wait(timeout=5)
            return MutationResult('success',{}, {})
        try:
            return dispatch_claimed(conn,claim=claim,dispatch=send,now=101)['dispatch_outcome']
        except StaleDispatchResult:
            if second: second_observed.set()
            return 'rejected'
        finally: conn.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(attempt)
        assert entered.wait(timeout=3)
        second=pool.submit(attempt,True)
        try: assert second_observed.wait(timeout=3)
        finally: release.set()
        results=[first.result(timeout=5),second.result(timeout=5)]
    assert len(sent)==1 and sorted(results)==['rejected','success']


def reserve():
    with database.get_db() as conn:
        row=conn.execute('SELECT account_code,email FROM accounts WHERE id=303').fetchone()
        return conn.execute("INSERT INTO reserved_packages(account_id,account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id,status) VALUES(303,?,?,'watch','Watch',20,30,0,?,'pending')",(row[0],row[1],ROOT)).lastrowid


@pytest.mark.parametrize('outcome',['success','unknown','definite_failure','exception'])
def test_watchdog_persists_target_and_attempt_before_first_effect(panel,monkeypatch,outcome):
    import json
    from crypto_store import decrypt_secret
    from panel_adapters.base import LookupResult,MutationResult
    import scheduler_service
    rid=reserve();email=_select('SELECT email FROM accounts WHERE id=303')[0]
    current=replace(client(observed=1800000000,used=20*1024**3),ref=(303,9,email))
    writes=[]
    class Adapter:
        async def get_client(self,identifier): return LookupResult('found',current)
        async def renew_client(self,identifier,target,operation_id):
            writes.append(operation_id)
            with database.get_db() as conn:
                op=conn.execute('SELECT * FROM panel_operations WHERE operation_id=?',(operation_id,)).fetchone()
                attempt=conn.execute('SELECT * FROM operation_attempts WHERE operation_id=?',(operation_id,)).fetchone()
                request=json.loads(decrypt_secret(op['request_cipher'],'hstagent/columns/v1'))
                assert request['request']['params']==target
                assert op['state']=='dispatching' and json.loads(attempt['evidence_json'])['dispatch_started']
            if outcome=='exception': raise TimeoutError('PRIVATE')
            return MutationResult(outcome,{},target if outcome=='success' else {})
    monkeypatch.setattr(database,'get_panel_adapter_for_account',lambda *a:Adapter())
    monkeypatch.setattr(rep_bot,'send_admin_log',lambda *a,**kw:None)
    monkeypatch.setattr(scheduler_service,'due_expiry_warnings',lambda *a,**kw:[])
    result=asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=SimpleNamespace(id=BOT)),now=1800000000))
    assert len(writes)==1
    with database.get_db() as conn:
        op=conn.execute('SELECT * FROM panel_operations WHERE operation_id=?',(writes[0],)).fetchone()
        expected='succeeded' if outcome=='success' else 'definite_failure' if outcome=='definite_failure' else 'needs_reconciliation'
        assert op['state']==expected
        assert conn.execute('SELECT status FROM reserved_packages WHERE id=?',(rid,)).fetchone()[0]==('activated' if outcome=='success' else 'pending')
        assert conn.execute('SELECT COUNT(*) FROM operation_locks WHERE lock_key IN (?,?)',('account:303',f'reservation-activation:{rid}')).fetchone()[0]==(2 if outcome in {'unknown','exception'} else 0)
    asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=SimpleNamespace(id=BOT)),now=1800000001))
    assert len(writes)==1


def test_watchdog_cut_before_network_preserves_prepared_operation_for_review(panel,monkeypatch):
    import reservation_service,reservation_dispatch
    from renewal_calculator import calculate_renewal
    rid=reserve()
    binding=database.get_account_panel_binding(account_id=303)
    with database.get_db() as conn: ticket=reservation_service.prepare_activation(conn,303,rid,now=1800000000)
    target=calculate_renewal(client(used=20*1024**3),{'quota_bytes':20*1024**3,'days':30},'reset_volume_time',1800000000)
    with database.get_db() as conn: operation_id=reservation_dispatch.prepare(conn,ticket,binding,target,now=1800000000)
    with database.get_db() as conn:
        assert conn.execute('SELECT state FROM panel_operations WHERE operation_id=?',(operation_id,)).fetchone()[0]=='prepared'
        assert reservation_service.prepare_activation(conn,303,rid,now=1800000001) is None
    database.resolve_reservation_activation(rid,ROOT,'Root','NOT_APPLIED','NOT_APPLIED: inspected exact account and no activation write occurred')
    assert _select('SELECT state FROM panel_operations WHERE operation_id=?',(operation_id,))[0]=='definite_failure'
    assert _select('SELECT COUNT(*) FROM operation_locks')[0]==0


def test_cached_account_card_keeps_synced_unknown_modes(panel,monkeypatch):
    import account_card_service as cards
    email=_select('SELECT email FROM accounts WHERE id=303')[0]
    item=replace(client(quota='unknown',expiry='unknown',used=None),ref=(303,9,email))
    assert sync(monkeypatch,item)['count']==1
    lines=cards._cached_lines(cards._load_account(303),1800000000)
    assert 'مصرف: نامعلوم / نامعلوم' in lines and 'انقضا: نامعلوم' in lines
    with database.get_db() as conn: conn.execute('UPDATE accounts SET expiry_time=2000000000000,revision=revision+1 WHERE id=303')
    assert '_sync_observation' not in cards._load_account(303)


@pytest.mark.parametrize('outcome',['success','unknown','definite_failure'])
def test_manual_activation_uses_durable_operation_without_charging_again(panel,monkeypatch,outcome):
    import reservation_dispatch
    from panel_adapters.base import LookupResult,MutationResult
    rid=reserve();email=_select('SELECT email FROM accounts WHERE id=303')[0]
    current=replace(client(used=20*1024**3),ref=(303,9,email));writes=[]
    class Adapter:
        async def get_client(self,email): return LookupResult('found',current)
        async def renew_client(self,email,target,operation_id):
            writes.append(operation_id)
            assert _select('SELECT state FROM panel_operations WHERE operation_id=?',(operation_id,))[0]=='dispatching'
            return MutationResult(outcome,{},target if outcome=='success' else {})
    monkeypatch.setattr(database,'get_panel_adapter_for_account',lambda *a:Adapter())
    before=_select('SELECT COUNT(*) FROM financial_ledger')[0]
    result=asyncio.run(reservation_dispatch.activate_manual(rid,{'actor_tg_id':ROOT,'actor_name':'Root'}))
    assert result['state']==outcome and len(writes)==1
    assert _select('SELECT COUNT(*) FROM financial_ledger')[0]==before
    assert _select('SELECT status FROM reserved_packages WHERE id=?',(rid,))[0]==('activated' if outcome=='success' else 'pending')
    if outcome!='definite_failure':
        asyncio.run(reservation_dispatch.activate_manual(rid,{'actor_tg_id':ROOT}))
        assert len(writes)==1


def test_manual_activation_denies_foreign_operator_before_panel_read(panel,monkeypatch):
    import reservation_dispatch
    rid=reserve();calls=[]
    monkeypatch.setattr(database,'get_panel_adapter_for_account',lambda *a:calls.append(1))
    with pytest.raises(PermissionError): asyncio.run(reservation_dispatch.activate_manual(rid,{'actor_tg_id':102}))
    assert not calls and _select('SELECT COUNT(*) FROM operation_locks')[0]==0


def test_manual_callback_uses_the_registered_operation_end_to_end(panel,monkeypatch):
    import admin_panel
    from test_admin_callback_routing import make_update
    from panel_adapters.base import LookupResult,MutationResult
    database.ensure_bot_user(ROOT,'root','Root',role='super_admin')
    monkeypatch.setattr(database,'ADMIN_TELEGRAM_ID',ROOT)
    rid=reserve();row=_select('SELECT account_code,email FROM accounts WHERE id=303');code,email=row
    current=replace(client(used=20*1024**3),ref=(303,9,email));writes=[]
    class Adapter:
        async def get_client(self,email): return LookupResult('found',current)
        async def renew_client(self,email,target,operation_id):
            writes.append(operation_id)
            assert _select('SELECT request_cipher FROM panel_operations WHERE operation_id=?',(operation_id,))[0]
            return MutationResult('success',{},target)
    monkeypatch.setattr(database,'get_panel_adapter_for_account',lambda *a:Adapter())
    update,query,_=make_update(f'admin:do_force_res:{rid}:{code}',user_id=ROOT)
    asyncio.run(admin_panel.handle_admin_callbacks(update,SimpleNamespace(user_data={})))
    assert len(writes)==1 and _select('SELECT status FROM reserved_packages WHERE id=?',(rid,))[0]=='activated'
    asyncio.run(admin_panel.handle_admin_callbacks(update,SimpleNamespace(user_data={})))
    assert len(writes)==1


@pytest.mark.parametrize('revoke',[False,True,'blocked'])
def test_rep_manual_activation_rechecks_identity_after_panel_read(panel,monkeypatch,revoke):
    import reservation_dispatch
    from panel_adapters.base import LookupResult,MutationResult
    rid=reserve();email=_select('SELECT email FROM accounts WHERE id=303')[0]
    with database.get_db() as conn:
        conn.execute('UPDATE reserved_packages SET rep_id=202 WHERE id=?',(rid,))
        conn.execute("UPDATE accounts SET seller_key='rep:202',rep_id=202 WHERE id=303")
    database.ensure_bot_user(303,'seller','Seller',role='rep')
    current=replace(client(used=20*1024**3),ref=(303,9,email));writes=[]
    class Adapter:
        async def get_client(self,email):
            if revoke:
                with database.get_db() as conn:
                    if revoke=='blocked': conn.execute('UPDATE bot_users SET is_blocked=1 WHERE telegram_id=303')
                    else: conn.execute('UPDATE representatives SET is_active=0 WHERE id=202')
            return LookupResult('found',current)
        async def renew_client(self,email,target,operation_id):
            writes.append(operation_id);return MutationResult('success',{},target)
    monkeypatch.setattr(database,'get_panel_adapter_for_account',lambda *a:Adapter())
    ctx={'actor_tg_id':303,'rep_id':202}
    if revoke:
        with pytest.raises(PermissionError): asyncio.run(reservation_dispatch.activate_manual(rid,ctx))
        assert not writes and _select('SELECT COUNT(*) FROM operation_locks')[0]==0
    else:
        assert asyncio.run(reservation_dispatch.activate_manual(rid,ctx))['state']=='success'
        assert len(writes)==1
