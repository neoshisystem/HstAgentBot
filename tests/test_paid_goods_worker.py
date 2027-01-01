"""Checkout, paid stock and Telegram delivery with a real SQLite database."""
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from telegram.error import Forbidden, RetryAfter

import database
import goods_delivery
import paid_goods
import rep_bot
from goods_service import import_inventory, save_product
from test_account_rotation_worker import ProcessInterrupted
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _button, _press, _select, _type_as_root, db
from test_paid_renewal_worker import _approve_card, panel


ITEM = "OFFLINE-GOODS-<item>&"


@pytest.fixture
def product(panel, monkeypatch):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    monkeypatch.setattr("runtime_workers.digital_ready", lambda bot: bot in {BOT, OTHER_BOT})
    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'Synthetic')")
    return _product("auto_inventory")


def _product(kind, **fields):
    product = save_product(product_code=kind, title=f"Synthetic {kind}", category_id=7,
                           delivery_type=kind, user_price=23000, rep_price=17000, **fields)
    if kind == "auto_inventory":
        import_inventory(product["id"], [ITEM])
    return product


def _preview(product, *, actor=OWNER, bot=BOT):
    return _press(f"v52:goods:{product['id']}", actor=actor, bot=bot)


def _order_page(product):
    preview = _preview(product)
    assert "23,000" in preview.text, preview.text
    selection = _press(_button(preview, "v52:order:"))
    assert "انتخاب روش پرداخت" in selection.text, selection.text
    return selection


def _buy(product):
    _, now = _approve_card(_order_page(product))
    return now


def _state():
    return tuple(_select(sql)[0] for sql in (
        "SELECT status FROM payment_orders", "SELECT state FROM goods_fulfillments",
        "SELECT state FROM delivery_outbox WHERE purpose='digital_goods'",
        "SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'",
    ))


def _stage(now):
    paid_goods.process_pending(clock=lambda: now)


def _bot(sender, *, bot=BOT, token="offline-telegram-token"):
    return SimpleNamespace(id=bot, token=token, send_message=sender, send_document=sender)


def _deliver(sender, now, **bot_options):
    asyncio.run(goods_delivery.deliver_pending(_bot(sender, **bot_options), clock=lambda: now))


def test_last_item_has_one_order_and_unpaid_expiry_reopens_stock(product):
    callbacks = [_button(_preview(product, actor=actor), "v52:order:") for actor in (OWNER, 102)]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(_press, callback, actor=actor) for callback, actor in zip(callbacks, (OWNER, 102))]
        pages = [result.result(timeout=5) for result in results]
    assert sum("انتخاب روش پرداخت" in page.text for page in pages) == 1
    assert sum("موجودی این کالا تمام شده" in page.text for page in pages) == 1
    order = _select("SELECT order_id,actor_tg_id,expires_at FROM payment_orders")
    assert tuple(_select("SELECT order_id,sold_to_tg_id,reservation_until FROM digital_inventory")) == tuple(order)
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    _stage(order["expires_at"])
    assert _select("SELECT status FROM payment_orders")[0] == "expired"
    assert tuple(_select("SELECT status,order_id FROM digital_inventory")) == ("available", None)


def test_paid_reservation_survives_expiry_and_recovers_atomic_enqueue(product):
    other = _button(_preview(product, actor=102), "v52:order:")
    selected = _order_page(product)
    _, now = _approve_card(selected)
    assert now > _select("SELECT reservation_until FROM digital_inventory")[0]
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_goods_queue BEFORE INSERT ON delivery_outbox "
                     "WHEN NEW.purpose='digital_goods' BEGIN SELECT RAISE(ABORT,'fixture outage'); END")
    _stage(now)
    assert tuple(_select("SELECT status,sold_to_tg_id,exposed_at FROM digital_inventory")) == ("reserved", OWNER, None)
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == "pending"
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    assert "موجودی این کالا تمام شده" in _press(other, actor=102).text
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_goods_queue")
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(_stage, [now + 1, now + 1]))
    assert _state() == ("accepted", "ready", "pending", "running")
    assert tuple(_select("SELECT status,sold_to_tg_id FROM digital_inventory")) == ("sold", OWNER)
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 1
    stored = _select("SELECT resource_id FROM delivery_outbox")[0]
    assert ITEM not in stored and _select("SELECT order_id FROM payment_orders")[0] not in stored


