"""Privacy and durable Radar behavior through the actual error handler."""
import asyncio
from contextlib import contextmanager
import sqlite3
from types import SimpleNamespace

import pytest

import forum_manager
import rep_bot


@pytest.fixture
def radar_db(tmp_path, monkeypatch):
    @contextmanager
    def connect():
        conn = sqlite3.connect(tmp_path / "radar.sqlite3")
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    monkeypatch.setattr(rep_bot.database, "get_db", connect)
    return connect


@pytest.mark.parametrize("destination", ["topic", "log", "delivery_error"])
@pytest.mark.parametrize("update_kind", ["callback_query", "message"])
def test_error_radar_uses_only_diagnostic_metadata(monkeypatch, caplog, radar_db, destination, update_kind):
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
        context = SimpleNamespace(error=exc, bot=SimpleNamespace(id=9001, send_message=send_message))

    update = SimpleNamespace(callback_query=None, message=None,
                             effective_user=SimpleNamespace(id=87654321, full_name=markers[2]))
    if update_kind == "callback_query":
        update.callback_query = SimpleNamespace(data=markers[0])
    else:
        update.message = SimpleNamespace(text=markers[1])

    monkeypatch.setattr(forum_manager, "resolve_topic_destination",
                        lambda _: (None, None) if destination == "log" else (-10042, 12))
    with caplog.at_level("WARNING", logger=rep_bot.logger.name):
        asyncio.run(rep_bot._v52_error_handler(update, context))

    text = caplog.text + "".join(message["text"] for message in sent)
    assert all(marker not in text for marker in [*markers, "87654321"])
    assert f"code=RuntimeError source=unclassified operation={update_kind}" in caplog.text
    if destination == "log":
        assert not sent
    else:
        assert (sent[0]["chat_id"], sent[0]["message_thread_id"]) == (-10042, 12)
        assert sent[0]["parse_mode"] is None and "RuntimeError" not in sent[0]["text"]
    assert ("notice outcome unconfirmed" in caplog.text) == (destination == "delivery_error")
    with radar_db() as conn:
        assert conn.execute("SELECT occurrences,status FROM radar_episodes").fetchone() == (1, "open")


def _get_updates_exception(exc, *, telegram_frame=True):
    scope = {"__name__": "telegram._bot" if telegram_frame else "test_application", "exc": exc}
    exec(compile("def get_updates():\n    raise exc\n", "_bot.py", "exec"), scope)
    try:
        scope["get_updates"]()
    except Exception as error:
        return error


def test_polling_errors_coalesced_but_all_logged_and_recovery_not_claimed(monkeypatch, caplog, radar_db):
    from telegram.error import NetworkError, TimedOut
    clock = [100]
    monkeypatch.setattr(rep_bot, "time", SimpleNamespace(time=lambda: clock[0]))
    destination = [-10042, 12]
    bot_id = [9001]
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: destination)
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    def fire(exc, now):
        clock[0] = now
        # A fresh context and a fresh DB connection model the poller restarting.
        ctx = SimpleNamespace(bot=SimpleNamespace(id=bot_id[0], send_message=send_message), bot_data={},
                              error=_get_updates_exception(exc))
        asyncio.run(rep_bot._v52_error_handler(None, ctx))

    with caplog.at_level("WARNING", logger=rep_bot.logger.name):
        fire(NetworkError("private token"), 100)
        fire(TimedOut("private token"), 101)
        fire(NetworkError("private token"), 159)
        with radar_db() as conn:
            tracking = conn.execute("SELECT tracking_id FROM radar_episodes").fetchone()[0]
        fire(NetworkError("private token"), 160)
        assert len(sent) == 2
        assert "اختلال ارتباط در دریافت" in sent[0]["text"]
        assert "بازیابی تأیید نشده" in sent[0]["text"]
        assert "تعداد رخدادها: 4" in sent[1]["text"]
        assert tracking in sent[0]["text"] and tracking in sent[1]["text"]
        assert caplog.text.count("category=polling_transport") == 4
        assert "source=telegram._bot:2" in caplog.text
        assert "private token" not in caplog.text + str(sent)
        destination[1] = 13
        fire(NetworkError("private token"), 161)
        assert len(sent) == 3 and sent[-1]["message_thread_id"] == 13
        bot_id[0] = 9002
        fire(NetworkError("private token"), 162)
        assert len(sent) == 4 and tracking not in sent[-1]["text"]


