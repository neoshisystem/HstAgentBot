"""Read bounded pages of panel accounts and stage verified usage alerts."""
import hashlib
import json
import logging
import time

import database
from access_service import _actor, _authorize_row
from internal_panel_compat import _run
from notification_service import notification_bot, plan_expiry_notifications
from outbox_service import _atomic
from panel_adapters.models import CanonicalClient
from panel_effects import account_binding, client_effect

logger = logging.getLogger(__name__)


def _version(conn, account):
    values = [account[key] for key in ("id", "owner_tg_id", "seller_key", "revision", "acl_revision", "expiry_time")]
    values.append(account_binding(conn, account["id"], account["panel_id"]))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def telemetry_binding(account):
    fields = ("id","panel_id","email","revision","acl_revision","owner_tg_id","seller_key","rep_id")
    return hashlib.sha256(json.dumps([account[k] for k in fields]).encode()).hexdigest()


def record_read(account, client, now):
    """Cache only public effect scalars, never the raw client or sync membership."""
    import sqlite3
    if not all(k in account.keys() for k in ("id","panel_id","email","revision","acl_revision","owner_tg_id","seller_key","rep_id")):
        return
    effect = client_effect(client, account_id=account["id"], panel_id=account["panel_id"],
                           identifier=account["email"])
    stamp = getattr(client, "observed_at", None)
    if not effect or type(stamp) is not int or not now-300 <= stamp <= now:
        effect, stamp = {}, now
    state = {k:effect.get(k) for k in ("time_mode","quota_mode","quota_bytes","used_bytes","expires_at","enabled")}
    state["account_revision"] = account["revision"]
    try:
        with database.get_db() as conn, _atomic(conn):
            fresh = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",(account["id"],)).fetchone()
            binding = telemetry_binding(account)
            if fresh and binding == telemetry_binding(fresh):
                conn.execute("""INSERT INTO service_telemetry VALUES(?,?,?,?)
                    ON CONFLICT(account_id) DO UPDATE SET observed_at=excluded.observed_at,
                    binding=excluded.binding,state_json=excluded.state_json
                    WHERE excluded.observed_at>=service_telemetry.observed_at""",
                    (account["id"], stamp, binding, json.dumps(state)))
    except sqlite3.Error as exc:
        logger.warning("Telemetry unavailable: %s", type(exc).__name__)


def unsettled(conn, account):
    from reservation_service import pending
    return pending(conn, account) or conn.execute(
        "SELECT 1 FROM panel_operations WHERE account_id=? AND state IN "
        "('prepared','dispatching','needs_reconciliation') LIMIT 1", (account["id"],)).fetchone()


def exhaustion(effect, now):
    if not effect or type(effect.get("enabled")) is not bool:
        return None
    mode, quota = effect.get("time_mode"), effect.get("quota_mode")
    if mode not in ("dated","unlimited") or quota not in ("finite","unlimited"):
        return None
    if quota == "finite" and type(effect.get("used_bytes")) is not int:
        return None
    volume = quota == "finite" and effect["used_bytes"] >= effect["quota_bytes"]
    expired = mode == "dated" and effect["expires_at"] <= now
    return "both" if expired and volume else "time" if expired else "volume" if volume else None


def end_event(conn, account, now):
    """Recompute from the latest bound observation at enqueue and again before delivery."""
    if not account["owner_tg_id"] or unsettled(conn,account):
        return None
    row = conn.execute("SELECT * FROM service_telemetry WHERE account_id=?", (account["id"],)).fetchone()
    if not row or row["binding"] != telemetry_binding(account) or not now-300 <= row["observed_at"] <= now:
        return None
    effect = json.loads(row["state_json"])
    reason = exhaustion(effect,row["observed_at"])
    if not reason:
        return None
    cycle = conn.execute("SELECT operation_id FROM panel_operations WHERE account_id=? AND state='succeeded' "
                         "AND kind IN ('vpn_buy','vpn_renew','vpn_addon','renew_client') "
                         "ORDER BY created_at DESC,operation_id DESC LIMIT 1", (account["id"],)).fetchone()
    fields = [account["id"],account["panel_id"],account["owner_tg_id"],account["seller_key"],
              cycle[0] if cycle else None,effect["quota_bytes"],effect["expires_at"]]
    return "ended:"+reason+":"+hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def end_recipients(conn, account, bot_id):
    from account_card_service import owned_purchase
    owner = account["owner_tg_id"]
    if not owner:
        return set()
    recipients = {owner}
    order = owned_purchase(conn, bot_id, account["id"], owner)
    if order and order["actor_tg_id"] != owner:
        buyer = order["actor_tg_id"]
        if _authorize_row(conn, _actor({"actor_tg_id":buyer}), account, "view_config"):
            recipients.add(buyer)
    return recipients