@pytest.mark.parametrize("result", ["success", "timeout", "missing_ack", "forbidden", "retry_after"])
def test_delivery_acknowledgment_controls_completion_and_send_replay(product, result):
    now = _buy(product)
    _stage(now)
    calls = []

    async def send(**request):
        calls.append(request)
        if result == "timeout":
            raise TimeoutError
        if result == "forbidden":
            raise Forbidden("fixture rejection")
        if result == "retry_after" and len(calls) == 1:
            raise RetryAfter(9)
        if result != "missing_ack":
            return SimpleNamespace(message_id=80)

    _deliver(send, now, bot=OTHER_BOT)
    assert not calls
    _deliver(send, now)
    if result == "retry_after":
        assert _state() == ("accepted", "ready", "pending", "running")
        _deliver(send, now + 8)
        assert len(calls) == 1
        _deliver(send, now + 9)
    _deliver(send, now + 120)
    assert len(calls) == (2 if result == "retry_after" else 1)
    assert all(call["chat_id"] == OWNER and "OFFLINE-GOODS-&lt;item&gt;&amp;" in call["text"] for call in calls)
    success = result in {"success", "retry_after"}
    expected = ("completed", "delivered", "sent", "complete") if success else (
        "accepted", "exception", "delivery_blocked" if result == "forbidden" else "delivery_unknown", "operator_review",
    )
    assert _state() == expected
    assert _select("SELECT message_id FROM delivery_outbox")[0] == (80 if success else None)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


def test_two_delivery_workers_share_one_live_claim(product):
    now = _buy(product)
    _stage(now)
    calls = []

    async def race():
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(**request):
            calls.append(request)
            entered.set()
            await release.wait()
            return SimpleNamespace(message_id=81)

        bot = _bot(send)
        task = asyncio.create_task(goods_delivery.deliver_pending(bot, clock=lambda: now))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            await goods_delivery.deliver_pending(bot, clock=lambda: now)
            assert len(calls) == 1
        finally:
            release.set()
            await task

    asyncio.run(race())
    assert _state() == ("completed", "delivered", "sent", "complete")


@pytest.mark.parametrize("interrupted", [False, True])
def test_restart_after_send_or_rolled_back_ack_never_resends(product, interrupted):
    now = _buy(product)
    _stage(now)
    calls = []

    def send(*args):
        calls.append(args)
        if interrupted:
            raise ProcessInterrupted
        return {"message_id": 82}

    if interrupted:
        with pytest.raises(ProcessInterrupted):
            goods_delivery._deliver(BOT, send, lambda: now, 1)
    else:
        with database.get_db() as conn:
            conn.execute("CREATE TRIGGER fail_goods_ack BEFORE UPDATE OF state ON goods_fulfillments "
                         "WHEN NEW.state='delivered' BEGIN SELECT RAISE(ABORT,'fixture ack outage'); END")
        goods_delivery._deliver(BOT, send, lambda: now, 1)
    assert _state() == ("accepted", "ready", "sending", "running")
    assert _select("SELECT message_id FROM delivery_outbox")[0] is None
    goods_delivery._deliver(BOT, send, lambda: now + 60, 1)
    assert len(calls) == 1
    assert _state() == ("accepted", "exception", "delivery_unknown", "operator_review")


