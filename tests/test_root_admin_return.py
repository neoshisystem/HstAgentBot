"""Root's real portal return button works independently of v5.2 admission."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import admin_panel
import config
import database
import identity_service
import rep_bot
import user_portal
from test_callback_confirmations import BOT, OWNER, ROOT, db


@pytest.fixture
def lab(db, monkeypatch):
    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    with database.get_db() as conn:
        identity_service.ensure_personal_identity(conn, ROOT)
        conn.execute("UPDATE system_settings SET value='1' WHERE key='v52_persona_switcher_enabled'")
        conn.execute("UPDATE system_settings SET value='0' WHERE key='v52_ui_enabled'")
        conn.execute("UPDATE user_settings SET active_persona='end_user' WHERE user_id=?", (ROOT,))


def _event(callback, *, actor=ROOT, chat_type="private", chat_id=None, bot_data=None):
    selected_chat = actor if chat_id is None and chat_type == "private" else (-99 if chat_id is None else chat_id)
    chat = SimpleNamespace(id=selected_chat, type=chat_type)
    message = SimpleNamespace(chat=chat, chat_id=selected_chat, message_id=11,
                              message_thread_id=None, text="Customer workspace", photo=[], caption=None)
    query = SimpleNamespace(data=callback, message=message,
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(
        id=actor, username="synthetic", full_name="Synthetic", first_name="Synthetic"),
        effective_chat=chat, effective_message=message)
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={},
                              bot_data=dict(bot_data or {}))
    return update, context


def _persona(actor=ROOT):
    with database.get_db() as conn:
        row = conn.execute("SELECT active_persona FROM user_settings WHERE user_id=?", (actor,)).fetchone()
        return row[0] if row else None


def _dashboard_shown(update):
    return any("Super Admin Dashboard" in str(call.kwargs.get("text", call.args[0] if call.args else ""))
               for call in update.callback_query.edit_message_text.call_args_list)


@pytest.mark.parametrize("ui_enabled,enforce,legacy", [
    (0, False, True), (0, True, False), (1, True, False), (1, False, True),
])
def test_real_portal_root_return_under_lab_and_ui_on(lab, ui_enabled, enforce, legacy):
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=? WHERE key='v52_ui_enabled'", (str(ui_enabled),))
    assert database.v52_ui_requested() == bool(ui_enabled)
    assert not database.v52_feature_available()
    update, context = _event("user:main", bot_data={
        "enforce_v52_readiness": enforce, "legacy_only": legacy})
    assert rep_bot._persona_aware_role(update.effective_user, update.effective_chat, None)[0] == "end_user"
    asyncio.run(user_portal.show_user_portal(update, context, edit_message=True))
    markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    button, = [button for row in markup.inline_keyboard for button in row
               if "بازگشت به مدیریت کل" in button.text]
    assert button.callback_data == "v52:persona:admin"
    update.callback_query.edit_message_text.reset_mock()
    update.callback_query.data = button.callback_data
    asyncio.run(rep_bot.handle_callback(update, context))
    assert _persona() == "admin"
    assert _dashboard_shown(update)
    keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    assert "admin:settings" in [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert context.bot_data == {"enforce_v52_readiness": enforce, "legacy_only": legacy}
    assert database.v52_ui_requested() == bool(ui_enabled)
    assert not database.v52_feature_available()


@pytest.mark.parametrize("case", ["ordinary", "forged_role", "blocked_root", "group", "other_private", "changed_root", "unknown_root"])
@pytest.mark.parametrize("direct", [False, True])
def test_return_rechecks_identity_block_and_private_scope(lab, monkeypatch, case, direct):
    actor = OWNER if case in {"ordinary", "forged_role"} else ROOT
    if case == "forged_role":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET role='super_admin' WHERE telegram_id=?", (OWNER,))
    if case == "blocked_root":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))
    if case == "changed_root":
        monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", ROOT + 100)
    if case == "unknown_root":
        actor = ROOT + 100
        monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", actor)
        monkeypatch.setattr(rep_bot, "ADMIN_TELEGRAM_ID", actor)
        monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", actor)
    update, context = _event("v52:persona:admin", actor=actor,
        chat_type="group" if case == "group" else "private",
        chat_id=OWNER if case == "other_private" else None,
        bot_data={"enforce_v52_readiness": True})
    if direct:
        assert asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin"))
    else:
        asyncio.run(rep_bot.handle_callback(update, context))
    assert not _dashboard_shown(update)
    assert _persona(ROOT) == "end_user"
    assert update.callback_query.answer.call_args.kwargs["show_alert"] is True


@pytest.mark.parametrize("callback", ["v52:home:admin:extra", "v52:persona:rep:extra", "v52:persona:user:extra", "v52:panels", "v52:shop"])
@pytest.mark.parametrize("enforce", [False, True])
def test_return_does_not_bypass_other_navigation_or_feature_gates(lab, callback, enforce):
    update, context = _event("v52:persona:admin", bot_data={
        "enforce_v52_readiness": enforce, "legacy_only": not enforce})
    asyncio.run(rep_bot.handle_callback(update, context))
    assert _dashboard_shown(update)
    update.callback_query.edit_message_text.reset_mock()
    update.callback_query.answer.reset_mock()
    update.callback_query.data = callback
    asyncio.run(rep_bot.handle_callback(update, context))
    assert _persona() == "admin"
    update.callback_query.edit_message_text.assert_not_called()
    assert update.callback_query.answer.call_args.kwargs["show_alert"] is True
    assert "خاموش" in update.callback_query.answer.call_args.args[0]


def test_ui_on_unready_feature_stays_blocked_after_return(lab):
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value='1' WHERE key='v52_ui_enabled'")
    update, context = _event("v52:persona:admin", bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    assert _dashboard_shown(update)
    update.callback_query.data = "v52:panels"
    update.callback_query.edit_message_text.reset_mock()
    asyncio.run(rep_bot.handle_callback(update, context))
    update.callback_query.edit_message_text.assert_not_called()
    assert update.callback_query.answer.call_args.kwargs["show_alert"] is True
