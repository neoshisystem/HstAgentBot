import asyncio
from types import SimpleNamespace
import user_portal
class Query:
    def __init__(self, data): self.data, self.answers = data, []
    async def answer(self, text=None, show_alert=False): self.answers.append((text, show_alert))
def test_primary_rep_service_readonly(monkeypatch):
    monkeypatch.setattr(user_portal.database, "v52_feature_available", lambda *a: True)
    monkeypatch.setattr(user_portal.database, "is_user_blocked", lambda _u: False)
    monkeypatch.setattr(user_portal.database, "get_user_role", lambda *a, **k: ("end_user", None))
    monkeypatch.setattr(user_portal.database, "get_user_owned_account", lambda *_: {"id": 12, "rep_id": 7, "account_code": "ACC-12", "email": "a@test"})
    calls = []
    monkeypatch.setattr(user_portal.database, "get_pricing_plans", lambda **_k: calls.append(1) or [])
    q = Query("user:renew_plans:ACC-12")
    user, chat = SimpleNamespace(id=501), SimpleNamespace(id=501, type="private")
    update = SimpleNamespace(callback_query=q, effective_user=user, effective_chat=chat,
        effective_message=SimpleNamespace(message_thread_id=None), message=SimpleNamespace())
    asyncio.run(user_portal.handle_user_callbacks(update, SimpleNamespace(user_data={})))
    assert q.answers and q.answers[-1][1] is True
    assert calls == []


from test_lab_activation import lab, db, OWNER, ROOT, _event


def _purchase_page(data, actor=OWNER, chat_type="private"):
    import rep_bot

    update, context = _event(data, actor=actor, chat_type=chat_type,
                             bot_data={"enforce_v52_readiness": True})
    asyncio.run(rep_bot.handle_callback(update, context))
    query = update.callback_query
    if not query.edit_message_text.called:
        assert query.answer.called
        return "", []
    result = query.edit_message_text.call_args
    buttons = result.kwargs["reply_markup"].inline_keyboard
    routes = [b.callback_data for row in buttons for b in row if b.callback_data]
    assert all(1 <= len(route.encode("utf-8")) <= 64 for route in routes)
    return str(result), routes


def test_owned_goods_preserve_page_and_recheck_owner(lab):
    import database
    import goods_service
    from crypto_store import encrypt_secret

    assert not database.v52_feature_available()
    with database.get_db() as conn:
        database.ensure_product_usage_guide_column(conn)
        conn.execute("INSERT INTO digital_categories(id,title) VALUES(7,'Synthetic')")
    goods_service.save_product(product_code="sample", title="Test_item", category_id=7,
                               delivery_type="auto_inventory", user_price=20, rep_price=10)
    with database.get_db() as conn:
        pid = conn.execute("SELECT id FROM digital_products WHERE product_code='sample'").fetchone()[0]
        for i in range(11):
            conn.execute("INSERT INTO digital_inventory(product_id,secret_cipher,status,sold_to_tg_id,sold_at,created_at) "
                         "VALUES(?,?,'sold',?,?,1)", (pid, encrypt_secret("sample-item", "hstagent/columns/v1"), OWNER, i+1))
        conn.execute("INSERT INTO digital_inventory(product_id,secret_cipher,status,sold_to_tg_id,sold_at,created_at) "
                     "VALUES(?,?,'sold',102,1,1)", (pid, encrypt_secret("other-item", "hstagent/columns/v1")))

    def inventory():
        with database.get_db() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM digital_inventory ORDER BY id")]

    before = inventory()
    keyboard = user_portal.build_user_portal_keyboard()
    routes = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert "v52:shop:catalog" not in routes
    entry = next(cb for cb in routes if cb == "user:digital_goods:1")
    _, first = _purchase_page(entry)
    assert first.count("user:main") == 1 and "user:digital_goods:2" in first
    _, second = _purchase_page(next(cb for cb in first if cb == "user:digital_goods:2"))
    def ids(rows):
        return {item.split(":")[2] for item in rows if item.startswith("user:digital_goods_detail:")}
    assert len(ids(first)) == 10 and len(ids(second)) == 1 and not ids(first) & ids(second)
    detail = next(item for item in second if item.startswith("user:digital_goods_detail:"))
    text, buttons = _purchase_page(detail)
    assert "sample-item" in text and "user:digital_goods:2" in buttons
    assert "sample-item" in _purchase_page(detail.rsplit(":", 1)[0])[0]
    assert detail in _purchase_page(next(cb for cb in buttons if cb == "user:digital_goods:2"))[1]
    assert entry in _purchase_page(next(cb for cb in first if cb == "user:main"))[1]
    assert "sample-item" not in _purchase_page(detail, 102)[0]
    assert "sample-item" not in _purchase_page(detail, OWNER, chat_type="group")[0]
    assert not _purchase_page("user:digital_goods_detail:bad")[1]
    assert before == inventory()


