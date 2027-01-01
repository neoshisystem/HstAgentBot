"""Exercise expiry planning, writer recovery and per-bot transport offline."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import database
import expiry_delivery
import scheduler_service
from test_callback_confirmations import BOT, OWNER, _select, db
from test_paid_renewal_worker import panel

NOW = 1_800_000_000


def _ready():
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET expiry_time=?,enable=1 WHERE id=303", ((NOW+86400)*1000,))


def _plan(now=NOW, limit=50):
    with database.get_db() as conn:
        return scheduler_service.due_expiry_warnings(conn, now=now, limit=limit)


def _stage(warning, now=NOW):
    with database.get_db() as conn:
        return expiry_delivery.stage_warning(conn, warning, now=now)


def _bot():
    return SimpleNamespace(id=BOT, token="offline-telegram-token",
                           send_message=AsyncMock(return_value=SimpleNamespace(message_id=71)))


def _deliver(bot, now):
    asyncio.run(expiry_delivery.deliver_pending(bot, clock=lambda: now))


def test_expiry_plan_recovers_and_late_owner_cannot_stage(panel):
    _ready()
    first, = _plan()
    assert _plan(NOW+299) == []
    recovered, = _plan(NOW+300)
    assert recovered["lease_token"] != first["lease_token"]
    assert not _stage(first, NOW+300)
    assert _stage(recovered, NOW+300)
    assert _plan(NOW+601) == []
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1


def test_failed_enqueue_rolls_back_and_recovers_with_full_next_page(panel):
    _ready()
    with database.get_db() as conn:
        for account_id in range(304, 357):
            conn.execute(
                "INSERT INTO accounts(id,account_code,email,owner_tg_id,seller_key,enable,expiry_time) "
                "VALUES(?,?,?,?,'root',1,?)",
                (account_id, f"fixture-{account_id}", f"{account_id}@example.invalid", OWNER, (NOW+86400)*1000))
        conn.execute("CREATE TRIGGER fail_expiry BEFORE INSERT ON delivery_outbox "
                     "BEGIN SELECT RAISE(ABORT,'expiry fault'); END")
    first = _plan(limit=50)
    assert len(first) == 50
    with pytest.raises(Exception, match="expiry fault"):
        _stage(first[0])
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?", (first[0]["job_key"],))[0] == "running"
    second = _plan(limit=50)
    assert len(second) == 4
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_expiry")
    for warning in second:
        assert _stage(warning)
    recovered = _plan(NOW+300, limit=50)
    assert len(recovered) == 50
    for warning in recovered:
        assert _stage(warning, NOW+300)
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 54


@pytest.mark.parametrize("timeout", [False, True])
def test_expiry_sender_records_ack_or_ambiguity_and_never_resends(panel, monkeypatch, timeout):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    _ready()
    assert _stage(_plan()[0])
    wrong = _bot()
    wrong.id = 9010
    _deliver(wrong, NOW)
    wrong.send_message.assert_not_awaited()
    bot = _bot()
    if timeout:
        bot.send_message.side_effect = TimeoutError("fixture lost response")
    _deliver(bot, NOW)
    _deliver(bot, NOW+200)
    bot.send_message.assert_awaited_once()
    expected = ("delivery_unknown", None) if timeout else ("sent", 71)
    assert tuple(_select("SELECT state,message_id FROM delivery_outbox")) == expected


def test_renewed_or_reassigned_account_blocks_the_pending_warning(panel):
    _ready()
    assert _stage(_plan()[0])
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET expiry_time=expiry_time+86400000 WHERE id=303")
    bot = _bot()
    _deliver(bot, NOW)
    bot.send_message.assert_not_awaited()
    assert _select("SELECT state FROM delivery_outbox")[0] == "delivery_blocked"


def test_period_recovery_fences_the_old_report_completion(db):
    with database.get_db() as conn:
        first = scheduler_service.claim_period_job(conn, kind="reportnight", target="root", period="day",
                                                   due_at=100, now=100, lease_seconds=30)
        assert scheduler_service.claim_period_job(conn, kind="reportnight", target="root", period="day",
                                                  due_at=100, now=129, lease_seconds=30) is None
        recovered = scheduler_service.claim_period_job(conn, kind="reportnight", target="root", period="day",
                                                       due_at=100, now=130, lease_seconds=30)
        assert recovered["lease_token"] != first["lease_token"]
        changed = conn.execute("UPDATE scheduled_jobs SET state='complete' WHERE job_key=? AND lease_token=?",
                               (first["job_key"], first["lease_token"]))
        assert changed.rowcount == 0


def test_watchdog_entry_stages_warning_without_direct_send(panel):
    import rep_bot
    _ready()
    bot = _bot()
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=0.5 WHERE key='critical_audit_days'")
    assert asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=bot), now=NOW))["expiry_warnings"] == 0
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=1 WHERE key='critical_audit_days'")
    result = asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=bot), now=NOW))
    assert result["expiry_warnings"] == 1
    bot.send_message.assert_not_awaited()
    assert _select("SELECT state FROM delivery_outbox")[0] == "pending"
    _deliver(bot, NOW)
    bot.send_message.assert_awaited_once()


def test_expiry_for_rep_without_dedicated_bot(panel, monkeypatch):
    monkeypatch.setattr("outbox_worker._LAST_SEND", {})
    _ready()
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
    assert _stage(_plan()[0])
    assert _select("SELECT bot_id FROM delivery_outbox")[0] == BOT
    bot = _bot()
    _deliver(bot, NOW)
    bot.send_message.assert_awaited_once()


@pytest.mark.parametrize("matching", [True, False])
def test_stale_expiry_evidence_waits_for_same_day_refresh(panel, monkeypatch, matching):
    import json
    from usage_monitor import telemetry_binding
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    _ready()
    assert _stage(_plan()[0])
    with database.get_db() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE id=303").fetchone()
        binding = telemetry_binding(account)
        state = dict(time_mode="dated", quota_mode="finite", quota_bytes=1000000000,
                     used_bytes=0, expires_at=NOW+86400, enabled=True)
        conn.execute("INSERT INTO service_telemetry(account_id,binding,observed_at,state_json) VALUES(?,?,?,?)",
                     (303, binding, NOW-301, json.dumps(state)))
    bot = _bot()
    _deliver(bot, NOW)
    bot.send_message.assert_not_awaited()
    assert _select("SELECT state FROM delivery_outbox")[0] == "pending"
    with database.get_db() as conn:
        conn.execute("UPDATE service_telemetry SET observed_at=?,binding=? WHERE account_id=303",
                     (NOW+30, binding if matching else "different"))
    _deliver(bot, NOW+30)
    _deliver(bot, NOW+60)
    if matching:
        bot.send_message.assert_awaited_once()
        assert _select("SELECT state FROM delivery_outbox")[0] == "sent"
    else:
        bot.send_message.assert_not_awaited()
        assert _select("SELECT state FROM delivery_outbox")[0] == "delivery_blocked"
