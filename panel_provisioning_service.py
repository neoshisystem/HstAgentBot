"""Real account creation on a 3X-UI panel when the pre-allocated pool is empty.

The pool is always tried first: a pre-allocated account is cheaper, already
verified and needs no panel mutation. Only when the pool has nothing does this
module create a client on the panel, and it does so through the same
prepared-operation discipline every other v5.2 mutation uses:

1. a provisional ``accounts`` row is persisted so the new client has a durable
   local identity before anything leaves the process;
2. a ``panel_operations`` row of kind ``create_client`` is persisted in state
   ``prepared`` — that row is exactly what the adapter's preflight demands, so a
   client can never be created without a prepared, account-bound operation;
3. the adapter is dispatched once;
4. the outcome is finalized: ``success`` keeps the account and records the panel
   identifiers, ``definite_failure`` removes the provisional row, and ``unknown``
   keeps both the row and the operation for reconciliation.

No network I/O happens in the ``prepare_*`` helpers, so they are unit-testable
without a panel.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from typing import Any, Mapping, Sequence

import crypto_store

CREATE_KIND = "create_client"
REQUEST_LABEL = "hstagent/columns/v1"
GIB = 1024 ** 3
MAX_PROVISION_ATTEMPTS = 3


class ProvisioningError(ValueError):
    """A client cannot be provisioned under the current panel/pool state."""


class NoEligiblePanel(ProvisioningError):
    """No active panel can serve this actor or plan."""


class InboundUnavailable(ProvisioningError):
    """The panel exposes no usable inbound for a new client."""


def _positive(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ProvisioningError(f"{label} must be a positive integer")
    return value


def _row(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    try:
        return dict(row)
    except (TypeError, ValueError):
        return {key: row[key] for key in row.keys()}


def _parse_inbound_ids(raw: Any) -> tuple[int, ...]:
    """Read ``panels.default_inbound_ids_json`` without trusting its shape."""
    value = raw
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return ()
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            continue
        if item not in result:
            result.append(item)
    return tuple(result)


def eligible_panels(
    conn: sqlite3.Connection, *, for_role: str = "end_user", rep_id: int | None = None,
    plan_code: str | None = None, mintable_only: bool = False,
    chosen_amount: bool = False,
) -> list[dict[str, Any]]:
    """Active panels this actor may be provisioned on, most specific first.

    A plan binding (``plan_panels``) wins when it exists; otherwise every active
    panel that is published to the actor's role is a candidate.  Unsupported
    driver types are never candidates.  ``mintable_only`` additionally
    requires a panel that can mint a fresh client at sale time (3X-UI with an
    automatic naming strategy) — the catalogue-sale contract (SVC-08);
    manual/pool panels remain eligible for the pre-allocated flow.
    """
    from eligibility_service import can_sell_new, panel_type_support
    role_column = "for_reps" if for_role == "rep" else "for_end_users"
    rows = [_row(r) for r in conn.execute(
        f"SELECT * FROM panels WHERE lifecycle='active' AND is_hidden=0 AND {role_column}=1 ORDER BY is_default DESC,id")]
    rows = [p for p in rows
            if panel_type_support(p.get("panel_type"), p.get("username_strategy"))["mode"] != "unsupported"
            or p.get("panel_type") is None]
    if mintable_only:
        rows = [p for p in rows
                if panel_type_support(p.get("panel_type"), p.get("username_strategy"))["supported"]]
    if plan_code is not None:
        rows = [p for p in rows if can_sell_new(conn, panel_id=p['id'], plan_code=plan_code,
                                               actor_type=for_role, rep_id=rep_id,
                                               chosen_amount=chosen_amount)]
    return rows


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def select_panel(
    conn: sqlite3.Connection, *, for_role: str = "end_user", rep_id: int | None = None,
    plan_code: str | None = None, panel_id: int | None = None,
    mintable_only: bool = False, chosen_amount: bool = False,
) -> dict[str, Any]:
    """Pick the panel a new client should be created on, or raise."""
    candidates = eligible_panels(conn, for_role=for_role, rep_id=rep_id, plan_code=plan_code,
                                 mintable_only=mintable_only, chosen_amount=chosen_amount)
    if panel_id is not None:
        candidates = [p for p in candidates if p['id'] == int(panel_id)]
    if not candidates:
        raise NoEligiblePanel("no active panel is published to this actor")
    return candidates[0]


def resolve_inbound_ids(panel: Mapping[str, Any]) -> tuple[int, ...]:
    """Configured default inbound scope for a panel, or an empty tuple."""
    return _parse_inbound_ids(panel.get("default_inbound_ids_json"))


def sellable_inbound_ids(inbounds: Any) -> tuple[int, ...]:
    """Enabled inbound ids a new UUID client can be sold on, sorted by id.

    Only VLESS/VMess are sellable for a fresh client (SVC-08/SVC-32); an
    enabled inbound of any other protocol is for existing clients and must
    never be picked silently for a new sale.
    """
    from eligibility_service import SELLABLE_PROTOCOLS
    result = []
    for item in inbounds or ():
        if not isinstance(item, Mapping):
            continue
        ident = item.get("id")
        protocol = str(item.get("protocol") or "").strip().lower()
        if (item.get("enable") is True and isinstance(ident, int)
                and not isinstance(ident, bool) and ident > 0
                and protocol in SELLABLE_PROTOCOLS and ident not in result):
            result.append(ident)
    return tuple(sorted(result))


def resolve_sellable_inbound_ids(panel: Mapping[str, Any], inbounds: Any) -> tuple[int, ...]:
    """Configured inbound set validated against the live sellable set.

    An empty configuration means the deterministic first sellable inbound;
    a configured set that is not a subset of the live sellable inbounds is
    an explicit error, never a silent panel skip.
    """
    configured = resolve_inbound_ids(panel)
    sellable = sellable_inbound_ids(inbounds)
    if not configured:
        if not sellable:
            raise InboundUnavailable("panel has no enabled sellable (vless/vmess) inbound")
        return (sellable[0],)
    if not set(configured) <= set(sellable):
        raise InboundUnavailable(
            "configured default inbounds are not all enabled sellable (vless/vmess) inbounds")
    return configured


async def discover_inbound_ids(adapter: Any) -> tuple[int, ...]:
    """First enabled sellable inbound, used when no default is configured."""
    lister = getattr(adapter, "list_inbounds", None)
    if not callable(lister):
        raise InboundUnavailable("adapter cannot enumerate inbounds")
    try:
        inbounds = await lister()
    except Exception as exc:
        raise InboundUnavailable(f"inbound enumeration failed: {type(exc).__name__}") from exc
    sellable = sellable_inbound_ids(inbounds)
    if not sellable:
        raise InboundUnavailable("panel has no enabled sellable (vless/vmess) inbound")
    return (sellable[0],)


def build_client_email(panel: Mapping[str, Any], *, prefix: str | None = None, conn=None, rep_id=None) -> str:
    """Stable, collision-resistant external identifier for the new client."""
    if conn is not None:
        from naming_service import allocate_username
        return allocate_username(conn, panel_id=int(panel['id']), rep_id=rep_id)['username']
    base = str(prefix or panel.get("custom_prefix") or "").strip()
    if not base:
        base = str(panel.get("panel_code") or "hst").strip() or "hst"
    base = "".join(ch for ch in base if ch.isalnum() or ch in "-_")[:12] or "hst"
    return f"{base}-{secrets.token_hex(5)}"


def build_candidate_credentials() -> dict[str, Any]:
    """A fresh UUID for a VLESS/VMess client; never reused across retries."""
    return {"id": str(uuid.uuid4())}


def prepare_provisioning(
    conn: sqlite3.Connection,
    *,
    panel: Mapping[str, Any],
    email: str,
    gb: float,
    days: int,
    owner_tg_id: int | None,
    actor_tg_id: int,
    bot_id: int,
    seller_key: str = "root",
    rep_id: int | None = None,
    customer_name: str = "",
    order_id: str | None = None,
    inbound_ids: Sequence[int] | None = None,
    comment: str = "",
    plan_code: str | None = None, for_role: str = "end_user", chosen_amount: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Persist the provisional account and the prepared operation; no network.

    Returns the ticket the dispatcher needs. The operation row is what makes the
    adapter's preflight pass, so dispatch is impossible without this step.
    """
    panel_id = _positive(int(panel.get("id") or 0), "panel_id")
    if plan_code is not None:
        select_panel(conn, for_role=for_role, rep_id=rep_id, plan_code=plan_code, panel_id=panel_id,
                     mintable_only=True, chosen_amount=chosen_amount)
    actor = _positive(int(actor_tg_id), "actor_tg_id")
    bot = _positive(int(bot_id), "bot_id")
    identifier = str(email or "").strip()
    if not identifier:
        raise ProvisioningError("email is required")
    if type(days) is not int or not 1 <= days <= 3650:
        raise ProvisioningError("days must be an integer between 1 and 3650")
    duration_days = days
    quota_gb = float(gb)
    if quota_gb < 0:
        raise ProvisioningError("gb cannot be negative")
    scope = tuple(int(i) for i in (inbound_ids or resolve_inbound_ids(panel)))
    if not scope:
        raise InboundUnavailable("no inbound is configured or discovered for this panel")
    timestamp = int(time.time()) if now is None else int(now)

    existing = conn.execute(
        "SELECT id FROM accounts WHERE panel_id=? AND LOWER(email)=LOWER(?)",
        (panel_id, identifier),
    ).fetchone()
    if existing is not None:
        raise ProvisioningError("an account with this identifier already exists on the panel")

    account_code = identifier
    cursor = conn.execute(
        "INSERT INTO accounts(rep_id, account_code, email, customer_name, sub_id, enable, "
        "total_gb, expiry_time, owner_tg_id, panel_id, seller_key, revision) "
        "VALUES(?,?,?,?,NULL,1,?,0,?,?,?,1)",
        (int(rep_id) if rep_id else None, account_code, identifier,
         str(customer_name or ""), quota_gb, owner_tg_id, panel_id, str(seller_key or "root")),
    )
    account_id = int(cursor.lastrowid)

    operation_id = uuid.uuid4().hex
    lock_key = f"panel-create:{panel_id}:{identifier.lower()}"
    lock_token = secrets.token_hex(16)
    credentials = build_candidate_credentials()
    spec = {"operation_id": operation_id, "email": identifier, "gb": quota_gb,
            "days": duration_days, "inbound_ids": scope, "order_id": order_id,
            "candidate_credentials": credentials, "prepared_at": timestamp}
    frozen = build_create_spec(spec, comment=comment)
    params = {"email": identifier, "inbound_ids": list(scope), "quota_mode": frozen['quota_mode'],
              "quota_bytes": frozen['quota_bytes'] or 0, "duration_seconds": frozen['duration_seconds'],
              "expires_at": frozen['expires_at'], "comment": frozen['comment'], "credentials": credentials}
    request_payload = {"candidate_id": identifier, "account_id": account_id, "panel_id": panel_id,
                       "request": {"binding": {"email": identifier}, "params": params}}
    expected_effect = {
        "snapshot": {"account_id": account_id, "panel_id": panel_id, "email": identifier},
        "target": {"enabled": True, "quota_mode": frozen["quota_mode"], "quota_bytes": frozen["quota_bytes"],
                   "time_mode": "dated", "expires_at": frozen["expires_at"]},
    }
    conn.execute(
        "INSERT INTO panel_operations(operation_id, order_id, actor_tg_id, bot_id, account_id, "
        "panel_id, kind, request_cipher, expected_effect_json, state, lock_key, lock_token, "
        "idempotency_key, generation, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,'prepared',?,?,?,0,?,?)",
        (
            operation_id, order_id, actor, bot, account_id, panel_id, CREATE_KIND,
            crypto_store.encrypt_secret(json.dumps(request_payload, sort_keys=True), REQUEST_LABEL),
            json.dumps(expected_effect, sort_keys=True),
            lock_key, lock_token, f"panel-create:{operation_id}", timestamp, timestamp,
        ),
    )
    return {
        "operation_id": operation_id,
        "account_id": account_id,
        "panel_id": panel_id,
        "email": identifier,
        "inbound_ids": scope,
        "lock_key": lock_key,
        "lock_token": lock_token,
        "gb": quota_gb,
        "days": duration_days,
        "owner_tg_id": owner_tg_id,
        "order_id": order_id,
        "prepared_at": timestamp,
        "candidate_credentials": credentials,
    }


