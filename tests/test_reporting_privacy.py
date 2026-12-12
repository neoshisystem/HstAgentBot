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
