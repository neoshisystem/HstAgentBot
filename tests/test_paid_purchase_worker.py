"""Offline card purchase from the Telegram quote through 3X-UI read-back."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

import database
import paid_renewal
import paid_renewal_delivery
from crypto_store import decrypt_secret
from test_callback_confirmations import BOT, OWNER, _button, _press, _select, db
from test_paid_renewal_worker import _approve_card, _state, panel
from test_account_rotation_worker import ProcessInterrupted


class PurchasePanel:
    def __init__(self, existing):
        self.clients = {existing["email"]: deepcopy(existing)}
        self.created = None
        self.calls = []
        self.inbound_enabled = True
        self.interrupt = False
        self.missing_effect = False
        self.partial = False
        self.normalized_record = False
        self.readback_changes = {}
        self.inbound_details = {}

    @staticmethod
    def response(obj=None, status=200):
        return SimpleNamespace(status_code=status, json=lambda: {"success": status == 200, "obj": obj})

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if method == "GET" and url.endswith("/server/status"):
            return self.response({"panelVersion": getattr(self, "version", "3.13.0")})
        if method == "GET" and url.endswith("/clients/list"):
            return self.response(deepcopy(list(self.clients.values())))
        if method == "GET" and url.endswith("/inbounds/list"):
            clients = [{"id": self.created["id"], "email": self.created["email"]}] if self.created and not self.partial else []
            return self.response([{"id": 9, "enable": self.inbound_enabled, "protocol": "vless",
                                   "settings": {"clients": clients}, **self.inbound_details}])
        if method == "GET" and "/clients/get/" in url:
            client = self.clients.get(unquote(url.rsplit("/", 1)[1]))
            if client is None:
                return SimpleNamespace(status_code=200, json=lambda: {
                    "success": False, "msg": "Obtain (record not found)", "obj": None,
                })
            snapshot = deepcopy(client)
            if self.normalized_record and client is self.created:
                inbounds = snapshot.pop("inboundIds")
                snapshot.update(uuid=snapshot["id"], id=431)
                snapshot.update(self.readback_changes)
                return self.response({"client": snapshot, "inboundIds": inbounds})
            return self.response(snapshot)
        if method == "POST" and url.endswith("/clients/add"):
            payload = deepcopy(kwargs["json"])
            if self.missing_effect:
                return self.response(status=502)
            client = payload["client"]
            client.update(inboundIds=payload["inboundIds"], subId="offline-purchase-link",
                          traffic={"up": 0, "down": 0})
            self.clients[client["email"]] = self.created = client
            if self.interrupt:
                raise ProcessInterrupted
            return self.response()
        raise AssertionError((method, url))

    @property
    def writes(self):
        return sum(method == "POST" for method, _ in self.calls)


@pytest.fixture
def purchase_panel(panel, monkeypatch):
    adapter = PurchasePanel(panel.client)
    monkeypatch.setattr("requests.Session", lambda: adapter)
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET max_clients=3,default_inbound_ids_json='[9]',username_strategy='numeric_id_random' WHERE id=9")
        conn.execute("UPDATE pricing_plans SET panel_scope='all' WHERE plan_code='20gb_30d'")
    return adapter


def _checkout(*, duration_days=30):
    preview = _press("v52:buy:20gb_30d")
    assert "پنل: Fixture" in preview.text, preview.text
    assert f"مدت سرویس: {duration_days} روز" in preview.text
    assert "این‌باند/پروتکل: شناسه 9 (VLESS)" in preview.text
    assert "لوکیشن/نود: " + "نامشخص" in preview.text
    return _button(preview, "v52:order:")


def _approve_purchase():
    button = _checkout()
    selection = _press(button)
    assert "انتخاب روش پرداخت" in selection.text, selection.text
    assert _select("SELECT state FROM capacity_reservations")[0] == "active"
    _, now = _approve_card(selection)
    return now


def _purchase():
    return _select("SELECT * FROM panel_operations WHERE kind='vpn_buy'")


def _account():
    return _select("SELECT * FROM accounts WHERE id=?", (_purchase()["account_id"],))


def _assert_pending():
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert tuple(_select("SELECT state,account_id FROM capacity_reservations")) == ("active", None)
    assert (_account()["owner_tg_id"], _account()["enable"], _account()["sub_id_cipher"]) == (None, 0, None)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0


def test_approved_purchase_allocates_once_and_delivers_the_bound_account(purchase_panel, monkeypatch):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    now = _approve_purchase()
    assert _purchase() is None and purchase_panel.writes == 0
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET gb=900,days=90 WHERE plan_code='20gb_30d'")
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [workers.submit(paid_renewal.process_pending, clock=lambda: now) for _ in range(2)]
        for task in tasks:
            task.result(timeout=8)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.writes == 1
    op, account = _purchase(), _account()
    assert tuple(_select("SELECT state,account_id FROM capacity_reservations")) == ("allocated", account["id"])
    assert (account["owner_tg_id"], account["enable"], account["total_gb"]) == (OWNER, 1, 20)
    assert account["expiry_time"] == (now + 30 * 86400) * 1000
    assert account["sub_id"] is None and database.read_account_sub_id(account["id"]) == purchase_panel.created["subId"]
    spec = json.loads(decrypt_secret(op["request_cipher"], "hstagent/columns/v1"))["request"]["spec"]
    assert spec["email"] == purchase_panel.created["email"]
    assert spec["candidate_credentials"]["id"] == purchase_panel.created["id"]
    assert purchase_panel.created["id"] not in op["evidence_json"] + op["expected_effect_json"]
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0

    messages = []

    async def send_message(**message):
        messages.append(message)
        return SimpleNamespace(message_id=75)

    for bot_id in (9999, BOT, BOT):
        bot = SimpleNamespace(id=bot_id, token="offline-telegram-token", send_message=send_message)
        asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))
    assert len(messages) == 1 and messages[0]["chat_id"] == OWNER
    assert messages[0]["reply_markup"].inline_keyboard[0][0].callback_data == f"v52:account:{account['id']}"
    assert purchase_panel.created["subId"] not in messages[0]["text"]

    order_id = op["order_id"]
    from checkout_ui import delivered_account_for_order
    ctx = {"actor_tg_id": OWNER, "bot_id": BOT, "chat_id": OWNER, "chat_type": "private"}
    assert delivered_account_for_order(ctx, order_id) == account["id"]
    with pytest.raises(PermissionError):
        delivered_account_for_order({**ctx, "chat_type": "group"}, order_id)
    with pytest.raises(PermissionError):
        delivered_account_for_order({**ctx, "actor_tg_id": OWNER+1, "chat_id": OWNER+1}, order_id)
    order_card = _press(f"v52:orders:1:{order_id}")
    assert _button(order_card, "v52:oa:") == f"v52:oa:1:{order_id}"
    card = _press(_button(order_card, "v52:oa:"))
    assert _button(card, "v52:orders:") == f"v52:orders:1:{order_id}"
    assert _button(card, "v52:direct:") == f"v52:direct:{account['id']}"
    from test_cp0213_service import Desk, button
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET sub_base_url='https://fixture.invalid/sub' WHERE id=9")

    async def media_back():
        desk = Desk()
        async def lookup(email):
            assert email == account["email"]
            return SimpleNamespace(state="found", client=SimpleNamespace(
                ref=(account["id"], account["panel_id"], email), subscription_id=purchase_panel.created["subId"]))
        desk.ctx.bot_data["panel_adapter_factory"] = SimpleNamespace(
            resolve_account_adapter=lambda aid: SimpleNamespace(get_client=lookup))
        await desk.tap(_button(order_card, "v52:oa:"))
        preview = desk.bot.send_photo.await_args.kwargs
        assert "وضعیت" in preview["caption"] and purchase_panel.created["subId"] in preview["caption"]
        opened = await desk.back_from_media("v52:account:")
        assert button(opened, "v52:orders:") == f"v52:orders:1:{order_id}"
        await desk.tap(button(opened, "v52:direct:"), desk.sent)
        returned = await desk.back_from_media("v52:account:")
        assert button(returned, "v52:orders:") == f"v52:orders:1:{order_id}"
        assert desk.bot.send_photo.await_count == desk.bot.send_message.await_count == 2
        from purchase_references import find
        with database.get_db() as conn:
            code = find(conn, "S", order_id)
        async def configs(email):
            assert email == account["email"]
            return desk.items
        desk.ctx.bot_data["panel_adapter_factory"] = SimpleNamespace(
            resolve_account_adapter=lambda aid: SimpleNamespace(get_client_configs=configs))
        choices = await desk.page(button(returned, "v52:cfg:"))
        await desk.tap(button(choices, "v52:qr:"))
        photo = desk.bot.send_photo.await_args.kwargs
        assert code and code in photo["caption"] and order_id not in photo["caption"]
        actions = [b for row in photo["reply_markup"].inline_keyboard for b in row]
        assert not any((b.callback_data or "").startswith(("v52:rotate:", "v52:renew:")) for b in actions)
        assert button(photo["reply_markup"], "v52:account:") == f"v52:account:{account['id']}"
        assert all(len((b.callback_data or "").encode()) <= 64 for b in actions)
        assert f"<code>{code}</code>" in photo["caption"] and photo["parse_mode"] == "HTML"
        assert not any(getattr(b, "copy_text", None) and b.copy_text.text == code for b in actions)

    asyncio.run(media_back())
    controls = _press(_button(card, "v52:account:access:"))
    labels = {b.text for row in controls.markup.inline_keyboard for b in row}
    assert {"🔑 تغییر دسترسی کانفیگ", "🔗 تغییر دسترسی سابسکریپشن"} <= labels
    assert _button(controls, "v52:account:") == f"v52:account:{account['id']}"
    preview = _press(_button(controls, "v52:rotate:sub:"))
    confirm = _press(_button(preview, "v52:rotate:confirm:sub:"))
    cancel = _press(_button(confirm, "v52:no:"))
    assert _button(cancel, "v52:account:") == f"v52:account:{account['id']}"
    assert _select("SELECT COUNT(*) FROM panel_operations WHERE order_id IS NULL")[0] == 0
    assert purchase_panel.writes == 1

    # The new account is visible on the panel; its allocated reservation must not count twice.
    assert "انتخاب روش پرداخت" in _press(_checkout(duration_days=90)).text
    assert tuple(_select("SELECT COUNT(*),SUM(state='active') FROM capacity_reservations")) == (2, 1)


def test_observer_with_stale_dispatch_row_cannot_finalize_after_another_worker_finishes(purchase_panel,monkeypatch):
    now=_approve_purchase()
    order_id=_select("SELECT order_id FROM payment_orders")[0]
    with database.get_db() as conn:
        operation_id=paid_renewal._prepare(conn,order_id,clock=lambda:now)
        claim=paid_renewal.claim_prepared(conn,operation_id=operation_id,clock=lambda:now,lease_seconds=120)
    original=paid_renewal._load_operation
    reads=[]
    def interleave(conn,op_id):
        row=original(conn,op_id)
        reads.append(row["state"])
        if len(reads)==2 and row["state"]=="dispatching" and row["lease_until"] is not None:
            # The observer has fetched the old row. The dispatch owner now
            # persists expiry and its successful attempt before the observer's
            # finalization transaction can start.
            with database.get_db() as owner:
                owner_row=original(owner,op_id)
                paid_renewal.dispatch_claimed(owner,claim=claim,clock=lambda:now,
                    dispatch=lambda payload:paid_renewal._mutate(owner,owner_row,claim,payload,clock=lambda:now,ready=lambda:True))
        return row
    monkeypatch.setattr(paid_renewal,"_load_operation",interleave)
    with database.get_db() as conn:
        paid_renewal._process(conn,order_id,clock=lambda:now,ready=lambda:True)
    assert purchase_panel.writes==1
    assert _purchase()["state"]=="dispatching"
    assert _select("SELECT outcome FROM operation_attempts")[0]=="success"
    monkeypatch.setattr(paid_renewal,"_load_operation",original)
    paid_renewal.process_pending(clock=lambda:now+1)
    assert _state()==("complete","completed","succeeded")
    assert purchase_panel.writes==1


def test_recovers_created_client_without_second_create(purchase_panel):
    now = _approve_purchase()
    purchase_panel.interrupt = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    paid_renewal.process_pending(clock=lambda: now + 120)
    _assert_pending()
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.writes == 1 and _account()["owner_tg_id"] == OWNER


def test_prepared_purchase_starts_full_duration_when_worker_dispatches(purchase_panel):
    now = _approve_purchase()
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    with database.get_db() as conn:
        operation_id = paid_renewal._prepare(conn, order_id, clock=lambda: now)
    assert _purchase()["state"] == "prepared" and purchase_panel.writes == 0
    start = now + 86400
    paid_renewal.process_pending(clock=lambda: start)
    assert _purchase()["operation_id"] == operation_id
    assert _state() == ("complete", "completed", "succeeded")
    assert _account()["expiry_time"] == (start + 30 * 86400) * 1000


@pytest.mark.parametrize("missing", [False, True])
def test_ambiguous_create_retains_capacity_and_provisional_account(purchase_panel, missing):
    now = _approve_purchase()
    purchase_panel.missing_effect = missing
    purchase_panel.partial = not missing
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 31)
    _assert_pending()
    assert purchase_panel.writes == 1
    database._sync_panel_rows([])
    _assert_pending()
    # A partially created client visible on the panel and its active reservation
    # jointly reserve one slot, leaving room for one more purchase.
    assert "انتخاب روش پرداخت" in _press(_checkout()).text
    last = _press("v52:buy:20gb_30d")
    assert "ظرفیت" in last.text and "پیش‌نمایش خرید" not in last.text


def test_no_write_refund_and_capacity_release_retry_together(purchase_panel):
    now = _approve_purchase()
    purchase_panel.inbound_enabled = False
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_capacity_release BEFORE UPDATE OF state ON capacity_reservations "
            "WHEN NEW.state='released' BEGIN SELECT RAISE(ABORT,'fixture interrupted release'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _select("SELECT state FROM capacity_reservations")[0] == "active"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    assert _account()["deleted_at"] is None
    calls = len(purchase_panel.calls)
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_capacity_release")
    paid_renewal.process_pending(clock=lambda: now + 1)
    paid_renewal.process_pending(clock=lambda: now + 2)
    assert _state() == ("complete", "closed_refunded", "definite_failure")
    assert _select("SELECT state FROM capacity_reservations")[0] == "released"
    assert _account()["deleted_at"] == now + 1
    assert tuple(_select("SELECT COUNT(*),SUM(amount) FROM financial_ledger")) == (
        1, _select("SELECT received_toman FROM payment_orders")[0],
    )
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 2  # buyer + root-failure (SVC-10)
    assert purchase_panel.writes == 0 and len(purchase_panel.calls) == calls


def test_purchase_local_failure_retries_verified_account_assignment(purchase_panel):
    now = _approve_purchase()
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_purchase_owner BEFORE UPDATE OF owner_tg_id ON accounts "
            "WHEN NEW.owner_tg_id IS NOT NULL BEGIN SELECT RAISE(ABORT,'fixture interrupted mapping'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _select("SELECT lease_until FROM panel_operations")[0] is None
    assert _select("SELECT outcome FROM operation_attempts")[0] == "success"
    assert _select("SELECT state FROM capacity_reservations")[0] == "active"
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    assert _account()["sub_id_cipher"] is None and _account()["owner_tg_id"] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_purchase_owner")
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.writes == 1 and _account()["owner_tg_id"] == OWNER


def test_two_orders_compete_for_last_observed_capacity_slot(purchase_panel):
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET max_clients=2 WHERE id=9")
    callbacks = [_checkout(), _checkout()]
    with ThreadPoolExecutor(max_workers=2) as workers:
        pages = list(workers.map(_press, callbacks))
    assert sum("انتخاب روش پرداخت" in page.text for page in pages) == 1
    assert sum("ظرفیت فروش این پنل تکمیل" in page.text for page in pages) == 1
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 1
    assert _select("SELECT COUNT(*) FROM capacity_reservations")[0] == 1


def test_explicit_node_pending_purchase_keeps_capacity_and_never_delivers_master_only(purchase_panel, monkeypatch):
    now = _approve_purchase()
    original = purchase_panel.request
    async def pending(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST" and url.endswith("/clients/add"):
            return purchase_panel.response({"nodePending": True, "nodeResults":[{"nodeId":7,"status":"pending"}]})
        return response
    monkeypatch.setattr(purchase_panel, "request", pending)
    paid_renewal.process_pending(clock=lambda: now)
    _assert_pending()
    assert purchase_panel.created is not None
    assert json.loads(_purchase()["evidence_json"])["node_apply_unverified"] is True
    calls=len(purchase_panel.calls)
    paid_renewal.process_pending(clock=lambda: now + 31)
    _assert_pending()
    assert all(m == "GET" for m, _u in purchase_panel.calls[calls:])  # SVC-53 read-only probe
    assert purchase_panel.writes==1



def test_service_catalogue_long_names(purchase_panel):
    import purchase_checkout
    ctx = {"actor_tg_id": OWNER, "bot_id": BOT, "persona": "user"}
    for policy, label in (("immediate", "روزشمار"), ("first_usage", "اولین مصرف")):
        with database.get_db() as conn:
            conn.execute("UPDATE pricing_plans SET name=?, start_policy=? WHERE plan_code='20gb_30d'",
                         ("طرح اینترنت ویژه با نام طولانی برای مشتری", policy))
        _, rows = purchase_checkout.catalogue(ctx, query="20gb_30d")
        choice = next(b for row in rows for b in row if b.callback_data.startswith("v52:buy:20gb_30d:9"))
        assert label in choice.text and len(choice.text) <= 25


def test_service_catalogue_distinguishes_pool_maintenance_and_mint_without_dispatch(purchase_panel):
    ctx = {"actor_tg_id": OWNER, "bot_id": BOT, "persona": "user"}
    import purchase_checkout

    for lifecycle, strategy, show_pool, show_buy in (
        ("active", "pool_preallocated", True, False),
        ("maintenance", "numeric_id_random", False, False),
        ("active", "numeric_id_random", False, True),
    ):
        with database.get_db() as conn:
            conn.execute("UPDATE panels SET lifecycle=?,username_strategy=? WHERE id=9",
                         (lifecycle, strategy))
        lines, rows = purchase_checkout.catalogue(ctx, query="20gb_30d")
        callbacks = [button.callback_data for row in rows for button in row]
        assert any("موجودی پیش‌تخصیص‌یافته" in line for line in lines) is show_pool
        assert any(key.startswith("v52:buy:20gb_30d:9") for key in callbacks) is show_buy
        assert all(len(key.encode()) <= 64 for key in callbacks)
        for row in rows:
            if row[0].callback_data.startswith("v52:buy:"):
                assert len(row) == 1 and 0 < len(row[0].text) <= 32
    assert purchase_panel.calls == []
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0


def test_root_personal_catalogue_explains_and_rep_keeps_paid_entry(purchase_panel):
    from identity_service import ensure_personal_identity
    from test_callback_confirmations import ROOT
    from test_cp0166_auth_finance import REP2_TG, _tree

    with database.get_db() as conn:
        root_rep = ensure_personal_identity(conn, ROOT)["root_rep_id"]
        _tree(conn)
    root_page = _press("v52:service", actor=ROOT, role="rep")
    assert "میزکار شخصی مدیر" in root_page.text
    assert "مصرف شخصی مدیر هنوز در دسترس نیست" in root_page.text
    keys = [button.callback_data for row in root_page.markup.inline_keyboard for button in row]
    assert "v52:home:rep" in keys
    assert not any(key.startswith("v52:buy:") for key in keys)
    direct = _press("v52:buy:20gb_30d:9", actor=ROOT, role="rep")
    assert "مصرف شخصی مدیر هنوز در دسترس نیست" in direct.text
    assert purchase_panel.calls == []

    rep_page = _press("v52:service", actor=REP2_TG, role="rep")
    assert "میزکار شخصی مدیر" not in rep_page.text
    assert any(button.callback_data == "v52:buy:20gb_30d:9"
               for row in rep_page.markup.inline_keyboard for button in row)
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM rep_edges WHERE child_rep_id=?", (root_rep,)).fetchone()[0] == 0
        for table in ("quotes", "payment_orders", "capacity_reservations"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_missing_card_does_not_reserve_a_service_order_and_wallet_stays_selectable(purchase_panel):
    with database.get_db() as conn:
        conn.execute("UPDATE bank_cards SET is_active=0")
    preview = _press("v52:buy:20gb_30d")
    choice = _button(preview, "v52:order:")
    denied = _press(choice, actor=102)
    assert "کارت‌به‌کارت در دسترس نیست" not in denied.text
    page = _press(choice)
    assert "کارت‌به‌کارت در دسترس نیست" in page.text
    assert _button(page, "v52:wallet:") == _button(preview, "v52:wallet:")
    assert _button(page, "v52:service") == "v52:service"
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    assert _select("SELECT COUNT(*) FROM capacity_reservations")[0] == 0


@pytest.mark.parametrize("changes,flag", [
    ({"id": True}, "connection_mismatch"),
    ({"id": 0}, "connection_mismatch"),
    ({"id": "conflicting-legacy-id"}, "connection_mismatch"),
    ({"uuid": None}, "connection_mismatch"),
    ({"uuid": "not-a-uuid"}, "connection_mismatch"),
    ({"subId": " "}, "subscription_invalid"),
    ({"expiryTime": 123}, "expiry_mismatch"),
    ({"totalGB": 123}, "volume_mismatch"),
])
def test_normalized_create_readback_rejects_ambiguous_fields(purchase_panel, changes, flag):
    purchase_panel.normalized_record = True
    purchase_panel.readback_changes = changes
    now = _approve_purchase()
    paid_renewal.process_pending(clock=lambda: now)
    _assert_pending()
    evidence = json.loads(_select("SELECT evidence_json FROM operation_attempts")[0])
    assert evidence[flag] is True and evidence["http_status"] == 200
    assert purchase_panel.writes == 1


def test_unlimited_panel_purchase_does_not_scan_all_clients(purchase_panel):
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET max_clients=0 WHERE id=9")
    now = _approve_purchase()
    assert not any(url.endswith("/clients/list") for _, url in purchase_panel.calls)
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.writes == 1


@pytest.mark.parametrize("dedicated", [False, True])
def test_purchase_binding_keeps_payer_owner_seller_and_bot_tenant_distinct(purchase_panel, dedicated, monkeypatch):
    import rep_bot
    import rep_panel
    from unittest.mock import AsyncMock
    from crypto_store import encrypt_secret
    from checkout_identity import accepted_purchase_identity, purchase_dispatch_authorized
    from test_cp0166_auth_finance import EDGE1, EDGE2, REP1, REP1_TG, REP2, REP2_TG, _tree
    from test_callback_confirmations import OTHER_BOT

    bot_id = OTHER_BOT if dedicated else BOT
    with database.get_db() as conn:
        _tree(conn)
        if dedicated:
            conn.execute("UPDATE pricing_plans SET gb=10,name='طرح نمونه' WHERE plan_code='20gb_30d'")
        conn.execute("UPDATE bot_registry SET rep_id=?,token_cipher=? WHERE bot_id=?",
                     (REP2, encrypt_secret("synthetic-owner-delivery", "hstagent/columns/v1"), OTHER_BOT))
        conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?",
                     (encrypt_secret("synthetic-owner-delivery", "hstagent/columns/v1"), BOT))
        conn.execute("UPDATE rep_edges SET credit_limit_toman=1000000 WHERE id IN (?,?)", (EDGE1, EDGE2))
    purchase_panel.inbound_details = {"remark": "Synthetic TLS", "port": 443}
    context = SimpleNamespace(bot=SimpleNamespace(id=bot_id), user_data={}, bot_data={})

    async def navigate(callback, *, actor=REP2_TG, chat_type="private"):
        query = SimpleNamespace(data=callback, answer=AsyncMock(), edit_message_text=AsyncMock(), message=None)
        update = SimpleNamespace(callback_query=query, effective_message=None,
                                 effective_user=SimpleNamespace(id=actor),
                                 effective_chat=SimpleNamespace(id=actor if chat_type == "private" else -51,
                                                                type=chat_type))
        assert await rep_bot._dispatch_v52_callback(update, context, role="rep")
        return query

    def page(query):
        sent = query.edit_message_text.call_args
        return SimpleNamespace(text=sent.args[0], markup=sent.kwargs["reply_markup"])

    home = SimpleNamespace(markup=rep_panel.build_rep_main_keyboard("rep", enforce_readiness=True))
    entry = _button(home, "v52:ri")
    choose = asyncio.run(navigate(entry))
    catalogue = asyncio.run(navigate(_button(page(choose), f"v52:riss:{OWNER}:")))
    selected = _button(page(catalogue), "v52:riq:")
    assert len(selected.encode("utf-8")) <= 64
    group = asyncio.run(navigate(selected, chat_type="group"))
    group.edit_message_text.assert_not_awaited()
    forged = asyncio.run(navigate(selected, actor=OWNER))
    assert "پیش‌نمایش خرید" not in page(forged).text
    preview = page(asyncio.run(navigate(selected)))
    assert "پیش‌نمایش خرید" in preview.text and "Synthetic TLS" in preview.text and "پورت 443" in preview.text
    assert "گیرنده:" in preview.text
    assert not any((button.callback_data or "").startswith("v52:order:")
                   for row in preview.markup.inline_keyboard for button in row)
    assert _button(preview, "v52:riss:").startswith(f"v52:riss:{OWNER}:")
    wallet_callback = _button(preview, "v52:wallet:")
    quote_id = wallet_callback.split(":")[-1]
    frozen = _select("SELECT * FROM quotes WHERE quote_id=?", (quote_id,))
    assert (frozen["actor_tg_id"], frozen["bot_id"], frozen["merchant_key"]) == (
        REP2_TG, bot_id, f"rep:{REP2}" if dedicated else "root")
    _press(f"v52:order:{quote_id}", actor=REP2_TG, bot=bot_id, role="rep")
    assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
    wallet = _press(wallet_callback, actor=REP2_TG, bot=bot_id, role="rep")
    assert "گیرنده:" in wallet.text
    assert _button(wallet, "v52:riss:").startswith(f"v52:riss:{OWNER}:")
    confirm = _button(wallet, "v52:ok:")
    _press(confirm, actor=REP2_TG, bot=bot_id, role="rep")
    _press(confirm, actor=REP2_TG, bot=bot_id, role="rep")
    with database.get_db() as conn:
        accepted = conn.execute("SELECT * FROM payment_orders WHERE quote_id=?", (quote_id,)).fetchone()
        assert accepted["status"] == "accepted"
        assert conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 1
        binding = accepted_purchase_identity(conn, accepted)
        assert binding == {"payer": REP2_TG, "owner": OWNER, "seller": f"rep:{REP1}",
                           "rep": REP2, "buyer_rep": REP2}
        assert purchase_dispatch_authorized(conn, accepted, binding)
        conn.execute("UPDATE bot_users SET assigned_rep_id=? WHERE telegram_id=?", (REP1, OWNER))
        assert not purchase_dispatch_authorized(conn, accepted, binding)
        conn.execute("UPDATE bot_users SET assigned_rep_id=? WHERE telegram_id=?", (REP2, OWNER))

    now = accepted["created_at"] + 3
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.writes == 1
    account = _account()
    assert (account["owner_tg_id"], account["rep_id"], account["seller_key"]) == (OWNER, REP2, f"rep:{REP1}")
    assert tuple(_select(
        "SELECT COUNT(*),COUNT(DISTINCT source_key) FROM financial_holds "
        "WHERE order_id=? AND state='captured'", (accepted["order_id"],),
    )) == (2, 2)
    assert _select(
        "SELECT COUNT(*) FROM financial_ledger WHERE order_id=? AND transaction_type='debit'",
        (accepted["order_id"],),
    )[0] == 2

    sent = {}

    async def send_message(**message):
        assert message["chat_id"] not in sent
        sent[message["chat_id"]] = message
        return SimpleNamespace(message_id=76)

    if dedicated:
        with database.get_db() as conn:
            conn.execute("UPDATE panels SET sub_base_url='https://qa.invalid/sub' WHERE id=9")
    bot = SimpleNamespace(id=bot_id, token="synthetic-owner-delivery", send_message=send_message, send_photo=send_message)
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now + 1))
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now + 2))
    assert set(sent) == ({OWNER, REP2_TG} if dedicated else {OWNER, REP1_TG, REP2_TG})
    assert all("reply_markup" not in message for actor, message in sent.items() if actor != OWNER)
    if dedicated:
        from test_cp0213_service import decode_fixture_png
        msg = sent[OWNER]
        url = "https://qa.invalid/sub/" + purchase_panel.created["subId"]
        assert decode_fixture_png(msg["photo"]) == url.encode()
        assert url in msg["caption"] and "خرید:" in msg["caption"] and "انقضای اولیه:" in msg["caption"]
        assert "مصرف: 0" in msg["caption"] and not msg["protect_content"]
        rows = msg["reply_markup"].inline_keyboard
        assert len(rows) == 5 and rows[0][0].copy_text.text == url
        callback = rows[-1][0].callback_data
        assert callback == f"v52:account:{account['id']}"
        from test_support_workflow import send
        from purchase_references import find
        card = _press(callback, bot=bot_id)
        with database.get_db() as conn:
            reference = find(conn, "S", accepted["order_id"])
        assert reference in card.text and reference in msg["caption"]
        assert "بازخوانی اولیه" not in card.text and "خرید:" in card.text
        assert len(msg["caption"].encode("utf-16-le")) <= 2048
        assert "طرح:" in msg["caption"] and "حجم خرید:" in msg["caption"]
        assert sum(map(len, card.markup.inline_keyboard)) <= 14
        assert rows[2][0].callback_data.endswith(":card")
        # The receipt is historical. Refresh reads the account again, even after an extension.
        from account_card_service import _format_epoch, owned_purchase, purchase_summary
        initial = msg["caption"]
        assert "حجم خرید: 10.00 GiB" in initial and "مانده: 10.00 GiB" in initial
        old_expiry = purchase_panel.created["expiryTime"]
        new_expiry = old_expiry + 7 * 86_400_000
        purchase_panel.created.update(totalGB=15 << 30, traffic={"up": 1 << 30, "down": 2 << 30},
                                      expiryTime=new_expiry)
        refreshed = _press(_button(card, callback), bot=bot_id)
        assert "حجم: 15.00 GiB · مصرف: 3.00 GiB · مانده: 12.00 GiB" in refreshed.text
        assert _format_epoch(new_expiry) in refreshed.text and _format_epoch(old_expiry) not in refreshed.text
        assert "10.00 GiB" not in refreshed.text and refreshed.text.count("مصرف:") == 1
        with monkeypatch.context() as offline:
            offline.setattr(purchase_panel, "request", AsyncMock(return_value=purchase_panel.response(status=503)))
            stale = _press(_button(refreshed, callback), bot=bot_id)
        assert "مصرف و ماندهٔ جاری نامعلوم" in stale.text and "مصرف: 0" not in stale.text
        assert "بازخوانی اولیه" not in stale.text and reference in stale.text
        with database.get_db() as conn:
            record = owned_purchase(conn, bot_id, account["id"], OWNER)
            assert purchase_summary(record) in initial and _format_epoch(old_expiry) in initial
        assert purchase_panel.writes == 1 and _state() == ("complete", "completed", "succeeded")
        assert _select("SELECT COUNT(*) FROM financial_ledger WHERE order_id=? AND transaction_type='debit'",
                       (accepted["order_id"],))[0] == 2
        direct = _press(callback, bot=bot_id, actor=REP2_TG, role="rep")
        assert reference not in direct.text and url not in direct.text
        assert [b.copy_text.text for row in direct.markup.inline_keyboard for b in row if getattr(b, "copy_text", None)] == [url]
        assert _button(direct, callback) == callback
        parent = _press(callback, bot=bot_id, actor=REP1_TG, role="rep")
        assert all(not (b.callback_data or "").startswith("v52:cfg:")
                   for row in parent.markup.inline_keyboard for b in row)
        _press(_button(card, "v52:support:"), bot=bot_id)
        handled, pages = send(text="synthetic issue", bot=bot_id)
        assert handled and "ثبت شد" in pages[-1].text
        assert tuple(_select("SELECT account_id,assigned_key,bot_id FROM support_tickets")) == (account["id"], "root", bot_id)
        body = decrypt_secret(_select("SELECT body_cipher FROM support_messages")[0], "hstagent/columns/v1")
        assert reference in body and url not in body
        return
    owner_button = sent[OWNER]["reply_markup"].inline_keyboard[0][0]
    assert owner_button.callback_data == f"v52:account:{account['id']}"
    assert purchase_panel.created["subId"] not in sent[OWNER]["text"]


@pytest.mark.parametrize("previous_seller", ["root", "rep:202"])
def test_personal_services_survive_rep_desk_switch_and_reentry(purchase_panel, previous_seller):
    import rep_bot
    from test_root_admin_return import _event
    from test_callback_confirmations import OTHER_BOT
    from test_cp0213_service import button

    # Older personal account predates the new representative membership.
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) "
                     "VALUES(205,'SELF','Test',?,'self',1)", (OWNER,))
        conn.execute("UPDATE bot_users SET role='rep',rep_id=205,registration_status='approved',"
                     "registration_decided_at=CURRENT_TIMESTAMP WHERE telegram_id=?", (OWNER,))
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?", (OTHER_BOT,))
        conn.execute("UPDATE system_settings SET value='1' WHERE key='v52_persona_switcher_enabled'")
        conn.execute("UPDATE accounts SET seller_key=?, rep_id=? WHERE id=303",
                     (previous_seller, None if previous_seller == "root" else 202))
    assert database.get_user_role(OWNER, OWNER)[0] == "rep"
    state = {}

    def press(data, bot=BOT, actor=OWNER, *, count=None):
        update, context = _event(data, actor=actor, bot_data={"enforce_v52_readiness": True})
        context.bot.id = bot
        context.user_data = state
        asyncio.run(rep_bot.handle_callback(update, context))
        call = update.callback_query.edit_message_text.await_args
        assert call, (data, update.callback_query.answer.await_args)
        if data == "rep:acc_list:all:1":
            assert "سرویس‌های مشتریان" in call.kwargs["text"]
        if count is not None:
            assert f"تعداد سرویس‌های متصل: **{count} سرویس**" in call.args[0]
        return call.kwargs["reply_markup"]

    def accounts(markup):
        return {b.callback_data.removesuffix(":summary") for row in markup.inline_keyboard for b in row
                if (b.callback_data or "").startswith("v52:account:")}

    home = press("v52:home:user")
    assert accounts(press(button(home, "user:services"))) == {"v52:account:303"}
    now = _approve_purchase()
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("complete", "completed", "succeeded")
    account = _account()
    assert (account["owner_tg_id"], account["rep_id"], account["seller_key"]) == (OWNER, None, "root")
    aid = account["id"]
    fresh = f"v52:account:{aid}"
    state.clear()
    home = press("v52:home:user")
    orders = press(button(home, "v52:orders"))
    detail = press(button(orders, "v52:orders:1:"))
    card = press(button(detail, "v52:oa:"))
    assert button(card, "v52:direct:") == f"v52:direct:{aid}"
    desk = press(button(home, "v52:persona:rep"))
    assert _select("SELECT active_persona FROM user_settings WHERE user_id=?", (OWNER,))[0] == "rep"
    state.clear()
    desk = press("rep:main")
    from unittest.mock import AsyncMock
    update, context = _event("", actor=OWNER)
    update.callback_query = None
    update.message = update.effective_message
    update.message.text = "v52-account-303"
    update.message.reply_to_message = None
    update.message.reply_text = AsyncMock()
    asyncio.run(rep_bot.handle_message(update, context))
    assert accounts(update.message.reply_text.await_args.kwargs["reply_markup"]) == {"v52:account:303"}
    coverage = press(button(desk, "rep:acc_list:"))
    assert accounts(coverage) == set()
    own = press(button(coverage, "rep:acc_list:personal:"))
    assert accounts(own) == {"v52:account:303", fresh}
    assert button(press(fresh), "rep:acc_list:personal:") == "rep:acc_list:personal:1"
    assert "سرویس‌های تحت پوشش" in next(b.text for row in desk.inline_keyboard for b in row
                                          if b.callback_data == "rep:acc_list:all:1")
    portal = press(button(coverage, "v52:persona:user"), count=2)
    personal = press(button(portal, "user:services"))
    assert accounts(personal) == {"v52:account:303", fresh}
    assert button(press(fresh), "user:services") == "user:services"
    assert accounts(press("user:services", actor=102)) == set()
    expected = set() if previous_seller == "root" else {"v52:account:303"}
    other = press("v52:home:user", bot=OTHER_BOT, count=len(expected))
    assert accounts(press(button(other, "user:services"), bot=OTHER_BOT)) == expected
    for bot, actor in ((OTHER_BOT, OWNER), (BOT, 102)):
        forbidden = press(fresh, bot=bot, actor=actor)
        assert not any((b.callback_data or "").startswith("v52:direct:")
                       for row in forbidden.inline_keyboard for b in row)
    foreign, ctx = _event("user:services", actor=OWNER, chat_id=102)
    asyncio.run(rep_bot.handle_callback(foreign, ctx))
    foreign.callback_query.edit_message_text.assert_not_awaited()
    # A different owner's managed service must stay out of the personal list.
    from v52_helpers import seed_account
    seed_account(database, account_id=901, owner_tg_id=102, rep_id=205)
    desk = press("v52:persona:rep")
    assert accounts(press(button(desk, "rep:acc_list:"))) == {"v52:account:901"}
    portal = press(button(desk, "v52:persona:user"), count=2)
    assert accounts(press(button(portal, "user:services"))) == {"v52:account:303", fresh}
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET deleted_at=1 WHERE id=303")
    assert accounts(press("user:services")) == {fresh}
    assert purchase_panel.writes == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1


@pytest.mark.parametrize("version", ["v3.13.0", "3.13.5"])
def test_first_usage_purchase(purchase_panel, version):
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET start_policy='first_usage'")
    purchase_panel.version = "3.13.6"
    denied = _press("v52:buy:20gb_30d")
    assert "3.13.0" in denied.text, denied.text
    assert not purchase_panel.writes
    purchase_panel.version = version
    now = _approve_purchase()
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET start_policy='immediate',days=90")
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("complete", "completed", "succeeded")
    assert purchase_panel.created["expiryTime"] == _account()["expiry_time"] == -30 * 86400000
    from account_card_service import _format_epoch
    callback = f"v52:account:{_account()['id']}"
    waiting = _press(callback)
    assert "30 روز از اولین مصرف" in waiting.text
    deadline = (now + 60 + 30 * 86400) * 1000
    purchase_panel.created.update(traffic={"up": 100, "down": 1}, expiryTime=deadline)
    refreshed = _press(_button(waiting, callback))
    assert _format_epoch(deadline) in refreshed.text and "در انتظار اولین مصرف" not in refreshed.text


@pytest.mark.parametrize("expiry", [-29 * 86400000, 1900000000000])
def test_first_usage_wrong_duration_or_unwitnessed_start(purchase_panel, expiry):
    database.update_plan_specs("20gb_30d", "Delayed", 20, 30, start_policy="first_usage")
    purchase_panel.normalized_record = True
    purchase_panel.readback_changes = {"expiryTime": expiry}
    now = _approve_purchase()
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now+45)
    _assert_pending()
    assert purchase_panel.writes == 1
