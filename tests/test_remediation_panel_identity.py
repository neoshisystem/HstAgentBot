"""R192–R197: synthetic acceptance cases, real isolated SQLite and fake transport."""
import asyncio
import base64
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
import pytest
from panel_adapters.credentials import classify_panel_credential, CredentialFormatError
from panel_adapters.manual_pool import ManualPoolRepository, ManualPoolAdapter, ManualPoolConflict
from panel_adapters.base import AdapterUnavailable
from test_v52_marzban_contract import make_adapter, make_client, FakeTransport

@pytest.mark.parametrize('value',[{'token':'synthetic'},{'username':'user','password':'pass'}])
def test_r192_structural_whitespace(value):
    a=classify_panel_credential(json.dumps(value,separators=(',',':')))
    assert classify_panel_credential(json.dumps(value,indent=2))==a

@pytest.mark.parametrize('value',[{'token':'a b'},{'token':' a'},{'token':'a\n'},{'username':'u','password':'p\t'},{'token':123},{'token':True}])
def test_r192_invalid_values(value):
    with pytest.raises(CredentialFormatError): classify_panel_credential(json.dumps(value))

@pytest.mark.parametrize('raw',['{broken','{"token":}','{}','{"token":"x"}trailing'])
def test_r192_invalid_json(raw):
    with pytest.raises(CredentialFormatError): classify_panel_credential(raw)

@pytest.mark.parametrize('raw,kind',[('token','bearer_token'),('user:pass','password'),(' {"api_token":"token"} ','bearer_token'),('{"user":"u","pass":"p"}','password')])
def test_r192_legacy(raw,kind): assert classify_panel_credential(raw).kind==kind

@pytest.fixture
def pool(tmp_path):
    path=tmp_path/'pool.db'
    with sqlite3.connect(path) as c:
        c.executescript('CREATE TABLE panels(id INTEGER PRIMARY KEY); CREATE TABLE accounts(id INTEGER PRIMARY KEY);')
        c.executescript((Path(__file__).parents[1]/'migrations/018_manual_pool.sql').read_text())
        c.executemany('INSERT INTO panels VALUES(?)',[(1,),(2,)])
        c.executemany('INSERT INTO accounts VALUES(?)',[(101,),(102,),(201,)])
    return ManualPoolRepository(path)

def add(pool,ext,account,*,panel=1,used=None):
    uri='vless://synthetic@node.invalid:443#'+ext
    pool.import_client(panel_id=panel,external_identifier=ext,config_cipher=json.dumps([uri]),config_uris=[uri],actor_is_root=True,used_bytes=used)
    pool.claim_client(panel_id=panel,operation_id='op-'+str(account),account_id=account)

def test_r194_legacy_collision(pool):
    add(pool,'102',101);add(pool,'other',102)
    with pytest.raises(ManualPoolConflict):pool.get_client(panel_id=1,identifier='102')


def test_r194_explicit_identity_and_configs(pool):
    add(pool,'102',101);add(pool,'other',102);add(pool,'102',201,panel=2)
    assert pool.get_client(panel_id=1,identifier='102',identifier_kind='external')['account_id']==101
    assert pool.get_client(panel_id=1,identifier='102',identifier_kind='account_id')['account_id']==102
    assert pool.get_client(panel_id=2,identifier='102',identifier_kind='external')['account_id']==201
    assert pool.get_client(panel_id=2,identifier='102',identifier_kind='account_id') is None
    assert pool.get_client(panel_id=1,identifier='other')['account_id']==102
    a=ManualPoolAdapter({'id':1},pool,decryptor=lambda x:x)
    assert asyncio.run(a.get_client('102')).client.ref==(101,1,'102')
    assert asyncio.run(a.get_client_configs('102'))[0].uri.endswith('#102')
    assert asyncio.run(a.get_client_by_account_id(102)).client.ref==(102,1,'other')
    assert asyncio.run(a.get_client_configs_by_account_id(102))[0].uri.endswith('#other')