def stage_end(conn, account, now):
    from outbox_service import enqueue_delivery
    key = end_event(conn, account, now)
    if not key:
        return
    bot = notification_bot(conn, account["seller_key"])
    if bot is not None:
        for recipient in end_recipients(conn, account, bot["bot_id"]):
            enqueue_delivery(conn,event_key=key,bot_id=bot["bot_id"],chat_id=recipient,
                             thread_id=None,purpose="usage_notice",resource_type="account",resource_id=str(account["id"]))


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
    try:
        lookup = _run(adapter.get_client(account["email"]))
    except Exception:
        record_read(account, None, int(clock()))
        raise
    client = lookup.client
    now = int(clock())
    record_read(account, client if lookup.state == "found" else None, now)
    if (lookup.state != "found" or not isinstance(client, CanonicalClient)
            or type(client.observed_at) is not int or not now-300 <= client.observed_at <= now
            or type(client.enabled) is not bool):
        return
    effect = client_effect(client, account_id=account["id"], panel_id=account["panel_id"], identifier=account["email"])
    if exhaustion(effect, now):
        with database.get_db() as conn, _atomic(conn):
            fresh = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account["id"],)).fetchone()
            if fresh and _version(conn, fresh) == version:
                stage_end(conn, fresh, now)
        return
    if not client.enabled or not effect or effect.get("time_mode") not in ("dated","unlimited"):
        return
    if "quota_bytes" not in effect or "used_bytes" not in effect or client.quota_mode != "finite":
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
        if unsettled(conn, fresh):
            return
        plan_expiry_notifications(conn, [snapshot], now=now, include_expiry=False, allow_transaction=True)


def notice_account(conn, claim):
    if claim["purpose"] != "usage_notice" or claim["resource_type"] != "account" or claim["thread_id"] is not None:
        return None
    account = conn.execute(
        "SELECT a.* FROM accounts a "
        "JOIN bot_users u ON u.telegram_id=? AND u.is_blocked=0 "
        "WHERE a.id=? AND a.deleted_at IS NULL AND a.enable=1",
        (claim["chat_id"], claim["resource_id"]),
    ).fetchone()
    if account is None:
        return None
    bot = notification_bot(conn, account["seller_key"])
    if bot is None or bot["bot_id"] != claim["bot_id"]:
        return None
    if unsettled(conn, account):
        return None
    if claim["event_key"].startswith("ended:"):
        return account if (claim["chat_id"] in end_recipients(conn, account, claim["bot_id"]) and
                           claim["event_key"] == end_event(conn, account, int(time.time()))) else None
    row = conn.execute("SELECT * FROM service_telemetry WHERE account_id=?", (account["id"],)).fetchone()
    if not row or row["binding"] != telemetry_binding(account) or not int(time.time())-300 <= row["observed_at"] <= int(time.time()):
        return None
    state = json.loads(row["state_json"])
    from notification_service import _setting
    threshold = _setting(conn, "critical_audit_gb")
    if (threshold is None or state["enabled"] is not True or state["quota_mode"] != "finite"
            or type(state["used_bytes"]) is not int or state["time_mode"] not in ("dated","unlimited")
            or not 0 < state["quota_bytes"]-state["used_bytes"] <= threshold*1024**3
            or exhaustion(state,int(time.time()))):
        return None
    parts = claim["event_key"].split(":")
    if len(parts) != 7 or parts[:3] != ["account", str(account["id"]), "usage"] or parts[4] != _version(conn, account):
        return None
    actor = _actor({"actor_tg_id": claim["chat_id"]})
    return account if _authorize_row(conn, actor, account, "view_config") else None
