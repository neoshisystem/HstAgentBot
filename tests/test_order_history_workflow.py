"""Read-only private order history through actual Telegram callbacks."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import checkout_ui
import rep_bot
import support_service
import database
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _press, _button, _select, db
from test_paid_goods_worker import product, _stage, _deliver
from test_paid_renewal_worker import panel
from test_wallet_checkout_worker import _fund, _confirm_button, _quote_amount, _now


def seed(conn, key, actor, bot=BOT, merchant="root"):
    conn.execute(
        "INSERT INTO quotes(quote_id,actor_tg_id,bot_id,merchant_key,purpose,amount_toman,"
        "spec_json,price_edges_json,policy_version,created_at,expires_at,fingerprint) "
        "VALUES(?,?,?,?,'vpn_buy',100,'{}','[]','v1.0',100,1900,?)",
        (key, actor, bot, merchant, key))
    conn.execute(
        "INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
        "payment_rail,amount_toman,status,created_at,expires_at) "
        "VALUES(?,?,?,?,?,'vpn_buy','wallet',100,'accepted',100,1900)",
        (key, key, actor, bot, merchant))


def snapshot():
    with database.get_db() as conn:
        return list(conn.iterdump())


def test_private_history_navigation_and_scope(db):
    old = OWNER + 894
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter) "
                     "VALUES(4321,'rep-history','Fixture',4311,'all')")
        conn.execute("UPDATE bot_registry SET rep_id=4321 WHERE bot_id=?", (OTHER_BOT,))
        from telegram_identity import ensure_schema
        ensure_schema(conn)
        conn.execute("INSERT INTO telegram_identity_transfers(old_tg_id,new_tg_id,actor_tg_id,"
                     "changed_at,confirmation_nonce) VALUES(?,?,?,?,?)", (old, OWNER, ROOT, 101, "history"))
        for i in range(13):
            seed(conn, f"own-{i:02}", old if i == 0 else OWNER)
        seed(conn, "foreign-person", 102)
        seed(conn, "foreign-bot", OWNER, OTHER_BOT, "rep:4321")
        seed(conn, "wrong-merchant", OWNER, BOT, "rep:4321")
    before = snapshot()
    first = _press("v52:orders")
    assert "تعداد سفارش‌های شما: 13" in first.text and "accepted" not in first.text
    second = _press(_button(first, "v52:orders:2"))
    key = _button(second, "v52:orders:2:own-00")
    assert len(key.encode()) <= 64
    detail = _press(key)
    assert "own-00" in detail.text and "وضعیت پرداخت: نامشخص" in detail.text
    assert _press(_button(detail, "v52:orders:2")).text == second.text
    assert _button(detail, "v52:home:") == "v52:home:user"
    for foreign in ("foreign-person", "foreign-bot", "wrong-merchant", "missing"):
        assert "وضعیت پرداخت:" not in _press("v52:orders:1:" + foreign).text
    for kwargs in ({"chat_type": "supergroup"}, {"bot": OTHER_BOT}):
        assert "own-00" not in _press(key, **kwargs).text
    ctx = {"actor_tg_id": OWNER, "chat_id": OWNER, "chat_type": "private", "bot_id": BOT}
    assert checkout_ui.show_order(ctx, {"order_id": "own-00", "amount_toman": 100}).kind == "error"
    assert checkout_ui.order_detail({**ctx, "actor_tg_id": old, "chat_id": old}, "own-00").kind == "error"
    assert before == snapshot()


def test_checkout_and_history_distinguish_hold_capture_and_delivery(product):
    pricing = _press(f"v52:goods:{product['id']}")
    _fund(_quote_amount())
    confirmed = _press(_confirm_button(pricing))
    assert "وضعیت پرداخت: مبلغ در کیف پول محفوظ است" in confirmed.text
    assert "وضعیت تحویل: تحویل شده" not in confirmed.text
    now = _now()
    _stage(now)
    before = snapshot()
    detail = _button(_press("v52:orders"), "v52:orders:1:")
    queued = _press(detail)
    assert "وضعیت پرداخت: پرداخت‌شده" in queued.text
    assert "وضعیت تحویل: در انتظار" in queued.text
    assert not any((b.callback_data or "").startswith("user:dga:") for row in queued.markup.inline_keyboard for b in row)
    assert before == snapshot()

    async def send(**kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(message_id=80)

    _deliver(send, now + 2)
    before = snapshot()
    delivered = _press(detail)
    assert "وضعیت تحویل: تحویل شده" in delivered.text
    asset = _button(delivered, "user:dga:")
    from test_v52_bridge_user import _purchase_page

    _, routes = _purchase_page(asset)
    assert detail in routes
    assert not _purchase_page(asset, bot=OTHER_BOT)[1]
    assert before == snapshot()


def test_owned_order_support_carries_context_and_keeps_private_back(db):
    from uuid import UUID

    key = str(UUID(int=7890))
    with database.get_db() as conn:
        seed(conn, key, OWNER)
    reference = checkout_ui.public_reference("S", key)
    assert len(reference) == 24 and key != reference
    detail = _press(f"v52:orders:1:{key}")
    route = _button(detail, "v52:sorder:")
    denied = _press(route, actor=102)
    assert reference not in denied.text
    assert _select("SELECT COUNT(*) FROM support_tickets")[0] == 0
    preview = _press(route)
    assert reference in preview.text and "100 تومان" in preview.text
    assert _button(preview, "v52:orders:1:") == f"v52:orders:1:{key}"
    message = SimpleNamespace(text="پیگیری آزمایشی", reply_text=AsyncMock(), message_thread_id=None)
    user = SimpleNamespace(id=OWNER)
    chat = SimpleNamespace(id=OWNER, type="private")
    update = SimpleNamespace(message=message, effective_user=user, effective_chat=chat)
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    assert "تیکت ثبت شد" in message.reply_text.await_args.args[0]
    ticket_id = _select("SELECT ticket_id FROM support_tickets")[0]
    messages = support_service.list_ticket_messages({"actor_tg_id": OWNER, "bot_id": BOT}, ticket_id)
    assert reference in messages[0]["body"] and "پیگیری آزمایشی" in messages[0]["body"]


def test_backfilled_purchase_code_copies_exactly_and_keeps_old_links(db):
    from uuid import UUID
    from purchase_references import provision

    key = str(UUID(int=245892))
    with database.get_db() as conn:
        seed(conn, key, OWNER)
        old_code = checkout_ui._legacy_reference("S", key)
        provision(conn)
        code = checkout_ui.public_reference("S", key, conn=conn)
        provision(conn)
        assert checkout_ui.public_reference("S", key, conn=conn) == code
    assert len(code) == 7 and code.startswith("SV-")
    for token in (key, old_code, code):
        card = _press(f"v52:orders:1:{token}")
        assert f"\u2066{code}\u2069" in card.text
        support = _button(card, "v52:sorder:")
        assert support.endswith(code) and len(support.encode()) <= 64
        assert code in _press(support).text
        assert code not in _press(support, actor=102).text
        from test_user_callback_routing import make_update

        update, query, _ = make_update(support, user_id=OWNER)
        update.effective_chat.id = OWNER
        context = SimpleNamespace(bot=SimpleNamespace(id=OTHER_BOT), user_data={}, bot_data={})
        assert asyncio.run(rep_bot._dispatch_v52_callback(update, context, role="user"))
        assert query.answers and query.answers[-1][1]
        assert not query.edits and code not in query.answers[-1][0]
        copies = [button.copy_text.text for row in card.markup.inline_keyboard for button in row
                  if getattr(button, "copy_text", None)]
        if copies:
            assert copies == [code]


def test_code_collision_exhaustion_rolls_back_backfill_and_format_is_forward_only(db, monkeypatch):
    from purchase_references import ReferenceUnavailable, provision
    import pytest

    with database.get_db() as conn:
        seed(conn, "older-ref", OWNER)
        monkeypatch.setattr("purchase_references.secrets.choice", lambda _: "4")
        provision(conn)
        assert conn.execute("SELECT code FROM purchase_references").fetchone()[0] == "SV-4444"
        seed(conn, "newer-ref", OWNER)
        before = list(conn.iterdump())
        with pytest.raises(ReferenceUnavailable):
            provision(conn)
        assert before == list(conn.iterdump())
        monkeypatch.setenv("HST_PURCHASE_REFERENCE_LENGTH", "6")
        provision(conn)
        assert [tuple(row) for row in conn.execute(
            "SELECT quote_id,code FROM purchase_references ORDER BY quote_id"
        )] == [("newer-ref", "SV-444"), ("older-ref", "SV-4444")]


def test_seller_support_stays_scoped_between_button_and_submission(db, monkeypatch):
    import time
    from uuid import UUID

    import v52_router
    from purchase_references import provision
    from test_user_callback_routing import make_update

    seller = 102
    rep_id = 192202
    order_id = str(UUID(int=192))
    monkeypatch.setattr(database, "v52_feature_available", lambda *_: True)
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter) "
                     "VALUES(?,'seller-support','Fixture Seller',?,'all')", (rep_id, seller))
        conn.execute("UPDATE bot_users SET role='rep',rep_id=? WHERE telegram_id=?", (rep_id, seller))
        conn.execute("INSERT INTO user_settings(user_id,active_persona) VALUES(?,'rep') "
                     "ON CONFLICT(user_id) DO UPDATE SET active_persona='rep'", (seller,))
        conn.execute("UPDATE bot_registry SET rep_id=? WHERE bot_id=?", (rep_id, OTHER_BOT))
        seed(conn, order_id, OWNER, OTHER_BOT, f"rep:{rep_id}")
        provision(conn)
        code = checkout_ui.public_reference("S", order_id, conn=conn)

    context = SimpleNamespace(bot=SimpleNamespace(id=OTHER_BOT), user_data={}, bot_data={"enforce_v52_readiness": True})
    def dispatch(data, actor=seller, *, bot=OTHER_BOT, chat_type="private"):
        update, query, _ = make_update(data, user_id=actor, chat_type=chat_type)
        if chat_type == "private":
            update.effective_chat.id = actor
        current = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data=context.user_data, bot_data=context.bot_data)
        asyncio.run(rep_bot.handle_callback(update, current))
        return query

    def markup(query):
        text, options = query.edits[-1]
        buttons = [b for row in options["reply_markup"].inline_keyboard for b in row]
        assert all(len(b.callback_data.encode()) <= 64 for b in buttons if b.callback_data)
        return text, buttons

    def send(text):
        update, _, message = make_update(user_id=seller)
        update.callback_query = None
        update.effective_chat.id = seller
        message.text = text
        assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
        return message.replies[-1][0]

    key = {"bot_id": OTHER_BOT, "actor_tg_id": seller, "chat_id": seller}
    baseline = snapshot()
    _, listing = markup(dispatch("v52:salesorders"))
    detail = next(b.callback_data for b in listing if b.callback_data == f"v52:salesorders:1:{order_id}")
    text, buttons = markup(dispatch(detail))
    assert code in text and order_id not in text
    copies = [b.copy_text.text for b in buttons if getattr(b, "copy_text", None)]
    if copies:
        assert copies == [code]
    action = next(b.callback_data for b in buttons if (b.callback_data or "").startswith("v52:ssale:"))
    text, form = markup(dispatch(action))
    assert code in text and "بدون توضیح" in text and any(b.callback_data == detail for b in form)
    from test_callback_confirmations import _press as press_bridge

    parent = press_bridge(detail, actor=ROOT, bot=BOT, role="super_admin")
    assert code in parent.text and "والد (فقط آمار)" in parent.text
    assert any(button.text == "پشتیبانی عمومی" for row in parent.markup.inline_keyboard for button in row)
    assert not any((button.callback_data or "").startswith("v52:ssale:")
                   for row in parent.markup.inline_keyboard for button in row)
    dispatch(detail)
    assert v52_router.DEFAULT_FSM.peek(key, now=int(time.time())) is None
    dispatch(action)
    assert "جزئیات فروش" in send("لغو")
    assert snapshot() == baseline

    for options in ({"actor": OWNER}, {"bot": BOT}, {"chat_type": "supergroup"}):
        denied = dispatch(action, **options)
        assert code not in str(denied.edits + denied.answers)
    assert snapshot() == baseline

    dispatch(action)
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=0 WHERE id=?", (rep_id,))
    assert "تیکت ثبت شد" not in send("متن آزمایشی")
    assert _select("SELECT count(*) FROM support_tickets")[0] == 0
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=1 WHERE id=?", (rep_id,))

    dispatch(action)
    assert "تیکت ثبت شد" in send("بدون توضیح")
    ticket = _select("SELECT ticket_id,sender_tg_id,bot_id,account_id FROM support_tickets")
    assert tuple(ticket)[1:] == (seller, OTHER_BOT, None)
    messages = support_service.list_ticket_messages(key, ticket["ticket_id"])
    assert code in messages[0]["body"] and order_id not in messages[0]["body"]
    assert _select("SELECT status FROM payment_orders")[0] == "accepted"
    assert _select("SELECT count(*) FROM financial_ledger")[0] == 0


def test_empty_services_uses_the_displayed_button_and_readiness(db, monkeypatch):
    from test_user_callback_routing import make_update

    monkeypatch.setattr(database, "get_user_linked_accounts", lambda *_: [])
    monkeypatch.setattr("v52_ui_policy.service_panel_configured", lambda: True)
    for ready in (True, False):
        monkeypatch.setattr(database, "v52_feature_available", lambda *_: ready)
        update, query, _ = make_update("user:services", user_id=OWNER)
        update.effective_chat.id = OWNER
        context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={"enforce_v52_readiness": True})
        asyncio.run(rep_bot.handle_callback(update, context))
        text, options = query.edits[-1]
        buttons = [b for row in options["reply_markup"].inline_keyboard for b in row]
        purchase = next(b for b in buttons if b.text.startswith("خرید سرویس"))
        assert purchase.text in text and "اتصال حساب" in text
        assert "خرید سرویس جدید" not in text and "اتصال اکانت" not in text
        assert purchase.callback_data == ("v52:service" if ready else "v52:featurehelp:service")
