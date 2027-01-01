"""Direct issuance must seal identity, capacity and recovery before panel I/O."""
import asyncio
import json
import time
from types import SimpleNamespace
import pytest
import database
import panel_provisioning_service as service
from crypto_store import decrypt_secret
from panel_adapters.models import CanonicalClient, NodeConfig
from test_v52_bugfix_s51 import s51, NOW, BOT_ID, JOINER_TG_ID

class Adapter:
    def __init__(self,mode='success'): self.mode=mode;self.spec=None;self.calls=0
    async def list_clients(self): return []
    async def create_client(self,spec):
        self.spec=spec;self.calls+=1
        with database.get_db() as conn:
            op=conn.execute('SELECT * FROM panel_operations WHERE operation_id=?',(spec['operation_id'],)).fetchone()
        payload=json.loads(decrypt_secret(op['request_cipher'],'hstagent/columns/v1'))
        assert payload['request']['params']['credentials']==spec['candidate_credentials']
        assert payload['request']['params']['expires_at']==spec['expires_at']
        assert op['state']=='dispatching'
        if self.mode=='raise': raise TimeoutError('PRIVATE')
        return SimpleNamespace(state='success' if self.mode in ('missing_sub','missing_config','mismatch') else self.mode,evidence={})
    async def read_created_client(self,spec):
        with database.get_db() as conn:
            row=conn.execute('SELECT id,panel_id FROM accounts WHERE email=?',(spec['email'],)).fetchone()
        return CanonicalClient((row['id'],row['panel_id'],spec['email']),True,'finite',
                               1 if self.mode=='mismatch' else spec['quota_bytes'],0,'dated',spec['expires_at'],None,None,None,
                               subscription_id=None if self.mode=='missing_sub' else 'PRIVATE-SUB', credential_revision=None)
    async def get_client_configs(self,email):
        return [] if self.mode=='missing_config' else [NodeConfig('n','N','vless','vless://synthetic@example.invalid:443')]


def prepare(conn,email='direct-test'):
    panel=service.select_panel(conn)
    return service.prepare_provisioning(conn,panel=panel,email=email,gb=20,days=30,
                                       owner_tg_id=JOINER_TG_ID,actor_tg_id=JOINER_TG_ID,bot_id=BOT_ID,inbound_ids=(7,),now=NOW)

def provision(adapter, email='direct-test'):
    with database.get_db() as conn:
        panel=service.select_panel(conn)
        return asyncio.run(service.provision_account(adapter,conn,panel=panel,email=email,gb=20,days=30,
                           owner_tg_id=JOINER_TG_ID,actor_tg_id=JOINER_TG_ID,bot_id=BOT_ID,inbound_ids=(7,)))


def test_request_and_dispatch_share_exact_encrypted_candidate(s51):
    adapter=Adapter();out=provision(adapter)
    assert out['state']=='success' and adapter.calls==1
    with database.get_db() as conn:
        account=conn.execute('SELECT * FROM accounts WHERE id=?',(out['account_id'],)).fetchone()
        assert decrypt_secret(account['sub_id_cipher'],'hstagent/columns/v1')=='PRIVATE-SUB'
        assert account['expiry_time']==adapter.spec['expires_at']*1000
    assert 'vless://' in out['ticket']['deliverable']


@pytest.mark.parametrize('mode',['missing_sub','missing_config','mismatch','raise','unknown'])
def test_unverified_creation_remains_reconcilable(s51,mode):
    out=provision(Adapter(mode));assert out['state']=='unknown'
    with database.get_db() as conn:
        op=conn.execute('SELECT * FROM panel_operations WHERE operation_id=?',(out['operation_id'],)).fetchone()
        payload=json.loads(decrypt_secret(op['request_cipher'],'hstagent/columns/v1'))
        assert op['state']=='needs_reconciliation' and op['generation']==1 and op['lease_until'] is None
        assert payload['request']['binding']['email']=='direct-test'
        assert payload['candidate_id']=='direct-test'


def test_direct_last_slot_is_reserved_before_dispatch_and_shared_with_next_create(s51):
    with database.get_db() as conn: conn.execute('UPDATE panels SET max_clients=1 WHERE id=1')
    one=provision(Adapter('unknown'),'one')
    two=Adapter()
    with pytest.raises(service.ProvisioningError): provision(two,'two')
    assert one['state']=='unknown' and two.calls==0


