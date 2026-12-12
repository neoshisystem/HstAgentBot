"""Configuration-bound, versioned DNS/TLS evidence; no network under a DB writer lock."""
import ipaddress,json,os,time
import domain_service as d
from confirmation_service import create_confirmation


def targets(conn,row,override=None):
    if row['role']=='node':
        p=conn.execute('SELECT extra_config_json FROM panels WHERE id=?',(row['panel_id'],)).fetchone()
        raw=json.loads(p[0] or '{}').get('node_public_hosts',[]) if p else []
        if not raw:raise d.DomainProofError('explicit node_public_hosts for the linked panel are required')
    else:
        import config
        raw=override if override is not None else list(filter(None,os.getenv('HST_SUB_GATEWAY_HOSTS','').split(','))) or ([config.SUB_DOMAIN] if config.SUB_DOMAIN else [])
    normalized=set()
    for value in raw:
        try:
            ip=ipaddress.ip_address(value)
        except ValueError:normalized.add(d.normalize_hostname(value))
        else:
            if not ip.is_global:raise d.DomainProofError('configured target is not public')
            normalized.add(str(ip))
    if not normalized:raise d.DomainProofError('destination allowlist is not configured')
    return sorted(normalized)


def binding(conn,row,override=None):
    return {**{k:row[k] for k in ('rep_id','hostname','challenge','role','panel_id')},'targets':targets(conn,row,override)}


def addresses(dns,host):
    return d._public_ips(d._records(dns,host,'A')+d._records(dns,host,'AAAA'))


def destination(dns,host,allowed):
    cnames=set(d._records(dns,host,'CNAME'))
    if cnames and not cnames.issubset(set(allowed)):raise d.DomainProofError('CNAME is outside the configured allowlist')
    ips=set()
    for target in allowed:
        try:ips.add(str(ipaddress.ip_address(target)))
        except ValueError:ips |= addresses(dns,target)
    if not ips:raise d.DomainProofError('configured targets have no public addresses')
    host_ips=addresses(dns,host)
    if host_ips:
        if not host_ips.issubset(ips):raise d.DomainProofError('domain addresses are outside configured destinations')
    elif cnames:host_ips=ips
    else:raise d.DomainProofError('domain has no allowed destination')
    return sorted(cnames),sorted(host_ips),sorted(ips)


def verify(conn,domain_id,*,resolver=None,tls_probe=None,gateway_hosts=None,now=None,actor_tg_id=None):
    d.ensure_domain_columns(conn)
    with conn:
        conn.execute('BEGIN IMMEDIATE') if not conn.in_transaction else None
        row=conn.execute('SELECT * FROM sub_domains WHERE domain_id=?',(domain_id,)).fetchone()
        if row is None or row['status'] not in ('pending','verified','drain','disabled'):
            raise d.DomainError('this domain state cannot be verified')
        if actor_tg_id is not None:d._require_owner(conn,actor_tg_id,row['rep_id'])
        revision=row['proof_revision']+1
        conn.execute('UPDATE sub_domains SET proof_revision=?,proof_json=NULL WHERE domain_id=?',(revision,domain_id))
    # Every authorized attempt invalidates the older evidence, even at the same timestamp.
    d.require_panel_permission(conn,row['rep_id'],row['panel_id'])
    expected=binding(conn,row,gateway_hosts)
    dns=resolver or d._default_resolver
    if set(d._records(dns,'_hst-sub.'+row['hostname'],'TXT'))!={row['challenge']}:
        raise d.DomainProofError('ownership TXT proof does not match')
    before=destination(dns,row['hostname'],expected['targets'])
    try:tls=(tls_probe or d._tls_probe)(row['hostname'],set(before[1]))
    except Exception:raise d.DomainProofError('TLS health proof failed') from None
    if isinstance(tls,dict):
        if tls.get('ok') is not True or tls.get('server_hostname',row['hostname'])!=row['hostname']:
            raise d.DomainProofError('TLS/SNI health proof is invalid')
        if tls.get('peer_ip'):
            try:peer=str(ipaddress.ip_address(tls['peer_ip']))
            except ValueError:raise d.DomainProofError('TLS peer address is invalid') from None
            if peer not in before[1]:raise d.DomainProofError('TLS peer is outside the verified destination')
    elif tls is not True:raise d.DomainProofError('TLS health proof is invalid')
    if destination(dns,row['hostname'],expected['targets'])!=before:raise d.DomainProofError('DNS changed during TLS verification')
    timestamp=int(time.time()) if now is None else int(now)
    with conn:
        conn.execute('BEGIN IMMEDIATE') if not conn.in_transaction else None
        current=conn.execute('SELECT * FROM sub_domains WHERE domain_id=?',(domain_id,)).fetchone()
        if current is None or current['proof_revision']!=revision or binding(conn,current,gateway_hosts)!=expected:
            raise d.DomainProofError('domain configuration changed during verification')
        d.require_panel_permission(conn,current['rep_id'],current['panel_id'])
        conn.execute("UPDATE sub_domains SET status='verified',verified_at=?,tls_checked_at=?,proof_json=? WHERE domain_id=?",
            (timestamp,timestamp,json.dumps({'binding':expected,'destination':before},sort_keys=True),domain_id))
    return d.DomainResult(domain_id,row['rep_id'],row['hostname'],row['challenge'],'verified',timestamp,timestamp)


def validate(conn,row,now,max_age=86400):
    d.require_panel_permission(conn,row['rep_id'],row['panel_id'])
    try:proof=json.loads(row['proof_json'])
    except (TypeError,ValueError,IndexError):raise d.DomainProofError('fresh configuration-bound evidence is required') from None
    if proof['binding']!=binding(conn,row):raise d.DomainProofError('evidence belongs to a different configuration')
    if row['tls_checked_at'] is None or not 0<=now-row['tls_checked_at']<=max_age:
        raise d.DomainProofError('TLS evidence expired')


def activation_preview(conn,actor,domain_id,bot_id,now):
    d.ensure_domain_columns(conn)
    with conn:
        conn.execute('BEGIN IMMEDIATE') if not conn.in_transaction else None
        row=conn.execute('SELECT * FROM sub_domains WHERE domain_id=?',(domain_id,)).fetchone()
        if row is None or row['status']!='verified':raise d.DomainProofError('fresh verification required')
        d._require_owner(conn,actor,row['rep_id']);validate(conn,row,now)
        return create_confirmation(conn,actor_tg_id=actor,bot_id=bot_id,action='domain.activate',target_type='sub_domain',target_id=domain_id,
            expected_revision=row['proof_revision'],payload={'domain_id':domain_id},now=now)