def test_scoped_service_catalog_has_no_wallet_intent(lab, monkeypatch):
    import purchase_checkout
    import database

    monkeypatch.setattr(database, "v52_feature_available", lambda *args: True)
    monkeypatch.setattr(database, "create_user_action_intent", lambda **kw: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(purchase_checkout, "catalogue", lambda ctx: ([], []))
    def menu():
        return {button.callback_data: button.text
                for row in user_portal.build_user_portal_keyboard().inline_keyboard for button in row}

    assert menu()["v52:featurehelp:service"] == "🛒 خرید سرویس جدید (غیرفعال)"
    assert "v52:shop" not in menu()
    assert menu()["v52:shop:catalog"] == "🛍 فروشگاه کالای دیجیتال"
    text, buttons = _purchase_page("v52:featurehelp:service")
    assert "با مدیر سامانه تماس بگیرید" in text and "v52:home:user" in buttons
    # Stale original callback explains missing configuration rather than
    # incorrectly claiming that this account has no offer.
    text, buttons = _purchase_page("v52:shop")
    assert "فعلاً غیرفعال" in text and "با مدیر سامانه تماس بگیرید" in text
    assert "v52:home:user" in buttons
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET auth_cipher='synthetic-only',for_end_users=1 WHERE id=801")
    assert menu()["v52:shop"] == "🛒 خرید سرویس جدید"
    text, buttons = _purchase_page("v52:shop")
    assert "قابل خریدی وجود ندارد" in text and "v52:home:user" in buttons


def test_service_four_states_preserve_draft_until_eligible(lab, monkeypatch):
    import time
    import database
    import purchase_checkout
    import rep_bot
    import v52_router
    from ui_v52 import button

    ready = {"finance": True}
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: ready["finance"] if feature == "corefinance" else True)
    calls = []
    offers = {"available": False}
    def catalogue(ctx):
        calls.append(ctx["actor_tg_id"])
        return (["Synthetic offer"], [[button("Synthetic offer", "v52:buy:fixture:801")]]) if offers["available"] else ([], [])
    monkeypatch.setattr(purchase_checkout, "catalogue", catalogue)
    def unexpected(*args, **kwargs):
        raise AssertionError("menu information must not create quote/order/wallet intent")
    monkeypatch.setattr(purchase_checkout, "quote", unexpected)
    monkeypatch.setattr(purchase_checkout, "create_order", unexpected)
    monkeypatch.setattr(database, "create_user_action_intent", unexpected)
    update, context = _event("v52:featurehelp:service", actor=OWNER, bot_data={"enforce_v52_readiness": True})
    ident = {"bot_id": context.bot.id, "actor_tg_id": OWNER, "chat_id": OWNER}
    now = int(time.time())
    draft = v52_router.DEFAULT_FSM.set(ident, "support_ticket_body", payload={"synthetic": "preserve"}, now=now)
    context.user_data["fsm_state"] = "synthetic_existing"
    def click(route):
        update.callback_query.data = route
        update.callback_query.answer.reset_mock()
        update.callback_query.edit_message_text.reset_mock()
        asyncio.run(rep_bot.handle_callback(update, context))
        return str(update.callback_query.edit_message_text.call_args)
    def intact():
        assert context.user_data["fsm_state"] == "synthetic_existing"
        assert v52_router.DEFAULT_FSM.peek(ident, now=int(time.time())) == draft
    try:
        # Forbidden scope stays hidden and a forged help key is denied.
        assert "v52:featurehelp:panels" not in {b.callback_data for row in user_portal.build_user_portal_keyboard().inline_keyboard for b in row}
        assert click("v52:featurehelp:panels") == "None"
        intact()
        # Missing setup: both current help and stale old action explain activation.
        assert "غیرفعال" in click("v52:featurehelp:service")
        intact()
        assert "غیرفعال" in click("v52:shop")
        intact()
        assert calls == []
        # Revoked financial readiness: stale action denied without losing draft.
        ready["finance"] = False
        assert click("v52:shop") == "None"
        intact()
        ready["finance"] = True
        with database.get_db() as conn:
            conn.execute("UPDATE panels SET auth_cipher='synthetic-only',for_end_users=1 WHERE id=801")
        # Configured but no eligible offer: no activation message or write.
        text = click("v52:shop")
        assert "برای این حساب" in text and "قابل خریدی وجود ندارد" in text and "غیرفعال" not in text
        intact()
        assert calls == [OWNER]
        # Eligible catalogue is normal navigation; now the old draft is retired.
        offers["available"] = True
        text = click("v52:shop")
        assert "Synthetic offer" in text and "v52:buy:fixture:801" in text
        assert "fsm_state" not in context.user_data
        assert v52_router.DEFAULT_FSM.peek(ident, now=int(time.time())) is None
        assert calls == [OWNER, OWNER]
    finally:
        v52_router.DEFAULT_FSM.clear(ident)