@pytest.mark.parametrize('damage',['hidden','audience','lifecycle'])
def test_explicit_panel_does_not_bypass_audience_or_lifecycle(s51,damage):
    with database.get_db() as conn:
        sql={'hidden':'is_hidden=1','audience':'for_end_users=0','lifecycle':"lifecycle='maintenance'"}[damage]
        conn.execute('UPDATE panels SET '+sql+' WHERE id=1')
        with pytest.raises(service.NoEligiblePanel): service.select_panel(conn,panel_id=1)


def test_production_name_uses_panel_sequence(s51):
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET username_strategy='custom_text_sequential',custom_prefix='LAB' WHERE id=1")
        panel=dict(conn.execute('SELECT * FROM panels WHERE id=1').fetchone())
        assert service.build_client_email(panel,conn=conn)=='LAB1'
        assert service.build_client_email(panel,conn=conn)=='LAB2'


def test_low_level_request_is_readable_by_shared_claim_worker(s51):
    from operation_worker import claim_prepared
    with database.get_db() as conn:
        ticket=prepare(conn);conn.commit()
        claim=claim_prepared(conn,operation_id=ticket['operation_id'],now=NOW)
        assert claim['state']=='claimed'
        assert claim['request']['request']['binding']['email']=='direct-test'
        assert 'credentials' in claim['request']['request']['params']


@pytest.mark.parametrize('choice',['APPLIED','NOT_APPLIED'])
def test_manual_reservation_resolution_releases_only_its_owned_pair(s51,choice):
    from reservation_service import prepare_activation,finish_activation
    with database.get_db() as conn:
        account=conn.execute("INSERT INTO accounts(account_code,email) VALUES('reserve-test','reserve-test')").lastrowid
        reservation=conn.execute("INSERT INTO reserved_packages(account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id,status) VALUES('reserve-test','reserve-test','p','Plan',20,30,0,1,'pending')").lastrowid
        conn.commit()
        prepared=prepare_activation(conn,account,reservation)
        finish_activation(conn,prepared,outcome='unknown')
    database.resolve_reservation_activation(reservation,1,'Root',choice,choice+': checked exact panel and expiry for test')
    with database.get_db() as conn:
        assert not conn.execute('SELECT 1 FROM operation_locks WHERE lock_key IN (?,?)',
                                (f'account:{account}',f'reservation-activation:{reservation}')).fetchone()


def test_manual_resolution_does_not_release_a_replaced_account_lock(s51):
    from reservation_service import prepare_activation
    with database.get_db() as conn:
        account=conn.execute("INSERT INTO accounts(account_code,email) VALUES('reserve-test','reserve-test')").lastrowid
        reservation=conn.execute("INSERT INTO reserved_packages(account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id,status) VALUES('reserve-test','reserve-test','p','Plan',20,30,0,1,'pending')").lastrowid
        conn.commit();prepare_activation(conn,account,reservation)
        conn.execute('UPDATE operation_locks SET token=? WHERE lock_key=?',('replaced',f'account:{account}'))
    with pytest.raises(ValueError): database.resolve_reservation_activation(reservation,1,'Root','APPLIED','APPLIED: checked exact panel and expiry for test')
    with database.get_db() as conn:
        assert conn.execute('SELECT token FROM operation_locks WHERE lock_key=?',(f'account:{account}',)).fetchone()[0]=='replaced'
        assert conn.execute('SELECT 1 FROM operation_locks WHERE lock_key=?',(f'reservation-activation:{reservation}',)).fetchone()


@pytest.mark.parametrize('policy',['mapping_deny','private','audience','sale_closed'])
def test_plan_specific_sales_policy_cannot_fall_back_to_other_panels(s51,policy):
    with database.get_db() as conn:
        conn.execute("INSERT INTO pricing_plans(plan_code,name,gb,days,user_price,rep_price,panel_scope) VALUES('policy','Policy',20,30,1,1,'all')")
        if policy=='mapping_deny': conn.execute("INSERT INTO plan_panels(plan_code,panel_id,allowed) VALUES('policy',1,0)")
        elif policy=='private': conn.execute("UPDATE panels SET access_type='private' WHERE id=1")
        elif policy=='audience': conn.execute('UPDATE panels SET for_end_users=0 WHERE id=1')
        else: conn.execute("UPDATE pricing_plans SET sale_status='hidden' WHERE plan_code='policy'")
        with pytest.raises(service.NoEligiblePanel): service.select_panel(conn,plan_code='policy',panel_id=1)


