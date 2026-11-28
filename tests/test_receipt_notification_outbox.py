import asyncio
import time

import pytest
from telegram.error import BadRequest, RetryAfter
from datetime import timedelta

import database
from receipt_notifications import process_receipt_notification_outbox
from test_callback_confirmations import OTHER_BOT, OWNER, db
from test_paid_renewal_worker import panel as checkout_panel
from test_v52_receipts import _new_attempt
from payment_service import submit_receipt


PHOTO_BOT = 9001


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "receipt-outbox.sqlite3"))
    database.init_db()
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *_: (None, None))


def submit_existing_receipt():
    code = database.create_payment_receipt(
        user_id=91001,
        role="end_user",
        amount_toman=125_000,
    )
    receipt = database.submit_payment_receipt(
        user_id=91001,
        role="end_user",
        amount_toman=125_000,
        photo_id="telegram-photo-001",
        receipt_id_or_code=code,
        recipient_chat_id=9000,
        recipient_thread_id=77,
        sender_name="Receipt Sender",
        sender_username="receipt_user",
        source_bot_id=PHOTO_BOT,
    )
    return receipt


def test_existing_fsm_receipt_and_outbox_are_persisted_together(isolated_db):
    code = database.create_payment_receipt(
        user_id=91002, role="end_user", amount_toman=250_000
    )
    receipt = database.submit_payment_receipt(
        user_id=91002,
        role="end_user",
        amount_toman=250_000,
        photo_id="fsm-photo",
        receipt_id_or_code=code,
        recipient_chat_id=9000,
        recipient_thread_id=77,
        sender_name="Sender",
        source_bot_id=PHOTO_BOT,
    )

    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert receipt["receipt_photo_id"] == "fsm-photo"
    assert outbox["status"] == "pending"
    assert outbox["recipient_chat_id"] == 9000
    assert outbox["recipient_thread_id"] == 77
    assert outbox["sender_name"] == "Sender"
    assert outbox["attempts"] == 0


def test_direct_photo_receipt_and_outbox_are_created_atomically(isolated_db):
    receipt = database.submit_payment_receipt(
        user_id=91003,
        role="end_user",
        amount_toman=300_000,
        photo_id="direct-photo",
        note="bank note",
        recipient_chat_id=9000,
    )
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert receipt["status"] == "pending"
    assert receipt["receipt_photo_id"] == "direct-photo"
    assert outbox is not None
    assert outbox["receipt_id"] == receipt["id"]


def test_submission_replay_is_idempotent_and_different_photo_is_rejected(isolated_db):
    receipt = submit_existing_receipt()
    replay = database.submit_payment_receipt(
        user_id=91001,
        role="end_user",
        amount_toman=125_000,
        photo_id="telegram-photo-001",
        receipt_id_or_code=receipt["id"],
        recipient_chat_id=9000,
    )
    assert replay["id"] == receipt["id"]
    assert database.get_receipt_notification_outbox(receipt["id"])["id"] is not None

    with pytest.raises(ValueError, match="different photo"):
        database.submit_payment_receipt(
            user_id=91001,
            role="end_user",
            amount_toman=125_000,
            photo_id="replacement-photo",
            receipt_id_or_code=receipt["id"],
        )
    assert database.get_payment_receipt(receipt["id"])["receipt_photo_id"] == "telegram-photo-001"


def test_outbox_enqueue_failure_rolls_back_receipt_photo_update(isolated_db, monkeypatch):
    code = database.create_payment_receipt(
        user_id=91004, role="end_user", amount_toman=100_000
    )

    def fail_enqueue(*_args, **_kwargs):
        raise RuntimeError("injected outbox insert failure")

    monkeypatch.setattr(database, "_insert_receipt_notification_outbox_cur", fail_enqueue)
    with pytest.raises(RuntimeError, match="injected outbox"):
        database.submit_payment_receipt(
            user_id=91004,
            role="end_user",
            amount_toman=100_000,
            photo_id="rollback-photo",
            receipt_id_or_code=code,
            recipient_chat_id=9000,
        )

    stored = database.get_payment_receipt(code)
    assert stored["receipt_photo_id"] is None
    assert database.get_receipt_notification_outbox(stored["id"]) is None