@pytest.mark.parametrize("kind", ["bad_request", "conflict", "invalid_token", "user_update", "non_telegram_frame"])
def test_polling_coalescing_never_catches_other_errors(monkeypatch, radar_db, kind):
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
    assert len(sent) == 1
    assert "اختلال ارتباط در دریافت" not in sent[0]["text"] and "private" not in str(sent)
    with radar_db() as conn:
        row = conn.execute("SELECT category,occurrences,fingerprint FROM radar_episodes").fetchone()
    assert row[0] != "polling_transport" and row[1] == 2 and row[2].startswith(exc_type.__name__ + ":")
    assert not ctx.bot_data


def test_failed_polling_alert_does_not_replay_and_later_summary_can_send(monkeypatch, caplog, radar_db):
    from telegram.error import NetworkError
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: (-10042, 12))
    clock = [100]
    monkeypatch.setattr(rep_bot, "time", SimpleNamespace(time=lambda: clock[0]))
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)
        if len(sent) == 1:
            raise TimeoutError("private delivery failure")

    ctx = SimpleNamespace(bot=SimpleNamespace(id=9001, send_message=send_message), bot_data={})
    for now in (100, 101, 160):
        clock[0] = now
        ctx.error = _get_updates_exception(NetworkError("private"))
        asyncio.run(rep_bot._v52_error_handler(None, ctx))
        assert len(sent) == (2 if now == 160 else 1)
    assert "تعداد رخدادها: 3" in sent[-1]["text"]
    assert "private" not in caplog.text + str(sent)
    assert "notice outcome unconfirmed" in caplog.text


@pytest.mark.parametrize("fault", ["no_id", "db_failure"])
def test_safe_diagnostics_survive_missing_persistence(monkeypatch, caplog, radar_db, fault):
    async def should_not_send(**kwargs):
        pytest.fail("A failed record must not send an unbound incident")

    if fault == "db_failure":
        def unavailable():
            raise sqlite3.OperationalError("private database location")
        monkeypatch.setattr(rep_bot.database, "get_db", unavailable)
    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: (-10042, 12))
    ctx = SimpleNamespace(error=RuntimeError("private application body"),
                          bot=SimpleNamespace(id=None if fault == "no_id" else 9001, send_message=should_not_send))
    asyncio.run(rep_bot._v52_error_handler(None, ctx))
    assert "code=RuntimeError" in caplog.text and "Radar observation unavailable" in caplog.text
    assert "private" not in caplog.text


def test_distinct_catalog_codes_and_trusted_locations_notify(monkeypatch, radar_db):
    from telegram.error import BadRequest, InvalidToken
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(forum_manager, "resolve_topic_destination", lambda _: (-10042, 12))
    ctx = SimpleNamespace(bot=SimpleNamespace(id=9001, send_message=send_message))
    for exc in (BadRequest("private"), InvalidToken("private"), RuntimeError("private")):
        ctx.error = exc
        asyncio.run(rep_bot._v52_error_handler(None, ctx))
    scope = {"__name__": "rep_bot"}
    exec(compile("def fail():\n    raise RuntimeError('private')", "rep_bot.py", "exec"), scope)
    try:
        scope["fail"]()
    except RuntimeError as exc:
        ctx.error = exc
    asyncio.run(rep_bot._v52_error_handler(None, ctx))
    with radar_db() as conn:
        assert conn.execute("SELECT count(DISTINCT fingerprint) FROM radar_episodes").fetchone()[0] == 4
    assert len(sent) == 4 and "private" not in str(sent)
