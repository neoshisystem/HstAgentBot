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


def test_admin_wallet_wizard_preserves_cutoff_and_holds(db, monkeypatch):
    import pytest
    import database
    from bootstrap_v52 import prepare_financial_activation, require_financial_activation
    from financial_service import reserve_holds
    from identity_service import ensure_personal_identity
    from report_service import reconcile_balances
    from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT

    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    with database.get_db() as conn:
        ensure_personal_identity(conn, ROOT)
    assert database.update_user_wallet_manual(OWNER, 1000, "legacy fixture", ROOT) == 1000
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        prepare_financial_activation(conn, offline_cutover=True, now=100)
        conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (ROOT,))
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(778899,'end_user')")

    chat = SimpleNamespace(id=ROOT, type="private")
    actor = SimpleNamespace(id=ROOT, full_name="Synthetic", username="synthetic")
    edit = AsyncMock()
    bot = SimpleNamespace(id=BOT, edit_message_text=edit)
    context = SimpleNamespace(bot=bot, user_data={}, bot_data={})
    prompt = SimpleNamespace(message_id=21, message_thread_id=None, chat=chat, text="",
                             photo=None, document=None, caption=None, reply_text=AsyncMock(),
                             edit_text=edit, edit_message_text=edit)

    def press(callback):
        query = SimpleNamespace(data=callback, message=prompt, answer=AsyncMock(), edit_message_text=edit)
        update = SimpleNamespace(effective_user=actor, effective_chat=chat, effective_message=prompt,
                                 message=prompt, callback_query=query)
        asyncio.run(rep_bot.handle_callback(update, context))

    def preview(target, delta):
        press(f"admin:prompt_charge_user:{target}")
        message = SimpleNamespace(text=str(delta), message_thread_id=None, delete=AsyncMock(),
                                  reply_text=AsyncMock(), reply_to_message=None)
        update = SimpleNamespace(effective_user=actor, effective_chat=chat, effective_message=message,
                                 message=message, callback_query=None)
        asyncio.run(rep_bot.handle_message(update, context))
        return next(b.callback_data for row in edit.call_args.kwargs["reply_markup"].inline_keyboard
                    for b in row if b.callback_data.startswith("v52:wz:confirm:"))

    confirmation = preview(ROOT, 80000)
    press(confirmation)
    press(confirmation)
    args = {"bot_id": BOT, "confirmation_version": confirmation.rsplit(":", 1)[1], "expected_balance": 0}
    assert database.update_user_wallet_manual(ROOT, 80000, "شارژ / کسر دستی توسط ادمین کل", ROOT, **args) == 80000
    with pytest.raises(ValueError):
        database.update_user_wallet_manual(ROOT, 1, "شارژ / کسر دستی توسط ادمین کل", ROOT, **args)
    with pytest.raises(PermissionError):
        database.update_user_wallet_manual(ROOT, 1, "synthetic", OWNER, **args)
    with pytest.raises(PermissionError):
        database.update_user_wallet_manual(ROOT, 1, "synthetic", ROOT, **{**args, "bot_id": OTHER_BOT})
    with pytest.raises(ValueError):
        database.update_user_wallet_manual(778900, 1, "synthetic", ROOT, **args)
    press(preview(778899, 1200))

    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO quotes(quote_id,actor_tg_id,bot_id,merchant_key,purpose,amount_toman,"
            "spec_json,price_edges_json,policy_version,created_at,expires_at,fingerprint) "
            "VALUES('hold-q',?,?,'root','vpn_buy',70000,'{}','[]','v1.0',100,1900,'hold-q')",
            (ROOT, BOT),
        )
        conn.execute(
            "INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
            "payment_rail,amount_toman,status,created_at,expires_at) "
            "VALUES('hold-o','hold-q',?,?,'root','vpn_buy','wallet',70000,'accepted',100,1900)", (ROOT, BOT),
        )
    with database.get_db() as conn:
        reserve_holds(conn, order_id="hold-o", holds={f"wallet:root:{ROOT}": 70000}, now=101)
    press(preview(ROOT, -10001))
    assert "ماندهٔ قابل برداشت" in edit.call_args.args[0]
    assert database.get_user_wallet_balance(ROOT) == 80000
    press(preview(ROOT, -10000))
    with database.get_db() as conn:
        assert database.get_user_wallet_balance(ROOT) == 70000
        assert database.get_user_wallet_balance(OWNER) == 1000
        assert database.get_user_wallet_balance(778899) == 1200
        posted = conn.execute(
            "SELECT transaction_type,amount,merchant_key,ledger_scope FROM financial_ledger "
            "WHERE business_key LIKE 'admin-wallet:%' ORDER BY id"
        ).fetchall()
        assert list(map(tuple, posted)) == [
            ("credit", 80000, "root", "wallet"), ("credit", 1200, "root", "wallet"),
            ("debit", 10000, "root", "wallet"),
        ]
        assert reconcile_balances(conn=conn)["state"] == "matched"
        require_financial_activation(conn)


