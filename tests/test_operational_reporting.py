"""Exercise report planning, accounting snapshots and registered-bot delivery."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import database
import expiry_delivery
import operational_reporting as reports
from crypto_store import decrypt_secret
import json
from test_callback_confirmations import BOT, ROOT, _select, db
from test_paid_renewal_worker import panel
from scheduler_service import tehran_period

NOW = 1_800_000_000


@pytest.fixture
def reporting(panel):
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=? WHERE key='admin_telegram_id'", (str(ROOT),))
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(99,'Fixture')")
        conn.execute("INSERT INTO digital_products(id,product_code,category_id,title,delivery_type,rep_price,user_price,"
                     "stock_warning_threshold,is_active) VALUES(919,'low-fixture',99,'Fixture product','auto_inventory',1,1,3,1)")
    return panel


def _run(now=NOW):
    reports.process_pending(clock=lambda: now)


def _snapshot():
    row = _select("SELECT result_json FROM scheduled_jobs WHERE kind='reportnight'")
    return json.loads(decrypt_secret(json.loads(row[0])["report_cipher"], "hstagent/columns/v1"))


def _bot():
    return SimpleNamespace(id=BOT, token="offline-telegram-token",
                           send_message=AsyncMock(return_value=SimpleNamespace(message_id=88)))


def _send(bot, now=NOW):
    asyncio.run(expiry_delivery.deliver_pending(bot, clock=lambda: now))


def test_nightly_and_stock_are_once_per_period_and_read_only(reporting):
    with database.get_db() as conn:
        conn.execute("UPDATE user_wallets SET balance_toman=123 WHERE user_id=101")
        ledger_before = [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger")]
    _run()
    _run()
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='operational_report'")[0] == 2
    result = _snapshot()
    _, start, _ = tehran_period(NOW)
    period, prior_start, prior_end = tehran_period(start-1)
    assert result["period"] == period
    assert result["metrics"]["period_utc"] == {"start": prior_start, "end": prior_end}
    assert result["reconciliation"]["mutated"] is False
    assert result["reconciliation"]["state"] == "alert"
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=101")[0] == 123
    with database.get_db() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger")] == ledger_before


def test_two_planners_create_one_job_and_one_notice_per_event(reporting):
    barrier = Barrier(2)
    def worker():
        barrier.wait(timeout=3)
        _run()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker(), range(2)))
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE state='complete'")[0] == 2
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 2


@pytest.mark.parametrize("failure_at", ["enqueue", "complete"])
def test_enqueue_failure_recovers_from_the_same_period(reporting, failure_at):
    with database.get_db() as conn:
        trigger = (
            "BEFORE INSERT ON delivery_outbox WHEN NEW.purpose='operational_report'"
            if failure_at == "enqueue" else
            "BEFORE UPDATE ON scheduled_jobs WHEN NEW.state='complete'"
        )
        conn.execute("CREATE TRIGGER fail_report " + trigger + " BEGIN SELECT RAISE(ABORT,'fixture outbox'); END")
    _run()
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE state='running'")[0] == 2
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_report")
    _run(NOW+299)
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    _run(NOW+300)
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 2
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE state='complete'")[0] == 2


@pytest.mark.parametrize("timeout", [False, True])
def test_report_delivery_uses_root_dm_and_never_replays_unknown(reporting, monkeypatch, timeout):
    _run()
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    bot = _bot()
    if timeout:
        bot.send_message.side_effect = TimeoutError
    wrong = _bot()
    wrong.id = 9003
    _send(wrong)
    wrong.send_message.assert_not_awaited()
    _send(bot)
    _send(bot, NOW+100)
    assert bot.send_message.await_count == 2
    assert all(call.kwargs["chat_id"] == ROOT for call in bot.send_message.await_args_list)
    expected = "delivery_unknown" if timeout else "sent"
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state=?", (expected,))[0] == 2


def test_root_destination_change_blocks_old_delivery(reporting):
    _run()
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value='998' WHERE key='admin_telegram_id'")
    bot = _bot()
    _send(bot)
    bot.send_message.assert_not_awaited()
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state='delivery_blocked'")[0] == 2


def test_restock_before_delivery_blocks_the_low_stock_alert(reporting):
    _run()
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET is_active=0 WHERE id=919")
    bot = _bot()
    _send(bot)
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state='delivery_blocked'")[0] == 1


def test_tehran_midnight_selects_the_newly_completed_day(reporting):
    _, start, end = tehran_period(NOW)
    _run(end-1)
    _run(end)
    with database.get_db() as conn:
        keys = [row[0] for row in conn.execute("SELECT job_key FROM scheduled_jobs WHERE kind='reportnight'")]
    assert len(keys) == 2
    assert "reportnight:root:" + tehran_period(start-1)[0] in keys
    assert "reportnight:root:" + tehran_period(start)[0] in keys


def test_report_ack_failure_is_not_resent_after_restart(reporting, monkeypatch):
    _run()
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_ack BEFORE UPDATE ON delivery_outbox WHEN NEW.state='sent' "
                     "BEGIN SELECT RAISE(ABORT,'fixture ack'); END")
    bot = _bot()
    with pytest.raises(Exception, match="fixture ack"):
        _send(bot)
    assert bot.send_message.await_count == 1
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_ack")
    _send(bot, NOW+60)
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE state='delivery_unknown'")[0] == 1
    assert bot.send_message.await_count == 2
    _send(bot, NOW+120)
    assert bot.send_message.await_count == 2


def test_operational_worker_runs_the_planner(reporting, monkeypatch):
    import rep_bot

    async def end_cycle(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(rep_bot.asyncio, "sleep", end_cycle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rep_bot.operational_report_worker())
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='operational_report'")[0] == 2


def test_unfinished_report_recovers_after_crossing_a_tehran_day(reporting):
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_report BEFORE INSERT ON delivery_outbox "
                     "BEGIN SELECT RAISE(ABORT,'fixture interruption'); END")
    _run()
    old_job = _select("SELECT job_key FROM scheduled_jobs WHERE kind='reportnight'")[0]
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_report")
    _run(NOW+86400)
    assert _select("SELECT state FROM scheduled_jobs WHERE job_key=?", (old_job,))[0] == "complete"
    assert _select("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='reportnight' AND state='complete'")[0] == 2
