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



def test_legacy_pending_shortcuts_open_scoped_unmodified_queue(lab):
    import asyncio
    import database
    import rep_bot
    from test_lab_activation import OWNER, ROOT
    from test_v52_bugfix_s50 import _credit, _locked_intent

    assert not database.v52_feature_available()
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO pricing_plans(plan_code,name,gb,days,user_price,rep_price,is_active) "
            "VALUES('P20-30','۲۰ گیگ ۱ ماهه',20,30,450000,400000,1)"
        )
    _credit(OWNER, 500000)
    intent_id = _locked_intent(OWNER)

    def snapshot():
        return (database.get_user_wallet_balance(OWNER), database.get_user_locked_amount(OWNER),
                database.get_unresolved_user_action_intent(intent_id))

    def callbacks(markup):
        values = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in values)
        return values

    def invoke(route, actor=ROOT, chat_type="private"):
        update, context = _event(route, actor=actor, chat_type=chat_type,
                                 bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        query = update.callback_query
        if not query.edit_message_text.called:
            assert query.answer.called
            return "", []
        call = query.edit_message_text.call_args
        return str(call.args), callbacks(call.kwargs["reply_markup"])

    before = snapshot()
    menu = callbacks(admin_panel.build_admin_main_keyboard())
    assert "v52:cards" not in menu
    shortcut = next(cb for cb in menu if cb == "admin:pending_tx")
    detail_route = "admin:pending_tx:" + intent_id
    for source in (menu, invoke(next(cb for cb in menu if cb == "admin:finance"))[1]):
        assert source.count(shortcut) == 1
        body, queue = invoke(next(cb for cb in source if cb == shortcut))
        assert "450,000" in body and detail_route in queue
        body, details = invoke(next(cb for cb in queue if cb == detail_route))
        assert "450,000" in body and shortcut in details
        assert detail_route in invoke(next(cb for cb in details if cb == shortcut))[1]
        assert shortcut in invoke(next(cb for cb in queue if cb == "admin:main"))[1]

    for actor, chat_type in ((OWNER, "private"), (ROOT, "group")):
        assert "450,000" not in invoke(detail_route, actor, chat_type)[0]
    assert snapshot() == before
