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

    assert menu()["v52:shop"] == "🛒 خرید سرویس جدید (غیرفعال)"
    assert menu()["v52:shop:catalog"] == "🛍 فروشگاه کالای دیجیتال"
    text, buttons = _purchase_page("v52:shop")
    assert "قابل خریدی وجود ندارد" in text and "v52:home:user" in buttons
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET auth_cipher='synthetic-only',for_end_users=1 WHERE id=801")
    assert menu()["v52:shop"] == "🛒 خرید سرویس جدید"
    text, buttons = _purchase_page("v52:shop")
    assert "قابل خریدی وجود ندارد" in text and "v52:home:user" in buttons