def build_create_spec(ticket: Mapping[str, Any], *, credentials: Mapping[str, Any] | None = None,
                      comment: str = "") -> dict[str, Any]:
    """Translate a ticket into the adapter's ``ClientCreateSpec``.

    ``on_first_connect`` is always ``False``: the published create schema has no
    documented first-connect timer, and the adapter refuses a ``True`` value.
    """
    gb = float(ticket.get("gb") or 0)
    if type(ticket.get("days")) is not int or not 1 <= ticket["days"] <= 3650:
        raise ProvisioningError("days must be an integer between 1 and 3650")
    quota_bytes = int(gb * GIB) if gb > 0 else None
    return {
        "operation_id": str(ticket["operation_id"]),
        "email": str(ticket["email"]),
        "quota_mode": "finite" if quota_bytes else "unlimited",
        "quota_bytes": quota_bytes,
        "duration_seconds": int(ticket["days"]) * 86400,
        "on_first_connect": False,
        "inbound_ids": tuple(int(i) for i in ticket["inbound_ids"]),
        "comment": str(comment or f"order:{ticket.get('order_id') or 'direct'}")[:200],
        "candidate_credentials": dict(credentials or ticket.get('candidate_credentials') or build_candidate_credentials()),
        **({"expires_at": int(ticket['prepared_at']) + int(ticket['days']) * 86400} if ticket.get('prepared_at') is not None else {}),
        "enable": True,
    }