def test_root_dashboard_links_to_private_operation_and_readback_reason(db, monkeypatch):
    import time
    from uuid import UUID

    import database
    import v52_router
    from purchase_references import provision
    from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT
    from test_order_history_workflow import seed, snapshot
    from test_user_callback_routing import make_update

    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setattr(database, "v52_feature_available", lambda *_: True)
    adapter_calls = MagicMock(side_effect=AssertionError("navigation must not access a panel"))
    monkeypatch.setattr(database, "_get_panel_adapter", adapter_calls)
    order_id = str(UUID(int=186))
    operation_id = str(UUID(int=187))
    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'admin')", (ROOT,))
        conn.execute("INSERT INTO panels(id,panel_code,name,panel_type,raw_url) "
                     "VALUES(9,'offline','Offline','3x-ui','https://fixture.invalid')")
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter) "
                     "VALUES(186202,'fixture-rep','Fixture',102,'all')")
        conn.execute("UPDATE bot_users SET role='rep',rep_id=186202 WHERE telegram_id=102")
        conn.execute("UPDATE bot_registry SET rep_id=186202 WHERE bot_id=?", (OTHER_BOT,))
        seed(conn, order_id, OWNER)
        provision(conn)
        code = conn.execute("SELECT code FROM purchase_references WHERE quote_id=?", (order_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO panel_operations(operation_id,order_id,actor_tg_id,bot_id,panel_id,kind,"
            "request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,generation,"
            "created_at,updated_at) VALUES(?,?,?,?,9,'vpn_buy','FIXTURE_PRIVATE','{}',"
            "'needs_reconciliation','fixture-lock','fixture-token','fixture-key',1,?,?)",
            (operation_id, order_id, OWNER, BOT, now, now),
        )
        conn.execute("UPDATE panel_operations SET evidence_json=? WHERE operation_id=?",
                     ('{"unknown_recovery":{"escalated_at":100}}', operation_id))
        conn.execute("INSERT INTO scheduled_jobs(job_key,kind,due_at,state) "
                     "VALUES(?,'fulfill_order',?,'operator_review')", (f"fulfill:order:{order_id}", now))

    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), bot_data={"enforce_v52_readiness": True}, user_data={})

    def press(callback, *, actor=ROOT, chat_type="private", bot=BOT):
        update, query, _ = make_update(callback, user_id=actor, chat_type=chat_type)
        if chat_type == "private":
            update.effective_chat.id = actor
        context.bot.id = bot
        asyncio.run(rep_bot.handle_callback(update, context))
        return update, query

    def page(query):
        text, options = query.edits[-1]
        buttons = [button for row in options["reply_markup"].inline_keyboard for button in row]
        assert all(len(button.callback_data.encode()) <= 64 for button in buttons if button.callback_data)
        return text, {button.callback_data: button.text for button in buttons}

    _, dashboard = press("admin:main")
    _, buttons = page(dashboard)
    assert buttons["v52:ops"] == "صف تطبیق عملیات"
    before = snapshot()
    _, pending = press("admin:pending_tx")
    text, pending_buttons = page(pending)
    assert "قدیمی وجود ندارد" in text and pending_buttons["v52:ops"] == buttons["v52:ops"]

    _, queue = press("v52:ops")
    listing, queue_buttons = page(queue)
    assert code in listing and "FIXTURE_PRIVATE" not in listing
    detail = next(value for value in queue_buttons if value == f"v52:reconcile:{operation_id}")
    _, opened = press(detail)
    text, detail_buttons = page(opened)
    assert code in text and "FIXTURE_PRIVATE" not in text
    assert "v52:ops" in detail_buttons
    requeue = next(value for value in detail_buttons if value.endswith(":requeue"))
    update, form = press(requeue)
    text, _ = page(form)
    assert "شرح یا مرجع شاهد" in text
    actor_context = rep_bot._v52_actor_context(update, context, "admin")
    draft = v52_router.DEFAULT_FSM.peek(actor_context, now=now)
    assert draft.state == "unknown_decision"
    assert draft.payload["operation_id"] == operation_id and draft.payload["decision"] == "requeue"
    assert draft.payload["generation"] == 1 and len(draft.payload["binding"]) == 64
    press(detail)
    assert v52_router.DEFAULT_FSM.peek(actor_context, now=now) is None

    for callback in ("v52:ops", detail, requeue):
        for options in ({"actor": OWNER}, {"actor": 102}, {"chat_type": "supergroup"}):
            _, denied = press(callback, **options)
            assert not denied.edits and denied.answers[-1][1]
    _, historical = press(detail, bot=OTHER_BOT)
    history_text, history_buttons = page(historical)
    assert "فقط‌خواندنی" in history_text
    assert not any(key.startswith("v52:opsdecide:") for key in history_buttons)
    adapter_calls.assert_not_called()
    assert snapshot() == before
    from unittest.mock import AsyncMock
    update, _ = press(requeue)
    update.message = SimpleNamespace(text="تأیید | مرجع مستقل آزمون بازخوانی", reply_text=AsyncMock())
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    update.message.reply_text.assert_awaited_once()
    with database.get_db() as conn:
        job = conn.execute("SELECT state FROM scheduled_jobs WHERE job_key=?",
                           (f"fulfill:order:{order_id}",)).fetchone()
        assert job["state"] == "pending"
    adapter_calls.assert_not_called()