class FakeBot:
    def __init__(self, photo_error=None, text_error=None, photo_errors=None, bot_id=PHOTO_BOT):
        self.id = bot_id
        self.photo_error = photo_error
        self.photo_errors = list(photo_errors) if photo_errors is not None else None
        self.text_error = text_error
        self.calls = []

    async def send_photo(self, **kwargs):
        self.calls.append(("photo", kwargs))
        error = self.photo_errors.pop(0) if self.photo_errors else self.photo_error
        if error:
            raise error
        return object()

    async def send_message(self, **kwargs):
        self.calls.append(("text", kwargs))
        if self.text_error:
            raise self.text_error
        return object()


def test_photo_failure_text_fallback_success_marks_outbox_sent(isolated_db, monkeypatch):
    monkeypatch.setattr(database, "get_setting",
                        lambda key, default=None, cast_type=str: "1" if key == "dm_alert_new_receipt" else database.get_setting(key, default, cast_type))
    receipt = submit_existing_receipt()
    bot = FakeBot(photo_error=RuntimeError("photo unavailable"))
    result = asyncio.run(process_receipt_notification_outbox(bot, limit=1))

    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert result == {"attempted": 1, "sent": 1}
    assert [kind for kind, _ in bot.calls] == ["photo", "text"]
    assert outbox["status"] == "sent"
    assert outbox["delivery_method"] == "text_fallback"
    assert outbox["delivered_at"] is not None


def test_photo_and_text_failure_schedule_durable_retry_without_financial_effects(isolated_db, monkeypatch):
    monkeypatch.setattr(database, "get_setting",
                        lambda key, default=None, cast_type=str: "1" if key == "dm_alert_new_receipt" else database.get_setting(key, default, cast_type))
    receipt = submit_existing_receipt()
    bot = FakeBot(
        photo_error=RuntimeError("photo unavailable"),
        text_error=RuntimeError("admin chat unavailable"),
    )
    before = time.time()
    result = asyncio.run(process_receipt_notification_outbox(bot, limit=1))

    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert result == {"attempted": 1, "sent": 0}
    assert outbox["status"] == "pending"
    assert outbox["attempts"] == 1
    assert outbox["next_attempt_at"] >= before + 59
    assert "text fallback failed" in outbox["last_error"]
    assert database.get_user_wallet_balance(91001) == 0
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0] == 0


def test_retry_reclaims_expired_lease_and_sent_rows_are_terminal(isolated_db):
    receipt = submit_existing_receipt()
    first = database.claim_next_receipt_notification(now=1000, lease_seconds=30, bot_id=PHOTO_BOT)
    assert first is not None
    assert first["attempts"] == 1
    assert database.claim_next_receipt_notification(now=1010, lease_seconds=30, bot_id=PHOTO_BOT) is None

    second = database.claim_next_receipt_notification(now=1031, lease_seconds=30, bot_id=PHOTO_BOT)
    assert second is not None
    assert second["attempts"] == 2
    assert database.mark_receipt_notification_sent(
        second["notification_id"], second["lease_token"], "photo"
    ) is True
    assert database.claim_next_receipt_notification(now=2000, bot_id=PHOTO_BOT) is None
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert outbox["status"] == "sent"
    assert outbox["attempts"] == 2


def test_notification_is_superseded_when_receipt_is_already_reviewed(isolated_db):
    receipt = submit_existing_receipt()
    database.approve_payment_receipt(receipt["id"], 9000, "Admin")
    assert database.claim_next_receipt_notification(now=time.time(), bot_id=PHOTO_BOT) is None
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert outbox["status"] == "superseded"


def test_unconfigured_admin_destination_keeps_notification_pending(isolated_db, monkeypatch):
    receipt = database.submit_payment_receipt(
        user_id=91005,
        role="end_user",
        amount_toman=80_000,
        photo_id="no-admin-photo",
        recipient_chat_id=None,
        source_bot_id=PHOTO_BOT,
    )
    monkeypatch.setattr(database, "get_setting", lambda *_args, **_kwargs: 0)
    bot = FakeBot()
    result = asyncio.run(process_receipt_notification_outbox(bot, limit=1))
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert result == {"attempted": 1, "sent": 0}
    assert bot.calls == []
    assert outbox["status"] == "pending"
    assert "not configured" in outbox["last_error"]


def _submit_receipt_to_destination(chat_id, thread_id=None, user_id=91020, bot_id=PHOTO_BOT):
    return database.submit_payment_receipt(
        user_id=user_id,
        role="end_user",
        amount_toman=120_000,
        photo_id=f"photo-{user_id}",
        recipient_chat_id=chat_id,
        recipient_thread_id=thread_id,
        sender_name="Topic Test",
        source_bot_id=bot_id,
    )


