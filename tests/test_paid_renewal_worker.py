"""Exercise a paid card renewal from Telegram through the real XUI adapter."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace

import pytest

import database
import paid_renewal
import paid_renewal_delivery
from confirmation_service import create_confirmation
from crypto_store import encrypt_secret
from payment_service import ReviewConflict, approve_order_receipt, submit_receipt
from test_account_rotation_worker import Panel, ProcessInterrupted
from test_callback_confirmations import BOT, OWNER, ROOT, _button, _press, _select, db


class RenewalPanel(Panel):
    resets = 0
    interrupt_reset = False

    async def request(self, method, url, **kwargs):
        if method == "POST" and "/clients/resetTraffic/" in url:
            self.resets += 1
            self.client["traffic"] = {"up": 0, "down": 0}
            if self.interrupt_reset:
                raise ProcessInterrupted
            return self._response(None)
        if method == "GET" and "/clients/traffic/" in url:
            return self._response(dict(self.client["traffic"]))
        return await super().request(method, url, **kwargs)


@pytest.fixture
def panel(db, monkeypatch):
    transport = RenewalPanel()
    transport.client["expiryTime"] = (int(time.time()) + 5 * 86400) * 1000
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'admin')", (ROOT,))
        conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?",
                     (encrypt_secret("offline-telegram-token", "hstagent/columns/v1"), BOT))
        conn.execute(
            "INSERT INTO panels(id,panel_code,name,panel_type,raw_url,auth_cipher) "
            "VALUES(9,'fixture','Fixture','3x-ui','https://p.example.invalid/panel/api-docs',?)",
            (encrypt_secret("synthetic-panel-bearer", "hstagent/columns/v1"),),
        )
        conn.execute("UPDATE accounts SET panel_id=9 WHERE id=303")
        conn.execute(
            "INSERT INTO bank_cards(id,merchant_key,card_number_cipher,card_holder,bank_name,"
            "target_scope,priority,daily_limit_toman,is_active) "
            "VALUES(1,'root',?,'Fixture','Fixture','all',1,0,1)",
            (encrypt_secret("4111111111111111", "hstagent/columns/v1"),),
        )
    monkeypatch.setattr("requests.Session", lambda: transport)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    return transport


def _approve(*, change=None):
    preview = _press("v52:renew:303:20gb_30d")
    assert "پیش از تمدید" in preview.text and "پس از تمدید" in preview.text, preview.text
    card = _button(preview, "v52:pay:")
    _press(card)
    order = _select("SELECT o.*,q.spec_json FROM payment_orders o JOIN quotes q USING(quote_id)")
    attempt = _select("SELECT attempt_id FROM payment_attempts")
    now = int(time.time()) + 1
    with database.get_db() as conn:
        receipt = submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=BOT,
            amount_toman=order["amount_toman"], receipt_photo_id="offline-receipt", now=now,
        )
        conn.execute("BEGIN IMMEDIATE")
        nonce = create_confirmation(
            conn, actor_tg_id=ROOT, bot_id=BOT, action="receipt.approve", target_type="receipt",
            target_id=receipt["receipt_id"], expected_revision=1, payload={}, now=now,
        )
    args = {"receipt_id": receipt["receipt_id"], "reviewer_tg_id": ROOT, "bot_id": BOT,
            "nonce": nonce["nonce"], "now": now + 1}
    with database.get_db() as conn:
        assert approve_order_receipt(conn, **args)["status"] == "accepted"
    with database.get_db() as conn:
        with pytest.raises(ReviewConflict):
            approve_order_receipt(conn, **args)
    if change is not None:
        change()
    return json.loads(order["spec_json"])["spec"]["after"], now + 3600


def _state():
    return (
        _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0],
        _select("SELECT status FROM payment_orders")[0],
        _select("SELECT state FROM panel_operations")[0],
    )


def test_approved_card_order_uses_frozen_target_after_quote_ttl(panel):
    expected, now = _approve()
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert panel.writes == panel.resets == 0
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 0
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"
    assert tuple(_select("SELECT total_gb,expiry_time FROM accounts WHERE id=303")) == (
        expected["quota_bytes"] / 1024**3, expected["expires_at"] * 1000,
    )
    assert "completed" in _press("v52:orders").text


def test_successful_panel_write_survives_worker_interruption(panel):
    expected, now = _approve()
    panel.interrupt = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    paid_renewal.process_pending(clock=lambda: now + 120)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert panel.client["expiryTime"] == expected["expires_at"] * 1000


def test_database_failure_after_response_replays_finalizing_without_panel(panel):
    _, now = _approve()
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_notice BEFORE INSERT ON delivery_outbox WHEN NEW.purpose='panel_operation_result' "
            "BEGIN SELECT RAISE(ABORT,'interrupted finalization'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _select("SELECT lease_until FROM panel_operations")[0] is None
    assert _select("SELECT outcome FROM operation_attempts")[0] == "success"
    assert _select("SELECT revision FROM accounts WHERE id=303")[0] == 1
    before = (panel.reads, panel.writes, panel.resets)
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_notice")
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert (panel.reads, panel.writes, panel.resets) == before


def test_drift_before_write_keeps_approved_receipt_for_review(panel):
    def drift():
        panel.client["traffic"]["up"] += 1

    _, now = _approve(change=drift)
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("operator_review", "accepted", "needs_reconciliation")
    assert _select("SELECT outcome FROM operation_attempts")[0] == "definite_failure"
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert panel.writes == panel.resets == 0


@pytest.mark.parametrize("times_out", [False, True])
def test_notice_uses_matching_bot_and_is_never_resent_after_ambiguous_response(panel, monkeypatch, times_out):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    _, now = _approve()
    paid_renewal.process_pending(clock=lambda: now)
    messages = []

    async def send_message(*, chat_id, text):
        messages.append((chat_id, text))
        if times_out:
            raise TimeoutError
        return SimpleNamespace(message_id=73)

    bot = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send_message)
    another = SimpleNamespace(id=9010, token=bot.token, send_message=send_message)
    asyncio.run(paid_renewal_delivery.deliver_pending(another, clock=lambda: now))
    assert not messages
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now + 90))
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    assert messages == [(OWNER, f"تمدید سفارش {order_id} تکمیل شد.")]
    assert tuple(_select("SELECT state,message_id FROM delivery_outbox")) == (
        ("delivery_unknown", None) if times_out else ("sent", 73)
    )
    assert _state() == ("complete", "completed", "succeeded")


def test_competing_workers_dispatch_same_order_once(panel):
    _, now = _approve()
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [workers.submit(paid_renewal.process_pending, clock=lambda: now) for _ in range(2)]
        for task in tasks:
            task.result(timeout=5)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1


def test_interruption_after_only_the_reset_keeps_order_unresolved(panel):
    _, now = _approve()
    panel.interrupt_reset = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 120)
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.resets == 1 and panel.writes == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 0


def test_card_order_with_conflicting_wallet_hold_is_not_dispatched(panel):
    _, now = _approve()
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO financial_holds(hold_id,order_id,source_key,amount_toman,state,created_at,expires_at) "
            "SELECT 'conflicting',order_id,'wallet:root:101',100,'active',created_at,expires_at FROM payment_orders"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == "operator_review"
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert panel.writes == panel.resets == 0
