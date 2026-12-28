"""CP0166 genuine entrypoint regressions (SVC-31, SVC-62)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import rep_bot
from test_callback_confirmations import db  # noqa: F401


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


def test_entrypoint_root_admin_home():
    import v52_router
    route = v52_router.route_callback("v52:home:admin")
    assert route.handler == "route_home" and route.params == {"persona": "admin"}
    assert route.scope == "persona"
    inventory = {(i["handler"], i["scope"]) for i in v52_router.callback_inventory()}
    assert ("route_home", "persona") in inventory


def test_entrypoint_rep_seller_home():
    import v52_router
    route = v52_router.route_callback("v52:home:rep")
    assert route.handler == "route_home" and route.params == {"persona": "rep"}
    # New callbacks from remaining packages are registered with scopes.
    for callback, handler in (
            ("v52:shop:page:2", "show_service_catalogue"),
            ("v52:service:page:2", "show_service_catalogue"),
            ("v52:shop:search", "begin_catalogue_search"),
            ("v52:salesorders", "list_sales_orders"),
            ("v52:salesorders:1:order-1", "show_sales_order_detail")):
        resolved = v52_router.route_callback(callback)
        assert resolved.handler == handler, callback
    assert "catalogue_search" in v52_router.TEXT_STATES
    assert "unknown_decision" in v52_router.TEXT_STATES


def test_callback_inventory_handlers_have_dispatch():
    """SVC-27: every inventory handler is dispatched somewhere in rep_bot."""
    import pathlib
    import v52_router
    source = pathlib.Path(rep_bot.__file__).read_text(encoding="utf-8")
    # Handlers dispatched by callback prefix / dedicated helper, with the
    # exact source evidence that must remain present.
    special = {
        "show_feature_help": "_v52_show_feature_help",
        "goods_resend_preview": "v52:goodsresend:",
        "goods_resend_confirm": "v52:goodsresendok:",
        "confirm_additional_payment": "additional_payment",
        "edit_bank_card": "v52:card:",
        "show_configs": "v52:cfg:",
        "deliver_config_qr": "v52:qr:",
        "deliver_all_configs": "v52:allcfg:",
    }
    missing = []
    for item in v52_router.callback_inventory():
        handler = item["handler"]
        if handler.startswith("wizard_"):
            continue  # shared wizard engine dispatch
        if handler in special:
            if special[handler] not in source:
                missing.append(handler)
        elif f'"{handler}"' not in source and f"'{handler}'" not in source:
            missing.append(handler)
    assert missing == []


# --- Real dispatch: admin/rep entrypoints, role + tenant + private chat ---

def _dispatch_fixture(db):
    import database
    from test_callback_confirmations import BOT, OTHER_BOT
    from test_cp0166_auth_finance import REP1, REP2, _tree

    database.ADMIN_TELEGRAM_ID = 777
    with database.get_db() as conn:
        _tree(conn)  # OTHER_BOT owned by REP1
        conn.execute(
            "INSERT INTO bot_registry(bot_id,rep_id,is_primary,status,revision) "
            "VALUES(9004,?,0,'active',1)", (REP2,))
        conn.execute(
            "UPDATE system_settings SET value='0' "
            "WHERE key='v52_persona_switcher_enabled'")
    return BOT, OTHER_BOT, 9004


def _press_callback(callback, *, actor, bot, chat_type="private", chat_id=None):
    answers, edits = [], []

    async def answer(*args, **kwargs):
        answers.append(args[0] if args else "")

    async def edit(text, **kwargs):
        edits.append(text)

    async def reply(text, **kwargs):
        edits.append(text)

    message = SimpleNamespace(
        message_thread_id=None, chat=SimpleNamespace(
            id=actor if chat_type == "private" else -51, type=chat_type),
        reply_text=reply, edit_message_text=edit, edit_text=edit,
        caption=None, photo=None, document=None,
    )
    query = SimpleNamespace(
        data=callback, answer=answer, edit_message_text=edit, message=message)
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=actor, username="synthetic", full_name="Synthetic"),
        effective_chat=SimpleNamespace(
            id=chat_id if chat_id is not None else (actor if chat_type == "private" else -51),
            type=chat_type),
        effective_message=message, message=message,
    )
    context = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data={}, bot_data={})
    asyncio.run(rep_bot.handle_callback(update, context))
    return answers, edits


def test_admin_entrypoint_dispatch_role_tenant_private(db):
    from test_callback_confirmations import DISABLED_BOT, OWNER, ROOT
    from test_cp0166_auth_finance import REP1_TG
    import authorization_policy

    primary, rep_bot_id, _sibling = _dispatch_fixture(db)
    # Positive: root, primary bot, own private chat reaches the admin surface.
    answers, edits = _press_callback("admin:main", actor=ROOT, bot=primary)
    assert authorization_policy.DENIED not in answers
    assert edits or answers != [authorization_policy.DENIED]
    # Root in a rep tenant bot never opens the admin desk there.
    answers, _ = _press_callback("admin:main", actor=ROOT, bot=rep_bot_id)
    assert authorization_policy.DENIED in answers
    answers, _ = _press_callback("v52:home:admin", actor=ROOT, bot=rep_bot_id)
    assert authorization_policy.DENIED in answers
    # Wrong roles, disabled bot, group and foreign private chat are denied.
    for actor, bot, kwargs in (
        (OWNER, primary, {}),
        (REP1_TG, primary, {}),
        (ROOT, DISABLED_BOT, {}),
        (ROOT, primary, {"chat_type": "supergroup"}),
        (ROOT, primary, {"chat_id": OWNER}),
    ):
        answers, _ = _press_callback("admin:main", actor=actor, bot=bot, **kwargs)
        assert any("⛔" in str(item) or item == authorization_policy.DENIED
                   for item in answers), (actor, bot, kwargs, answers)


def test_rep_entrypoint_dispatch_role_tenant_private(db):
    from test_callback_confirmations import DISABLED_BOT, OWNER, ROOT
    from test_cp0166_auth_finance import REP1_TG, REP2_TG
    import authorization_policy

    primary, own_bot, sibling_bot = _dispatch_fixture(db)
    # Positive: rep desk in the primary bot and in the rep's own tenant bot.
    for bot in (primary, own_bot):
        answers, edits = _press_callback("rep:main", actor=REP1_TG, bot=bot)
        assert authorization_policy.DENIED not in answers, (bot, answers)
        assert edits, (bot, answers)
    # Sibling tenant, wrong roles, disabled bot, group, foreign private chat.
    for actor, bot, kwargs in (
        (REP1_TG, sibling_bot, {}),
        (REP2_TG, own_bot, {}),
        (OWNER, own_bot, {}),
        (ROOT, own_bot, {}),
        (REP1_TG, DISABLED_BOT, {}),
        (REP1_TG, own_bot, {"chat_type": "supergroup"}),
        (REP1_TG, own_bot, {"chat_id": OWNER}),
    ):
        answers, edits = _press_callback("rep:main", actor=actor, bot=bot, **kwargs)
        assert any("⛔" in str(item) or item == authorization_policy.DENIED
                   for item in answers), (actor, bot, kwargs, answers)
    answers, _ = _press_callback("v52:home:rep", actor=REP1_TG, bot=sibling_bot)
    assert authorization_policy.DENIED in answers


def test_start_command_tenant_desk_matrix(db, monkeypatch):
    from test_callback_confirmations import OWNER, ROOT
    from test_cp0166_auth_finance import REP1_TG

    primary, own_bot, sibling_bot = _dispatch_fixture(db)
    opened = []

    async def admin_dash(update, context, **kwargs):
        opened.append("admin")

    async def rep_dash(update, context, rep, **kwargs):
        opened.append("rep")

    async def user_portal(update, context, **kwargs):
        opened.append("user")

    monkeypatch.setattr(rep_bot.admin_panel, "show_admin_dashboard", admin_dash)
    monkeypatch.setattr(rep_bot.rep_panel, "show_rep_dashboard", rep_dash)
    monkeypatch.setattr(rep_bot.user_portal, "show_user_portal", user_portal)

    def start(actor, bot):
        message = SimpleNamespace(
            message_thread_id=None, reply_text=AsyncMock(), text="/start")
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=actor, username="synthetic", full_name="Synthetic"),
            effective_chat=SimpleNamespace(id=actor, type="private"),
            message=message, effective_message=message, callback_query=None,
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(id=bot), user_data={}, bot_data={}, args=[])
        asyncio.run(rep_bot.start_cmd(update, context))

    start(ROOT, primary)
    start(ROOT, own_bot)       # root desk never opens in a rep tenant
    start(REP1_TG, own_bot)
    start(REP1_TG, sibling_bot)  # rep desk never opens in a sibling tenant
    start(OWNER, own_bot)
    assert opened == ["admin", "user", "rep", "user", "user"]


def test_admin_new_account_text_never_allocates_or_locks(db, monkeypatch):
    from test_callback_confirmations import BOT, ROOT

    monkeypatch.setattr(rep_bot.database, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setattr(rep_bot.admin_panel, "process_admin_text_input", AsyncMock(return_value=False))

    def unexpected(*args, **kwargs):
        raise AssertionError("administrator text reached a mutation path")

    monkeypatch.setattr(rep_bot.xui_manager, "allocate_pool_client", unexpected)
    monkeypatch.setattr(rep_bot.database, "acquire_operation_lock", unexpected)
    monkeypatch.setattr(rep_bot.database, "create_rep_action_intent", unexpected)
    message = SimpleNamespace(
        text="اکانت جدید 20 گیگ 30 روز", message_thread_id=None,
        reply_to_message=None, reply_text=AsyncMock(),
    )
    update = SimpleNamespace(
        message=message, effective_message=message, callback_query=None,
        effective_user=SimpleNamespace(id=ROOT, full_name="Synthetic", username="synthetic"),
        effective_chat=SimpleNamespace(id=ROOT, type="private"),
    )
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={})
    intent, params = rep_bot.nlp_matcher.detect_intent(message.text)
    assert intent == "new_account" and (params["gb"], params["days"]) == (20, 30)
    asyncio.run(rep_bot.handle_message(update, context))
    message.reply_text.assert_awaited_once()
    assert "صدور مستقیم از پیام متنی بسته است" in message.reply_text.await_args.args[0]
    assert message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