def test_private_admin_chat_ignores_configured_thread_id(isolated_db, monkeypatch):
    monkeypatch.setattr(database, "get_setting",
                        lambda key, default=None, cast_type=str: "1" if key == "dm_alert_new_receipt" else database.get_setting(key, default, cast_type))
    receipt = submit_existing_receipt()
    bot = FakeBot()

    result = asyncio.run(process_receipt_notification_outbox(bot, limit=1))

    assert result == {"attempted": 1, "sent": 1}
    assert bot.calls[0][0] == "photo"
    assert bot.calls[0][1]["chat_id"] == 9000
    assert bot.calls[0][1]["message_thread_id"] is None
    assert database.get_receipt_notification_outbox(receipt["id"])["status"] == "sent"


def test_invalid_finance_topic_keeps_exact_route_for_retry(isolated_db):
    receipt = _submit_receipt_to_destination(-1009000, 77)
    bot = FakeBot(photo_errors=[BadRequest("Message thread not found"), None])

    assert asyncio.run(process_receipt_notification_outbox(bot, limit=1, now=100)) == {
        "attempted": 1, "sent": 0,
    }
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert (outbox["status"], outbox["recipient_chat_id"], outbox["recipient_thread_id"]) == (
        "pending", -1009000, 77,
    )
    assert "thread not found" in outbox["last_error"]
    assert asyncio.run(process_receipt_notification_outbox(bot, limit=1, now=159))["attempted"] == 0
    assert asyncio.run(process_receipt_notification_outbox(bot, limit=1, now=160))["sent"] == 1
    assert [(kind, args["chat_id"], args["message_thread_id"]) for kind, args in bot.calls] == [
        ("photo", -1009000, 77), ("photo", -1009000, 77),
    ]
    assert database.get_user_wallet_balance(receipt["user_id"]) == 0


def test_group_without_stored_topic_stays_pending(isolated_db):
    receipt = _submit_receipt_to_destination(-1009000)
    bot = FakeBot()
    assert asyncio.run(process_receipt_notification_outbox(bot, limit=1, now=100))["sent"] == 0
    assert not bot.calls
    outbox = database.get_receipt_notification_outbox(receipt["id"])
    assert outbox["status"] == "pending" and "topic is missing" in outbox["last_error"]


def test_non_topic_bad_request_keeps_standard_text_fallback(isolated_db, monkeypatch):
    monkeypatch.setattr(database, "get_setting",
                        lambda key, default=None, cast_type=str: "1" if key == "dm_alert_new_receipt" else database.get_setting(key, default, cast_type))
    receipt = submit_existing_receipt()
    bot = FakeBot(photo_errors=[BadRequest("Photo file is too large")])

    result = asyncio.run(process_receipt_notification_outbox(bot, limit=1))

    assert result == {"attempted": 1, "sent": 1}
    assert [kind for kind, _ in bot.calls] == ["photo", "text"]
    assert bot.calls[0][1]["chat_id"] == 9000
    assert bot.calls[0][1]["message_thread_id"] is None
    assert database.get_receipt_notification_outbox(receipt["id"])["delivery_method"] == "text_fallback"


def test_shared_finance_route_receives_only_one_card(isolated_db, monkeypatch):
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *_: (-1009000, 77))
    receipt = _submit_receipt_to_destination(-1009000, 77)
    bot = FakeBot()
    assert asyncio.run(process_receipt_notification_outbox(bot, now=100))["sent"] == 1
    assert [(kind, args["chat_id"], args["message_thread_id"]) for kind, args in bot.calls] == [
        ("photo", -1009000, 77),
    ]
    assert database.get_receipt_notification_outbox(receipt["id"])["status"] == "sent"


@pytest.mark.parametrize("dm_enabled", ["0", "1"])
def test_finance_retry_does_not_repeat_private_delivery(isolated_db, monkeypatch, dm_enabled):
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *_: (-1009000, 77))
    database.set_setting("dm_alert_new_receipt", dm_enabled)
    receipt = submit_existing_receipt()
    errors = [BadRequest("Message thread not found"), None]
    if dm_enabled == "1":
        errors.insert(0, None)
    bot = FakeBot(photo_errors=errors)
    assert asyncio.run(process_receipt_notification_outbox(bot, now=100))["sent"] == 0
    before = database.get_receipt_notification_outbox(receipt["id"])
    assert (before["status"], before["delivery_method"]) == (
        "pending", "photo" if dm_enabled == "1" else "dm_silenced",
    )
    assert (before["finance_chat_id"], before["finance_thread_id"]) == (-1009000, 77)
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *_: (-1009100, 88))
    assert asyncio.run(process_receipt_notification_outbox(bot, now=160))["sent"] == 1
    expected = [("photo", 9000, None)] if dm_enabled == "1" else []
    expected += [("photo", -1009000, 77), ("photo", -1009000, 77)]
    assert [(kind, args["chat_id"], args["message_thread_id"]) for kind, args in bot.calls] == expected
    assert database.get_receipt_notification_outbox(receipt["id"])["status"] == "sent"


