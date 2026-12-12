"""Domain proof/configuration binding, role isolation and direct panel grants."""
import json,sqlite3
import pytest
import database,domain_service as d
from test_callback_confirmations import db,ROOT,BOT
from confirmation_service import create_confirmation

@pytest.fixture(autouse=True)
def setup(db,monkeypatch):
    monkeypatch.setenv('ADMIN_TELEGRAM_ID',str(ROOT))
    monkeypatch.setenv('HST_SUB_GATEWAY_HOSTS','gateway.example')
    with database.get_db() as c:
        c.execute("INSERT OR IGNORE INTO panels(id,panel_code,name,panel_type) VALUES(9,'domain-test','Synthetic','3x-ui')")
        d.ensure_domain_columns(c)
        c.execute("UPDATE panels SET lifecycle='active',extra_config_json=? WHERE id=9",(json.dumps({'node_public_hosts':['node-origin.example']}),))


def grant(c):c.execute("INSERT OR REPLACE INTO panel_rep_assignments(panel_id,rep_id,effect,assigned_by) VALUES(9,202,'allow',?)",(ROOT,))
def register(c,host='brand.example',role='subscription',panel=9):return d.register_domain(c,303,202,host,role=role,panel_id=panel,now=100,challenge='Synthetic-Challenge-01234567890123456789')
def resolver(domain,order=False,invalid=False):
    counter=[0]
    def resolve(name,kind):
        if name.startswith('_hst-sub.'):return [domain.challenge]
        if kind=='CNAME':return []
        if kind=='A':
            if name==domain.hostname:
                counter[0]+=1
                if invalid:return ['8.8.8.8','bad-ip']
                if order and counter[0]>1:return ['1.1.1.1','8.8.8.8','8.8.8.8']
            return ['8.8.8.8','1.1.1.1']
        return []
    return resolve

def proof(c,x,**kw):return d.verify_domain(c,x.domain_id,resolver=resolver(x),tls_probe=lambda *a:True,now=200,**kw)
def conf(c,x,revision,now=201):
    c.execute('BEGIN IMMEDIATE')
    v=create_confirmation(c,actor_tg_id=303,bot_id=BOT,action='domain.activate',target_type='sub_domain',target_id=x.domain_id,expected_revision=revision,payload={},now=now)
    c.commit();return v['nonce']


def test_r032_refresh_same_timestamp():
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x);proof(c,x)
        assert c.execute('SELECT status FROM sub_domains').fetchone()[0]=='verified'


def test_r033_role_uniqueness():
    with database.get_db() as c:
        grant(c);a=register(c);b=register(c,'node.example','node')
        c.execute("UPDATE sub_domains SET status='active' WHERE domain_id=?",(a.domain_id,))
        c.execute("UPDATE sub_domains SET status='active' WHERE domain_id=?",(b.domain_id,))
        assert d.active_domain_rep(c,'node.example') is None


def test_r034_missing_direct_grant():
    with database.get_db() as c:
        with pytest.raises(d.DomainPermissionError):register(c)


def test_r035_equivalent_set():
    with database.get_db() as c:
        grant(c);x=register(c)
        d.verify_domain(c,x.domain_id,resolver=resolver(x,order=True),tls_probe=lambda *a:True,now=200)


def test_r035_mixed_invalid():
    with pytest.raises(d.DomainProofError):d._public_ips(['8.8.8.8','not-an-ip'])


def activate(c,x,now=201):
    from domain_proofs import activation_preview
    token=activation_preview(c,303,x.domain_id,BOT,now)['nonce']
    return d.activate_domain(c,303,x.domain_id,nonce=token,bot_id=BOT,now=now)

@pytest.mark.parametrize('change',['refresh','failed','challenge','hostname','role','panel','target','grant'])
def test_r032_old_approval_rejected(change,monkeypatch):
    from domain_proofs import activation_preview
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x)
        token=activation_preview(c,303,x.domain_id,BOT,201)['nonce']
        if change=='refresh':proof(c,x)
        elif change=='failed':
            with pytest.raises(d.DomainProofError):d.verify_domain(c,x.domain_id,resolver=resolver(x),tls_probe=lambda *args:False,now=200)
        elif change=='target':monkeypatch.setenv('HST_SUB_GATEWAY_HOSTS','other.example')
        elif change=='grant':c.execute("UPDATE panel_rep_assignments SET effect='deny' WHERE panel_id=9")
        else:
            values={'challenge':'different','hostname':'different.example','role':'node','panel':None}
            c.execute('UPDATE sub_domains SET '+('panel_id' if change=='panel' else change)+'=? WHERE domain_id=?',(values[change],x.domain_id));c.commit()
        with pytest.raises((d.DomainError,ValueError)):d.activate_domain(c,303,x.domain_id,nonce=token,bot_id=BOT,now=202)
        assert c.execute('SELECT status FROM sub_domains').fetchone()[0]!='active'