def test_pool_claim_is_durable_replayable_and_bound_to_rep_actor(s51):
    import legacy_rep_issuance
    from panel_adapters.manual_pool import ManualPoolRepository
    from crypto_store import encrypt_secret
    rep_id=s51['rep_id'];actor=101258153
    database.add_or_update_plan('rep-direct','Rep Direct',20,30,100,150)
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET panel_scope='all' WHERE plan_code='rep-direct'")
        conn.execute('UPDATE representatives SET credit_limit_toman=1000000 WHERE id=?',(rep_id,))
    intent=database.create_rep_action_intent(rep_id,actor,'rep-direct','Rep Direct',20,30,100)
    assert database.begin_rep_action_intent(intent,rep_id,actor)['status']=='started'
    uris=['vless://synthetic@example.invalid:443']
    ManualPoolRepository(database.DB_PATH).import_client(panel_id=1,external_identifier='pool-new',
        config_cipher=encrypt_secret(json.dumps(uris),'hstagent/columns/v1'),config_uris=uris,actor_is_root=True,
        # SVC-11: pool expiry must fall inside the purchased term + 1 day grace.
        quota_mode='finite',quota_bytes=20*1024**3,used_bytes=0,time_mode='dated',
        expires_at=int(time.time())+30*86400+3600)
    first=legacy_rep_issuance.claim_pool(intent,rep_id,actor)
    assert first['email']=='pool-new' and 'vless://' in first['deliverable']
    assert legacy_rep_issuance.claim_pool(intent,rep_id,actor)['account_id']==first['account_id']
    with pytest.raises(ValueError): legacy_rep_issuance.claim_pool(intent,rep_id,actor+1)
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_pool_clients WHERE status='allocated'").fetchone()[0]==1
        assert conn.execute('SELECT account_email FROM rep_action_intents WHERE intent_id=?',(intent,)).fetchone()[0]=='pool-new'


@pytest.mark.parametrize('same_credentials',[True,False])
def test_unknown_create_reconciles_exact_sealed_identity_not_just_quota(s51,same_credentials):
    from dataclasses import replace
    from reconciliation_service import reconcile_operation
    from panel_adapters.base import LookupResult
    from panel_adapters.xui_openapi import XUIOpenAPIAdapter
    adapter=Adapter('unknown');out=provision(adapter)
    client=asyncio.run(adapter.read_created_client(adapter.spec))
    revision=XUIOpenAPIAdapter._credential_revision(adapter.spec['candidate_credentials'])
    client=replace(client,credential_revision=revision if same_credentials else 'foreign-candidate')
    with database.get_db() as conn:
        result=reconcile_operation(conn,operation_id=out['operation_id'],lookup=lambda *a:LookupResult('found',client),now=int(__import__('time').time()))
        assert result['state']==('succeeded' if same_credentials else 'needs_reconciliation')
        account=conn.execute('SELECT sub_id_cipher FROM accounts WHERE id=?',(out['account_id'],)).fetchone()
        assert bool(account[0]) is same_credentials


@pytest.mark.parametrize('field',['credentials','email','expires_at','inbound_ids'])
def test_adapter_preflight_rejects_changed_candidate_before_network(s51,monkeypatch,field):
    import internal_panel_compat
    monkeypatch.setattr(internal_panel_compat,'_FACTORY',None)
    with database.get_db() as conn:
        ticket=prepare(conn);conn.commit()
        op=conn.execute('SELECT request_cipher FROM panel_operations WHERE operation_id=?',(ticket['operation_id'],)).fetchone()
    params=json.loads(decrypt_secret(op[0],'hstagent/columns/v1'))['request']['params']
    check=internal_panel_compat._factory().operation_preflight
    assert check(ticket['operation_id'],params,'client_create')
    changed=dict(params);changed[field]={'id':'foreign'} if field=='credentials' else 'changed'
    assert not check(ticket['operation_id'],changed,'client_create')


