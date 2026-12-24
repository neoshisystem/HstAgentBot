import inspect
import admin_panel
def test_root_all_scopes_no_hardcoded_url():
    source = inspect.getsource(admin_panel)
    assert "xui_manager.BASE_URL" not in source
    assert "panel_adapter_factory" in source
    assert "list_clients(scope_filter=" in source


from test_lab_activation import lab, db, _event


def test_registration_buttons_and_cancel_return_to_category(lab):
    import asyncio
    import ui_v52

    _, rows = admin_panel.build_settings_category_page("registration")
    buttons = [b.callback_data for row in rows for b in row]
    assert all(1 <= len(data.encode("utf-8")) <= 64 for data in buttons)
    data = next(x for x in buttons if "referral_purchase_reward_percent" in x)
    update, context = _event(data)
    asyncio.run(admin_panel._handle_admin_callbacks_impl(update, context))
    assert ui_v52.wizard_state(context.user_data)
    asyncio.run(ui_v52.wizard_handle_callback(update, context, "cancel"))
    assert ui_v52.wizard_state(context.user_data) is None
    markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    assert data in [b.callback_data for row in markup.inline_keyboard for b in row]
    assert admin_panel.is_hidden_setting("v52.seed.initial_pricing_plans")


def test_sync_failure_and_panel_error_are_not_success(lab, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    def run(action):
        update, context = _event("admin:" + action)
        asyncio.run(admin_panel._handle_admin_callbacks_impl(update, context))
        query = update.callback_query
        return query.edit_message_text.call_args.args[0], query.answer.call_args.args[0]

    probe = AsyncMock(return_value=[])
    monkeypatch.setattr(admin_panel, "_get_admin_panel_adapter", lambda **kw: SimpleNamespace(list_clients=probe))
    empty = run("audit")
    probe.side_effect = RuntimeError("synthetic")
    error = run("audit")
    assert error != empty and "ناموفق" in error[0] and "synthetic" not in error[0]
    monkeypatch.setattr(admin_panel.database, "sync_all_active_reps_async", AsyncMock(return_value={"status": "error"}))
    assert all("ناموفق" in text for text in run("sync"))
