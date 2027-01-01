"""Seal reservation activation before its first panel effect; consume dispatch once."""
from __future__ import annotations
import asyncio
import json
import logging
import time
import uuid

from panel_effects import node_application_unverified
import database
import config
from crypto_store import decrypt_secret, encrypt_secret
from operation_service import _atomic, sanitize_node_results
from operation_worker import _expire_dispatch, claim_prepared, dispatch_claimed
from panel_effects import account_binding, account_projection, client_effect, exact_effect
from runtime_workers import run_in_thread
from v52_models import MutationResult

logger = logging.getLogger(__name__)


def manual_context(update, context, user, rep=None):
    """Missing chat or bot evidence cannot authorize an order-backed reservation."""
    chat = getattr(update, "effective_chat", None)
    return {"actor_tg_id": user.id, "actor_name": user.full_name or getattr(user, "username", None),
            "rep_id": rep["id"] if rep else None, "bot_id": getattr(getattr(context, "bot", None), "id", None),
            "chat_id": getattr(chat, "id", None), "chat_type": getattr(chat, "type", None)}


def authorize_manual(conn, ctx, reservation, account):
    from access_service import _actor, _authorize_row
    actor=_actor(ctx)
    if dict(reservation).get("order_id"):
        from authorization_policy import current
        if (ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor["id"]
                or not conn.execute("SELECT 1 FROM payment_orders WHERE order_id=? AND bot_id=?",
                                    (reservation["order_id"], ctx.get("bot_id"))).fetchone()):
            return False
        current(conn, actor["id"], bot_id=ctx["bot_id"], root=actor["root"])
    if not actor['root']:
        user=conn.execute('SELECT is_blocked FROM bot_users WHERE telegram_id=?',(actor['id'],)).fetchone()
        if user is not None and user[0]: return False
    if not _authorize_row(conn,actor,account,'renew'): return False
    if int(ctx['actor_tg_id'])==int(config.ADMIN_TELEGRAM_ID): return True
    rep_id=ctx.get('rep_id')
    if not rep_id or reservation['rep_id']!=rep_id: return False
    return conn.execute('SELECT 1 FROM representatives WHERE id=? AND telegram_id=? AND is_active=1 AND deleted_at IS NULL',
                        (rep_id,int(ctx['actor_tg_id']))).fetchone() is not None