def finalize_provisioning(
    conn: sqlite3.Connection, ticket: Mapping[str, Any], result: Any, *,
    now: int | None = None,
) -> dict[str, Any]:
    """Apply one dispatch outcome to the account and the operation row.

    ``success`` records the panel identifiers on the account; ``definite_failure``
    deletes the provisional account so no orphan row survives; ``unknown`` keeps
    both rows and the persistent lock for reconciliation.
    """
    timestamp = int(time.time()) if now is None else int(now)
    operation_id = str(ticket["operation_id"])
    account_id = int(ticket["account_id"])
    state = str(getattr(result, "state", None) or (result or {}).get("state") or "unknown")
    evidence = getattr(result, "evidence", None)
    if evidence is None and isinstance(result, Mapping):
        evidence = result.get("evidence")
    evidence_json = json.dumps(evidence or {}, sort_keys=True, default=str)[:4000]
    current = conn.execute('SELECT state,generation FROM panel_operations WHERE operation_id=?', (operation_id,)).fetchone()
    if current is None or current['generation'] != int(ticket.get('generation', current['generation'])):
        raise ProvisioningError('stale provisioning generation')
    if current['state'] in {'succeeded', 'definite_failure'}:
        return {'state': 'success' if current['state'] == 'succeeded' else 'definite_failure',
                'account_id': account_id, 'operation_id': operation_id, 'replayed': True}
    conn.execute('UPDATE panel_operations SET lease_until=NULL WHERE operation_id=?', (operation_id,))

    if state == "success":
        conn.execute(
            "UPDATE panel_operations SET state='succeeded', evidence_json=?, updated_at=? "
            "WHERE operation_id=?",
            (evidence_json, timestamp, operation_id),
        )
        conn.execute(
            "UPDATE accounts SET revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (account_id,),
        )
        return {"state": "success", "account_id": account_id, "operation_id": operation_id}

    if state == "definite_failure":
        conn.execute(
            "UPDATE panel_operations SET state='definite_failure', evidence_json=?, updated_at=? "
            "WHERE operation_id=?",
            (evidence_json, timestamp, operation_id),
        )
        # The panel never created the client, so the provisional row must not be
        # usable: an orphan account would be handed to the next buyer. It is
        # soft-deleted rather than removed so the operation keeps its audit link
        # and the ``panel_operations.account_id`` foreign key stays valid.
        conn.execute(
            "UPDATE accounts SET deleted_at=CURRENT_TIMESTAMP, enable=0, "
            "revision=revision+1 WHERE id=? AND sub_id IS NULL",
            (account_id,),
        )
        return {"state": "definite_failure", "account_id": account_id,
                "operation_id": operation_id, "account_removed": True}

    conn.execute(
        "UPDATE panel_operations SET state='needs_reconciliation', evidence_json=?, updated_at=? "
        "WHERE operation_id=?",
        (evidence_json, timestamp, operation_id),
    )
    return {"state": "unknown", "account_id": account_id, "operation_id": operation_id,
            "locks_retained": True}