def test_each_worker_claims_only_known_photos_from_its_bot(isolated_db):
    old = _submit_receipt_to_destination(-1009000, 77, user_id=91021, bot_id=None)
    primary = _submit_receipt_to_destination(-1009000, 77, user_id=91022)
    secondary = _submit_receipt_to_destination(-1009000, 77, user_id=91023, bot_id=9002)
    first, second = FakeBot(), FakeBot(bot_id=9002)
    assert asyncio.run(process_receipt_notification_outbox(second, now=100))["sent"] == 1
    assert database.get_receipt_notification_outbox(primary["id"])["attempts"] == 0
    assert asyncio.run(process_receipt_notification_outbox(first, now=100))["sent"] == 1
    assert [args["photo"] for _, args in second.calls] == [secondary["receipt_photo_id"]]
    assert [args["photo"] for _, args in first.calls] == [primary["receipt_photo_id"]]
    row = database.get_receipt_notification_outbox(old["id"])
    assert (row["status"], row["attempts"], row["source_bot_id"]) == ("pending", 0, None)


def test_receipt_photo_cannot_be_rebound_to_another_source_bot(isolated_db):
    receipt = submit_existing_receipt()
    with pytest.raises(PermissionError, match="different bot"):
        database.submit_payment_receipt(
            user_id=receipt["user_id"], role=receipt["role"], amount_toman=receipt["amount_toman"],
            photo_id=receipt["receipt_photo_id"], receipt_id_or_code=receipt["id"], source_bot_id=9002,
        )
    assert database.get_receipt_notification_outbox(receipt["id"])["source_bot_id"] == PHOTO_BOT


@pytest.mark.parametrize("delay", [120, 7200, timedelta(seconds=125)])
def test_telegram_retry_after_survives_worker_restart(isolated_db, delay):
    receipt = _submit_receipt_to_destination(-1009000, 77)
    bot = FakeBot(photo_error=RetryAfter(delay))
    assert asyncio.run(process_receipt_notification_outbox(bot, now=100))["sent"] == 0
    seconds = delay.total_seconds() if isinstance(delay, timedelta) else delay
    row = database.get_receipt_notification_outbox(receipt["id"])
    assert row["next_attempt_at"] >= 100 + seconds
    database.init_db()
    restarted = FakeBot()
    assert asyncio.run(process_receipt_notification_outbox(restarted, now=100+seconds-1))["attempted"] == 0
    assert not restarted.calls
    assert asyncio.run(process_receipt_notification_outbox(restarted, now=100+seconds))["sent"] == 1
    assert len(restarted.calls) == 1


def test_checkout_receipt_is_claimed_by_its_bot_and_finance_route_is_sent_once(checkout_panel, monkeypatch):
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *_, **__: (-1009000, 77))
    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (OTHER_BOT,))
        conn.execute("UPDATE bank_cards SET merchant_key='rep:202' WHERE id=1")
    order, attempt = _new_attempt(database, actor=OWNER, bot=OTHER_BOT, merchant="rep:202", card_id=1, now=now)
    with database.get_db() as conn:
        receipt = submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=OTHER_BOT,
            amount_toman=200, receipt_photo_id="checkout-photo-on-rep-bot", now=now,
        )
    primary, seller = FakeBot(), FakeBot(bot_id=OTHER_BOT)
    assert asyncio.run(process_receipt_notification_outbox(primary, now=now))["attempted"] == 0
    assert asyncio.run(process_receipt_notification_outbox(seller, now=now))["sent"] == 1
    assert not primary.calls and len(seller.calls) == 1
    kind, args = seller.calls[0]
    assert (kind, args["photo"], args["chat_id"], args["message_thread_id"]) == (
        "photo", "checkout-photo-on-rep-bot", -1009000, 77,
    )
    assert database.get_receipt_notification_outbox(receipt["receipt_id"])["status"] == "sent"
    with database.get_db() as conn:
        assert conn.execute("SELECT status FROM payment_orders WHERE order_id=?",
                            (order["order_id"],)).fetchone()[0] == "pending_review"