def _still_allowed(conn, ticket):
    from access_service import connection_block
    from reservation_service import authorized_order
    account = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (ticket["account_id"],)).fetchone()
    package = conn.execute("SELECT * FROM reserved_packages WHERE id=? AND status='pending'",
                           (ticket["reservation_id"],)).fetchone()
    if (not account or not package or connection_block(conn, account["id"])
            or dict(package) != ticket["reservation"]):
        return False
    try:
        order = authorized_order(conn, package, account)
        if order:
            from eligibility_service import can_renew_existing
            from authorization_policy import current
            if account["owner_tg_id"] and account["owner_tg_id"] != order["actor_tg_id"]:
                current(conn, account["owner_tg_id"], bot_id=order["bot_id"])
            from checkout_identity import representative_funding
            sponsored = representative_funding(conn, account, order["actor_tg_id"])
            if not can_renew_existing(conn, panel_id=account["panel_id"],
                                      actor_type="rep" if sponsored else "end_user",
                                      rep_id=account["rep_id"] if sponsored else None):
                return False
    except (PermissionError, ValueError):
        return False
    return not ticket.get("requester") or authorize_manual(conn, ticket["requester"], package, account)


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
        if reservation is None or not _still_allowed(conn, ticket):
            raise PermissionError('reservation activation authorization changed')
        if (account is None or account['panel_id'] != binding['panel_id'] or account['email'] != binding['email']
                or panel is None or panel[0] not in ('active','capacity')
                or panel['revision'] != binding.get('panel_revision',panel['revision'])
                or account['revision'] != binding.get('revision',account['revision'])
                or account['acl_revision'] != binding.get('acl_revision',account['acl_revision'])):
            raise ValueError('activation account or panel changed')
        prior = conn.execute('SELECT operation_id FROM panel_operations WHERE idempotency_key=?', (key,)).fetchone()
        if prior:
            return prior[0]
        from reservation_service import authorized_order
        order = authorized_order(conn, reservation, account)
        if order:
            bot_id, actor_id = order["bot_id"], order["actor_tg_id"]
            if (not ticket.get("baseline") or target.get("method") != "reset_volume_time"
                    or target.get("used_bytes") != 0 or target.get("quota_bytes") != reservation["gb"] * 1024**3
                    or (target.get("time_mode"), target.get("expires_at"), target.get("on_hold_expiry_ms")) != (
                        ("on_hold", None, -86400000 * reservation["days"]) if reservation["on_first_connect"]
                        else ("dated", target["observed_at"] + 86400 * reservation["days"], None))):
                raise ValueError("reservation requires live identity and exact replacement terms")
        else:
            bot = conn.execute("SELECT bot_id FROM bot_registry WHERE is_primary=1 AND status='active' ORDER BY bot_id LIMIT 1").fetchone()
            if bot is None:
                raise ValueError("primary bot unavailable")
            bot_id, actor_id = bot[0], int((ticket.get("requester") or {}).get("actor_tg_id") or config.ADMIN_TELEGRAM_ID)
        operation_id = str(uuid.uuid4())
        effect = {k: target[k] for k in ('quota_mode', 'quota_bytes', 'time_mode', 'expires_at', 'used_bytes')}
        if effect['time_mode'] == 'on_hold':
            effect['on_hold_expiry_ms'] = target['on_hold_expiry_ms']
        request = {'candidate_id': binding['email'], 'account_id': account['id'], 'panel_id': binding['panel_id'],
                   'request': {'binding': {'email': binding['email'],
                                            'version': account_binding(conn, account['id'], binding['panel_id']),
                                            'baseline': ticket.get('baseline')},
                               'params': dict(target), 'reservation_id': ticket['reservation_id'],
                               'locks': ticket['locks']}}
        expected = {'snapshot': {'account_id': account['id'], 'panel_id': binding['panel_id']}, 'target': effect}
        conn.execute("INSERT INTO panel_operations(operation_id,order_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,generation,created_at,updated_at) VALUES(?,?,?,?,?,?,'renew_client',?,?,'prepared',?,?,?,0,?,?)",
                     (operation_id,order['order_id'] if order else None,actor_id,bot_id,account['id'],binding['panel_id'],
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
            owned = owned and _still_allowed(conn, ticket)
            if not owned or panel is None or panel[0] not in ('active','capacity') or panel['revision']!=binding.get('panel_revision',panel['revision']):
                return MutationResult('definite_failure',{
                    'not_applied_proven':True,
                    'proof':'reservation_scope_changed_before_send',
                    'classification':'failed_not_applied',
                    'wire_write_started':False})
            result=send(binding['email'],payload['request']['params'],op_id)
            if node_application_unverified(getattr(result, 'evidence', None)):
                evidence={'reason':'node_apply_unverified',
                          'node_apply_unverified':True,
                          'classification':'unknown'}
                nodes=sanitize_node_results(
                    (getattr(result,'evidence',None) or {}).get('node_results')
                    or (getattr(result,'evidence',None) or {}).get('nodeResults'))
                if nodes:
                    evidence['node_results']=nodes
                    evidence['expected_nodes']=[n['node_id'] for n in nodes]
                return MutationResult('unknown', evidence)
            state=getattr(result,'state','unknown')
            actual=getattr(result,'expected_effect',None)
            if state=='success':
                # Older adapter receipts attest the numeric fields; the recovery
                # lookup also verifies the explicit canonical modes.
                # Exact quota/expiry; used_bytes directional (traffic
                # increase is legitimate, SVC-53).
                matched = exact_effect({key: expected[key] for key in
                                        ("quota_bytes", "expires_at", "on_hold_expiry_ms") if key in expected}, actual)
                if matched is not None:
                    used = actual.get("used_bytes") if isinstance(actual, dict) else None
                    if type(used) is not int or used < expected["used_bytes"]:
                        matched = None
                    else:
                        matched["used_bytes"] = expected["used_bytes"]
                if matched is not None:
                    modes = {key: expected[key] for key in ("quota_mode", "time_mode")}
                    for key, value in modes.items():
                        if actual.get(key, value) != value:
                            return MutationResult("unknown", {"reason": "reservation_modes_mismatch"})
                    matched.update(modes)
                if matched is None: return MutationResult('unknown',{'reason':'reservation_effect_unverified'})
                return MutationResult('success',{},matched)
            return MutationResult(state if state in {'unknown','definite_failure'} else 'unknown',{})
        result=dispatch_claimed(conn,claim=claim,dispatch=dispatch,clock=clock,
                               heartbeat_factory=lambda: database.get_db())
        return result['dispatch_outcome']


def _matches_identity(client, baseline):
    return (client is not None and client.subscription_id == baseline["subscription_id"]
            and client.credential_revision == baseline["credential_revision"]
            and client.enabled is True)


async def activate(adapter, ticket, binding, target, *, clock=time.time):
    loop=asyncio.get_running_loop()
    package = ticket["reservation"]
    if package.get("order_id"):
        from reservation_service import thresholds, due
        from renewal_calculator import calculate_renewal
        try:
            fresh = await asyncio.wait_for(adapter.get_client(binding["email"]), 30)
            client = fresh.client
            now = int(clock())
            with database.get_db() as conn:
                if (fresh.state != "found" or not client or not _still_allowed(conn, ticket)
                        or client.ref != (binding["id"], binding["panel_id"], binding["email"])
                        or not client.subscription_id or not client.credential_revision
                        or not due(client, now, thresholds(conn)) or not callable(getattr(adapter, "extend_client", None))):
                    return "definite_failure"
            ticket["baseline"] = {key: getattr(client, key) for key in (
                "credential_revision", "subscription_id", "quota_mode", "quota_bytes",
                "used_bytes", "time_mode", "expires_at", "enabled")}
            target = calculate_renewal(client, {"quota_bytes": round(package["gb"] * 1024**3),
                                               "days": package["days"]}, "reset_volume_time", now)
            from renewal_calculator import apply_start_policy
            apply_start_policy(target, "first_usage" if package["on_first_connect"] else "immediate", package["days"])
            target.update(usage_intent="reset", renewal_method="reset_volume_time")
        except Exception:
            return "definite_failure"  # no operation or wire write yet

    def send(email, sealed, operation_id):
        def may_write():
            with database.get_db() as conn:
                row=conn.execute('SELECT a.revision,a.acl_revision,p.revision AS panel_revision,p.lifecycle FROM accounts a JOIN panels p ON p.id=a.panel_id WHERE a.id=? AND a.panel_id=? AND a.email=? AND a.deleted_at IS NULL', (ticket['account_id'],binding['panel_id'],email)).fetchone()
                allowed = _still_allowed(conn, ticket)
                return (allowed and row is not None and row['lifecycle'] in ('active','capacity')
                        and all(row[k]==binding.get(k,row[k]) for k in ('revision','acl_revision','panel_revision'))
                        and all(conn.execute('SELECT 1 FROM operation_locks WHERE lock_key=? AND token=?',(l['key'],l['token'])).fetchone() for l in ticket['locks']))
        extend=getattr(adapter,'extend_client',None)
        async def execute():
            if not ticket.get("baseline"):
                return await (extend(email, sealed, operation_id, before_write=may_write)
                              if callable(extend) else adapter.renew_client(email, sealed, operation_id))
            baseline = ticket["baseline"]
            result = await extend(email, sealed, operation_id, expected_before=baseline, before_write=may_write)
            if result.state != "success" or node_application_unverified(result.evidence):
                return result
            read = await adapter.get_client(email)
            if (read.state != "found" or not _matches_identity(read.client, baseline)
                    or read.client.ref != (binding["id"], binding["panel_id"], email)
                    or read.client.quota_mode != "finite" or read.client.time_mode != sealed["time_mode"]
                    or getattr(read.client, "on_hold_expiry_ms", None) != sealed.get("on_hold_expiry_ms")
                    or read.client.quota_bytes != sealed["quota_bytes"] or read.client.expires_at != sealed["expires_at"]
                    or type(read.client.used_bytes) is not int or read.client.used_bytes < 0
                    or (read.client.used_bytes and not result.evidence.get("reset_zero_observed"))):
                return MutationResult("unknown", {"reason": "reservation_readback_conflict"})
            return result
        coro = execute()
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
        expected = json.loads(row['expected_effect_json'])
        target = expected['target']
        sealed = json.loads(decrypt_secret(row['request_cipher'], "hstagent/columns/v1"))
        version = sealed['request']['binding'].get('version')
        if version and version != account_binding(conn, row['account_id'], row['panel_id']):
            raise ValueError('reservation account binding changed before finalization')
        if exact_effect(target,evidence.get('expected_effect')) is None:
            raise ValueError('reservation target was not verified')
        mapping=account_projection(target)
        if row["order_id"]:
            mapping["enable"] = 1
        if mapping:
            assignments = ','.join(f'{column}=?' for column in mapping)
            conn.execute(f'UPDATE accounts SET {assignments},revision=revision+1 WHERE id=?',
                         (*mapping.values(), ticket['account_id']))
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
    if reservation.get('on_first_connect') and not reservation.get('order_id'): return {'state':'definite_failure'}
    adapter=database.get_panel_adapter_for_account(binding['id'])
    lookup=await adapter.get_client(binding['email'])
    if getattr(lookup,'state',None)!='found' or lookup.client is None: return {'state':'unknown'}
    client=lookup.client
    if tuple(client.ref)!=(binding['id'],binding['panel_id'],binding['email']): raise ValueError('panel returned another account')
    if reservation.get("order_id"):
        with database.get_db() as conn:
            if not reservation_service.due(client, int(time.time()), reservation_service.thresholds(conn)):
                return {"state": "waiting"}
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


def _recovery_ticket(conn, row, now):
    """Restore only the original operation and exact reservation lock pair."""
    if node_application_unverified(row["evidence_json"]):
        return None  # Master readback alone is insufficient.
    if (row["generation"] <= 0 or row["lease_until"] is not None
            or row["state"] not in {"dispatching", "needs_reconciliation"}):
        return None
    attempt = conn.execute(
        "SELECT evidence_json FROM operation_attempts WHERE operation_id=? AND attempt_no=?",
        (row["operation_id"], row["generation"]),
    ).fetchone()
    if not attempt or json.loads(attempt[0] or "{}").get("dispatch_started") is not True:
        return None
    request = json.loads(decrypt_secret(row["request_cipher"], "hstagent/columns/v1"))
    body = request["request"]
    binding, rid, locks = body["binding"], body["reservation_id"], body["locks"]
    aid, pid = row["account_id"], row["panel_id"]
    expected = json.loads(row["expected_effect_json"])
    target = expected["target"]
    keys = {"quota_mode", "quota_bytes", "time_mode", "expires_at", "used_bytes"}
    if target.get("time_mode") == "on_hold":
        keys.add("on_hold_expiry_ms")
    if (type(rid) is not int or rid <= 0 or set(target) != keys
            or exact_effect(target, body["params"]) is None
            or request["account_id"] != aid or request["panel_id"] != pid
            or expected["snapshot"] != {"account_id": aid, "panel_id": pid}
            or not binding["version"] or binding["version"] != account_binding(conn, aid, pid)
            or [lock["key"] for lock in locks] != [f"account:{aid}", f"reservation-activation:{rid}"]
            or row["lock_key"] != locks[0]["key"] or row["lock_token"] != locks[0]["token"]
            or row["idempotency_key"] != f"reservation:{rid}:{locks[1]['token']}"):
        return None
    account = conn.execute("SELECT email,account_code FROM accounts WHERE id=?", (aid,)).fetchone()
    reservation = conn.execute("SELECT * FROM reserved_packages WHERE id=?", (rid,)).fetchone()
    claim = conn.execute("SELECT * FROM reservation_activation_claims WHERE reservation_id=?", (rid,)).fetchone()
    if (account["email"] != binding["email"]
            or reservation is None or reservation["status"] != "pending"
            or reservation["account_id"] not in (None, aid)
            or reservation["email"].strip().casefold() != binding["email"].strip().casefold()
            or reservation["account_code"].strip().casefold() != account["account_code"].strip().casefold()
            or claim is None or claim["account_id"] != aid
            or claim["account_token"] != locks[0]["token"] or claim["reservation_token"] != locks[1]["token"]):
        return None
    for lock in locks:
        if not conn.execute("SELECT 1 FROM operation_locks WHERE lock_key=? AND token=? AND expires_at>?",
                            (lock["key"], lock["token"], now)).fetchone():
            return None
    return {"account_id": aid, "reservation_id": rid, "operation_id": row["operation_id"],
            "generation": row["generation"], "locks": locks}, binding, target


async def recover(operation_id, *, now):
    """Recover from GET evidence only. Keep held locks on every ambiguous result."""
    from reservation_service import finish_activation
    with database.get_db() as conn, _atomic(conn):
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None:
            return False
        if row["state"] == "dispatching" and row["lease_until"] is not None:
            if row["lease_until"] > now:
                return False
            _expire_dispatch(conn, operation_id, row["generation"], now)
            row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        try:
            restored = _recovery_ticket(conn, row, now)
        except (ValueError, TypeError, KeyError, AttributeError):
            restored = None
    if restored is None:
        return False
    ticket, binding, target = restored
    try:
        adapter = database.get_panel_adapter_for_account(ticket["account_id"])
        lookup = await asyncio.wait_for(adapter.get_client(binding["email"]), timeout=30)
        if lookup.state != "found" or getattr(lookup.client, "ref", None) != (
            ticket["account_id"], row["panel_id"], binding["email"],
        ):
            return False
        actual = client_effect(lookup.client, account_id=ticket["account_id"],
                               panel_id=row["panel_id"], identifier=binding["email"])
    except Exception:
        return False
    if binding.get("baseline") and not _matches_identity(lookup.client, binding["baseline"]):
        return False
    if row["order_id"] and not binding.get("baseline"):
        return False
    matched = exact_effect(target, actual)
    if matched is None:
        return False

    def record(conn):
        current = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        if (dict(current) != dict(row) or _recovery_ticket(conn, current, now) != restored):
            raise ValueError("reservation operation changed during readback")
        evidence = {"outcome": "success", "expected_effect": matched, "source": "watchdog_readback"}
        conn.execute("UPDATE panel_operations SET evidence_json=? WHERE operation_id=?",
                     (json.dumps(evidence, sort_keys=True), operation_id))

    with database.get_db() as conn:
        return finish_activation(conn, ticket, outcome="success", _record_readback=record)["state"] == "success"


async def recover_pending(*, now):
    """Sweep expired or unresolved dispatches, and skip locked reservations in the normal pass."""
    with database.get_db() as conn:
        tables = conn.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone()
        if tables is None:
            return set(), 0
        locked = {int(row[0].split(":")[1]) for row in conn.execute(
            "SELECT lock_key FROM operation_locks WHERE lock_key GLOB 'reservation-activation:[0-9]*' "
            "AND expires_at>?", (now,)) if row[0].split(":")[1].isdigit()}
        operations = []
        for row in conn.execute(
            "SELECT operation_id,idempotency_key,state,lease_until FROM panel_operations "
            "WHERE idempotency_key LIKE 'reservation:%' AND state IN "
            "('prepared','dispatching','needs_reconciliation') ORDER BY created_at,operation_id",
        ):
            key = row["idempotency_key"].split(":")
            if len(key) == 3 and key[1].isdigit():
                locked.add(int(key[1]))
            lease = row["lease_until"]
            if row["state"] != "prepared" and (lease is None or lease <= now):
                operations.append(row["operation_id"])
    recovered = 0
    for operation_id in operations:
        try:
            recovered += int(await recover(operation_id, now=now))
        except Exception as exc:
            logger.warning("Reservation recovery deferred: %s", type(exc).__name__)
    return locked, recovered