@pytest.mark.parametrize("mode", ["legacy", "long", "unknown"])
def test_file_is_bound_to_registered_origin_and_sent_as_document(product, mode):
    file_id = "OFFLINE-TELEGRAM-FILE"
    file_product = _product("file_document", file_telegram_id=file_id, file_bot_id=BOT)
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (OTHER_BOT,))
    assert "بات" in _preview(file_product, bot=OTHER_BOT).text
    from goods_service import set_product_validity

    with database.get_db() as conn:
        set_product_validity(conn, file_product["id"], 0)
    from goods_service import set_product_usage_guide

    guide = "<b>راهنما</b>" + "a" * 750 + "😀" * 595 + "b" * 400 + "پایان راهنما"
    if mode != "legacy":
        set_product_usage_guide(file_product["id"], guide)
    now = _buy(file_product)
    _stage(now)
    calls = []

    async def send(**request):
        calls.append(request)
        if mode == "unknown":
            raise TimeoutError
        return SimpleNamespace(message_id=83)

    _deliver(send, now)
    _deliver(send, now + 120)
    assert len(calls) == 1
    assert calls[0]["chat_id"] == OWNER and calls[0]["document"] == file_id
    if mode == "legacy":
        assert "caption" not in calls[0]
    else:
        assert calls[0]["parse_mode"] is None and calls[0]["caption"].startswith("<b>راهنما</b>")
        assert len(calls[0]["caption"].encode("utf-16-le")) // 2 <= 1024
    if mode == "unknown":
        assert _state() == ("accepted", "exception", "delivery_unknown", "operator_review")
        return
    assert _state() == ("completed", "delivered", "sent", "complete")
    assert file_id not in _select("SELECT spec_json FROM quotes")[0]
    from test_v52_bridge_user import _purchase_page

    _, buttons = _purchase_page("user:digital_goods:1")
    details = next(cb for cb in buttons if cb.startswith("user:dg_order:"))
    assert len(details.encode()) <= 64
    with database.get_db() as conn:
        assert ("usage_guide" in {col["name"] for col in conn.execute("PRAGMA table_info(digital_products)")}) == (mode != "legacy")
    text, back = _purchase_page(details)
    with database.get_db() as conn:
        assert ("usage_guide" in {col["name"] for col in conn.execute("PRAGMA table_info(digital_products)")}) == (mode != "legacy")
    assert "دائمی" in text and file_id not in text and "user:digital_goods:1" in back
    assert "دائمی" not in _purchase_page(details, chat_type="group")[0]
    assert "دائمی" not in _purchase_page(details, bot=OTHER_BOT)[0]
    links = [route for route in back if route.startswith("user:dg_guide:")]
    if mode == "legacy":
        assert not links
    else:
        assert len(links) == 1
        from test_v52_bridge_user import _event

        update, context = _event(links[0], actor=OWNER, chat_type="private",
                                 bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        call = update.callback_query.edit_message_text.call_args
        assert call.kwargs["parse_mode"] is None
        first = call.args[0]
        nav = [button.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for button in row]
        assert all(len(route.encode()) <= 64 for route in nav)
        assert "<b>راهنما</b>" in first and details in nav
        following = next(route for route in nav if route.startswith("user:dg_guide:"))
        assert "پایان راهنما" in _purchase_page(following)[0]
        assert "راهنما</b>" not in _purchase_page(links[0], chat_type="group")[0]
        assert "راهنما</b>" not in _purchase_page(links[0], bot=OTHER_BOT)[0]


def test_manual_delivery_requires_seller_confirmation_and_uses_same_queue(product, monkeypatch):
    monkeypatch.setattr(rep_bot, "_persona_aware_role", lambda *args: ("super_admin", None))
    from goods_service import set_product_validity

    item = _product("manual_fulfill")
    with database.get_db() as conn:
        set_product_validity(conn, item["id"], 30)
    now = _buy(item)
    _stage(now)
    assert _select("SELECT state FROM goods_fulfillments")[0] == "awaiting_manual"
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    callback = f"v52:fulfill:{order_id}"
    assert "مجاز نیست" in _press(callback).text
    operator = _press("v52:orders", actor=ROOT, role="super_admin")
    assert _button(operator, "v52:fulfill:") == callback
    assert "گفت‌وگوی خصوصی" in _press(callback, actor=ROOT, role="super_admin").text
    preview = _type_as_root(ITEM)
    assert ITEM not in preview.text
    assert _select("SELECT payload_cipher FROM goods_fulfillments")[0] is None
    assert "ثبت تحویل دستی" in _press(_button(preview, "v52:fulfill:"), actor=ROOT, role="super_admin").text
    _stage(now)
    calls = []

    async def send(**request):
        calls.append(request)
        return SimpleNamespace(message_id=84)

    _deliver(send, now)
    assert len(calls) == 1 and calls[0]["chat_id"] == OWNER
    assert _state() == ("completed", "delivered", "sent", "complete")

    from test_v52_bridge_user import _purchase_page

    _, buttons = _purchase_page("user:digital_goods:1")
    details = next(cb for cb in buttons if cb.startswith("user:dg_order:"))
    from html import escape
    from telegram.constants import ParseMode
    from test_lab_activation import _event

    update, context = _event(details, actor=OWNER, chat_type="private",
                             bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    result = update.callback_query.edit_message_text.call_args
    assert result is not None
    text = result.args[0]
    back = [button.callback_data
            for row in result.kwargs["reply_markup"].inline_keyboard
            for button in row]
    assert all(1 <= len(route.encode("utf-8")) <= 64 for route in back)
    assert escape(ITEM) in text and "شروع (تهران)" in text and "user:digital_goods:1" in back
    assert result.kwargs["parse_mode"] == ParseMode.HTML


def test_restart_recovers_an_already_expired_outbox_without_sending(product):
    from outbox_service import claim_delivery

    now = _buy(product)
    _stage(now)
    delivery_id = _select("SELECT id FROM delivery_outbox")[0]
    with database.get_db() as conn:
        assert claim_delivery(conn, delivery_id=delivery_id, now=now, lease_seconds=60)
        assert claim_delivery(conn, delivery_id=delivery_id, now=now + 60) is None
    assert _state() == ("accepted", "ready", "delivery_unknown", "running")

    async def send(**_):
        pytest.fail("an expired delivery may already have been sent")

    _deliver(send, now + 61)
    assert _state() == ("accepted", "exception", "delivery_unknown", "operator_review")


def test_dedicated_seller_bot_is_the_only_sender(product):
    from crypto_store import encrypt_secret

    rep_token = "offline-representative-bot-token"
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202,token_cipher=? WHERE bot_id=?",
                     (encrypt_secret(rep_token, "hstagent/columns/v1"), OTHER_BOT))
        conn.execute("UPDATE bank_cards SET merchant_key='rep:202'")
        conn.execute("INSERT INTO rep_edges(parent_key,child_rep_id,billing_mode,active,started_at) "
                     "VALUES('root',202,'credit',1,?)", (int(time.time()),))
    preview = _preview(product, bot=OTHER_BOT)
    order = _press(_button(preview, "v52:order:"), bot=OTHER_BOT)
    _, now = _approve_card(order, bot=OTHER_BOT)
    _stage(now)
    calls = []

    async def send(**request):
        calls.append(request)
        return SimpleNamespace(message_id=85)

    _deliver(send, now, bot=BOT)
    assert not calls
    _deliver(send, now, bot=OTHER_BOT, token=rep_token)
    assert len(calls) == 1 and calls[0]["chat_id"] == OWNER
    assert _state() == ("completed", "delivered", "sent", "complete")


def test_pending_receipt_keeps_stock_until_authorized_rejection(product):
    from confirmation_service import create_confirmation
    from payment_service import reject_order_receipt, submit_receipt

    payment = _order_page(product)
    _press(_button(payment, "v52:pay:"))
    order = _select("SELECT * FROM payment_orders")
    attempt = _select("SELECT attempt_id FROM payment_attempts")
    now = order["created_at"] + 1
    with database.get_db() as conn:
        receipt = submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=BOT,
            amount_toman=order["amount_toman"], receipt_photo_id="offline-receipt", now=now,
        )
    expires = order["expires_at"]
    _stage(expires)
    assert _select("SELECT status FROM payment_orders")[0] == "pending_review"
    assert _select("SELECT status FROM digital_inventory")[0] == "reserved"
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        nonce = create_confirmation(
            conn, actor_tg_id=ROOT, bot_id=BOT, action="receipt.reject", target_type="receipt",
            target_id=receipt["receipt_id"], expected_revision=1, payload={}, now=expires + 1,
        )
    with database.get_db() as conn:
        reject_order_receipt(conn, receipt_id=receipt["receipt_id"], reviewer_tg_id=ROOT,
                             bot_id=BOT, nonce=nonce["nonce"], now=expires + 2)
    assert _select("SELECT status FROM payment_orders")[0] == "expired"
    assert tuple(_select("SELECT status,order_id FROM digital_inventory")) == ("available", None)