def test_r032_activation_does_not_extend_tls_and_legacy_needs_check():
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x);activate(c,x,now=250)
        assert c.execute('SELECT tls_checked_at FROM sub_domains').fetchone()[0]==200
        c.execute("UPDATE sub_domains SET status='disabled'");c.commit()
        with pytest.raises(d.DomainProofError):d.set_domain_status(c,303,x.domain_id,status='active')
        proof(c,x);activate(c,x)
        c.execute("UPDATE sub_domains SET status='verified',proof_json=NULL");c.commit()
        with pytest.raises(d.DomainProofError):activate(c,x)

@pytest.mark.parametrize('state',['verified','drain','disabled'])
def test_r032_recheck_states(state):
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x)
        c.execute('UPDATE sub_domains SET status=?',(state,));c.commit()
        proof(c,x)
        assert c.execute('SELECT proof_revision FROM sub_domains').fetchone()[0]==2


def test_r033_node_explicit_panel_target_and_gateway_role():
    with database.get_db() as c:
        grant(c);x=register(c,'node.example',role='node');proof(c,x);activate(c,x)
        assert d.active_domain_rep(c,'node.example') is None
        profile={'brand_rep_id':202,'is_default':0}
        assert not d.resolve_profile_host(c,profile,'node.example','canonical.example')
        c.execute("UPDATE sub_domains SET status='disabled'")
        c.execute("UPDATE panels SET extra_config_json='{}' WHERE id=9");c.commit()
        with pytest.raises(d.DomainProofError):proof(c,x)


def test_r034_root_uses_owner_grant_and_link_revocation(monkeypatch):
    import sub_manager
    with database.get_db() as c:
        with pytest.raises(d.DomainPermissionError):d.register_domain(c,ROOT,202,'root-selected.example',panel_id=9)
        grant(c);x=register(c);proof(c,x);activate(c,x)
        c.execute('UPDATE accounts SET panel_id=9,rep_id=202,owner_tg_id=101 WHERE id=303');c.commit()
    assert sub_manager.get_subscription_url('synthetic',account_ref=303).startswith('https://brand.example/')
    with database.get_db() as c:c.execute("UPDATE panel_rep_assignments SET effect='deny' WHERE panel_id=9")
    assert sub_manager.get_subscription_url('synthetic',account_ref=303)==''


def test_r033_sqlite_legacy_upgrade_preserves_active():
    c=sqlite3.connect(':memory:');c.row_factory=sqlite3.Row
    c.executescript("CREATE TABLE representatives(id INTEGER PRIMARY KEY); INSERT INTO representatives VALUES(202); CREATE TABLE panels(id INTEGER PRIMARY KEY); CREATE TABLE sub_domains(domain_id INTEGER PRIMARY KEY,rep_id INTEGER,hostname TEXT,challenge TEXT,status TEXT CHECK(status IN('pending','verified','active','disabled')),verified_at INTEGER,tls_checked_at INTEGER,created_at INTEGER);CREATE UNIQUE INDEX ux_active_rep_domain ON sub_domains(rep_id) WHERE status='active';INSERT INTO sub_domains VALUES(1,202,'legacy.example','legacy','active',10,10,1);")
    d.ensure_domain_columns(c);d.ensure_domain_columns(c)
    r=c.execute('SELECT * FROM sub_domains').fetchone()
    assert (r['status'],r['role'],r['proof_json'],r['proof_revision'])==('active','subscription',None,0)
    c.execute("INSERT INTO sub_domains(domain_id,rep_id,hostname,challenge,status,role,created_at) VALUES(2,202,'node.example','new','active','node',1)")
    assert not c.execute('PRAGMA foreign_key_check').fetchall()
    c.close()

@pytest.mark.parametrize('bad',['a','cname','mixed','tls'])
def test_r035_real_change_and_invalid_results(bad):
    with database.get_db() as c:
        grant(c);x=register(c)
        dns=resolver(x);calls=[0]
        def changing(name,kind):
            if name==x.hostname and kind=='A':
                calls[0]+=1
                if bad=='mixed':return ['8.8.8.8','invalid']
                if bad=='a' and calls[0]>1:return ['1.1.1.1']
            if name==x.hostname and kind=='CNAME' and bad=='cname' and calls[0]>0:return ['bad.example']
            return dns(name,kind)
        with pytest.raises(d.DomainProofError):d.verify_domain(c,x.domain_id,resolver=changing,tls_probe=lambda *a:bad!='tls',now=200)
        assert c.execute('SELECT proof_json FROM sub_domains').fetchone()[0] is None