import pytest


@pytest.mark.parametrize("route", ["user:buy_service", "user:buy_service:all",
                                   "user:confirm_buy:stale", "user:do_buy:stale"])
@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("direct", [False, True])
def test_enforced_legacy_buy_never_admits_or_consumes_draft(lab, monkeypatch, route, ready, direct):
    import time
    import database
    import rep_bot
    import v52_router
    monkeypatch.setattr(database, "v52_feature_available", lambda *_: ready)
    if ready:
        with database.get_db() as conn:
            conn.execute("UPDATE panels SET auth_cipher='synthetic-only',for_end_users=1 WHERE id=801")
    def unexpected(*args, **kwargs):
        raise AssertionError("legacy callback must not read or claim any purchase intent")
    for name in ("create_user_action_intent", "get_user_action_intent", "begin_user_action_intent",
                 "get_pricing_plans", "get_user_wallet_balance"):
        monkeypatch.setattr(database, name, unexpected)
    update, context = _event(route, actor=OWNER, bot_data={"enforce_v52_readiness": True})
    context.user_data.update(referral_pending="keep", user_state={"step": "keep"}, fsm_state="keep")
    original_state = dict(context.user_data)
    ident = {"bot_id": context.bot.id, "actor_tg_id": OWNER, "chat_id": OWNER}
    draft = v52_router.DEFAULT_FSM.set(ident, "support_ticket_body", payload={"synthetic": "keep"}, now=int(time.time()))
    def snapshot():
        with database.get_db() as conn:
            return list(conn.iterdump())
    before = snapshot()
    try:
        handler = user_portal.handle_user_callbacks if direct else rep_bot.handle_callback
        asyncio.run(handler(update, context))
        rendered = str(update.callback_query.edit_message_text.call_args)
        assert "هیچ خرید یا برداشتی انجام نشد" in rendered
        assert "v52:home:user" in rendered
        assert ("به خانه برگردید" if ready else "فعلاً غیرفعال") in rendered
        assert context.user_data == original_state
        assert v52_router.DEFAULT_FSM.peek(ident, now=int(time.time())) == draft
        assert snapshot() == before
    finally:
        v52_router.DEFAULT_FSM.clear(ident)


