from __future__ import annotations

import socket
import urllib.request

import config

import pytest

# Keep the selector runnable in a tiny offline harness without python-telegram-bot.
import goods_ui


def _guard_network(monkeypatch):
    attempts = []
    def blocked(name):
        def call(*args, **kwargs):
            attempts.append(name)
            raise AssertionError("network=0 violation")
        return call
    monkeypatch.setattr(socket, "create_connection", blocked("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", blocked("socket.socket.connect"))
    monkeypatch.setattr(urllib.request, "urlopen", blocked("urllib.request.urlopen"))
    return attempts


def _callbacks(page):
    return [button.callback_data for row in page.reply_markup.inline_keyboard for button in row]


def test_three_delivery_flows(tmp_path, monkeypatch):
    attempts = _guard_network(monkeypatch)
    monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", 9901)
    user = {"actor_tg_id": 101, "bot_id": 9001, "chat_id": 101, "chat_type": "private", "persona": "user", "merchant_key": "root"}
    products = [
        {"id": 1, "product_code": "AUTO-1", "title": "Auto code", "delivery_type": "auto_inventory", "user_price": 100, "rep_price": 80, "available_count": 0, "is_active": True, "seller_key": "root"},
        {"id": 2, "product_code": "FILE-1", "title": "File pack", "delivery_type": "file_document", "user_price": 120, "rep_price": 90, "file_bot_id": 9001, "file_telegram_id": "FILE_SECRET_MARKER", "is_active": True, "seller_key": "root"},
        {"id": 3, "product_code": "MANUAL-1", "title": "Manual setup", "delivery_type": "manual_fulfill", "user_price": 150, "rep_price": 110, "is_active": True, "seller_key": "root"},
    ]

    # App-shop entry is available to every persona, but zero-stock automatic goods are not purchasable.
    for persona in ("user", "rep", "admin"):
        ctx = {**user, "persona": persona}
        catalog = goods_ui.show_catalog(ctx, products)
        assert catalog.kind == "catalog"
        callbacks = _callbacks(catalog)
        assert "v52:goods:2" in callbacks and "v52:goods:3" in callbacks
        assert "v52:goods:1" not in callbacks
        assert "تومان" in catalog.text
        expected_price = "100" if persona == "user" else "80"
        assert expected_price in catalog.text

    quote = {
        "purpose": "digital_product_buy", "product_id": 2, "amount_toman": 120,
        "quote_nonce": "abcdefghijklmnopqrstuvwx", "snapshot": {"product_id": 2},
    }
    file_preview = goods_ui.preview_product(user, products[1], quote=quote)
    assert file_preview.kind == "preview"
    assert "120" in file_preview.text
    assert "FILE_SECRET_MARKER" not in file_preview.text
    assert "v52:q:abcdefghijklmnopqrstuvwx" in _callbacks(file_preview)

    wrong_bot = goods_ui.preview_product({**user, "bot_id": 9002}, products[1], quote=quote)
    assert wrong_bot.kind == "error"

    # Assigned merchant can claim one manual order; the token and payload never render.
    merchant_ctx = {**user, "actor_tg_id": 303, "merchant_key": "rep:55", "rep_id": 55}
    order = {
        "order_id": "ord-manual-55", "purpose": "digital_product_buy", "delivery_type": "manual_fulfill",
        "status": "accepted", "actor_tg_id": 101, "merchant_key": "rep:55", "product_title": "Manual setup",
    }
    claims, completions, resends = [], [], []
    def claim_service(order_id, operator_id, *, now=None):
        claims.append((order_id, operator_id))
        return {"order_id": order_id, "operator_id": operator_id, "claim_token": "NEVER_RENDER_THIS_CLAIM_TOKEN"}
    def complete_service(order_id, operator_id, payload, *, claim_token, now=None):
        completions.append((order_id, operator_id, payload, claim_token))
        return {"order_id": order_id, "state": "ready", "replayed": False}
    result = goods_ui.prepare_manual_delivery(
        merchant_ctx, order, secret_payload="MANUAL_SECRET_MARKER", confirm=True,
        claim_service=claim_service, complete_service=complete_service, now=200,
    )
    assert result.kind == "result"
    assert claims == [("ord-manual-55", 303)]
    assert completions == [("ord-manual-55", 303, "MANUAL_SECRET_MARKER", "NEVER_RENDER_THIS_CLAIM_TOKEN")]
    assert "MANUAL_SECRET_MARKER" not in result.text
    assert "NEVER_RENDER_THIS_CLAIM_TOKEN" not in result.text

    # A resend targets the same accepted order and never claims a fresh inventory item.
    def resend_service(order_id):
        resends.append(order_id)
        return {"order_id": order_id, "state": "delivered", "replayed": True}
    resend = goods_ui.prepare_manual_delivery(
        merchant_ctx, order, fulfillment={"state": "ready"}, confirm=True,
        resend_service=resend_service, now=201,
    )
    assert resend.kind == "delivery"
    assert resends == ["ord-manual-55"]
    assert claims == [("ord-manual-55", 303)]
    assert "v52:fulfill:ord-manual-55" in _callbacks(resend)

    unauthorized = goods_ui.prepare_manual_delivery(
        {**merchant_ctx, "merchant_key": "rep:56", "rep_id": 56}, order,
        secret_payload="OTHER_SECRET", confirm=True, claim_service=claim_service,
    )
    assert unauthorized.kind == "error"
    assert len(claims) == 1
    assert attempts == []


from test_lab_activation import lab, db, ROOT, BOT


def test_product_draft_backward_steps_do_not_write(lab):
    import time
    import database
    import v52_router
    ctx = dict(actor_tg_id=ROOT, chat_id=ROOT, bot_id=BOT, persona="admin", chat_type="private")
    for delivery in ("auto_inventory", "file_document"):
        answers = dict(title="Sample", category_title="Category", delivery_type=delivery)
        for current, target in [("category", "title"), ("delivery", "category"), ("file", "delivery"),
                                ("price", "file" if delivery == "file_document" else "delivery"),
                                ("description", "price"), ("audience", "description")]:
            _, rows = goods_ui._render_wizard_step(ctx, current, answers, "v52:shop")
            assert any("لغو" in b.text for row in rows for b in row)
            data = next(b.callback_data for row in rows for b in row if "گام قبل" in b.text)
            goods_ui.handle_product_wizard_choice(ctx, *data.split(":")[-2:])
            state = v52_router.DEFAULT_FSM.peek(ctx, now=int(time.time()))
            assert state.payload["step"] == target
    text, rows = goods_ui.build_product_wizard_step(ctx, {"step": "price"}, value="invalid")
    assert "base_price" not in text and "تومان" in text and len(rows) >= 2
    with database.get_db() as conn:
        assert not conn.execute("SELECT COUNT(*) FROM digital_products WHERE title='Sample'").fetchone()[0]



from test_lab_activation import db, lab


def test_admin_shop_dashboard_uses_active_count_and_inventory_contract(lab, monkeypatch):
    import asyncio

    import admin_panel
    import database
    import rep_bot
    from goods_service import import_inventory, save_product
    from test_lab_activation import OWNER, ROOT
    from test_root_admin_return import _event

    attempts = _guard_network(monkeypatch)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature in {None, "digital"})
    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'Synthetic')")
        conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (ROOT,))

    def product(code, title, *, threshold=2, stock=0, active=True, delivery="auto_inventory"):
        row = save_product(product_code=code, title=title, category_id=7, delivery_type=delivery,
                           user_price=200, rep_price=150, is_active=active,
                           stock_warning_threshold=threshold)
        if stock:
            import_inventory(row["id"], [f"synthetic-{code}-{i}" for i in range(stock)])

    product("zero", "صفر <نمونه>")
    product("low", "یک موجود", stock=1)
    product("equal", "برابر آستانه", threshold=1, stock=1)
    product("disabled", "هشدار خاموش", threshold=0)
    product("manual", "تحویل دستی", delivery="manual_fulfill")
    product("inactive", "کالای غیرفعال", active=False)

    def inventory():
        with database.get_db() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM digital_inventory ORDER BY id")]

    def navigate(route, actor=ROOT):
        update, context = _event(route, actor=actor, bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        return update.callback_query.edit_message_text.call_args

    before = inventory()
    entry = next(b.callback_data for row in admin_panel.build_admin_main_keyboard().inline_keyboard
                 for b in row if b.callback_data == "v52:shop")
    call = navigate(entry)
    body = str(call.args[0] if call.args else call.kwargs["text"])
    assert "**" not in body
    assert "تعداد محصولات فعال: 5" in body
    assert "تعداد دسته‌بندی‌ها: 1" in body
    assert "صفر &lt;نمونه&gt; — 0" in body and "یک موجود — 1" in body
    assert all(title not in body for title in ("برابر آستانه", "هشدار خاموش", "تحویل دستی", "کالای غیرفعال"))
    routes = {b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row}
    assert {"v52:shop:categories", "v52:shop:catalog:1", "v52:home:admin"} <= routes
    back = navigate(next(route for route in routes if route == "v52:home:admin"))
    assert any(b.callback_data == entry for row in back.kwargs["reply_markup"].inline_keyboard for b in row)
    non_root = navigate(entry, actor=OWNER)
    assert non_root is None or "کمبود موجودی" not in str(non_root)
    assert inventory() == before and not attempts



def test_category_management_links_existing_product_wizard(lab, monkeypatch):
    import asyncio
    import time
    from unittest.mock import AsyncMock

    import admin_panel
    import database
    import rep_bot
    import v52_router
    from test_lab_activation import BOT, OWNER, ROOT
    from test_root_admin_return import _event

    attempts = _guard_network(monkeypatch)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature in {None, "digital"})
    with database.get_db() as conn:
        conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (ROOT,))
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'دسته موجود')")

    def snapshot():
        with database.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
                    for table in ("digital_categories", "digital_products")}

    def unwrap(call):
        if call is None:
            return "", {}
        text = str(call.args[0] if call.args else call.kwargs["text"])
        rows = {b.callback_data: b.text for row in call.kwargs["reply_markup"].inline_keyboard
                for b in row if b.callback_data}
        assert all(0 < len(route.encode("utf-8")) <= 64 for route in rows)
        return text, rows

    def navigate(route, actor=ROOT, chat_type="private"):
        update, context = _event(route, actor=actor, chat_type=chat_type,
                                 bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        return unwrap(update.callback_query.edit_message_text.call_args)

    def type_text(text):
        update, context = _event("message", bot_data={"enforce_v52_readiness": True})
        update.message = update.effective_message
        update.message.text = text
        update.message.reply_text = AsyncMock()
        assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
        return unwrap(update.message.reply_text.call_args)

    before = snapshot()
    shop = next(b.callback_data for row in admin_panel.build_admin_main_keyboard().inline_keyboard
                for b in row if b.callback_data == "v52:shop")
    _, dashboard = navigate(shop)
    category = next(route for route in dashboard if route == "v52:shop:categories")
    body, rows = navigate(category)
    assert "دسته موجود" in body
    assert "در گام «دسته‌بندی»" in body and "مرحلهٔ تأیید ویزارد محصول" in body
    assert rows[shop] == "بازگشت به مدیریت فروشگاه"
    wizard = next(route for route in rows if route == "v52:shop:new")
    first, first_rows = navigate(wizard)
    assert "نام محصول" in first and first_rows[shop] == "لغو"
    _, step_two = type_text("محصول آزمایشی ناتمام")
    new_category = next(route for route in step_two if route == "v52:shop:wiz:category:__new__")
    prompt, draft_rows = navigate(new_category)
    assert "نام دسته‌بندی جدید" in prompt
    _, delivery = type_text("دسته آزمایشی ناتمام")
    assert snapshot() == before
    cancel = next(route for route in delivery if delivery[route] == "لغو")
    _, restored = navigate(cancel)
    assert category in restored
    scope = {"actor_tg_id": ROOT, "bot_id": BOT, "chat_id": ROOT}
    assert v52_router.DEFAULT_FSM.peek(scope, now=int(time.time())) is None
    for actor, chat_type in ((OWNER, "private"), (ROOT, "group")):
        text, denied = navigate(category, actor=actor, chat_type=chat_type)
        assert "دسته موجود" not in text and wizard not in denied
    assert snapshot() == before and not attempts


@pytest.mark.parametrize("failure", ["file_bot", "sqlite", "inactive", "ambiguous", None])
def test_confirm_product_commits_category_and_guide_together(lab, monkeypatch, failure):
    import time
    import database
    import goods_service
    import v52_router
    from crypto_store import encrypt_secret
    from test_callback_confirmations import _press, BOT, ROOT, OTHER_BOT

    monkeypatch.setattr(goods_ui.random, "randint", lambda *_: 1000)
    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'fixture-existing')")
        goods_service.save_product(product_code="PRD-1000", title="occupied", category_id=7,
                                   delivery_type="auto_inventory", conn=conn)
        database.ensure_product_usage_guide_column(conn)
        if failure == "inactive":
            conn.execute("INSERT INTO digital_categories(title,is_active) VALUES('fixture-inactive',0)")
        if failure == "ambiguous":
            conn.execute("INSERT INTO digital_categories(title,parent_id) VALUES('fixture-duplicate',NULL)")
            conn.execute("INSERT INTO digital_categories(title,parent_id) VALUES('fixture-duplicate',7)")
        if failure == "sqlite":
            conn.execute("CREATE TRIGGER fixture_guide_rollback BEFORE UPDATE OF usage_guide ON digital_products "
                         "BEGIN SELECT RAISE(ABORT,'fixture'); END")
    guide = "راهنمای استفاده 🪪"
    draft = {"step": "preview", "title": "fixture-new", "category_title": "fixture-new-category",
             "delivery_type": "auto_inventory", "base_price": 100, "audience": "all",
             "description": guide}
    if failure in {"inactive", "ambiguous"}:
        draft["category_title"] = "fixture-inactive" if failure == "inactive" else "fixture-duplicate"
    if failure == "file_bot":
        draft.update(delivery_type="file_document", file_reference=encrypt_secret(
            '{"file_bot_id":%d,"file_telegram_id":"fixture"}' % OTHER_BOT, "hstagent/columns/v1"))
    ctx = {"actor_tg_id": ROOT, "bot_id": BOT, "chat_id": ROOT, "chat_type": "private"}
    v52_router.DEFAULT_FSM.set(ctx, "goods_product_draft", payload=draft,
                               parent_callback="v52:shop", now=int(time.time()))
    try:
        _press("v52:shop:wiz:confirm", actor=ROOT, role="super_admin")
        if failure is None:
            _press("v52:shop:wiz:confirm", actor=ROOT, role="super_admin")
        with database.get_db() as conn:
            category_count = conn.execute("SELECT COUNT(*) FROM digital_categories WHERE title=?",
                                          (draft["category_title"],)).fetchone()[0]
            rows = conn.execute("SELECT product_code,usage_guide FROM digital_products WHERE title=?",
                                (draft["title"],)).fetchall()
            assert category_count == {None: 1, "inactive": 1, "ambiguous": 2}.get(failure, 0)
            assert list(map(tuple, rows)) == ([] if failure else [("PRD-1001", guide)])
    finally:
        v52_router.DEFAULT_FSM.clear(ctx)