def test_admin_sale_status_reports_configuration_without_buyer_or_panel_calls(db, monkeypatch):
    import database
    from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT
    from test_order_history_workflow import snapshot
    from test_user_callback_routing import make_update

    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setattr(database, "v52_feature_available", lambda *_: False)
    adapter = MagicMock(side_effect=AssertionError("no panel calls in configuration views"))
    monkeypatch.setattr(database, "_get_panel_adapter", adapter)
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'admin')", (ROOT,))
        conn.execute("INSERT INTO user_settings(user_id,active_persona) VALUES(?,'admin')", (ROOT,))
        conn.executemany(
            "INSERT INTO panels(id,panel_code,name,panel_type,lifecycle,is_hidden,username_strategy) "
            "VALUES(?,?,?,'3x-ui',?,?,?)",
            [(91, "direct-fixture", "پنل مستقیم", "active", 0, "numeric_id_random"),
             (92, "hidden-fixture", "پنل پنهان", "maintenance", 1, "numeric_id_random"),
             (93, "pool-fixture", "پنل استخر", "active", 0, "pool_preallocated")],
        )
        conn.executemany(
            "INSERT INTO pricing_plans(plan_code,name,gb,days,rep_price,user_price,sort_order,panel_scope) "
            "VALUES(?,?,10,30,45000,80000,?,'selected')",
            [("status-direct", "تعرفه مستقیم", -20), ("status-unmapped", "تعرفه بی‌پنل", -19),
             ("status-hidden", "تعرفه پنهان", -18), ("status-pool", "تعرفه استخر", -17)],
        )
        conn.executemany("INSERT INTO plan_panels(plan_code,panel_id,allowed) VALUES(?,?,1)",
                         [("status-direct", 91), ("status-hidden", 92), ("status-pool", 93)])
        conn.execute("UPDATE pricing_plans SET for_reps=0 WHERE plan_code='status-hidden'")

    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={"enforce_v52_readiness": True})
    def press(callback, *, actor=ROOT, bot=BOT, chat_type="private"):
        update, query, _ = make_update(callback, user_id=actor, chat_type=chat_type)
        if chat_type == "private":
            update.effective_chat.id = actor
        selected = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data=context.user_data, bot_data=context.bot_data)
        asyncio.run(rep_bot.handle_callback(update, selected))
        return query

    def page(query):
        text, options = query.edits[-1]
        buttons = [button for row in options["reply_markup"].inline_keyboard for button in row]
        assert all(len(button.callback_data.encode()) <= 64 for button in buttons)
        return text, {button.callback_data: button.text for button in buttons}

    before = snapshot()
    _, dashboard = page(press("admin:main"))
    assert dashboard["v52:salestatus"] == "وضعیت فروش سرویس"
    text, buttons = page(press("v52:salestatus"))
    assert "میزکار شخصی مدیر" not in text and "ظرفیت زنده" in text
    assert "صدور تنظیم‌شده" in text and "بی‌پنل" in text and "استخر/دستی" in text
    for code, expected in (("status-direct", "80,000"), ("status-unmapped", "هیچ پنلی"),
                           ("status-hidden", "پنل پنهان"), ("status-pool", "پیش‌تخصیص")):
        route = next(key for key in buttons if key.startswith(f"v52:sd:{code}:"))
        detail, detail_buttons = page(press(route))
        assert expected in detail and "v52:salestatus:p:1" in detail_buttons
        assert "v52:home:admin" in detail_buttons
    _, second = page(press("v52:salestatus:p:2"))
    assert "v52:salestatus:p:1" in second

    assert "نام، کد یا دسته" in page(press("v52:salestatus:q"))[0]
    update, _, message = make_update(user_id=ROOT)
    update.callback_query = None
    update.effective_chat.id = ROOT
    message.text = "تعرفه بی‌پنل"
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    result = message.replies[-1][0]
    assert "تعرفه بی‌پنل" in result and "تعرفه مستقیم" not in result

    for options in ({"actor": OWNER}, {"actor": 102}, {"bot": OTHER_BOT}, {"chat_type": "supergroup"}):
        denied = press("v52:salestatus", **options)
        assert not denied.edits and denied.answers[-1][1]
    adapter.assert_not_called()
    assert snapshot() == before
