"""Lab activation package: real callback, menu and lifecycle entry points, fake IO."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import admin_panel
import config
import database
import identity_service
import multi_bot_runtime as runtime
import rep_bot
import rep_panel
import user_portal
from test_callback_confirmations import BOT, OWNER, ROOT, OTHER_BOT, db
from test_root_admin_return import _event, _persona
from test_session47_runtime import App


@pytest.fixture
def lab(db, monkeypatch):
    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    with database.get_db() as conn:
        identity_service.ensure_personal_identity(conn, ROOT)
        conn.execute("UPDATE system_settings SET value='1' WHERE key='v52_persona_switcher_enabled'")
        conn.execute("UPDATE system_settings SET value='0' WHERE key='v52_ui_enabled'")
        conn.execute("INSERT INTO panels(id,panel_code,name,panel_type,lifecycle,raw_url) "
                     "VALUES(801,'SYN801','SYNTHETIC_PRIVATE_PANEL','3x-ui','active',"
                     "'https://synthetic-private.invalid/control')")
    runtime._ACTIVE.clear()
    yield
    runtime._ACTIVE.clear()


def output(query):
    return " ".join(str(c.args) + str(c.kwargs) for c in
                    query.edit_message_text.call_args_list + query.answer.call_args_list)


@pytest.mark.parametrize("callback", ["v52:panels", "v52:panel", "v52:panel:801", "v52:panel:802"])
@pytest.mark.parametrize("case", ["ordinary", "forged_role", "blocked_root", "group", "other_private", "unknown_root"])
@pytest.mark.parametrize("direct", [False, True])
def test_c11_ready_panel_reads_require_current_root_private(lab, monkeypatch, callback, case, direct):
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    actor = OWNER if case in {"ordinary", "forged_role"} else ROOT
    if case == "forged_role":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET role='super_admin' WHERE telegram_id=?", (actor,))
    if case == "blocked_root":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))
    if case == "unknown_root":
        actor = ROOT + 100
        monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", actor)
    update, context = _event(callback, actor=actor,
        chat_type="group" if case == "group" else "private",
        chat_id=OWNER if case == "other_private" else None,
        bot_data={"enforce_v52_readiness": True})
    if direct:
        asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin"))
    else:
        asyncio.run(rep_bot.handle_callback(update, context))
    text = output(update.callback_query)
    assert "SYNTHETIC_PRIVATE_PANEL" not in text
    assert "synthetic-private.invalid" not in text
    assert "پنل موردنظر وجود ندارد" not in text  # no existence oracle
    assert any(word in text for word in ("مجاز", "مسدود", "دسترسی"))


@pytest.mark.parametrize("callback,expected", [("v52:panels", "SYNTHETIC_PRIVATE_PANEL"),
                                               ("v52:panel:801", "synthetic-private.invalid")])
def test_c11_ready_root_reads_still_work(lab, monkeypatch, callback, expected):
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    update, context = _event(callback, bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    assert expected in output(update.callback_query)


@pytest.mark.parametrize("prefix", ["persona", "home"])
@pytest.mark.parametrize("ui", [0, 1])
@pytest.mark.parametrize("enforce", [False, True])
def test_c01_root_roundtrip_uses_real_desk_buttons(lab, prefix, ui, enforce):
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=? WHERE key='v52_ui_enabled'", (str(ui),))
    update, context = _event("v52:persona:admin", bot_data={
        "enforce_v52_readiness": enforce, "legacy_only": not enforce})
    for target, stored in [("admin", "admin"), ("rep", "rep"), ("user", "end_user"),
                           ("rep", "rep"), ("admin", "admin"), ("user", "end_user"), ("admin", "admin")]:
        update.callback_query.data = f"v52:{prefix}:{target}"
        update.callback_query.edit_message_text.reset_mock()
        asyncio.run(rep_bot.handle_callback(update, context))
        assert _persona() == stored
        assert update.callback_query.edit_message_text.called
        markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
        if target != "admin":
            assert "v52:persona:admin" in callbacks
    assert not database.v52_feature_available("multipanel")
    update.callback_query.data = "v52:panels"
    update.callback_query.edit_message_text.reset_mock()
    asyncio.run(rep_bot.handle_callback(update, context))
    update.callback_query.edit_message_text.assert_not_called()


@pytest.mark.parametrize("prefix", ["persona", "home"])
@pytest.mark.parametrize("target", ["admin", "rep", "user"])
@pytest.mark.parametrize("case", ["blocked", "group", "other_private", "forged_role"])
def test_c01_navigation_rechecks_scope_and_identity(lab, prefix, target, case):
    actor = OWNER if case == "forged_role" else ROOT
    if case == "forged_role":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET role='super_admin' WHERE telegram_id=?", (OWNER,))
    if case == "blocked":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))
    update, context = _event(f"v52:{prefix}:{target}", actor=actor,
        chat_type="group" if case == "group" else "private",
        chat_id=OWNER if case == "other_private" else None,
        bot_data={"enforce_v52_readiness": True})
    before = _persona(actor)
    asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin"))
    if case == "forged_role" and target == "user":
        assert _persona(actor) == "end_user"  # an ordinary user may use their own desk
    else:
        assert _persona(actor) == before
        update.callback_query.edit_message_text.assert_not_called()
        assert update.callback_query.answer.call_args.kwargs["show_alert"]


def test_c01_representative_can_return_from_own_customer_desk(lab):
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET telegram_id=? WHERE id=202", (OWNER,))
    update, context = _event("v52:persona:rep", actor=OWNER, bot_data={"enforce_v52_readiness": True})
    for target in ("rep", "user", "rep"):
        update.callback_query.data = "v52:persona:" + target
        asyncio.run(rep_bot.handle_callback(update, context))
        assert _persona(OWNER) == ("end_user" if target == "user" else target)
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=0 WHERE id=202")
    update.callback_query.data = "v52:persona:rep"
    update.callback_query.edit_message_text.reset_mock()
    asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="rep", rep={"id": 202}))
    update.callback_query.edit_message_text.assert_not_called()


@pytest.mark.parametrize("case", ["no_membership", "ambiguous", "inactive", "deleted"])
def test_c01_caller_supplied_representative_never_authorizes_navigation(lab, case):
    with database.get_db() as conn:
        if case != "no_membership":
            conn.execute("UPDATE representatives SET telegram_id=? WHERE id=202", (OWNER,))
        if case == "ambiguous":
            conn.execute("INSERT INTO representatives(rep_code,name,telegram_id,scope_filter) VALUES('SYN2','Synthetic',?,'')", (OWNER,))
        if case == "inactive":
            conn.execute("UPDATE representatives SET is_active=0 WHERE id=202")
        if case == "deleted":
            conn.execute("UPDATE representatives SET deleted_at=1 WHERE id=202")
    before = _persona(OWNER)
    update, context = _event("v52:persona:rep", actor=OWNER, bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin", rep={"id": 202}))
    assert _persona(OWNER) == before
    update.callback_query.edit_message_text.assert_not_called()


_PRIMARY_AFFORDANCES = {
    "admin": {"panels": "v52:panels", "bots": "v52:bots", "domains": "v52:domains",
              "cards": "v52:cards", "plans": "v52:plans", "shop": "v52:shop", "salestatus": "v52:salestatus",
              "adminsvc": "v52:adminsvc:active:1",
              "tickets": "v52:tickets", "ticketsettings": "v52:ticketsettings",
              "abuse_admin": "v52:abuse:list", "tiers": "v52:tiers",
              "forums": "v52:forums:root", "coupons": "v52:coupons"},
    "rep": {"profiles": "v52:profiles", "shop": "v52:shop", "service": "v52:service",
            "issuance": "v52:ri",
            "salesorders": "v52:salesorders",
            "tickets": "v52:tickets", "domains": "v52:domains"},
    "user": {"orders": "v52:orders", "catalog": "v52:shop:catalog", "profiles": "v52:profiles",
             "tickets": "v52:tickets", "abuse_user": "v52:abuse",
             "service": "v52:service"},
}


def _observed_primary_buttons(persona, keyboard, *, enforce=True):
    buttons = {b.callback_data: b.text for row in keyboard.inline_keyboard for b in row}
    if persona == "user":
        # The gated affordances moved under the corresponding menu headings.
        gated = set(_PRIMARY_AFFORDANCES["user"].values()) - {"v52:service"}
        gated |= {"v52:featurehelp:" + k for k in _PRIMARY_AFFORDANCES["user"] if k != "service"}
        for route in ("user:goods_hub", "user:support_hub", "user:services"):
            update, context = _event(route, actor=OWNER, bot_data={"enforce_v52_readiness": enforce})
            asyncio.run(rep_bot.handle_callback(update, context))
            markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            buttons.update({b.callback_data: b.text for row in markup.inline_keyboard for b in row
                            if b.callback_data in gated})
    return buttons


@pytest.mark.parametrize("ready", ["corefinance", "multipanel", "multibot", "subgateway", "digital", "support", "forums", "uuid_disconnect", "four", "all"])
def test_c02_three_menus_offer_ready_actions_or_readonly_guidance(lab, monkeypatch, ready):
    from readiness_service import FEATURES
    gates = (set(FEATURES) if ready == "all" else
             {"digital", "support", "forums", "multibot"} if ready == "four" else {ready})
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature is None or feature in gates)
    for persona, keyboard in (
        ("admin", admin_panel.build_admin_main_keyboard()),
        ("rep", rep_panel.build_rep_main_keyboard()),
        ("user", user_portal.build_user_portal_keyboard()),
    ):
        buttons = _observed_primary_buttons(persona, keyboard)
        assert all(len(route.encode()) <= 64 for route in buttons)
        expected = set()
        for key, route in _PRIMARY_AFFORDANCES[persona].items():
            gate = rep_bot._v52_route_feature(route, persona=persona)
            ready_action = (gate in {None, "preview"} or gate in gates) and not (persona == "user" and key == "service")
            help_route = "v52:featurehelp:" + key
            assert (route in buttons) is ready_action
            assert (help_route in buttons) is not ready_action
            chosen = route if ready_action else help_route
            assert ("غیرفعال" in buttons[chosen]) is not ready_action
            expected.add(chosen)
        assert {k for k in buttons if k.startswith("v52:") and not k.startswith("v52:persona:")} == expected


@pytest.mark.parametrize("persona,key,expected", [
    ("admin","panels","مهاجرت"), ("admin","forums","مدیریت تاپیک"),
    ("rep","domains","با مدیر"), ("user","service","با مدیر"),
    ("user","catalog","با مدیر"), ("user","tickets","با مدیر"),
])
def test_feature_help_is_role_specific_and_readonly(lab, monkeypatch, persona, key, expected):
    actor = ROOT if persona == "admin" else OWNER
    with database.get_db() as conn:
        if persona == "rep":
            conn.execute("UPDATE representatives SET telegram_id=? WHERE id=202", (OWNER,))
        conn.execute("INSERT INTO user_settings(user_id,first_connect_mode,active_persona) VALUES(?,0,?) "
                     "ON CONFLICT(user_id) DO UPDATE SET active_persona=excluded.active_persona",
                     (actor, "end_user" if persona == "user" else persona))
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature is None)
    def dump():
        with database.get_db() as conn:
            return tuple(conn.iterdump())
    before = dump()
    update, context = _event("v52:featurehelp:" + key, actor=actor,
                            bot_data={"enforce_v52_readiness": True})
    # Direct bridge role parameter is deliberately wrong; real identity must win.
    asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin" if persona != "admin" else "end_user"))
    text = output(update.callback_query)
    assert expected in text and "غیرفعال" in text
    assert "synthetic-private.invalid" not in text and "SYNTHETIC_PRIVATE_PANEL" not in text
    markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    assert {b.callback_data for row in markup.inline_keyboard for b in row} == {"v52:home:" + persona}
    assert any("بازگشت" in b.text for row in markup.inline_keyboard for b in row)
    assert dump() == before


@pytest.mark.parametrize("case", ["ordinary", "forged_role", "blocked", "group", "wrong_chat", "unknown_key", "unknown_actor", "retired"])
def test_feature_help_denies_bad_identity_or_unknown_route(lab, monkeypatch, case):
    actor = ROOT if case in {"blocked","group","wrong_chat","unknown_key","retired"} else OWNER
    if case == "unknown_actor":
        actor = 99999
    with database.get_db() as conn:
        conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (ROOT,))
        if case == "forged_role":
            conn.execute("UPDATE bot_users SET role='super_admin' WHERE telegram_id=?", (OWNER,))
        if case == "blocked":
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))
    if case == "retired":
        import telegram_identity
        monkeypatch.setattr(telegram_identity,"retired",lambda conn, actor_id: True)
    update, context = _event("v52:featurehelp:" + ("madeup" if case == "unknown_key" else "panels"),
                            actor=actor, chat_type="group" if case == "group" else "private",
                            chat_id=OWNER if case == "wrong_chat" else None,
                            bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="super_admin"))
    assert not update.callback_query.edit_message_text.called
    assert update.callback_query.answer.call_args.kwargs["show_alert"]
    assert "مدیریت پنل" not in output(update.callback_query)


@pytest.mark.parametrize("ui,expected", [(0, "خاموش"), (1, "شواهد")])
def test_c02_callback_message_distinguishes_ui_from_feature_evidence(lab, ui, expected):
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=? WHERE key='v52_ui_enabled'", (str(ui),))
    update, context = _event("v52:panels", bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    text = update.callback_query.answer.call_args.args[0]
    assert expected in text
    assert "مدیریت پنل" in text
    assert "یا خاموش" not in text


class ForumBot:
    def __init__(self, *, timeout=False, rights=True):
        self.id = BOT
        self.creates = []
        self.edits = []
        self.timeout, self.rights = timeout, rights
        self.get_my_commands = AsyncMock(return_value=())
        self.get_chat_menu_button = AsyncMock()
        self.set_my_commands = AsyncMock(return_value=True)
        self.set_chat_menu_button = AsyncMock(return_value=True)
        self.get_me = AsyncMock(return_value=SimpleNamespace(id=BOT, username="synthetic_primary"))

    async def get_chat(self, **kwargs):
        return {"type": "supergroup", "is_forum": True}

    async def get_chat_member(self, **kwargs):
        return {"status": "administrator", "can_manage_topics": self.rights, "can_pin_messages": True}

    async def create_forum_topic(self, **kwargs):
        self.creates.append(kwargs)
        if self.timeout:
            raise TimeoutError("synthetic uncertain create")
        return {"message_thread_id": 710 + len(self.creates)}

    async def edit_forum_topic(self, **kwargs):
        self.edits.append(kwargs)


def setup_startup(monkeypatch, *, ready=True, migrations=True, group=-100001):
    monkeypatch.setattr(config, "read_v52_settings", lambda: SimpleNamespace(migrations_enabled=migrations))
    monkeypatch.setattr(database, "bootstrap_v52_installation", lambda **kwargs: {"synthetic": True})
    monkeypatch.setattr(database, "get_main_group_id", lambda: group)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: ready)


@pytest.mark.parametrize("timeout,rights", [(False, True), (True, True), (False, False)])
def test_c09_single_startup_repeat_has_no_duplicate_topics(lab, monkeypatch, timeout, rights):
    setup_startup(monkeypatch)
    bot = ForumBot(timeout=timeout, rights=rights)
    app = SimpleNamespace(bot=bot, bot_data={})
    workers = []
    monkeypatch.setattr(rep_bot, "_start_application_workers", lambda app: workers.append(app))
    async def exercise():
        await rep_bot._post_init_single_bot(app)
        await rep_bot._post_init_single_bot(app)
    asyncio.run(exercise())
    assert len(bot.creates) == (6 if rights else 0)
    with database.get_db() as conn:
        states = [r[0] for r in conn.execute("SELECT state FROM forum_topics")]
    assert states == (["unknown" if timeout else "active"] * 6 if rights else [])
    assert not bot.edits
    assert workers == [app, app]


@pytest.mark.parametrize("ready,migrations,group", [(False, True, -100001), (True, False, -100001), (True, True, 0)])
def test_c09_startup_still_respects_each_gate(lab, monkeypatch, ready, migrations, group):
    setup_startup(monkeypatch, ready=ready, migrations=migrations, group=group)
    bot = ForumBot()
    asyncio.run(rep_bot._bootstrap_v52_startup(SimpleNamespace(bot=bot, bot_data={})))
    assert not bot.creates


def test_c09_real_multibot_loop_runs_primary_startup_once_per_application(lab, monkeypatch):
    from crypto_store import encrypt_secret
    setup_startup(monkeypatch)
    with database.get_db() as conn:
        for bot_id in (BOT, OTHER_BOT):
            conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?", (
                encrypt_secret(f"{bot_id}:synthetic", "hstagent/columns/v1"), bot_id))
    bot = ForumBot()
    made = []
    real_run = runtime.run_registered_bots
    def factory(token):
        app = App(token)
        if app.bot.id == BOT:
            app.bot = bot
        app.add_error_handler = lambda handler: None
        made.append(app)
        return app
    async def reconcile(conn, **kwargs):
        return await real_run(conn, application_factory=factory, **kwargs)
    cycles = []
    async def tick(seconds):
        cycles.append(seconds)
        if len(cycles) == 1:
            with database.get_db() as conn:
                conn.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id=?", (BOT,))
        elif len(cycles) == 2:
            with database.get_db() as conn:
                conn.execute("UPDATE bot_registry SET status='active' WHERE bot_id=?", (BOT,))
        elif len(cycles) == 4:
            raise asyncio.CancelledError()
    monkeypatch.setattr(runtime, "run_registered_bots", reconcile)
    monkeypatch.setattr(rep_bot, "BOT_TOKEN", f"{BOT}:synthetic")
    monkeypatch.setattr(rep_bot, "_start_application_workers", lambda *a, **kw: None)
    monkeypatch.setattr(rep_bot.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rep_bot._run_multi_bot_runtime())
    assert len(bot.creates) == 6  # includes recovery and another normal reconciliation
    assert bot.get_me.await_count == 2  # only primary Application startup/recovery
    assert len(made) == 3 and not runtime._ACTIVE


@pytest.mark.parametrize("failure", ["identity", "hook", "cancel"])
def test_c09_hook_runs_after_identity_and_cleans_partial_start(lab, failure):
    from crypto_store import encrypt_secret
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?", (
            encrypt_secret(f"{BOT}:synthetic", "hstagent/columns/v1"), BOT))
        conn.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id<>?", (BOT,))
    made, calls = [], []
    def factory(token):
        app = App(token)
        if failure == "identity":
            app.bot.id = BOT + 1
        made.append(app)
        return app
    async def hook(app, bot_id):
        calls.append(bot_id)
        assert [e[0] for e in app.events] == ["initialize"]
        if failure == "cancel":
            raise asyncio.CancelledError()
        raise RuntimeError("synthetic startup failure")
    async def exercise():
        with database.get_db() as conn:
            state = await runtime.run_registered_bots(conn, database=database, scheduler=object(),
                handler_factory=lambda *a: [], application_factory=factory, startup_hook=hook)
            assert state["failed_bot_ids"] == [BOT] and not state["applications"]
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(exercise())
    else:
        asyncio.run(exercise())
    assert calls == ([] if failure == "identity" else [BOT])
    assert [e[0] for e in made[0].events] == ["initialize", "shutdown"]
    assert not runtime._ACTIVE


def test_c09_failed_cleanup_retains_application_before_retry(lab):
    from crypto_store import encrypt_secret
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?", (
            encrypt_secret(f"{BOT}:synthetic", "hstagent/columns/v1"), BOT))
        conn.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id<>?", (BOT,))
    made, calls = [], []
    def factory(token):
        app = App(token)
        app.fail_shutdown = not made
        made.append(app)
        return app
    async def hook(app, bot_id):
        calls.append(bot_id)
        if len(calls) == 1:
            raise RuntimeError("synthetic hook failure")
    async def exercise():
        with database.get_db() as conn:
            args = dict(database=database, scheduler=object(), handler_factory=lambda *a: [],
                        application_factory=factory, startup_hook=hook)
            first = await runtime.run_registered_bots(conn, **args)
            again = await runtime.run_registered_bots(conn, **args)
            assert len(made) == 1 and calls == [BOT]
            assert first["records"][BOT]["application"] is again["records"][BOT]["application"]
            made[0].fail_shutdown = False
            recovered = await runtime.run_registered_bots(conn, **args)
            repeat = await runtime.run_registered_bots(conn, **args)
            assert calls == [BOT, BOT] and len(made) == 2
            assert recovered["applications"][BOT] is repeat["applications"][BOT]
            assert [e[0] for e in made[1].events] == ["initialize", "start", "poll"]
            await runtime.stop_registered_bots(repeat)
    asyncio.run(exercise())
    assert not runtime._ACTIVE



@pytest.mark.parametrize("finance,digital", [(False, False), (True, False), (False, True), (True, True)])
def test_user_service_and_digital_catalogues_have_independent_gates(lab, monkeypatch, finance, digital):
    import purchase_checkout

    availability = {None: finance or digital, "corefinance": finance, "digital": digital}
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: availability.get(feature, False))
    def menu():
        return {b.callback_data: b.text for row in user_portal.build_user_portal_keyboard().inline_keyboard for b in row}

    buttons = menu()
    if finance or digital:
        assert "v52:shop" not in buttons
        assert "غیرفعال" in buttons["v52:featurehelp:service"]  # missing panel credential, no sale
    else:
        # Legacy presentation is separately selected when all v5.2 gates are off.
        assert "user:buy_service" in buttons and "v52:shop" not in buttons
    assert ("user:goods_hub" in buttons) is bool(finance or digital)
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET auth_cipher='synthetic-only',for_end_users=1 WHERE id=801")
    if finance or digital:
        after = menu()
        assert ("v52:service" in after) is finance
        assert ("v52:featurehelp:service" in after) is not finance
    catalogue_calls = []

    def catalogue(ctx, **kw):
        catalogue_calls.append(ctx)
        return [], []

    monkeypatch.setattr(purchase_checkout, "catalogue", catalogue)
    update, context = _event("v52:shop", actor=OWNER, bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    assert bool(catalogue_calls) is finance
    assert update.callback_query.edit_message_text.called is finance
    if not finance:
        assert update.callback_query.answer.call_args.kwargs["show_alert"]
    assert rep_bot._v52_route_is_blocked(context, "v52:shop:catalog") is not digital
    assert not rep_bot._v52_route_is_blocked(context, "v52:orders")


def _fresh_root_database(tmp_path, monkeypatch):
    from pathlib import Path
    from migrations_runner import apply_migrations

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "fresh.sqlite3")
    for module in (config, database, rep_bot):
        monkeypatch.setattr(module, "ADMIN_TELEGRAM_ID", ROOT)
    database.init_db()
    with database.get_db() as conn:
        apply_migrations(conn, Path(database.__file__).with_name("migrations"), now=1_800_000_000)
        for key, value in (
            ("v52_persona_switcher_enabled", "1"),
            ("v52_multi_bot_enabled", "0"),
            ("v52_ui_enabled", "0"),
        ):
            conn.execute("UPDATE system_settings SET value=? WHERE key=?", (value, key))


def _fresh_start(*, actor=ROOT, chat_type="private", chat_id=None):
    update, context = _event("start", actor=actor, chat_type=chat_type, chat_id=chat_id,
                             bot_data={"enforce_v52_readiness": True})
    update.message = update.effective_message
    update.message.reply_text = AsyncMock()
    asyncio.run(rep_bot.start_cmd(update, context))
    return update


@pytest.mark.parametrize("existing_balance", [None, 137])
def test_fresh_root_opens_all_desks_with_finance_and_multibot_off(tmp_path, monkeypatch, existing_balance):
    _fresh_root_database(tmp_path, monkeypatch)
    if existing_balance is not None:
        with database.get_db() as conn:
            conn.execute("INSERT INTO user_wallets(user_id,balance_toman) VALUES(?,?)", (ROOT, existing_balance))
    initial = _fresh_start()
    assert _persona() == "admin"
    initial.message.reply_text.assert_awaited()
    keyboard = initial.message.reply_text.await_args.kwargs["reply_markup"]
    assert any(b.callback_data == "admin:reserves" and "(0)" in b.text
               for row in keyboard.inline_keyboard for b in row)
    assert not database.v52_feature_available("corefinance")
    assert not database.v52_feature_available("multibot")
    for target, expected in (("user", "end_user"), ("rep", "rep"), ("admin", "admin")):
        update, context = _event("v52:persona:" + target, bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        assert _persona() == expected
        update.callback_query.edit_message_text.assert_awaited()
        _fresh_start()
        assert _persona() == expected
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM representatives WHERE rep_code='root_admin_rep'").fetchone()[0] == 1
        assert conn.execute("SELECT balance_toman FROM user_wallets WHERE user_id=?", (ROOT,)).fetchone()[0] == (existing_balance or 0)
        for table in ("bot_customers", "payment_orders", "financial_ledger", "accounts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("case", ["foreign_actor", "wrong_private_chat", "blocked", "retired"])
def test_root_desk_bootstrap_excludes_untrusted_context(tmp_path, monkeypatch, case):
    _fresh_root_database(tmp_path, monkeypatch)
    actor = OWNER if case == "foreign_actor" else ROOT
    chat_id = OWNER if case == "wrong_private_chat" else actor
    with database.get_db() as conn:
        if case == "blocked":
            conn.execute("INSERT INTO bot_users(telegram_id,role,is_blocked) VALUES(?,'end_user',1)", (ROOT,))
        if case == "retired":
            from telegram_identity import ensure_schema

            ensure_schema(conn)
            conn.execute("INSERT INTO telegram_identity_transfers VALUES(?,?,?,?,?)",
                         (ROOT, ROOT + 10, ROOT, 0, "fixture-retired"))
    if case == "wrong_private_chat":
        monkeypatch.setattr("reservation_service.visible_pending", lambda ctx: pytest.fail("unexpected queue read"))
    started = _fresh_start(actor=actor, chat_id=chat_id)
    if case == "wrong_private_chat":
        assert not any(call.kwargs.get("reply_markup") for call in started.message.reply_text.await_args_list)
    with database.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM representatives WHERE rep_code='root_admin_rep'").fetchone()
        assert not conn.execute("SELECT 1 FROM user_settings WHERE user_id=?", (ROOT,)).fetchone()
        assert not conn.execute("SELECT 1 FROM user_wallets WHERE user_id=?", (ROOT,)).fetchone()


@pytest.mark.parametrize("persona", ["admin", "rep", "user"])
def test_enforced_all_closed_primary_capabilities_remain_visible(lab, monkeypatch, persona):
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: False)
    update, context = _event("v52:persona:" + persona, bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    buttons = _observed_primary_buttons(persona, markup)
    # This entry point switches the configured root into each workspace.
    gated = {key: route for key, route in _PRIMARY_AFFORDANCES[persona].items()
             if key not in {"orders", "salestatus", "issuance", "adminsvc"}}
    assert "v52:ri" not in buttons and "v52:featurehelp:issuance" not in buttons
    expected = {"v52:featurehelp:" + key for key in gated}
    assert {route for route in buttons if route.startswith("v52:featurehelp:")} == expected
    assert all("غیرفعال" in buttons[route] for route in expected)
    assert not set(gated.values()) & set(buttons)
    if persona == "user":
        assert buttons["v52:orders"] == "📋 سفارش‌های من"
    if persona == "admin":
        assert buttons["v52:salestatus"] == "وضعیت فروش سرویس"
        assert buttons["v52:adminsvc:active:1"] == "📋 فهرست سرویس‌ها"
    assert "user:buy_service" not in buttons
    assert all(len(route.encode()) <= 64 for route in buttons)


@pytest.mark.parametrize("persona", ["admin", "rep", "user"])
def test_non_enforced_legacy_menu_still_supported(lab, monkeypatch, persona):
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: False)
    update, context = _event("v52:persona:" + persona, bot_data={"legacy_only": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    buttons = {b.callback_data for row in markup.inline_keyboard for b in row}
    assert not any(route.startswith("v52:featurehelp:") for route in buttons)
    assert ("user:buy_service" in buttons) is (persona == "user")


@pytest.mark.parametrize('stored,route,event,parent,label',[
    ('admin','panel_connection_name','text','v52:panels','مدیریت پنل‌ها'),
    ('rep','support_reply','text','v52:tickets','پشتیبانی'),
    ('admin','support_reply','photo','v52:tickets','پشتیبانی'),
    ('rep','support_reply','photo','v52:tickets','پشتیبانی'),
    ('end_user','support_ticket_body','text','v52:newticket','پشتیبانی'),
    ('end_user','support_ticket_body','photo','v52:newticket','پشتیبانی'),
])
def test_readiness_closed_mid_draft_preserves_original_and_persona(lab,monkeypatch,stored,route,event,parent,label):
    import time, v52_router
    with database.get_db() as conn:
        conn.execute('UPDATE user_settings SET active_persona=? WHERE user_id=?',(stored,ROOT))
    u,c=_event('v52:home:admin',bot_data={'enforce_v52_readiness':True})
    u.message=u.effective_message;u.callback_query=None
    u.message.reply_text=AsyncMock();u.message.text='SYNTHETIC_PRIVATE_INPUT'
    u.message.photo=[SimpleNamespace(file_id='SYNTHETIC_PRIVATE_PHOTO')] if event=='photo' else []
    monkeypatch.setattr(database,'v52_feature_available',lambda feature=None:False)
    def no_dispatch(*args,**kwargs):raise AssertionError('closed gate reached the action')
    monkeypatch.setattr(rep_bot,'_v52_actor_context',no_dispatch)
    identity=dict(bot_id=BOT,actor_tg_id=ROOT,chat_id=ROOT)
    v52_router.DEFAULT_FSM.clear(identity)
    entry=v52_router.DEFAULT_FSM.set(identity,route,payload={'synthetic':1},parent_callback=parent,now=int(time.time()))
    try:
        assert asyncio.run((rep_bot._route_v52_fsm_text if event=='text' else rep_bot._route_v52_fsm_photo)(u,c))
        assert v52_router.DEFAULT_FSM.peek(identity,now=int(time.time())) is entry
        args=u.message.reply_text.call_args
        assert label in args.args[0] and 'پیش‌نویس تا پایان مهلت قبلی' in args.args[0]
        assert 'SYNTHETIC_PRIVATE' not in args.args[0]
        cb=[b.callback_data for row in args.kwargs['reply_markup'].inline_keyboard for b in row]
        assert cb==['v52:home:'+('user' if stored=='end_user' else stored)]
    finally:v52_router.DEFAULT_FSM.clear(identity)


@pytest.mark.parametrize('mode',['replacement','expired'])
def test_closed_draft_does_not_replace_new_form_or_extend_ttl(lab,monkeypatch,mode):
    import time,v52_router
    monkeypatch.setattr(database,'v52_feature_available',lambda feature=None:False)
    u,c=_event('v52:home:admin',bot_data={'enforce_v52_readiness':True})
    u.message=u.effective_message;u.callback_query=None;u.message.reply_text=AsyncMock()
    identity=dict(bot_id=BOT,actor_tg_id=ROOT,chat_id=ROOT)
    v52_router.DEFAULT_FSM.clear(identity)
    now=int(time.time());entry=v52_router.DEFAULT_FSM.set(identity,'support_reply',now=now)
    original=v52_router.route_text; replacement=[]
    def route(*args,**kwargs):
        result=original(*args,**kwargs)
        if mode=='replacement':replacement.append(v52_router.DEFAULT_FSM.set(identity,'support_ticket_body',now=now))
        else:monkeypatch.setattr(rep_bot.time,'time',lambda:entry.expires_at)
        return result
    monkeypatch.setattr(v52_router,'route_text',route)
    try:
        assert asyncio.run(rep_bot._route_v52_fsm_text(u,c))
        assert v52_router.DEFAULT_FSM.peek(identity,now=int(time.time())) is (replacement[0] if replacement else None)
        assert 'پیش‌نویس تا پایان مهلت قبلی' not in u.message.reply_text.call_args.args[0]
    finally:v52_router.DEFAULT_FSM.clear(identity)


@pytest.mark.parametrize('action,feature,persona,label',[
    ('profile.pause','corefinance','user','خرید و امور مالی'),
    ('bot.disable','multibot','admin','مدیریت بات‌ها'),
    ('rotate_subscription_url','multipanel','user','مدیریت پنل‌ها'),
    ('rotate_connection_credentials','multipanel','user','مدیریت پنل‌ها'),
])
def test_closed_confirmation_guidance_leaves_nonce_unconsumed(lab,monkeypatch,action,feature,persona,label):
    import time
    from confirmation_service import create_confirmation
    now=int(time.time());actor=ROOT if persona=='admin' else OWNER
    context=SimpleNamespace(bot_data={'enforce_v52_readiness':True})
    monkeypatch.setattr(database,'v52_feature_available',lambda requested=None:requested!=feature)
    with database.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        rec=create_confirmation(conn,actor_tg_id=actor,bot_id=BOT,action=action,target_type='synthetic',target_id=999,expected_revision=1,payload={},now=now)
    def no_dispatch(*args,**kwargs):raise AssertionError('closed confirmation reached action')
    for name in ('_v52_apply_profile_confirmation','_v52_apply_bot_action','_v52_account_rotation'):
        monkeypatch.setattr(rep_bot,name,no_dispatch)
    ctx=dict(actor_tg_id=actor,bot_id=BOT,chat_id=actor,chat_type='private')
    page=rep_bot._v52_consume_confirmation(ctx,persona,rec['nonce'],context=context)
    assert page.kind=='error' and label in page.text and 'هیچ تغییری انجام نشد' in page.text
    assert 'v52:home:'+persona in [b.callback_data for row in page.reply_markup.inline_keyboard for b in row]
    with database.get_db() as conn:
        row=conn.execute('SELECT consumed_at,operation_id,expires_at FROM action_confirmations WHERE nonce=?',(rec['nonce'],)).fetchone()
        assert tuple(row)==(None,None,rec['expires_at'])