def test_user_digital_catalogue_preview_back_does_not_order(panel, monkeypatch):
    import user_portal
    from test_root_admin_return import _event

    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature in {None, "digital"})

    def navigate(route):
        update, context = _event(route, actor=OWNER, bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        call = update.callback_query.edit_message_text.call_args
        buttons = {b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row if b.callback_data}
        return str(call.args), buttons

    def snapshot():
        with database.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("digital_inventory", "user_wallets", "payment_orders",
                                  "financial_ledger", "delivery_outbox")}

    menu = {b.callback_data for row in user_portal.build_user_portal_keyboard().inline_keyboard for b in row}
    hub = next(route for route in menu if route == "user:goods_hub")
    _, goods = navigate(hub)
    entry = next(route for route in goods if route == "v52:shop:catalog")
    assert "user:digital_goods:1" in goods
    assert not any(route.startswith("v52:goods:") for route in navigate(entry)[1])
    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'Synthetic')")
    item = _product("auto_inventory")
    before = snapshot()
    _, populated = navigate(entry)
    text, preview = navigate(next(route for route in populated if route == f"v52:goods:{item['id']}"))
    assert "23,000" in text and ITEM not in text
    assert "v52:shop" not in preview
    assert f"v52:goods:{item['id']}" in navigate(next(route for route in preview if route == entry))[1]
    assert before == snapshot()
    assert _select("SELECT COUNT(*) FROM quotes")[0] == 1