@pytest.mark.parametrize('update',["enabled=0","status='disabled'","status='defective'"])
def test_r195_replay_rejects_current_bad_state(pool,update):
    add(pool,'one',101)
    with sqlite3.connect(pool.db_path) as c:c.execute('UPDATE manual_pool_clients SET '+update)
    a=ManualPoolAdapter({'id':1},pool)
    assert a.claim_existing('op-101',101).state!='found'
    with pytest.raises(ManualPoolConflict):pool.claim_client(panel_id=1,operation_id='op-101',account_id=101)


def test_r195_healthy_replay_and_binding(pool):
    add(pool,'one',101)
    a=ManualPoolAdapter({'id':1},pool)
    assert a.claim_existing('op-101',101).state=='found'
    assert a.claim_existing('op-101',102).state!='found'
    with sqlite3.connect(pool.db_path) as c:assert c.execute('SELECT count(*) FROM manual_pool_clients WHERE account_id=101').fetchone()[0]==1

@pytest.mark.parametrize('used',[0,None])
def test_r193_staged_roundtrip(pool,monkeypatch,used):
    import config,inventory_admin_ui as ui
    monkeypatch.setenv('BACKUP_ENCRYPTION_KEY',base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip('='))
    monkeypatch.setattr(config,'ADMIN_TELEGRAM_ID',9901)
    @contextmanager
    def db():
        c=sqlite3.connect(pool.db_path);c.row_factory=sqlite3.Row
        try:yield c
        finally:c.close()
    monkeypatch.setattr(ui,'_db',db)
    ctx={'actor_tg_id':9901,'bot_id':5,'chat_type':'private','persona':'admin'}
    p=ui.begin_manual_import(ctx,1,'one',['vless://synthetic@node.invalid:443'],used_bytes=used,now=100)
    assert p.kind=='preview'
    with db() as c:
        token=c.execute('SELECT token FROM inventory_import_staging').fetchone()[0]
        assert json.loads(c.execute('SELECT meta_json FROM inventory_import_staging').fetchone()[0])['used_bytes']==used
    assert ui.confirm_manual_import(ctx,token,repository=pool,now=101).kind=='result'
    assert pool.get_client(panel_id=1,identifier='one')['used_bytes']==used
    pool.claim_client(panel_id=1,operation_id='op',account_id=101)
    a=ManualPoolAdapter({'id':1},pool)
    assert asyncio.run(a.get_client('one')).client.used_bytes==used
    assert asyncio.run(a.list_clients())[0].used_bytes==used

SPEC=dict(operation_id='synthetic-op',email='synthetic-created',quota_mode='finite',quota_bytes=2097152,duration_seconds=86400,expires_at=1800086500,on_first_connect=False,inbound_ids=(11,),comment='synthetic',candidate_credentials={'uuid':'synthetic-uuid'})
def wire():return make_client(username=SPEC['email'],operation_id=SPEC['operation_id'],credentials=SPEC['candidate_credentials'],data_limit=SPEC['quota_bytes'],expire=SPEC['expires_at']*1000)

@pytest.mark.parametrize('replay',[False,True])
@pytest.mark.parametrize('field,value',[('data_limit',1),('expire',1800000000000),('time_mode','unlimited'),('username','other'),('credentials',{'uuid':'other'}),('operation_id','other')])
def test_r196_mismatch(field,value,replay):
    w=wire();w[field]=value;t=FakeTransport()
    t.queue('client.read',*(([{'state':'not_found'}] if not replay else [])+[{'state':'success','data':{'client':w}}]))
    t.queue('client.create',{'state':'success'})
    result=asyncio.run(make_adapter(t).create_client(SPEC))
    assert result.state!='success'
    assert sum(c[0]=='client.create' for c in t.calls)==(0 if replay else 1)

@pytest.mark.parametrize('replay',[False,True])
def test_r196_matching(replay):
    t=FakeTransport();t.queue('client.read',*(([{'state':'not_found'}] if not replay else [])+[{'state':'success','data':{'client':wire()}}]))
    t.queue('client.create',{'state':'success'})
    assert asyncio.run(make_adapter(t).create_client(SPEC)).state=='success'


