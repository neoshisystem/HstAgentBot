"""Exercise terminal panel notices through the production per-bot consumer."""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, RetryAfter

import database
from checkout_ui import display_reference
import paid_renewal_delivery
from crypto_store import encrypt_secret
from panel_adapters.base import MutationResult
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, _select, db
from test_paid_renewal_worker import _approve, panel
from test_panel_compat_recovery import OPERATION, _dispatch, _prepare


def _bot(bot_id=BOT, token="offline-telegram-token", *, response=207):
    send = AsyncMock(return_value=SimpleNamespace(message_id=response))
    return SimpleNamespace(id=bot_id, token=token, send_message=send)


def _success():
    assert _dispatch(MutationResult("success", expected_effect={"enabled": False}))["operation_state"] == "succeeded"


def _run(bot, now=100):
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))


def _delivery():
    return tuple(_select("SELECT state,attempts,message_id,last_error_code FROM delivery_outbox"))


@pytest.fixture(autouse=True)
def _rate_budget(monkeypatch):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)


def test_legacy_operation_is_delivered_only_by_its_seller_bot(panel):
    token = "offline-secondary-token"
    _prepare({"enabled": False})
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202,token_cipher=? WHERE bot_id=?",
                     (encrypt_secret(token, "hstagent/columns/v1"), OTHER_BOT))
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
        conn.execute("UPDATE panel_operations SET bot_id=? WHERE operation_id=?", (OTHER_BOT, OPERATION))
    _success()
    primary, seller = _bot(), _bot(OTHER_BOT, token)
    _run(primary)
    assert _delivery() == ("pending", 0, None, None)
    _run(seller)
    _run(seller, 200)
    primary.send_message.assert_not_awaited()
    seller.send_message.assert_awaited_once_with(chat_id=OWNER, text="عملیات حساب با موفقیت انجام شد.")
    assert _delivery() == ("sent", 1, 207, None)


def test_legacy_paid_order_notice_does_not_depend_on_key_prefix_or_adapter_kind(panel):
    _, now = _approve()
    _prepare({"enabled": False})
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    with database.get_db() as conn:
        conn.execute("UPDATE panel_operations SET order_id=?,kind='renew' WHERE operation_id=?",
                     (order_id, OPERATION))
    _success()
    bot = _bot()
    _run(bot, now)
    bot.send_message.assert_awaited_once_with(chat_id=OWNER, text=f"تمدید سفارش {display_reference('S', order_id)} تکمیل شد.")
    assert _delivery() == ("sent", 1, 207, None)


@pytest.mark.parametrize("edit", [
    "UPDATE delivery_outbox SET chat_id=102",
    "UPDATE delivery_outbox SET thread_id=8",
    "UPDATE delivery_outbox SET event_key=event_key||':different'",
    "UPDATE bot_users SET is_blocked=1 WHERE telegram_id=101",
    "UPDATE accounts SET owner_tg_id=102 WHERE id=303",
    "UPDATE accounts SET seller_key='rep:202' WHERE id=303",
])
def test_legacy_notice_rechecks_private_route_and_fresh_scope(panel, edit):
    _prepare({"enabled": False})
    _success()
    with database.get_db() as conn:
        conn.execute(edit)
    bot = _bot()
    _run(bot)
    bot.send_message.assert_not_awaited()
    assert _delivery() == ("delivery_blocked", 1, None, "acl_revoked")


def test_acknowledgement_transaction_failure_expires_without_resending(panel):
    _prepare({"enabled": False})
    _success()
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER stop_ack BEFORE UPDATE ON delivery_outbox WHEN NEW.state='sent' "
            "BEGIN SELECT RAISE(ABORT,'fixture acknowledgement failure'); END"
        )
    bot = _bot()
    with pytest.raises(sqlite3.IntegrityError, match="fixture acknowledgement"):
        _run(bot)
    assert _delivery() == ("sending", 1, None, None)
    _run(bot, 159)
    _run(bot, 160)
    _run(bot, 220)
    bot.send_message.assert_awaited_once()
    assert _delivery() == ("delivery_unknown", 1, None, "lease_expired")
    assert _select("SELECT state FROM panel_operations")[0] == "succeeded"


def test_late_acknowledgement_does_not_override_expired_lease(panel):
    _prepare({"enabled": False})
    _success()
    bot = _bot()
    now = 100

    async def finish_late(**kwargs):
        nonlocal now
        now = 160
        return SimpleNamespace(message_id=207)

    bot.send_message.side_effect = finish_late
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))
    bot.send_message.assert_awaited_once()
    assert _delivery() == ("delivery_unknown", 1, None, "lease_expired")


def test_two_notice_workers_cannot_both_send_the_same_result(panel):
    _prepare({"enabled": False})
    _success()
    bot = _bot()

    async def race():
        started, release = asyncio.Event(), asyncio.Event()

        async def send(**kwargs):
            started.set()
            await release.wait()
            return SimpleNamespace(message_id=207)

        bot.send_message.side_effect = send
        delivery = paid_renewal_delivery.deliver_pending
        first = asyncio.create_task(delivery(bot, clock=lambda: 100))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            await delivery(bot, clock=lambda: 101)
        finally:
            release.set()
            await first

    asyncio.run(race())
    bot.send_message.assert_awaited_once()
    assert _delivery() == ("sent", 1, 207, None)


def test_explicit_telegram_rate_limit_can_retry_then_forbidden_is_terminal(panel):
    _prepare({"enabled": False})
    failure = MutationResult("definite_failure", {"network_call_made": False})
    assert _dispatch(failure)["operation_state"] == "definite_failure"
    bot = _bot()
    bot.send_message.side_effect = [RetryAfter(7), Forbidden("fixture blocked recipient")]
    _run(bot)
    assert _delivery() == ("pending", 1, None, "telegram_rate_limited")
    assert _select("SELECT next_attempt_at FROM delivery_outbox")[0] == 107
    _run(bot, 106)
    _run(bot, 107)
    _run(bot, 300)
    assert _delivery() == ("delivery_blocked", 2, None, "telegram_forbidden")
    assert bot.send_message.await_count == 2