def test_two_direct_buyers_cannot_take_one_last_slot(s51):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    barrier=Barrier(2)
    class ConcurrentAdapter(Adapter):
        async def list_clients(self): barrier.wait(timeout=5);return []
    with database.get_db() as conn: conn.execute('UPDATE panels SET max_clients=1 WHERE id=1')
    def attempt(email):
        try: return provision(ConcurrentAdapter('unknown'),email)['state']
        except service.ProvisioningError: return 'full'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,['last-one','last-two']))
    assert sorted(results)==['full','unknown']
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM panel_operations WHERE kind='create_client'").fetchone()[0]==1


@pytest.mark.parametrize('interrupt_completion',[False,True])
def test_real_rep_callback_claims_pool_once_and_retains_recovery_on_local_failure(s51,monkeypatch,interrupt_completion):
    import rep_panel
    from panel_adapters.manual_pool import ManualPoolRepository
    from crypto_store import encrypt_secret
    from test_v52_bugfix_s51 import make_update,make_context
    actor=101258153;rep_id=s51['rep_id']
    database.add_or_update_plan('callback-pool','Callback Pool',20,30,100,150)
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET panel_scope='all' WHERE plan_code='callback-pool'")
        conn.execute('UPDATE representatives SET credit_limit_toman=1000000 WHERE id=?',(rep_id,))
    intent=database.create_rep_action_intent(rep_id,actor,'callback-pool','Callback Pool',20,30,100)
    uris=['vless://synthetic@example.invalid:443']
    ManualPoolRepository(database.DB_PATH).import_client(panel_id=1,external_identifier='callback-pool-client',
        config_cipher=encrypt_secret(json.dumps(uris),'hstagent/columns/v1'),config_uris=uris,actor_is_root=True,
        # SVC-11: pool expiry must fall inside the purchased term + 1 day grace.
        quota_mode='finite',quota_bytes=20*1024**3,used_bytes=0,time_mode='dated',
        expires_at=int(time.time())+30*86400+3600)
    if interrupt_completion:
        def interrupted(*a,**kw): raise RuntimeError('cut after committed pool allocation')
        monkeypatch.setattr(database,'complete_rep_action_intent',interrupted)
    update,query,_=make_update(data='rep:issue_acc_direct:'+intent,user_id=actor)
    context=make_context()
    asyncio.run(rep_panel.handle_rep_callbacks(update,context,database.get_rep_by_id(rep_id)))
    expected='needs_reconciliation' if interrupt_completion else 'succeeded'
    assert database.get_rep_action_intent(intent,rep_id,actor)['status']==expected
    asyncio.run(rep_panel.handle_rep_callbacks(update,context,database.get_rep_by_id(rep_id)))
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_pool_clients WHERE status='allocated'").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger WHERE rep_id=? AND transaction_type='debit'",(rep_id,)).fetchone()[0]==1


@pytest.mark.parametrize('strategy',['pool_preallocated','custom_username'])
def test_paid_direct_checkout_rejects_strategy_requiring_missing_input_before_payment(s51,strategy):
    from purchase_checkout import _scope
    with database.get_db() as conn:
        conn.execute("INSERT INTO pricing_plans(plan_code,name,gb,days,user_price,rep_price,panel_scope) VALUES('not-direct','Not Direct',20,30,1,1,'all')")
        conn.execute('UPDATE panels SET username_strategy=? WHERE id=1',(strategy,))
        with pytest.raises(ValueError): _scope(conn,JOINER_TG_ID,BOT_ID,'not-direct',1)
        assert conn.execute('SELECT COUNT(*) FROM payment_orders').fetchone()[0]==0


def test_marzban_capacity_contract_blocks_before_create(s51):
    from test_v52_marzban_contract import make_adapter, FakeTransport
    transport=FakeTransport()
    adapter=make_adapter(transport)
    with pytest.raises(service.ProvisioningError,match='capacity observation unavailable'):
        provision(adapter)
    assert transport.calls==[]
    assert not hasattr(adapter,'read_created_client')


