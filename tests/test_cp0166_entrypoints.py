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
            ("v52:shop:page:2", "show_catalog"),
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