@pytest.mark.parametrize("case", ["group", "foreign_chat", "admin", "blocked"])
@pytest.mark.parametrize("direct", [False, True])
def test_legacy_buy_guard_rechecks_actor_scope(lab, monkeypatch, case, direct):
    import database
    import rep_bot
    def unexpected(*args, **kwargs):
        raise AssertionError("unauthorized legacy purchase must not be admitted")
    monkeypatch.setattr(database, "begin_user_action_intent", unexpected)
    actor = ROOT if case == "admin" else OWNER
    if case == "admin":
        with database.get_db() as conn:
            conn.execute("UPDATE user_settings SET active_persona='admin' WHERE user_id=?", (actor,))
    if case == "blocked":
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (actor,))
    update, context = _event("user:do_buy:stale", actor=actor,
        chat_type="group" if case == "group" else "private",
        chat_id=102 if case == "foreign_chat" else None,
        bot_data={"enforce_v52_readiness": True})
    context.user_data["referral_pending"] = "keep"
    handler = user_portal.handle_user_callbacks if direct else rep_bot.handle_callback
    asyncio.run(handler(update, context))
    assert update.callback_query.answer.called
    assert not update.callback_query.edit_message_text.called
    assert context.user_data["referral_pending"] == "keep"


def test_non_enforced_legacy_buy_keeps_compatibility(lab, monkeypatch):
    import database
    calls = []
    monkeypatch.setattr(database, "begin_user_action_intent", lambda *a: calls.append(a) or {"status": "not_found"})
    update, context = _event("user:do_buy:stale", actor=OWNER, bot_data={"enforce_v52_readiness": False})
    asyncio.run(user_portal.handle_user_callbacks(update, context))
    assert calls == [("stale", OWNER, "buy")]


@pytest.mark.parametrize("route", ["user:renew_plans:SYN", "user:do_renew:stale"])
@pytest.mark.parametrize("direct", [False, True])
def test_user_renew_closed_before_intent_ownership_or_draft(lab,monkeypatch,route,direct):
    import time
    import database
    import rep_bot
    import v52_router
    monkeypatch.setattr(database,"v52_feature_available",lambda *_:False)
    def unexpected(*a,**k): raise AssertionError("closed renewal must not access intent or account")
    for name in ("create_user_action_intent","get_user_action_intent","get_user_owned_account","begin_user_action_intent","get_pricing_plans"):
        monkeypatch.setattr(database,name,unexpected)
    update,context=_event(route,actor=OWNER,bot_data={"enforce_v52_readiness":True})
    context.user_data.update(referral_pending="keep",user_state={"step":"keep"})
    state=dict(context.user_data)
    ident={"bot_id":context.bot.id,"actor_tg_id":OWNER,"chat_id":OWNER}
    draft=v52_router.DEFAULT_FSM.set(ident,"support_ticket_body",payload={"synthetic":"keep"},now=int(time.time()))
    try:
        handler=user_portal.handle_user_callbacks if direct else rep_bot.handle_callback
        asyncio.run(handler(update,context))
        assert "تمدید سرویس فعلاً غیرفعال" in str(update.callback_query.answer.call_args)
        assert context.user_data==state
        assert v52_router.DEFAULT_FSM.peek(ident,now=int(time.time()))==draft
    finally:
        v52_router.DEFAULT_FSM.clear(ident)


@pytest.mark.parametrize("enforce",[False,True])
def test_user_renew_ready_or_non_enforced_preserves_canonical_intent(lab,monkeypatch,enforce):
    import database
    import rep_bot
    monkeypatch.setattr(database,"v52_feature_available",lambda *_:enforce)
    update,context=_event("user:do_renew:stale",actor=OWNER,bot_data={"enforce_v52_readiness":enforce})
    seen=[]
    monkeypatch.setattr(database,"get_user_action_intent",lambda *a:{"action_type":"renew","account_code":"SYN","account_email":"synthetic@test.invalid","plan_code":"fixture"})
    monkeypatch.setattr(database,"get_user_owned_account",lambda *a:{"account_code":"SYN","email":"synthetic@test.invalid"})
    monkeypatch.setattr(database,"begin_user_action_intent",lambda *a:seen.append(a) or {"status":"not_found"})
    asyncio.run(rep_bot.handle_callback(update,context))
    assert seen==[("stale",OWNER,"renew")]