def test_marzban_missing_delivery_reader_retains_reconciliation(s51,monkeypatch):
    from test_v52_marzban_contract import make_adapter, make_client, FakeTransport
    transport=FakeTransport();adapter=make_adapter(transport)
    async def capacity_stub():return []
    monkeypatch.setattr(adapter,'list_clients',capacity_stub)
    original=adapter.create_client
    async def create(spec):
        transport.queue('client.read',{'state':'not_found'},{'state':'success','data':{'client':make_client(
            username=spec['email'],operation_id=spec['operation_id'],credentials=spec['candidate_credentials'],
            data_limit=spec['quota_bytes'],expire=spec['expires_at']*1000)}})
        transport.queue('client.create',{'state':'success'})
        result=await original(spec)
        assert result.state=='success'
        return result
    monkeypatch.setattr(adapter,'create_client',create)
    out=provision(adapter)
    assert out['state']=='unknown'
    assert sum(c[0]=='client.create' for c in transport.calls)==1
    with database.get_db() as conn:
        op=conn.execute('SELECT state FROM panel_operations WHERE operation_id=?',(out['operation_id'],)).fetchone()
        assert op['state']=='needs_reconciliation'


@pytest.mark.parametrize("fault", ["generation", "lease", "binding", "missing_config", "lost_during_timeout", "preflight", "success"])
def test_direct_purchase_preserves_financial_state_after_dispatch(s51, monkeypatch, fault):
    import user_portal
    from test_v52_bugfix_s51 import ROOT_TG_ID, make_update, make_context

    class ChangingAdapter(Adapter):
        async def list_clients(self):
            if fault == "preflight":
                raise TimeoutError
            return []

        async def create_client(self, spec):
            result = await super().create_client(spec)
            if fault == "lost_during_timeout":
                with database.get_db() as conn:
                    conn.execute("UPDATE panel_operations SET generation=generation+1")
                raise TimeoutError
            return result

        async def get_client_configs(self, email):
            with database.get_db() as conn:
                if fault == "generation":
                    conn.execute("UPDATE panel_operations SET generation=generation+1")
                elif fault == "lease":
                    conn.execute("UPDATE panel_operations SET lease_until=1")
                elif fault == "binding":
                    conn.execute("UPDATE accounts SET revision=revision+1 WHERE email=?", (email,))
            return await super().get_client_configs(email)

    adapter = ChangingAdapter("missing_config" if fault == "missing_config" else "success")
    database.record_user_payment(JOINER_TG_ID, 500, "fixture", ROOT_TG_ID, "Root")
    database.add_or_update_plan("direct-test", "Direct", 20, 30, 100, 100)
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET panel_scope='all' WHERE plan_code='direct-test'")
        conn.execute("UPDATE panels SET default_inbound_ids_json='[7]',username_strategy='numeric_id_random'")
    intent = database.create_user_action_intent(user_id=JOINER_TG_ID, action_type="buy",
        plan_code="direct-test", plan_name="Direct", gb=20, days=30, amount=100)
    monkeypatch.setattr(user_portal.xui_manager, "allocate_pool_client",
                        lambda *args, **kwargs: {"status": "unknown", "state": "unknown", "dispatched": False})
    monkeypatch.setattr(user_portal.xui_manager, "get_panel_adapter", lambda _: adapter)
    for _ in range(2):
        update, _, _ = make_update(data=f"user:do_buy:{intent}", user_id=JOINER_TG_ID)
        asyncio.run(user_portal.handle_user_callbacks(update, make_context()))

    expected = {"preflight": "refunded", "success": "succeeded"}.get(fault, "needs_reconciliation")
    assert database.get_user_action_intent(intent, JOINER_TG_ID)["status"] == expected
    assert adapter.calls == (0 if fault == "preflight" else 1)
    assert database.get_user_wallet_balance(JOINER_TG_ID) == (500 if fault == "preflight" else 400)
    assert database.get_user_locked_amount(JOINER_TG_ID) == (100 if expected == "needs_reconciliation" else 0)
    with database.get_db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM referral_legacy_debits WHERE intent_id=?", (intent,)
        ).fetchone()[0] == 1
        lock = conn.execute("SELECT token FROM operation_locks WHERE lock_key=?",
                            (f"user-buy:{JOINER_TG_ID}",)).fetchone()
        if expected == "needs_reconciliation":
            assert lock[0] == conn.execute(
                "SELECT operation_lock_token FROM user_action_intents WHERE intent_id=?", (intent,)
            ).fetchone()[0]
        else:
            assert lock is None
        if fault in {"generation", "lease", "binding", "lost_during_timeout"}:
            assert conn.execute("SELECT state FROM panel_operations").fetchone()[0] == "dispatching"
            assert conn.execute("SELECT sub_id_cipher FROM accounts").fetchone()[0] is None
