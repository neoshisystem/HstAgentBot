"""CP0166 genuine entrypoint regressions (SVC-31, SVC-62)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import rep_bot


def _update(uid=7, chat_type="private"):
    message = SimpleNamespace(reply_text=AsyncMock(), photo=None, document=None,
                              caption="", message_thread_id=None)
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=uid, type=chat_type),
        message=message, effective_message=message, callback_query=None,
    )


def test_command_gate_denies_before_handler(monkeypatch):
    called = []

    async def handler(update, context):
        called.append(True)

    monkeypatch.setattr(rep_bot.authz, "allowed", lambda *a, **k: False)
    update = _update()
    asyncio.run(rep_bot._command_gate(handler)(update, SimpleNamespace(bot=SimpleNamespace(id=99))))
    assert called == []
    update.message.reply_text.assert_awaited_once()


def test_root_command_gate_requests_root_authorization(monkeypatch):
    seen = {}

    async def handler(update, context):
        seen["called"] = True

    def allowed(update, context, *, root=False):
        seen["root"] = root
        return True

    monkeypatch.setattr(rep_bot.authz, "allowed", allowed)
    asyncio.run(rep_bot._command_gate(handler, root=True)(
        _update(), SimpleNamespace(bot=SimpleNamespace(id=99))))
    assert seen == {"root": True, "called": True}


def test_registered_commands_are_gated_except_onboarding_and_cancel():
    app = MagicMock()
    app.bot_data = {}
    rep_bot._register_application_handlers(app)
    handlers = {}
    for call in app.add_handler.call_args_list:
        handler = call.args[0]
        commands = getattr(handler, "commands", None)
        if commands:
            for command in commands:
                handlers[command] = handler.callback
    assert handlers["start"] is rep_bot.start_cmd
    assert handlers["cancel"] is rep_bot.cancel_cmd
    for command in ("link", "pricing", "wallet", "deposit", "stats"):
        assert handlers[command].__cp0166_root_gate__ is False
    for command in ("setprice", "card", "pay", "sync", "operations", "unlock",
                    "resolveintent", "radarreview"):
        assert handlers[command].__cp0166_root_gate__ is True


def test_image_document_file_id_validation():
    doc = SimpleNamespace(document=SimpleNamespace(
        file_id="img-1", mime_type="image/png", file_size=1234), photo=None)
    assert rep_bot._message_image_file_id(doc) == "img-1"
    bad = SimpleNamespace(document=SimpleNamespace(
        file_id="pdf-1", mime_type="application/pdf", file_size=1234), photo=None)
    assert rep_bot._message_image_file_id(bad) is None
    huge = SimpleNamespace(document=SimpleNamespace(
        file_id="img-2", mime_type="image/jpeg", file_size=11 * 1024 * 1024), photo=None)
    assert rep_bot._message_image_file_id(huge) is None
