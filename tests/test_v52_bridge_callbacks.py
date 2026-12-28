import asyncio
from types import SimpleNamespace
import account_actions_ui
import rep_bot
class Message:
    message_id = 1
    message_thread_id = None
class Query:
    def __init__(self, data): self.data, self.answers, self.edits = data, [], []
    async def answer(self, text=None, show_alert=False): self.answers.append((text, show_alert))
    async def edit_message_text(self, text, **kwargs): self.edits.append((text, kwargs))
def test_old_destructive_button_never_executes(monkeypatch):
    monkeypatch.setattr(rep_bot.database, "get_setting", lambda *a, **k: "1")
    monkeypatch.setattr(rep_bot.database, "get_user_role", lambda *a, **k: ("rep", {"id": 7, "scope_filter": "all"}))
    monkeypatch.setattr(rep_bot.database, "is_user_blocked", lambda _u: False)
    monkeypatch.setattr(rep_bot.database, "get_account_by_code_or_email", lambda _c: {"id": 12, "account_code": "ACC-12"})
    monkeypatch.setattr(account_actions_ui, "preview_rotation", lambda *a, **k: SimpleNamespace(text="preview only", reply_markup=None))
    mutations = []
    monkeypatch.setattr(rep_bot.sub_manager, "reset_client_subscription", lambda *a, **k: mutations.append(1) or {"status": "ok"})
    q = Query("reset_sub:ACC-12")
    user, chat = SimpleNamespace(id=700), SimpleNamespace(id=700, type="private")
    update = SimpleNamespace(callback_query=q, effective_user=user, effective_chat=chat,
        effective_message=SimpleNamespace(message_thread_id=None), message=Message())
    asyncio.run(rep_bot.handle_callback(update, SimpleNamespace(user_data={}, bot=SimpleNamespace(id=123))))
    assert mutations == []
    assert q.edits and q.edits[0][0] == "preview only"


from test_lab_activation import lab, db, _event


def test_actor_store_renders_html_once(lab, monkeypatch):
    import asyncio
    import database
    import rep_bot
    import purchase_checkout

    monkeypatch.setattr(database, "v52_feature_available", lambda *args: True)
    monkeypatch.setattr(purchase_checkout, "catalogue", lambda ctx, **kw: (["A < B"], [[rep_bot.InlineKeyboardButton("test", callback_data="v52:shop")]]))
    for persona in ("rep", "user"):
        update, context = _event("v52:persona:" + persona)
        asyncio.run(rep_bot.handle_callback(update, context))
        query = update.callback_query
        query.data = "v52:service"
        query.edit_message_text.reset_mock()
        asyncio.run(rep_bot.handle_callback(update, context))
        result = query.edit_message_text.call_args
        keys = [b.callback_data for row in result.kwargs["reply_markup"].inline_keyboard for b in row]
        assert "A &lt; B" in str(result) and "&lt;b&gt;" not in str(result)
        assert [k for k in keys if k.startswith("v52:home:")] == ["v52:home:" + persona]


def test_private_smoke_admission(lab, monkeypatch):
    import database
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from telegram.ext import ApplicationHandlerStop
    from test_lab_activation import ROOT, OWNER

    clock = [1000]
    monkeypatch.setattr(rep_bot, "time", SimpleNamespace(time=lambda: clock[0]))
    challenge = "syntheticOnly" * 2
    gate = rep_bot._SmokeAdmission(challenge)
    clock[0] = 1010

    def dispatch(actor, stamp, callback=False, text="/start"):
        u, c = _event("v52:persona:user", actor=actor)
        q, m = u.callback_query, u.effective_message
        m.date = datetime.fromtimestamp(stamp, timezone.utc)
        m.reply_text = AsyncMock()
        m.text = text
        u.message = None if callback else m
        if not callback:
            u.callback_query = None
        try:
            asyncio.run(gate.check(u, c))
        except ApplicationHandlerStop:
            assert not (q.answer.called or q.edit_message_text.called or m.reply_text.called)
            return False
        if callback:
            asyncio.run(rep_bot.handle_callback(u, c))
            assert q.edit_message_text.called
        return True

    with database.get_db() as conn:
        before = tuple(conn.iterdump())
    start = "/start " + challenge
    assert not dispatch(ROOT, 900, True)
    assert not dispatch(OWNER, 900)
    assert not dispatch(OWNER, 1005, text=start)
    assert not dispatch(ROOT, 1005, True)
    assert not dispatch(ROOT, 1005)
    assert not dispatch(ROOT, 900, text=start)
    assert dispatch(ROOT, 1006, text=start)
    assert not dispatch(ROOT, 1007, text=start)
    assert not dispatch(ROOT, 900, True)
    assert not dispatch(OWNER, 1008)
    with database.get_db() as conn:
        assert before == tuple(conn.iterdump())
    assert dispatch(ROOT, 1009, True)