def test_delivery_path_lifecycle():
    import runtime_workers as workers

    async def exercise():
        central = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=BOT))
        sender = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=OTHER_BOT))
        central_started, sender_started = asyncio.Event(), asyncio.Event()

        async def cycle(stage, started):
            workers.stage_result(stage, ok=True)
            started.set()
            await asyncio.Future()

        central_jobs = [("paid-fulfillment", lambda: cycle("digital", central_started))]
        sender_jobs = [("order-notices", lambda: cycle("digital-notices", sender_started))]
        workers.start(central, central_jobs, stage_contract=True)
        try:
            assert not workers.digital_ready(OTHER_BOT)
            state = workers.start(sender, sender_jobs, stage_contract=True)
            assert not workers.digital_ready(OTHER_BOT)
            await asyncio.wait_for(asyncio.gather(central_started.wait(), sender_started.wait()), timeout=3)
            assert workers.digital_ready(OTHER_BOT)
            assert not workers.digital_ready(BOT)
            state["tasks"][0].cancel()
            assert not workers.digital_ready(OTHER_BOT)
            await workers.stop(sender)
            sender_started.clear()
            workers.start(sender, sender_jobs, stage_contract=True)
            await asyncio.wait_for(sender_started.wait(), timeout=3)
            assert workers.digital_ready(OTHER_BOT)
            await workers.stop(central)
            assert not workers.digital_ready(OTHER_BOT)
        finally:
            await workers.stop(sender)
            await workers.stop(central)

    asyncio.run(exercise())


def test_card_admission_after_selection_preserves_existing_order(product, monkeypatch):
    preview = _preview(product)
    entry = _button(preview, "v52:order:")
    selected = _press(entry)
    pay = _button(selected, "v52:pay:")
    order = _select("SELECT order_id FROM payment_orders")[0]
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature != "digital")
    with database.get_db() as conn:
        before = list(conn.iterdump())
    from checkout_ui import public_reference
    assert public_reference("S", order) in _press(entry).text
    _press(pay)
    with database.get_db() as conn:
        assert list(conn.iterdump()) == before