def test_managed_stock_actual_menu_edit_archive_and_stale_reservation(lab):
    import database
    import goods_service
    from test_callback_confirmations import _button, _press, _type_as_root, ROOT, BOT, OWNER

    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(94,'Synthetic')")
    product = goods_service.save_product(product_code="stock-fixture", title="Fixture", category_id=94,
                                         delivery_type="auto_inventory")
    pid = product["id"]
    item, other = goods_service.import_inventory(pid, ["ORIGINAL-PRIVATE", "DUPLICATE-PRIVATE"])

    def press(data):
        return _press(data, actor=ROOT, bot=BOT, role="super_admin")

    hub = press(f"v52:shop:stock:{pid}")
    listing = _button(hub, "v52:shop:sl:")
    card = press(listing)
    assert "ORIGINAL-PRIVATE" not in card.text
    edit = f"v52:shop:si:e:{pid}:{item}:1"
    assert _button(card, edit) == edit
    press(edit)
    def snapshot(*tables):
        with database.get_db() as conn:
            return tuple([tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                         for table in tables)

    stock = ("digital_inventory", "digital_inventory_identity", "audit_logs")
    finance = ("payment_orders", "financial_ledger")
    before_finance = snapshot(*finance)
    before_duplicate = snapshot(*stock)
    duplicate = _type_as_root("DUPLICATE-PRIVATE")
    press(_button(duplicate, "v52:shop:sc:"))
    assert snapshot(*stock) == before_duplicate
    press(edit)
    draft = _type_as_root("REPLACEMENT-PRIVATE")
    assert "REPLACEMENT-PRIVATE" not in draft.text
    code = _button(draft, "v52:shop:sc:")
    assert len(code.encode()) <= 64
    press(code)
    after_edit = snapshot(*stock)
    press(code)
    assert snapshot(*stock) == after_edit
    with database.get_db() as conn:
        assert conn.execute("SELECT status FROM digital_inventory WHERE id=?", (item,)).fetchone()[0] == "defective"
        replacement = conn.execute("SELECT MAX(id) FROM digital_inventory").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM digital_inventory WHERE product_id=?", (pid,)).fetchone()[0] == 3
    archive = press(f"v52:shop:si:r:{pid}:{replacement}:1")
    press(listing)  # Back cancels the pending confirmation.
    press(_button(archive, "v52:shop:sc:"))
    archive = press(f"v52:shop:si:r:{pid}:{replacement}:1")
    with database.get_db() as conn:
        conn.execute("UPDATE digital_inventory SET status='reserved' WHERE id=?", (replacement,))
    press(_button(archive, "v52:shop:sc:"))
    with database.get_db() as conn:
        assert conn.execute("SELECT status FROM digital_inventory WHERE id=?", (replacement,)).fetchone()[0] == "reserved"
    assert goods_service.import_inventory(pid, ["ORIGINAL-PRIVATE"]) == []
    with database.get_db() as conn:
        digest_before = tuple(conn.execute(
            "SELECT digest,inventory_id FROM digital_inventory_identity WHERE inventory_id=?", (other,),
        ).fetchone())
    retire = press(f"v52:shop:si:r:{pid}:{other}:1")
    press(_button(retire, "v52:shop:sc:"))
    from crypto_store import decrypt_secret
    import json

    with database.get_db() as conn:
        assert conn.execute("SELECT status FROM digital_inventory WHERE id=?", (other,)).fetchone()[0] == "defective"
        assert tuple(conn.execute(
            "SELECT digest,inventory_id FROM digital_inventory_identity WHERE inventory_id=?", (other,),
        ).fetchone()) == digest_before
        audit = conn.execute(
            "SELECT details_cipher FROM audit_logs WHERE action='goods_stock_retired' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
        assert json.loads(decrypt_secret(audit, "hstagent/columns/v1")) == {
            "product_id": pid, "inventory_id": other, "replacement_id": None,
        }
    assert snapshot(*finance) == before_finance
    with pytest.raises(PermissionError):
        goods_service.archive_managed_stock(
            {"bot_id": BOT, "actor_tg_id": OWNER, "chat_id": OWNER, "chat_type": "private"},
            pid, other,
        )



@pytest.mark.parametrize("case", ["group", "bot", "product", "sold", "exposed", "linked", "reserved"])
def test_managed_stock_denials_preserve_stock_and_history(lab, case):
    import database
    import goods_service
    from test_callback_confirmations import BOT, OTHER_BOT, ROOT
    from test_v52_bridge_user import _sold_goods

    with database.get_db() as conn:
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(94,'Synthetic')")
    adjust = goods_service.save_product(product_code="guard-source", title="Fixture", category_id=94,
                                        delivery_type="auto_inventory")["id"]
    foreign = goods_service.save_product(product_code="guard-other", title="Other", category_id=94,
                                         delivery_type="auto_inventory")["id"]
    inventory_id = goods_service.import_inventory(adjust, ["SYNTHETIC-PRIVATE"])[0]
    ctx = {"bot_id": BOT, "actor_tg_id": ROOT, "chat_id": ROOT, "chat_type": "private"}
    if case == "group":
        ctx.update(chat_id=-1234, chat_type="group")
    if case == "bot":
        ctx["bot_id"] = OTHER_BOT
    with database.get_db() as conn:
        if case in {"sold", "reserved"}:
            conn.execute("UPDATE digital_inventory SET status=? WHERE id=?", (case, inventory_id))
        elif case == "exposed":
            conn.execute("UPDATE digital_inventory SET exposed_at=100 WHERE id=?", (inventory_id,))
        elif case == "linked":
            _sold_goods(conn, adjust, "synthetic-linked-order")
            conn.execute("UPDATE goods_fulfillments SET inventory_id=? WHERE order_id='synthetic-linked-order'",
                         (inventory_id,))

    def snapshot():
        with database.get_db() as conn:
            return tuple([tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                         for table in ("digital_inventory", "digital_inventory_identity", "payment_orders",
                                       "goods_fulfillments", "financial_ledger", "audit_logs"))

    before = snapshot()
    exception = PermissionError if case in {"group", "bot"} else goods_service.GoodsValidationError
    with pytest.raises(exception):
        goods_service.archive_managed_stock(ctx, foreign if case == "product" else adjust, inventory_id)
    assert snapshot() == before