async def provision_account(
    adapter: Any, conn: sqlite3.Connection, **kwargs: Any
) -> dict[str, Any]:
    """Full create flow: prepare, dispatch once, finalize.

    The caller owns the transaction. ``conn`` must be idle (no open transaction)
    when this is called, because the adapter performs network I/O between the
    prepared write and the finalizing write.
    """
    if conn.in_transaction:
        raise ProvisioningError("provision_account requires an idle connection")
    # Fresh panel observation happens before taking the SQLite writer lock.
    observed_at = int(time.time())
    def allocation_version():
        return (conn.execute("SELECT COUNT(*) FROM panel_operations WHERE panel_id=? AND kind='create_client' AND state='succeeded'", (int(kwargs['panel']['id']),)).fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM capacity_reservations WHERE panel_id=? AND state='allocated'", (int(kwargs['panel']['id']),)).fetchone()[0])
    version = allocation_version()
    try:
        observed = await adapter.list_clients()
        visible = {c.ref[2].casefold() for c in observed
                   if c.time_mode == 'on_hold' or (c.enabled and
                       (c.time_mode == 'unlimited' or (c.expires_at or 0) > int(time.time())))}
        if any(c.ref[1] != int(kwargs['panel']['id']) or c.enabled is None or c.time_mode == 'unknown' for c in observed):
            raise ProvisioningError('panel capacity is unknown')
    except Exception as exc:
        raise ProvisioningError('panel capacity observation unavailable') from exc
    from operation_service import _atomic
    with _atomic(conn):
        panel = conn.execute('SELECT * FROM panels WHERE id=?', (int(kwargs['panel']['id']),)).fetchone()
        if (panel is None or panel['lifecycle'] != 'active'
                or panel['revision'] != kwargs['panel']['revision']
                or allocation_version() != version or int(time.time()) - observed_at > 300):
            raise ProvisioningError('panel no longer accepts sales')
        pending = conn.execute("SELECT a.email,p.order_id FROM panel_operations p JOIN accounts a ON a.id=p.account_id WHERE p.panel_id=? AND p.kind='create_client' AND p.state IN ('prepared','dispatching','needs_reconciliation')", (panel['id'],)).fetchall()
        inflight = len({r['email'].casefold() for r in pending} - visible)
        pending_orders = {str(r['order_id']) for r in pending if r['order_id'] is not None}
        inflight += sum(1 for r in conn.execute(
            "SELECT order_id FROM capacity_reservations WHERE panel_id=? AND state='active' AND account_id IS NULL",
            (panel['id'],)) if str(r['order_id']) not in pending_orders)
        if panel['max_clients'] and len(visible) + inflight >= panel['max_clients']:
            raise ProvisioningError('panel capacity is full')
        if not kwargs.get('email'):
            try:
                kwargs['email'] = build_client_email(dict(panel), conn=conn, rep_id=kwargs.get('rep_id'))
            except (ValueError, RuntimeError) as exc:
                raise ProvisioningError('configured username strategy cannot allocate a name') from exc
        ticket = prepare_provisioning(conn, **kwargs)
    conn.commit()
    from operation_worker import claim_prepared
    claim = claim_prepared(conn, operation_id=ticket['operation_id'], lease_seconds=120)
    if not claim or claim.get('state') != 'claimed':
        # Another worker may own the durable dispatch. Do not authorize a refund.
        return {"state": "unknown", "operation_id": ticket["operation_id"],
                "account_id": ticket["account_id"], "locks_retained": True}
    ticket['generation'] = claim['generation']
    from panel_effects import account_binding
    ticket['account_binding'] = account_binding(conn, ticket['account_id'], ticket['panel_id'])
    comment = str(kwargs.get("comment") or "")
    spec = build_create_spec(ticket, comment=comment)
    dispatch_error = None
    try:
        result = await adapter.create_client(spec)
    except Exception as exc:
        # The request may have reached the panel. Use the same ownership fence
        # for timeouts and for results returned by the adapter.
        dispatch_error = type(exc).__name__
        result = {"state": "unknown", "evidence": {"exception": dispatch_error}}
    state = getattr(result, 'state', None) or (result.get('state') if isinstance(result, Mapping) else None)
    mapping = None
    if state == 'success':
        try:
            from panel_effects import client_effect, exact_effect
            client = await adapter.read_created_client(spec)
            configs = await adapter.get_client_configs(ticket['email'])
            target = json.loads(conn.execute('SELECT expected_effect_json FROM panel_operations WHERE operation_id=?',
                                             (ticket['operation_id'],)).fetchone()[0])['target']
            actual = client_effect(client, account_id=ticket['account_id'], panel_id=ticket['panel_id'], identifier=ticket['email'])
            uris = [c.uri for c in configs if isinstance(c.uri, str) and '://' in c.uri]
            if exact_effect(target, actual) is None or not uris or not client.subscription_id:
                raise ProvisioningError('created account or delivery is incomplete')
            mapping = (crypto_store.encrypt_secret(client.subscription_id, REQUEST_LABEL), client.expires_at*1000, float(ticket['gb']), ticket['account_id'])
            ticket['deliverable'] = '\n'.join(uris)
            ticket['sub_id'] = client.subscription_id
        except Exception:
            result = {'state': 'unknown', 'evidence': {'reason': 'creation_delivery_readback_incomplete'}}
    with _atomic(conn):
        current = conn.execute('SELECT state,generation,lease_until FROM panel_operations WHERE operation_id=?', (ticket['operation_id'],)).fetchone()
        if (current is None or current['generation'] != ticket['generation']
                or current['state'] != 'dispatching'
                or current['lease_until'] is None or current['lease_until'] <= int(time.time())
                or account_binding(conn, ticket['account_id'], ticket['panel_id']) != ticket['account_binding']):
            # Creation may already exist. Leave the durable operation to its
            # current owner or lease recovery, and keep the caller's funds held.
            return {"state": "unknown", "operation_id": ticket["operation_id"],
                    "account_id": ticket["account_id"], "locks_retained": True}
        if mapping is not None and (getattr(result, 'state', None) or (result.get('state') if isinstance(result, Mapping) else None)) == 'success':
            conn.execute('UPDATE accounts SET sub_id=NULL,sub_id_cipher=?,expiry_time=?,total_gb=?,enable=1 WHERE id=?', mapping)
        outcome = finalize_provisioning(conn, ticket, result)
    conn.commit()
    if dispatch_error is not None:
        outcome["dispatch_error"] = dispatch_error
        return outcome
    outcome["ticket"] = ticket
    return outcome


__all__ = [
    "ProvisioningError", "NoEligiblePanel", "InboundUnavailable", "CREATE_KIND",
    "eligible_panels", "select_panel", "resolve_inbound_ids", "discover_inbound_ids",
    "sellable_inbound_ids", "resolve_sellable_inbound_ids",
    "build_client_email", "build_candidate_credentials", "prepare_provisioning",
    "build_create_spec", "finalize_provisioning", "provision_account",
]