def test_card_stages_and_delivers_once_when_admission_closes(product, monkeypatch):
    now = _buy(product)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: False)
    _stage(now)
    calls = []

    async def send(**request):
        calls.append(request["chat_id"])
        return SimpleNamespace(message_id=87)

    _deliver(send, now + 1)
    _stage(now + 2)
    _deliver(send, now + 3)
    assert calls == [OWNER]
    assert _state() == ("completed", "delivered", "sent", "complete")


def test_actual_callback_requires_live_sender_in_same_loop(panel):
    import runtime_workers as workers

    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'Synthetic')")
    item = _product("auto_inventory")
    data = _button(_preview(item), "v52:order:")

    async def exercise():
        central = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=OTHER_BOT))
        sender = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=BOT))
        central_started, sender_started = asyncio.Event(), asyncio.Event()

        async def cycle(stage, started):
            workers.stage_result(stage, ok=True)
            started.set()
            await asyncio.Future()

        central_jobs = [("paid-fulfillment", lambda: cycle("digital", central_started))]
        sender_jobs = [("order-notices", lambda: cycle("digital-notices", sender_started))]
        pages = []

        async def edit(text, **kwargs):
            pages.append(text)

        async def answer(*args, **kwargs):
            pass

        update = SimpleNamespace(
            callback_query=SimpleNamespace(data=data, edit_message_text=edit, answer=answer, message=None),
            effective_user=SimpleNamespace(id=OWNER), effective_chat=SimpleNamespace(id=OWNER, type="private"))
        ctx = SimpleNamespace(bot=sender.bot, user_data={}, bot_data={"enforce_v52_readiness": True})
        workers.start(central, central_jobs, stage_contract=True)
        await asyncio.wait_for(central_started.wait(), timeout=3)
        try:
            await rep_bot._dispatch_v52_callback(update, ctx, role="end_user")
            assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
            workers.start(sender, sender_jobs, stage_contract=True)
            await asyncio.wait_for(sender_started.wait(), timeout=3)
            await rep_bot._dispatch_v52_callback(update, ctx, role="end_user")
            assert "انتخاب روش پرداخت" in pages[-1]
            assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
            assert _select("SELECT status FROM digital_inventory")[0] == "reserved"
        finally:
            await workers.stop(sender)
            await workers.stop(central)

    asyncio.run(exercise())


@pytest.mark.parametrize("confirmed", [True, False])
def test_validity_uses_frozen_term_and_definite_delivery(product, confirmed):
    import json
    import sqlite3
    from goods_service import delivered_validity, set_product_validity

    item = product
    with database.get_db() as conn:
        set_product_validity(conn, item["id"], 2)
    now = _buy(item)
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    terms = json.loads(_select("SELECT spec_json FROM quotes")[0])["spec"]
    assert terms["validity_mode"] == "limited" and terms["validity_days"] == 2
    _stage(now)
    with database.get_db() as conn:
        set_product_validity(conn, item["id"], 30)
        assert "نامشخص" in delivered_validity(conn, order_id, now=now)
    calls = []

    async def send(**request):
        calls.append(request)
        return SimpleNamespace(message_id=42 if confirmed else None)

    _deliver(send, now)
    _deliver(send, now + 61)
    assert len(calls) == 1
    with database.get_db() as conn:
        if not confirmed:
            assert "نامشخص" in delivered_validity(conn, order_id, now=now + 61)
            assert _state() == ("accepted", "exception", "delivery_unknown", "operator_review")
            return
        row = conn.execute("SELECT starts_at,ends_at,message_id FROM goods_validity_anchors").fetchone()
        assert tuple(row) == (now, now + 2 * 86400, 42)
        assert "اعتبار قراردادی: فعال" in delivered_validity(conn, order_id, now=row["ends_at"] - 1)
        assert "غیرفعال" in delivered_validity(conn, order_id, now=row["ends_at"])
        from goods_service import record_confirmed_validity

        with pytest.raises(ValueError, match="does not match the order"):
            record_confirmed_validity(conn, order_id, 1, event_key="digital-order:foreign",
                                      purpose="digital_goods", resource_type="goods_order", now=now)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE goods_validity_anchors SET starts_at=0")
