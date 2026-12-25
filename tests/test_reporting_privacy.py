"""Regression coverage for the global error radar and its log fallback."""
import asyncio
from types import SimpleNamespace

import pytest

import forum_manager
import rep_bot


@pytest.mark.parametrize("destination", ["topic", "log", "delivery_error"])
@pytest.mark.parametrize("update_kind", ["callback_query", "message"])
def test_error_radar_uses_only_diagnostic_metadata(monkeypatch, caplog, destination, update_kind):
    sent = []
    markers = ["private-callback", "private-message", "private-actor",
               "private-exception", "private-cause", "private-delivery"]

    async def send_message(**kwargs):
        sent.append(kwargs)
        if destination == "delivery_error":
            raise RuntimeError(markers[5])

    def fail():
        try:
            raise ValueError(markers[4])
        except ValueError as cause:
            raise RuntimeError(markers[3]) from cause

    try:
        fail()
    except RuntimeError as exc:
        context = SimpleNamespace(error=exc, bot=SimpleNamespace(send_message=send_message))

    update = SimpleNamespace(callback_query=None, message=None,
                             effective_user=SimpleNamespace(id=87654321, full_name=markers[2]))
    if update_kind == "callback_query":
        update.callback_query = SimpleNamespace(data=markers[0])
    else:
        update.message = SimpleNamespace(text=markers[1])

    monkeypatch.setattr(forum_manager, "resolve_topic_destination",
                        lambda _: (None, None) if destination == "log" else (-10042, 12))
    with caplog.at_level("DEBUG", logger=rep_bot.logger.name):
        asyncio.run(rep_bot._v52_error_handler(update, context))

    text = caplog.text + "".join(message["text"] for message in sent)
    assert all(marker not in text for marker in [*markers, "87654321"])
    assert "RuntimeError" in text and update_kind in text and "in fail" in text
    if destination == "log":
        assert not sent
    else:
        assert (sent[0]["chat_id"], sent[0]["message_thread_id"]) == (-10042, 12)
    assert ("Unhandled exception" in caplog.text) == (destination != "topic")


def _get_updates_exception(exc, *, telegram_frame=True):
    # Synthetic traceback only; never contacts Telegram.
    scope = {"__name__": "telegram._bot" if telegram_frame else "test_application", "exc": exc}
    exec(compile("def get_updates():\n    raise exc\n", "_bot.py", "exec"), scope)
    try:
        scope["get_updates"]()
    except Exception as error:
        return error


def test_polling_errors_coalesced_but_all_logged_and_recovery_not_claimed(monkeypatch, caplog):
    from telegram.error import NetworkError, TimedOut
    clock = [100.0]
    monkeypatch.setattr(rep_bot, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    destination = [-10042, 12]
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: destination)
    sent = []
    async def send_message(**kwargs):
        sent.append(kwargs)
    ctx = SimpleNamespace(bot=SimpleNamespace(id=9001, send_message=send_message), bot_data={})
    def fire(exc, now):
        clock[0] = now
        ctx.error = _get_updates_exception(exc)
        asyncio.run(rep_bot._v52_error_handler(None, ctx))
    with caplog.at_level("WARNING", logger=rep_bot.logger.name):
        fire(NetworkError("private token"), 100)
        fire(TimedOut("private token"), 101)
        fire(NetworkError("private token"), 159)
        fire(NetworkError("private token"), 160)
        assert len(sent) == 2
        assert "اختلال ارتباط در دریافت" in sent[0]["text"]
        assert "بازیابی هنوز تأیید نشده" in sent[0]["text"]
        assert "با این مورد): 3" in sent[1]["text"]
        assert caplog.text.count("Telegram polling transport error") == 4
        assert "private token" not in caplog.text + str(sent)
        destination[1] = 13
        fire(NetworkError("private token"), 161)
        assert len(sent) == 3 and sent[-1]["message_thread_id"] == 13
        ctx.bot.id = 9002
        fire(NetworkError("private token"), 162)
        assert len(sent) == 4


@pytest.mark.parametrize("kind", ["bad_request", "conflict", "invalid_token", "user_update", "non_telegram_frame"])
def test_polling_coalescing_never_catches_other_errors(monkeypatch, kind):
    from telegram.error import NetworkError, BadRequest, Conflict, InvalidToken
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: (-10042, 12))
    sent = []
    async def send_message(**kwargs):
        sent.append(kwargs)
    exc_type = {"bad_request": BadRequest, "conflict": Conflict, "invalid_token": InvalidToken}.get(kind, NetworkError)
    ctx = SimpleNamespace(bot=SimpleNamespace(id=9001, send_message=send_message), bot_data={})
    update = SimpleNamespace(message=SimpleNamespace(text="private"), callback_query=None) if kind == "user_update" else None
    for _ in range(2):
        ctx.error = _get_updates_exception(exc_type("private"), telegram_frame=kind != "non_telegram_frame")
        asyncio.run(rep_bot._v52_error_handler(update, ctx))
    assert len(sent) == 2
    assert all("خطای پیش‌بینی‌نشده" in message["text"] for message in sent)
    assert not ctx.bot_data


def test_failed_polling_alert_does_not_silence_next(monkeypatch, caplog):
    from telegram.error import NetworkError
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: (-10042, 12))
    sent = []
    async def send_message(**kwargs):
        sent.append(kwargs)
        if len(sent) == 1:
            raise RuntimeError("private delivery failure")
    ctx = SimpleNamespace(bot=SimpleNamespace(id=9001, send_message=send_message), bot_data={})
    for _ in range(2):
        ctx.error = _get_updates_exception(NetworkError("private"))
        asyncio.run(rep_bot._v52_error_handler(None, ctx))
    assert len(sent) == 2
    assert "private" not in caplog.text + str(sent)
    assert "Unhandled exception" in caplog.text