def test_private_smoke_entry(monkeypatch):
    from unittest.mock import MagicMock
    import pytest
    builder = MagicMock()
    app = builder.token.return_value.build.return_value
    monkeypatch.setattr(rep_bot, "Application", SimpleNamespace(builder=lambda: builder))
    monkeypatch.setenv("HST_PRIVATE_SMOKE_CHALLENGE", "")
    with pytest.raises(ValueError):
        rep_bot.main()
    monkeypatch.setenv("HST_PRIVATE_SMOKE_CHALLENGE", "syntheticOnly" * 2)
    rep_bot.main()
    first = app.add_handler.call_args_list[0]
    assert first.kwargs["group"] == -100
    assert isinstance(first.args[0].callback.__self__, rep_bot._SmokeAdmission)
    app.run_polling.assert_called_once_with(drop_pending_updates=False)



def test_private_smoke_dispatcher(lab, monkeypatch):
    from telegram import Update
    from telegram.ext import Application, ExtBot, TypeHandler
    from unittest.mock import AsyncMock
    from test_lab_activation import ROOT, OWNER
    import database

    # Offline dispatcher: ambient proxy env must not leak into httpx client
    # construction (a bracketed IPv6 NO_PROXY entry crashes ExtBot()).
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)

    async def scenario():
        bot = ExtBot("123:synthetic")
        monkeypatch.setattr(ExtBot, "initialize", AsyncMock())
        monkeypatch.setattr(ExtBot, "shutdown", AsyncMock())
        monkeypatch.setattr(ExtBot, "username", "fixture_bot")
        app = Application.builder().bot(bot).build()
        challenge = "SyntheticOnly" * 2
        gate = rep_bot._SmokeAdmission(challenge)
        gate.boundary -= 10
        app.add_handler(TypeHandler(Update, gate.check), group=-100)
        start, callback = AsyncMock(), AsyncMock()
        monkeypatch.setattr(rep_bot, "start_cmd", start)
        monkeypatch.setattr(rep_bot, "handle_callback", callback)
        rep_bot._register_application_handlers(app)
        now = gate.boundary + 10

        async def send(i, actor, when, button=False):
            user = dict(id=actor, first_name="Test", is_bot=False)
            m = {"message_id": i, "chat": {"id": actor, "type": "private"},
                 "date": when, "from": user, "text": "/start " + challenge,
                 "entities": [{"type": "bot_command", "offset": 0, "length": 6}]}
            data = {"update_id": i}
            if button:
                data["callback_query"] = {"id": str(i), "from": user, "message": m,
                                          "chat_instance": "fixture", "data": "v52:persona:user"}
            else:
                data["message"] = m
            await app.process_update(Update.de_json(data, bot))

        async with app:
            with database.get_db() as conn:
                before = tuple(conn.iterdump())
            await send(1, ROOT, now - 3600, True)
            await send(2, OWNER, now - 3600)
            start.assert_not_awaited()
            callback.assert_not_awaited()
            with database.get_db() as conn:
                assert before == tuple(conn.iterdump())
            await send(3, ROOT, now - 2)
            start.assert_awaited_once()
            await send(4, ROOT, now - 3600, True)
            callback.assert_not_awaited()
            await send(5, ROOT, now, True)
            callback.assert_awaited_once()

    asyncio.run(scenario())




def test_service_navigation_and_goods_are_separate_for_each_persona(lab, monkeypatch):
    import asyncio
    import database
    import purchase_checkout
    import rep_bot

    monkeypatch.setattr(database, "v52_feature_available", lambda *_: True)
    monkeypatch.setattr("v52_ui_policy.service_panel_configured", lambda: True)
    seen = []

    def catalogue(ctx, **kwargs):
        seen.append(ctx["persona"])
        return ["SERVICE-ONLY"], [[rep_bot.InlineKeyboardButton("تعرفه", callback_data="v52:buy:synthetic:1")]]

    monkeypatch.setattr(purchase_checkout, "catalogue", catalogue)

    def press(update, context, data):
        query = update.callback_query
        query.data = data
        query.edit_message_text.reset_mock()
        asyncio.run(rep_bot.handle_callback(update, context))
        result = query.edit_message_text.call_args
        assert result is not None
        keys = [b.callback_data for row in result.kwargs["reply_markup"].inline_keyboard for b in row]
        assert all(len(key.encode()) <= 64 for key in keys if key)
        return str(result), keys

    for persona in ("user", "rep", "admin"):
        update, context = _event("v52:home:" + persona)
        _, home = press(update, context, "v52:home:" + persona)
        service_route = "v52:salestatus" if persona == "admin" else "v52:service"
        assert service_route in home
        markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        if persona in ("user", "rep"):
            assert [b.callback_data for row in markup.inline_keyboard if len(row) == 1 for b in row].count("v52:service") == 1
        if persona == "user":
            body, actions = press(update, context, "user:services")
            assert "v52:service" in actions and "user:buy_service" not in actions
            _, hub = press(update, context, "user:goods_hub")
            assert {"v52:shop:catalog", "user:digital_goods:1"} <= set(hub)
        body, actions = press(update, context, service_route)
        assert ("SERVICE-ONLY" in body) is (persona != "admin")
        if persona == "admin":
            assert "وضعیت فروش سرویس" in body
        assert "v52:home:" + persona in actions
        assert ("v52:buy:synthetic:1" in actions) is (persona != "admin")
        if persona != "user":
            before = list(seen)
            body, _ = press(update, context, "v52:shop")
            assert "SERVICE-ONLY" not in body and seen == before
    assert seen == ["user", "rep"]
