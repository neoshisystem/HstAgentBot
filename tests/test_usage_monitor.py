"""Verify usage monitoring against real adapter normalization and offline Telegram."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import database
import expiry_delivery
import usage_monitor
from internal_panel_compat import _run
from panel_adapters.base import LookupResult
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, _select, db
from test_paid_renewal_worker import panel


def _low(panel):
    panel.client["totalGB"] = 5 * 1024**3
    panel.client["traffic"] = {"up": 0, "down": 4*1024**3}


def _bot(bot_id=BOT, token="offline-telegram-token"):
    return SimpleNamespace(id=bot_id, token=token, send_message=AsyncMock(return_value=SimpleNamespace(message_id=93)))


def _send(bot, now=1_800_000_000):
    asyncio.run(expiry_delivery.deliver_pending(bot, clock=lambda: now))


def test_real_adapter_units_deduplication_and_seller_bot_delivery(panel, monkeypatch):
    _low(panel)
    token = "offline-usage-seller-token"
    from crypto_store import encrypt_secret
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
        conn.execute("UPDATE bot_registry SET rep_id=202,token_cipher=? WHERE bot_id=?",
                     (encrypt_secret(token, "hstagent/columns/v1"), OTHER_BOT))
    usage_monitor.process_pending()
    usage_monitor.process_pending()
    assert tuple(_select("SELECT COUNT(*),bot_id,chat_id,purpose FROM delivery_outbox")) == (
        1, OTHER_BOT, OWNER, "usage_notice",
    )
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    primary, seller = _bot(), _bot(OTHER_BOT, token)
    _send(primary)
    primary.send_message.assert_not_awaited()
    _send(seller)
    _send(seller)
    seller.send_message.assert_awaited_once()
    assert _select("SELECT state FROM delivery_outbox")[0] == "sent"


@pytest.mark.parametrize("difference", ["unavailable", "quota", "used", "panel", "account", "email", "stale", "future", "renewed"])
def test_uncertain_or_wrong_snapshot_cannot_queue(panel, monkeypatch, difference):
    _low(panel)
    adapter = database.get_panel_adapter_for_account(303)
    client = _run(adapter.get_client(panel.client["email"])).client
    if difference == "quota":
        client = replace(client, quota_mode="unknown", quota_bytes=None)
    elif difference == "used":
        client = replace(client, used_bytes=None)
    elif difference == "panel":
        client = replace(client, ref=(303, 8, client.ref[2]))
    elif difference == "account":
        client = replace(client, ref=(304, 9, client.ref[2]))
    elif difference == "email":
        client = replace(client, ref=(303, 9, "other@example.invalid"))
    elif difference == "stale":
        client = replace(client, observed_at=client.observed_at-301)
    elif difference == "future":
        client = replace(client, observed_at=client.observed_at+400)

    async def get_client(identifier):
        if difference == "renewed":
            with database.get_db() as conn:
                conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
        return LookupResult("unavailable") if difference == "unavailable" else LookupResult("found", client)

    monkeypatch.setattr(database, "get_panel_adapter_for_account", lambda _: SimpleNamespace(get_client=get_client))
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0


def test_pending_usage_notice_checks_revoked_grant_and_account_version(panel):
    _low(panel)
    with database.get_db() as conn:
        conn.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,created_at,granted_by_tg_id) "
                     "VALUES(303,102,'viewer',100,101)")
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 2
    with database.get_db() as conn:
        conn.execute("UPDATE account_access_grants SET revoked_at=101 WHERE grantee_tg_id=102")
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
    bot = _bot()
    _send(bot)
    bot.send_message.assert_not_awaited()
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state='delivery_blocked'")[0] == 2


def test_usage_timeout_does_not_resend(panel, monkeypatch):
    _low(panel)
    usage_monitor.process_pending()
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    bot = _bot()
    bot.send_message.side_effect = TimeoutError
    _send(bot)
    _send(bot, 1_800_000_100)
    bot.send_message.assert_awaited_once()
    assert _select("SELECT state FROM delivery_outbox")[0] == "delivery_unknown"


def test_threshold_is_applied_in_gib_and_new_quota_creates_a_new_event(panel):
    _low(panel)
    panel.client["traffic"]["down"] = 2 * 1024**3
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    panel.client["traffic"]["down"] = 3 * 1024**3
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1
    panel.client["totalGB"] = 6 * 1024**3
    panel.client["traffic"]["down"] = 4 * 1024**3
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 2


def test_periodic_watchdog_calls_usage_monitor(panel, monkeypatch):
    import rep_bot
    _low(panel)
    monkeypatch.setattr(rep_bot, "_watchdog_cycle", AsyncMock())

    async def stop_after_cycle(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(rep_bot.asyncio, "sleep", stop_after_cycle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rep_bot.watchdog_worker(SimpleNamespace(bot=_bot())))
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='usage_notice'")[0] == 1


@pytest.mark.parametrize("reason", ["time","volume","both"])
def test_verified_end_once(panel, reason, monkeypatch):
    monkeypatch.setattr("outbox_worker._LAST_SEND", {})
    import time
    _low(panel)
    if reason != "time":
        panel.client["traffic"]["down"] = 5*1024**3
    if reason != "volume":
        panel.client["expiryTime"] = (int(time.time())-60)*1000
    before = tuple(_select("SELECT revision,owner_tg_id,deleted_at FROM accounts WHERE id=303"))
    for _ in range(2):
        usage_monitor.process_pending()
    assert tuple(_select("SELECT revision,owner_tg_id,deleted_at FROM accounts WHERE id=303")) == before
    assert not _select("SELECT COUNT(*) FROM account_sync_observations WHERE account_id=303")[0]
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1
    assert _select("SELECT event_key FROM delivery_outbox")[0].startswith("ended:"+reason+":")
    bot = _bot()
    _send(bot)
    _send(bot)
    bot.send_message.assert_awaited_once()
    assert "پایان رسید" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.parametrize("change", ["pending", "unavailable", "revision"])
def test_stop_obsolete_end_before_delivery(panel, monkeypatch, change):
    import time
    monkeypatch.setattr("outbox_worker._LAST_SEND", {})
    _low(panel)
    panel.client["traffic"]["down"] = 5*1024**3
    usage_monitor.process_pending()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1
    with database.get_db() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE id=303").fetchone()
        if change == "pending":
            conn.execute("INSERT INTO reserved_packages(account_id,account_code,email,plan_code,plan_name,gb,days,charge_amount,actor_id) "
                         "VALUES(303,?,?,'test','Test',5,30,0,?)",(account["account_code"], account["email"],OWNER))
        if change == "revision":
            conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
    if change == "unavailable":
        usage_monitor.record_read(account, None, int(time.time()))
    bot = _bot()
    _send(bot)
    bot.send_message.assert_not_awaited()


def test_critical_values_and_bound_hint(panel):
    import account_card_service
    for key in ("critical_audit_days","critical_audit_gb"):
        for value in ("NaN","Infinity",-1,"bad"):
            with pytest.raises(ValueError):
                database.set_setting(key,value)
    _low(panel)
    usage_monitor.process_pending()
    with database.get_db() as conn:
        account = dict(conn.execute("SELECT * FROM accounts WHERE id=303").fetchone())
    assert account_card_service.service_filter([account],"critical",None)[0]
    assert not account_card_service.service_filter([dict(account,revision=account["revision"]+1)],"critical",None)[0]

@pytest.mark.parametrize("ended", [False, True])
def test_rep_without_dedicated_bot_routes_to_primary(panel, monkeypatch, ended):
    monkeypatch.setattr("outbox_worker._LAST_SEND", {})
    _low(panel)
    if ended:
        panel.client["traffic"]["down"] = 5*1024**3
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
    usage_monitor.process_pending()
    usage_monitor.process_pending()
    assert tuple(_select("SELECT COUNT(*),bot_id,chat_id FROM delivery_outbox")) == (1, BOT, OWNER)
    primary = _bot()
    _send(primary)
    _send(primary)
    primary.send_message.assert_awaited_once()
    assert _select("SELECT state FROM delivery_outbox")[0] == "sent"
