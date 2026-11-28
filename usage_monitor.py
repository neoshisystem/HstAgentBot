"""Read bounded pages of panel accounts and stage verified usage alerts."""
import hashlib
import json
import logging
import time

import database
from access_service import _actor, _authorize_row
from internal_panel_compat import _run
from notification_service import plan_expiry_notifications
from outbox_service import _atomic
from panel_adapters.models import CanonicalClient
from panel_effects import account_binding, client_effect

logger = logging.getLogger(__name__)


def _version(conn, account):
    values = [account[key] for key in ("id", "owner_tg_id", "seller_key", "revision", "acl_revision", "expiry_time")]
    values.append(account_binding(conn, account["id"], account["panel_id"]))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def process_pending(*, clock=time.time):
    cursor = 0
    while True:
        with database.get_db() as conn:
            accounts = conn.execute(
                "SELECT a.* FROM accounts a JOIN panels p ON p.id=a.panel_id "
                "WHERE a.id>? AND a.deleted_at IS NULL AND a.enable=1 AND p.lifecycle<>'maintenance' "
                "ORDER BY a.id LIMIT 50", (cursor,),
            ).fetchall()
        if not accounts:
            return
        for account in accounts:
            cursor = account["id"]
            try:
                _read_and_stage(account, clock)
            except Exception as error:
                logger.warning("Usage observation for account %s unavailable: %s", cursor, type(error).__name__)


def _read_and_stage(account, clock):
    with database.get_db() as conn:
        version = _version(conn, account)
    adapter = database.get_panel_adapter_for_account(account["id"])
    lookup = _run(adapter.get_client(account["email"]))
    client = lookup.client
    now = int(clock())
    if (lookup.state != "found" or not isinstance(client, CanonicalClient)
            or type(client.observed_at) is not int or not now-300 <= client.observed_at <= now
            or client.enabled is not True):
        return
    effect = client_effect(client, account_id=account["id"], panel_id=account["panel_id"], identifier=account["email"])
    if effect is None or "quota_bytes" not in effect or "used_bytes" not in effect or client.quota_mode != "finite":
        return
    snapshot = dict(
        account_id=account["id"], validated=True, latest=True, state="available",
        observed_at=client.observed_at, quota_mode="finite", quota_bytes=client.quota_bytes,
        used_bytes=client.used_bytes, expiry_version=f"{version}:{client.quota_bytes}:{client.expires_at}",
    )
    with database.get_db() as conn, _atomic(conn):
        fresh = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account["id"],)).fetchone()
        if fresh is None or _version(conn, fresh) != version or not fresh["enable"]:
            return
        plan_expiry_notifications(conn, [snapshot], now=now, include_expiry=False, allow_transaction=True)


def notice_account(conn, claim):
    if claim["purpose"] != "usage_notice" or claim["resource_type"] != "account" or claim["thread_id"] is not None:
        return None
    account = conn.execute(
        "SELECT a.* FROM accounts a JOIN bot_registry b ON b.bot_id=? AND b.status='active' "
        "JOIN bot_users u ON u.telegram_id=? AND u.is_blocked=0 "
        "WHERE a.id=? AND a.deleted_at IS NULL AND a.enable=1 "
        "AND ((a.seller_key='root' AND b.is_primary=1 AND b.rep_id IS NULL) "
        "OR (a.seller_key='rep:'||b.rep_id AND b.is_primary=0))",
        (claim["bot_id"], claim["chat_id"], claim["resource_id"]),
    ).fetchone()
    if account is None:
        return None
    parts = claim["event_key"].split(":")
    if len(parts) != 7 or parts[:3] != ["account", str(account["id"]), "usage"] or parts[4] != _version(conn, account):
        return None
    actor = _actor({"actor_tg_id": claim["chat_id"]})
    return account if _authorize_row(conn, actor, account, "view_config") else None