def test_r034_shared_panel_owner_specific_links():
    from domain_proofs import activation_preview
    import sub_manager
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x);activate(c,x)
        c.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) VALUES(203,'r203','Other',404,'all',1)")
        c.execute("INSERT INTO panel_rep_assignments(panel_id,rep_id,effect,assigned_by) VALUES(9,203,'allow',?)",(ROOT,));c.commit()
        y=d.register_domain(c,404,203,'other.example',panel_id=9,challenge='Other-Synthetic-Challenge-0123456789',now=100)
        proof(c,y)
        token=activation_preview(c,404,y.domain_id,BOT,201)['nonce']
        d.activate_domain(c,404,y.domain_id,nonce=token,bot_id=BOT,now=201)
        c.execute('UPDATE accounts SET panel_id=9,rep_id=203,owner_tg_id=102 WHERE id=303');c.commit()
    assert sub_manager.get_subscription_url('synthetic',account_ref=303).startswith('https://other.example/')
    with database.get_db() as c:c.execute('UPDATE accounts SET rep_id=202,owner_tg_id=101 WHERE id=303')
    assert sub_manager.get_subscription_url('synthetic',account_ref=303).startswith('https://brand.example/')


def test_r035_ipv6_equivalence(monkeypatch):
    with database.get_db() as c:
        grant(c);x=register(c);count=[0]
        def dns(name,kind):
            if kind=='TXT':return [x.challenge]
            if kind=='AAAA':
                count[0]+=1
                return ['2606:4700:4700:0:0:0:0:1111'] if count[0]%2 else ['2606:4700:4700::1111','2606:4700:4700::1111']
            return []
        d.verify_domain(c,x.domain_id,resolver=dns,tls_probe=lambda *args:True,now=200)


def test_r032_target_reordering_is_equivalent(monkeypatch):
    monkeypatch.setenv('HST_SUB_GATEWAY_HOSTS','gateway.example,other-target.example')
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x)
        monkeypatch.setenv('HST_SUB_GATEWAY_HOSTS','other-target.example,gateway.example,gateway.example')
        activate(c,x)


def test_r034_root_account_cannot_use_another_owner_domain():
    import sub_manager
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x);activate(c,x)
        c.execute('UPDATE accounts SET panel_id=9,rep_id=NULL,owner_tg_id=101 WHERE id=303');c.commit()
    assert sub_manager.get_subscription_url('synthetic',account_ref=303)==''


def test_r034_gateway_rechecks_panel_grant():
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x);activate(c,x)
        assert d.active_domain_rep(c,x.hostname)==202
        c.execute("UPDATE panel_rep_assignments SET effect='deny' WHERE panel_id=9");c.commit()
        assert d.active_domain_rep(c,x.hostname) is None


def test_r032_real_ui_preview_and_permission_revoked(monkeypatch):
    from test_callback_confirmations import _press,_button
    monkeypatch.setattr('time.time',lambda:201)
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x)
    page=_press(f'v52:domainactivate:{x.domain_id}',actor=ROOT,role='super_admin')
    token=_button(page,'v52:domainconfirm:')
    with database.get_db() as c:
        assert c.execute('SELECT status FROM sub_domains').fetchone()[0]=='verified'
        c.execute("UPDATE panel_rep_assignments SET effect='deny' WHERE panel_id=9")
    rejected=_press(token,actor=ROOT,role='super_admin')
    assert 'فعال شد' not in rejected.text
    with database.get_db() as c:assert c.execute('SELECT status FROM sub_domains').fetchone()[0]=='verified'


def test_r032_one_use_and_expired_proof():
    from domain_proofs import activation_preview
    with database.get_db() as c:
        grant(c);x=register(c);proof(c,x)
        with pytest.raises(d.DomainProofError):activation_preview(c,303,x.domain_id,BOT,200+86401)
        token=activation_preview(c,303,x.domain_id,BOT,201)['nonce']
        d.activate_domain(c,303,x.domain_id,nonce=token,bot_id=BOT,now=201)
        with pytest.raises(d.DomainProofError):d.activate_domain(c,303,x.domain_id,nonce=token,bot_id=BOT,now=202)


def test_r034_ancestor_deny_overrides_direct_allow():
    with database.get_db() as c:
        c.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) VALUES(201,'parent201','Parent',401,'all',1)")
        c.execute('UPDATE representatives SET parent_rep_id=201 WHERE id=202')
        grant(c)
        c.execute("INSERT INTO panel_rep_assignments(panel_id,rep_id,effect,include_sub_reps,assigned_by) VALUES(9,201,'deny',1,?)",(ROOT,));c.commit()
        with pytest.raises(d.DomainPermissionError):register(c)