def test_r196_unknown_readback_does_not_recreate():
    t=FakeTransport();t.queue('client.read',{'state':'not_found'},{'state':'unavailable'},{'state':'not_found'})
    t.queue('client.create',{'state':'success'},{'state':'success'})
    a=make_adapter(t)
    assert asyncio.run(a.create_client(SPEC)).state=='unknown'
    assert asyncio.run(a.create_client(SPEC)).state=='unknown'
    assert sum(c[0]=='client.create' for c in t.calls)==1

@pytest.mark.parametrize('expiry',[None,0,-1,True,'1800000000',1800000000001,'absent'])
def test_r197_invalid_dated(expiry):
    w=make_client(expire=expiry)
    if expiry=='absent':del w['expire']
    t=FakeTransport();t.queue('client.read',{'state':'success','data':{'client':w}})
    assert asyncio.run(make_adapter(t).get_client(w['username'])).state!='found'

@pytest.mark.parametrize('mode,expiry',[('dated',1800000000000),('unlimited',None),('on_hold',None)])
def test_r197_valid_modes(mode,expiry):
    w=make_client(time_mode=mode,expire=expiry);t=FakeTransport();t.queue('client.read',{'state':'success','data':{'client':w}})
    assert asyncio.run(make_adapter(t).get_client(w['username'])).state=='found'

@pytest.mark.parametrize('volume_unit,factor,expiry_unit,expiry_factor',[('bytes',1,'unix_seconds',1),('kibibytes',1024,'unix_milliseconds',1000),('mebibytes',1024**2,'unix_milliseconds',1000)])
def test_r196_unit_contract(volume_unit,factor,expiry_unit,expiry_factor):
    a=make_adapter(FakeTransport());a._contract['unit_mapping'].update(volume=volume_unit,expiry=expiry_unit)
    w=wire();w.update(data_limit=SPEC['quota_bytes']//factor,used_traffic=0,expire=SPEC['expires_at']*expiry_factor)
    a._transport.queue('client.read',{'state':'not_found'},{'state':'success','data':{'client':w}})
    a._transport.queue('client.create',{'state':'success'})
    assert asyncio.run(a.create_client(SPEC)).state=='success'
    request=next(c[1] for c in a._transport.calls if c[0]=='client.create')
    assert request['data_limit']==SPEC['quota_bytes']//factor
    assert request['duration_seconds']==SPEC['duration_seconds']

@pytest.mark.parametrize('change',[{'expires_at':None},{'on_first_connect':True},{'quota_mode':'unknown'},{'duration_seconds':True}])
def test_r196_unprovable_target_never_dispatched(change):
    a=make_adapter(FakeTransport());spec={**SPEC,**change}
    assert asyncio.run(a.create_client(spec)).state=='definite_failure'
    assert a._transport.calls==[]


def test_r194_real_config_bridge_uses_external_identifier(pool,monkeypatch):
    import internal_panel_compat as bridge
    from types import SimpleNamespace
    add(pool,'102',101);add(pool,'other',102)
    a=ManualPoolAdapter({'id':1},pool,decryptor=lambda x:x)
    monkeypatch.setattr(bridge,'_lookup',lambda *args,**kw:({'id':101,'panel_id':1,'email':'102'},{'state':'found'}))
    monkeypatch.setattr(bridge,'_factory',lambda:SimpleNamespace(resolve_account_adapter=lambda aid:a))
    assert bridge.get_client_links('102')[0].endswith('#102')


def test_r196_candidate_cannot_override_order_identity():
    a=make_adapter(FakeTransport())
    spec={**SPEC,'candidate_credentials':{'username':'other','uuid':'synthetic-uuid'}}
    assert asyncio.run(a.create_client(spec)).state=='definite_failure'
    assert a._transport.calls==[]


def test_r195_no_second_allocation_for_same_account(pool):
    add(pool,'one',101)
    pool.import_client(panel_id=1,external_identifier='two',config_cipher='synthetic',config_uris=['vless://synthetic@node.invalid:443'],actor_is_root=True)
    a=ManualPoolAdapter({'id':1},pool)
    assert a.claim_existing('new-operation',101).state!='found'
    assert a.claim_existing('op-101',101).state=='found'
    assert pool.get_client(panel_id=1,identifier='two')['status']=='available'
