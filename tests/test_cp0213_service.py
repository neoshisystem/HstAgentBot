"""Private dispatch, actual PTB media, synthetic SQLite and panel transport."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Document, Message, PhotoSize

import admin_panel
import config_delivery_ui
import database
import profile_360
import rep_bot
import rotation_service
import runtime_workers
import user_portal
from test_callback_confirmations import BOT, OWNER, ROOT, db, _select
from test_account_rotation_worker import panel, _operation, _queue


def button(markup, prefix):
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
    assert all(len(data.encode()) <= 64 for data in callbacks)
    return next(data for data in callbacks if data.startswith(prefix))


class Desk:
    def __init__(self, actor=OWNER):
        self.actor = NS(id=actor, first_name="QA", full_name="QA", username="qa")
        self.chat = Chat(id=actor, type="private")
        self.bot = NS(id=BOT, send_message=AsyncMock(), send_photo=AsyncMock(), send_document=AsyncMock())
        self.ctx = NS(bot=self.bot, user_data={}, bot_data={"panel_adapter_factory": self})
        self.source = self.message(10)
        self.photo = self.message(11, photo=[PhotoSize("local", "unique", 5, 5)])
        self.doc = self.message(12, document=Document("local", "unique"))
        self.sent = self.message(13)
        self.bot.send_message.return_value = self.sent
        self.bot.send_photo.return_value = self.photo
        self.bot.send_document.return_value = self.doc
        self.items = [NS(label="Phone", node_key="edge", uri="vless://fixture@demo.invalid:443?type=tcp&security=tls#تست")]

    def message(self, mid, **media):
        msg = Message(message_id=mid, date=datetime.now(timezone.utc), chat=self.chat,
                      text=None if media else "page", caption="QR" if media else None, **media)
        msg.set_bot(self.bot)
        return msg

    def resolve_account_adapter(self, aid):
        assert aid == 303
        return self

    async def get_client(self, email):
        return NS(state="found", client=NS(ref=(303,9,email), subscription_id="original-link"))

    async def get_client_configs(self, email):
        assert email == "v52-account-303@example.invalid"
        return self.items

    async def tap(self, data, source=None):
        msg = source or self.source
        query = NS(message=msg, data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                   get_bot=lambda: self.bot, from_user=self.actor)
        update = NS(callback_query=query, effective_chat=self.chat, effective_user=self.actor,
                    effective_message=msg, message=None)
        if data.startswith("admin:"):
            await admin_panel.handle_admin_callbacks(update, self.ctx)
        elif data.startswith("user:"):
            await user_portal.handle_user_callbacks(update, self.ctx)
        else:
            role = "super_admin" if self.actor.id == ROOT else "user"
            assert await rep_bot._dispatch_v52_callback(update, self.ctx, role=role)
        if msg.photo or msg.document:
            query.edit_message_text.assert_not_awaited()
        return query

    async def page(self, data, source=None):
        query = await self.tap(data, source)
        args = query.edit_message_text.await_args
        assert args is not None, data
        return args.kwargs["reply_markup"]

    async def back_from_media(self, prefix, media=None):
        sender = self.bot.send_document if media is self.doc else self.bot.send_photo
        body = sender.await_args.kwargs
        assert body["protect_content"] == (self.actor.id == ROOT) and body["chat_id"] == self.actor.id
        await self.tap(button(body["reply_markup"], prefix), media or self.photo)
        fresh = self.bot.send_message.await_args.kwargs
        assert fresh["protect_content"] == (self.actor.id == ROOT) and fresh["chat_id"] == self.actor.id
        return fresh["reply_markup"]


@pytest.mark.parametrize("origin", ["services", "360"])
def test_private_config_photo_document_back_and_home(panel, monkeypatch, origin):
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET expiry_time=1801108946000 WHERE id=303")
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'end_user')", (ROOT,))
    monkeypatch.setattr(user_portal, "ensure_portal_customer_rows", lambda *_: None)
    monkeypatch.setattr("sub_manager._panel_subscription_base", lambda *_: "https://fixture.invalid/sub")

    async def journey():
        desk = Desk(ROOT if origin == "360" else OWNER)
        if origin == "360":
            _, rows = profile_360._services_page(OWNER, "users", "1")
            callback = button(NS(inline_keyboard=rows), "v52:p360acc:")
            parent = f"p360:view:{OWNER}:users:1"
        else:
            callback = button(await desk.page("user:services"), "v52:account:")
            parent = "user:services"
        if origin == "services":
            await desk.tap(callback)
            card = await desk.back_from_media("v52:account:")
            desk.source = desk.sent
        else:
            card = await desk.page(callback)
        assert button(card, parent) == parent
        configs = await desk.page(button(card, "v52:cfg:"))
        qr = button(configs, "v52:qr:")
        await desk.tap(qr)
        photo = desk.bot.send_photo.await_args.kwargs
        assert photo["photo"].getvalue().startswith(b"\x89PNG")
        assert "2027-01-28 07:32" in photo["caption"] and "&amp;security" in photo["caption"]
        fresh = await desk.back_from_media("v52:cfg:")
        card = await desk.page(button(fresh, "v52:account:"), desk.sent)
        assert button(card, parent) == parent
        await desk.tap(button(card, "v52:direct:"), desk.sent)
        card = await desk.back_from_media("v52:account:")
        assert button(card, parent) == parent
        desk.items[0].uri += "x" * 4400
        stale = await desk.tap(qr)
        assert "معتبر نیست" in stale.answer.await_args.args[0]
        pages = await desk.page(button(card, "v52:cfg:"), desk.sent)
        await desk.tap(button(pages, "v52:qr:"), desk.sent)
        assert desk.bot.send_photo.await_count == (3 if origin == "services" else 2)
        doc = desk.bot.send_document.await_args.kwargs
        assert doc["document"].getvalue() == desk.items[0].uri.encode()
        assert desk.bot.send_document.await_count == 1
        returned = await desk.back_from_media("v52:cfg:", desk.doc)
        await desk.tap(button(returned, "v52:allcfg:"), desk.sent)
        assert desk.bot.send_document.await_count == 2
        assert desk.bot.send_message.await_count == (4 if origin == "services" else 3)
        if origin == "services":
            await desk.tap(button(doc["reply_markup"], "v52:home:"), desk.doc)
            assert desk.bot.send_message.await_count == 5
            assert button(desk.bot.send_message.await_args.kwargs["reply_markup"], "user:services")
    asyncio.run(journey())


def test_qr_value_error_and_foreign_page_token_are_safe(panel, monkeypatch, caplog):
    async def exercise():
        desk = Desk()
        qr = button(await desk.page("v52:cfg:303"), "v52:qr:")
        def fail(uri, qr_factory=None):
            raise ValueError("PRIVATE_TEST_URI")
        monkeypatch.setattr(config_delivery_ui, "_qr_bytes", fail)
        bad = await desk.tap(qr)
        assert "ساخت QR" in bad.answer.await_args.args[0] and bad.answer.await_args.kwargs["show_alert"]
        expired = await desk.tap(qr + ":t_" + "0"*16)
        assert "معتبر نیست" in expired.answer.await_args.args[0]
        desk.bot.send_photo.assert_not_awaited()
        assert "stage=format" in caplog.text and "PRIVATE_TEST_URI" not in caplog.text
        assert desk.items[0].uri not in caplog.text
    asyncio.run(exercise())


@pytest.mark.parametrize("cap,used,available", [(0,0,False),(2,0,True),(2,2,False)])
def test_root_rep_detail_quota_round_trip(db, monkeypatch, cap, used, available):
    import v52_router
    monkeypatch.setattr(v52_router, "DEFAULT_FSM", v52_router.DraftFSM())
    monkeypatch.setattr(database, "get_user_role", lambda *_: ("super_admin", None))
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'end_user')", (ROOT,))
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,can_create_sub_reps,max_sub_reps) "
                     "VALUES(601,'fresh','Test',700,'',?,?)", (int(cap>0),cap))
        for i in range(used):
            conn.execute("INSERT INTO representatives(rep_code,name,telegram_id,scope_filter,parent_rep_id) "
                         "VALUES(?,'child',?,'',601)",(f"child{i}",701+i))
    def state():
        with database.get_db() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM representatives ORDER BY id")]
    before = state()
    async def read():
        desk = Desk(ROOT)
        detail = await desk.tap("admin:rep_detail:601")
        edit = detail.edit_message_text.await_args.kwargs
        listing = await desk.tap(button(edit["reply_markup"], "v52:subreps:"))
        data = listing.edit_message_text.await_args
        for text in (edit["text"], data.args[0]):
            assert f"سقف: {cap}" in text and f"استفاده‌شده: {used}" in text
        entries = data.kwargs["reply_markup"]
        assert any(b.callback_data == "v52:repnew:601" for row in entries.inline_keyboard for b in row) == available
        assert button(entries, "admin:rep_detail:") == "admin:rep_detail:601"
        again = await desk.page(button(entries, "admin:rep_detail:"))
        form = await desk.tap(button(again, "v52:repquota:"))
        assert f"استفاده‌شده: {used}" in form.edit_message_text.await_args.args[0]
        back = button(form.edit_message_text.await_args.kwargs["reply_markup"], "v52:repedit:")
        ctx = {"actor_tg_id": ROOT, "bot_id": BOT, "chat_id": ROOT, "chat_type": "private"}
        assert v52_router.DEFAULT_FSM.peek(ctx, now=1).state == "rep_lifecycle"
        assert button(await desk.page(back), "v52:repquota:") == "v52:repquota:601"
        assert v52_router.DEFAULT_FSM.peek(ctx, now=1) is None
    asyncio.run(read())
    assert state() == before


def _isolate_workers(monkeypatch):
    async def idle(*_):
        await asyncio.Event().wait()
    for name in ("watchdog_worker", "backup_document_worker", "paid_renewal_worker",
                 "operational_report_worker", "receipt_notification_worker",
                 "inventory_staging_cleanup_worker", "draft_cleanup_worker"):
        monkeypatch.setattr(rep_bot, name, idle)
    for module in ("paid_renewal_delivery", "goods_delivery", "expiry_delivery", "support_delivery"):
        monkeypatch.setattr(module + ".deliver_pending", AsyncMock())
    monkeypatch.setattr(rep_bot.config, "WORKER_ROTATION_INTERVAL_SECONDS", 60)


async def _started(app):
    state = rep_bot._start_application_workers(app)
    assert rep_bot._start_application_workers(app) is state
    assert sum(t.get_name() == "account-rotation" for t in state["tasks"]) == 1
    for _ in range(300):
        if runtime_workers.rotation_ready(BOT):
            break
        await asyncio.sleep(.01)
    checks = runtime_workers.health(app)["account-rotation"]["checks"]
    assert all(checks[k]["ok"] for k in ("rotation", "compat"))
    assert runtime_workers.rotation_ready(BOT) and not runtime_workers.rotation_ready(BOT+1)
    return state


def test_worker_expires_idle_prepared_without_action_readiness(panel, monkeypatch):
    _isolate_workers(monkeypatch)
    _queue("sub")
    row = _operation()
    assert row["generation"] == 0 and row["state"] == "prepared"
    now = row["created_at"] + rotation_service.unknown_policy().prepared_ttl_seconds + 1
    process = rotation_service.process_pending
    monkeypatch.setattr(rotation_service, "process_pending", lambda: process(clock=lambda: now))
    monkeypatch.setattr(database, "v52_feature_available", lambda *a: False)

    async def exercise():
        app = Desk().ctx
        try:
            await _started(app)
            assert _operation()["state"] == "definite_failure"
            assert panel.writes == panel.reads == 0
        finally:
            await rep_bot._stop_application_workers(app)
        assert not runtime_workers.rotation_ready(BOT)
    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["sub", "cred"])
@pytest.mark.parametrize("version", ["3.13.0", "3.13.5"])
def test_native_rotation_from_service_without_session_evidence(panel, monkeypatch, kind, version):
    panel.version = version
    _isolate_workers(monkeypatch)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature in (None,"multipanel"))
    monkeypatch.setattr("sub_manager._panel_subscription_base", lambda *_: "https://fixture.invalid/sub")
    initial = panel.client["id"]
    desk = Desk()
    desk.ctx.bot_data["enforce_v52_readiness"] = True
    async def confirm():
        listing = await desk.page("user:services")
        await desk.tap(button(listing, "v52:account:"))
        card = await desk.back_from_media("v52:account:")
        desk.source = desk.sent
        access = await desk.page(button(card, "v52:account:access:"))
        assert button(access, "v52:account:") == "v52:account:303"
        action = button(access, f"v52:rotate:{kind}:")
        cold = await desk.tap(action)
        assert "آماده نیست" in cold.answer.await_args.args[0]
        try:
            state = await _started(desk.ctx)
            preview = await desk.page(action)
            wall = await desk.page(button(preview, "v52:rotate:confirm:"))
            ok = button(wall, "v52:ok:")
            for stage in ("rotation", "compat", "service-notices"):
                saved = state["stages"][stage]
                state["stages"][stage] = (False, 0)
                blocked = await desk.tap(ok)
                assert "آماده نیست" in blocked.edit_message_text.await_args.args[0]
                assert _operation() is None
                state["stages"][stage] = saved
            pending = await desk.page(ok)
            assert button(pending, "v52:ok:") == ok
            assert _operation()["state"] == "prepared"
            return ok
        finally:
            await rep_bot._stop_application_workers(desk.ctx)

    ok = asyncio.run(confirm())
    for _ in range(2):
        assert rotation_service.process_pending()
    assert _operation()["state"] == "succeeded" and panel.writes == 1
    assert (panel.client["id"] != initial) == (kind == "cred")
    assert (panel.client["subId"] != "original-link") == (kind == "sub")
    assert panel.inbound_uuid == panel.client["id"]

    async def result():
        page = await desk.page(ok)
        if kind == "cred":
            desk.items[0].uri = f"vless://{initial}@demo.invalid:443"
            stale = await desk.tap(button(page, "v52:cfg:"))
            assert initial not in stale.edit_message_text.await_args.args[0]
            desk.items[0].uri = f"vless://{panel.client['id']}@demo.invalid:443"
            links = await desk.tap(button(page, "v52:cfg:"))
            body = links.edit_message_text.await_args.args[0]
            assert panel.client["id"] in body and initial not in body
        else:
            desk.ctx.bot_data["panel_adapter_factory"] = NS(resolve_account_adapter=lambda aid: database._get_panel_adapter(9))
            link = await desk.tap(button(page, "v52:direct:"))
            link.edit_message_text.assert_not_awaited()
            body = desk.bot.send_photo.await_args.kwargs["caption"]
            assert panel.client["subId"] in body and "original-link" not in body
        back = await desk.page(button(page, "v52:account:"))
        assert button(back, "user:services") == "user:services"
    asyncio.run(result())
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1 and panel.writes == 1


def decode_fixture_png(photo):
    """Decode pristine qrcode default PNGs (byte mode, level M, no error repair)."""
    from io import BytesIO
    from PIL import Image
    from qrcode import base, util, QRCode, constants
    image = Image.open(BytesIO(photo.getvalue())).convert("L")
    size = image.width // 10 - 8
    version = (size - 17) // 4
    def pixel(r, c):
        return int(image.getpixel((45 + 10*c, 45 + 10*r)) < 128)
    fmt = sum(pixel(r, 8) << i for i, r in enumerate(
        [0, 1, 2, 3, 4, 5, 7, 8, *range(size-7, size)]))
    mask = util.mask_func(next(i for i in range(8) if util.BCH_type_info(i) == fmt))
    grid = QRCode(version)
    grid.modules_count = size
    grid.modules = [[None]*size for _ in range(size)]
    for r, c in [(0, 0), (size-7, 0), (0, size-7)]:
        grid.setup_position_probe_pattern(r, c)
    grid.setup_position_adjust_pattern()
    grid.setup_timing_pattern()
    grid.setup_type_info(True, 0)
    if version >= 7:
        grid.setup_type_number(True)
    bits = []
    for stripe, right in enumerate(range(size-1, 0, -2)):
        right -= int(right <= 6)
        for row in range(size):
            r = row if stripe % 2 else size-1-row
            for c in (right, right-1):
                if grid.modules[r][c] is None:
                    bits.append(str(pixel(r, c) ^ int(mask(r, c))))
    stream = "".join(bits)
    blocks = base.rs_blocks(version, constants.ERROR_CORRECT_M)
    data = [""]*len(blocks)
    pos = 0
    for j in range(max(b.data_count for b in blocks)):
        for i, block in enumerate(blocks):
            if j < block.data_count:
                data[i] += stream[pos:pos+8]
                pos += 8
    raw = "".join(data)
    assert raw[:4] == "0100"
    start = 12 if version < 10 else 20
    length = int(raw[4:start], 2)
    return bytes(int(raw[i:i+8], 2) for i in range(start, start+length*8, 8))


@pytest.mark.parametrize("count", [4, 10])
def test_config_import_dispatch(panel, count):
    async def run():
        desk = Desk()
        def uri(i):
            prefix = f"vless://test{i}@demo.invalid:443?x="
            return prefix + "a" * ((256 if i == 0 else 257 if i == 1 else 560 if count == 10 else 110) - len(prefix))
        desk.items = [NS(uri=uri(i), label="یکسان", node_key=str(i)) for i in range(count)]
        card = await desk.page("v52:account:303")
        page = await desk.page(button(card, "v52:cfg:"))
        copies = [b.copy_text.text for row in page.inline_keyboard for b in row if getattr(b, "copy_text", None)]
        assert uri(0) in copies and uri(1) not in copies
        file = next(b.callback_data for row in page.inline_keyboard for b in row if "فایل کانفیگ 2" in b.text)
        await desk.tap(file)
        assert desk.bot.send_document.await_args.kwargs["document"].getvalue() == uri(1).encode()
        qr = await desk.page(button(page, "v52:cfg:303:qr"))
        for _ in range((count-1)//4):
            qr = await desk.page(button(qr, "v52:cfg:303:t_"))
        selected = [b.callback_data for row in qr.inline_keyboard for b in row
                    if (b.callback_data or "").startswith("v52:qr:")][-1]
        await desk.tap(selected)
        assert decode_fixture_png(desk.bot.send_photo.await_args.kwargs["photo"]) == uri(count-1).encode()
        returned = await desk.back_from_media("v52:cfg:")
        assert button(returned, selected) == selected
        await desk.tap(button(page, "v52:allcfg:"))
        exported = desk.bot.send_document if count == 10 else desk.bot.send_message
        assert button(exported.await_args.kwargs["reply_markup"], "v52:cfg:") == "v52:cfg:303"
        payload = "\n".join(uri(i) for i in range(count))
        if count == 10:
            assert desk.bot.send_document.await_args.kwargs["document"].getvalue() == payload.encode()
        else:
            assert desk.bot.send_message.await_args.kwargs["text"] == "<code>" + payload + "</code>"
    asyncio.run(run())


def test_single_long_qr_file_returns_to_selected_page(panel):
    async def run():
        desk = Desk()
        desk.items = [NS(uri=f"vless://entry{i}@demo.invalid:443?x=" + "a" * 1250,
                         inbound_remark="آزمایش <A>", node_name="نود ۲", node_key=str(i)) for i in range(10)]
        card = await desk.page(button(await desk.page("user:services"), "v52:account:"))
        configs = await desk.page(button(card, "v52:cfg:"))
        page = await desk.page(button(configs, "v52:cfg:303:qr"))
        second = button(page, "v52:cfg:303:t_")
        page = await desk.page(second)
        selected = button(page, "v52:qr:")
        assert "443" in page.inline_keyboard[0][0].text and "نود ۲" in page.inline_keyboard[0][0].text
        await desk.tap(selected)
        photo = desk.bot.send_photo.await_args.kwargs
        assert not photo["protect_content"] and desk.bot.send_document.await_count == 0
        assert len(photo["caption"].encode("utf-16-le")) <= 2048 and "&lt;A&gt;" in photo["caption"]
        expected = desk.items[4].uri.encode()
        assert decode_fixture_png(photo["photo"]) == expected
        markup = photo["reply_markup"]
        assert button(markup, "v52:cfg:") == second
        download = button(markup, "v52:qr:")
        assert ":f_" in download and "فایل همین کانفیگ" in markup.inline_keyboard[0][0].text
        assert not any((b.callback_data or "").startswith(("v52:allcfg:", "v52:rotate:", "v52:renew:"))
                       for row in markup.inline_keyboard for b in row)
        await desk.tap(download, desk.photo)
        doc = desk.bot.send_document.await_args.kwargs
        assert doc["document"].getvalue() == expected and not doc["protect_content"]
        assert button(doc["reply_markup"], "v52:cfg:") == second
        returned = await desk.back_from_media("v52:cfg:", desk.doc)
        assert button(returned, "v52:qr:") == selected
        prior = await desk.page(button(returned, "v52:cfg:303:qr"), desk.sent)
        card = await desk.page(button(prior, "v52:account:"), desk.sent)
        assert button(card, "user:services") == "user:services"
        desk.items[4].uri += "stale"
        await desk.tap(download, desk.photo)
        assert desk.bot.send_document.await_count == desk.bot.send_photo.await_count == 1
        assert panel.writes == 0
    asyncio.run(run())


def test_old_protected_card_replies_fresh_and_scoped_rep_can_export(panel, monkeypatch):
    from test_cp0166_auth_finance import _tree, REP2, REP2_TG, REP1_TG, REP1
    with database.get_db() as conn:
        _tree(conn)
        conn.execute("UPDATE panels SET sub_base_url='https://fixture.invalid/sub' WHERE id=9")
        conn.execute("UPDATE accounts SET rep_id=?,seller_key=? WHERE id=303", (REP2, f"rep:{REP2}"))

    async def run():
        for actor in (OWNER, REP2_TG):
            desk = Desk(actor)
            old = desk.message(33, has_protected_content=True)
            q = await desk.tap("v52:account:303", old)
            q.edit_message_text.assert_not_awaited()
            fresh = desk.bot.send_message.await_args.kwargs
            assert not fresh["protect_content"] and fresh["chat_id"] == actor
            await desk.tap("v52:account:303:summary", desk.sent)
            preview = desk.bot.send_photo.await_args.kwargs
            assert "وضعیت" in preview["caption"] and "original-link" in preview["caption"]
            assert button(preview["reply_markup"], "v52:account:") == "v52:account:303"
            await desk.tap(button(fresh["reply_markup"], "v52:direct:"), desk.sent)
            photo = desk.bot.send_photo.await_args.kwargs
            assert not photo["protect_content"] and photo["chat_id"] == actor
            assert photo["reply_markup"].inline_keyboard[0][0].copy_text.text.endswith("original-link")
            await desk.tap("v52:allcfg:303", desk.sent)
            assert not desk.bot.send_message.await_args.kwargs["protect_content"]
        denied = Desk(REP1_TG)
        await denied.tap("v52:direct:303")
        denied.bot.send_photo.assert_not_awaited()
        for rep in (REP1, REP2):
            with database.get_db() as conn:
                conn.execute("DELETE FROM panel_rep_assignments WHERE panel_id=9")
                conn.execute("INSERT INTO panel_rep_assignments(panel_id,rep_id,effect,include_sub_reps,assigned_by) "
                             "VALUES(9,?,'deny',1,?)", (rep, ROOT))
            for actor in (OWNER, REP2_TG):
                blocked = Desk(actor)
                await blocked.tap("v52:direct:303")
                blocked.bot.send_photo.assert_not_awaited()
    asyncio.run(run())


def test_private_commands_registration_and_service_picker(monkeypatch):
    desk = Desk()
    desk.bot.set_my_commands = AsyncMock(return_value=True)
    desk.bot.set_chat_menu_button = AsyncMock(return_value=True)
    desk.bot.get_my_commands = AsyncMock(side_effect=lambda **kw: desk.bot.set_my_commands.await_args.args[0])
    desk.bot.get_chat_menu_button = AsyncMock(side_effect=lambda: desk.bot.set_chat_menu_button.await_args.kwargs["menu_button"])
    asyncio.run(rep_bot._install_private_menu(desk.ctx))
    assert desk.ctx.bot_data["private_menu"] == {"commands":"verified","button":"verified","fa":"compatible"}
    assert desk.bot.get_my_commands.await_args.kwargs["scope"].type == "all_private_chats"
    call = desk.bot.set_my_commands.await_args
    assert call.kwargs["scope"].type == "all_private_chats"
    assert {c.command for c in call.args[0]} == {"start", "menu", "services", "orders", "support", "buy", "wallet", "shop"}
    assert desk.bot.set_chat_menu_button.await_args.kwargs["menu_button"].type == "commands"
    desk.bot.get_my_commands = AsyncMock(return_value=[])
    desk.bot.get_chat_menu_button = AsyncMock(return_value=NS(type="web_app"))
    asyncio.run(rep_bot._install_private_menu(desk.ctx))
    assert desk.ctx.bot_data["private_menu"]["commands"] == "mismatch"
    home = AsyncMock()
    monkeypatch.setattr(rep_bot, "start_cmd", home)
    asyncio.run(rep_bot._private_home(NS(effective_chat=desk.chat, effective_user=NS(id=desk.chat.id, language_code="fa")), desk.ctx))
    home.assert_awaited_once()
    assert desk.bot.get_my_commands.await_args.kwargs["scope"].chat_id == desk.chat.id
    for role, target in (("rep", "rep:acc_list:all:1"), ("end_user", "user:services"), ("super_admin", "admin:users")):
        monkeypatch.setattr(rep_bot, "_persona_aware_role", lambda *_: (role, None))
        msg = NS(text="/services", reply_text=AsyncMock())
        asyncio.run(rep_bot._private_menu_command(NS(effective_chat=desk.chat, effective_user=desk.actor, message=msg), desk.ctx))
        assert msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == target


@pytest.mark.parametrize("count", [0, 10, 11, 101])
def test_private_service_pages(panel, monkeypatch, count):
    desk = Desk()
    monkeypatch.setattr(user_portal, "ensure_portal_customer_rows", lambda *_: None)
    monkeypatch.setattr(user_portal, "_personal_services", lambda *_: [
        dict(id=i, account_code=str(i), enable=True) for i in range(1,count+1)])

    async def check():
        pages = max(1, (count+9)//10)
        seen = []
        for n in range(1,pages+1):
            markup = await desk.page(f"user:services:{n if n < pages else 999}")
            ids = [b.callback_data for row in markup.inline_keyboard for b in row
                   if (b.callback_data or "").startswith("v52:account:")]
            assert len(ids) <= 10
            seen.extend(ids)
            assert button(markup,"v52:rq:") == f"v52:rq:u:{n}:1"
            if n > 1:
                assert button(markup,f"user:services:{n-1}")
        assert seen == [f"v52:account:{i}:summary" for i in range(1,count+1)]
        for _ in range(2):
            await desk.tap("user:services:999",desk.photo)
            if count:
                assert any(key[-2:] == (desk.sent.message_id,count) for key in desk.ctx.user_data["service_parents"])
    asyncio.run(check())


def test_service_states():
    from account_card_service import service_state
    now = 1800000000
    base = dict(account_revision=3, enabled=True, time_mode="dated", expires_at=now+86401,
                quota_mode="finite", quota_bytes=2**31, used_bytes=0)
    def state(**changes):
        return service_state(dict(base, **changes),now,3,now,1,1)
    assert state() == "active"
    assert state(expires_at=(now+86400)*1000) == state(used_bytes=2**30) == "critical"
    assert state(used_bytes=2**31) == state(expires_at=now) == state(enabled=False) == "inactive"
    assert state(time_mode="on_hold",expires_at=None) == "waiting"
    assert state(time_mode="unlimited",expires_at=None,quota_mode="unlimited",quota_bytes=None) == "active"
    assert state(used_bytes=False) == state(account_revision=4) == "unknown"
    assert service_state(base,now-301,3,now,1,1) == "unknown"


def test_service_lookup_form(panel, monkeypatch):
    desk = Desk()
    desk.ctx.bot_data.update(enforce_v52_readiness=True, legacy_only=False)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: feature is None)
    monkeypatch.setattr(rep_bot, "_persona_aware_role", lambda *_: ("end_user",None))
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET customer_name='نام چند کلمه' WHERE id=303")
    async def check():
        listing = await desk.page("user:services:1:any")
        queue = await desk.page(button(listing,"v52:rq:u_any:"))
        assert button(queue,"user:services:1:any")
        await desk.page(button(listing, "v52:svcq:"))
        message = NS(text="نام چند کلمه", reply_text=AsyncMock(return_value=desk.sent))
        update = NS(effective_user=desk.actor, effective_chat=desk.chat, message=message)
        assert await rep_bot._route_v52_fsm_text(update, desk.ctx)
        result = message.reply_text.await_args.kwargs["reply_markup"]
        assert button(result,"v52:account:303:")
        assert button(result,"user:services:1:any")
    asyncio.run(check())


def test_scoped_search_pages(panel):
    import rep_panel
    desk = Desk()
    with database.get_db() as conn:
        for i in range(304,318):
            conn.execute("INSERT INTO accounts(id,account_code,email,owner_tg_id,panel_id,seller_key,customer_name) "
                         "VALUES(?,?,?,?,9,'root','FixtureName')",
                         (i,str(i),f"{i}@example.invalid",OWNER if i < 317 else ROOT))

    async def check():
        msg = NS(reply_text=AsyncMock(return_value=desk.source))
        update = NS(message=msg, effective_user=desk.actor, effective_chat=desk.chat)
        ctx = rep_bot._v52_actor_context(update, desk.ctx, "user")
        assert await rep_panel.service_search(update, ctx, "FixtureName")
        next_page = button(msg.reply_text.await_args.kwargs["reply_markup"], "v52:findsvc:")
        assert "FixtureName" not in next_page
        assert button(await desk.page(next_page), "v52:account:316:")
        with database.get_db() as conn:
            conn.execute("UPDATE accounts SET owner_tg_id=? WHERE id=316", (ROOT,))
        await desk.tap(next_page, desk.photo)
        items = desk.bot.send_message.await_args.kwargs["reply_markup"]
        assert button(items, "v52:account:315:")
        assert not any((b.callback_data or "").startswith(("v52:account:316:", "v52:account:317:"))
                       for row in items.inline_keyboard for b in row)
        assert any(k[-2:] == (desk.sent.message_id,315) for k in desk.ctx.user_data["service_parents"])
    asyncio.run(check())


def test_root_service_desk(panel, monkeypatch):
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: False)
    monkeypatch.setattr(rep_bot, "_persona_aware_role", lambda *_: ("super_admin", None))
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'end_user')", (ROOT,))
        conn.execute("UPDATE accounts SET customer_name='Root scope lookup' WHERE id=303")
    async def check():
        menu = admin_panel.build_admin_main_keyboard(enforce_readiness=True)
        cb = button(menu,"v52:adminsvc:")
        desk = Desk(ROOT)
        desk.ctx.bot_data.update(enforce_v52_readiness=True, legacy_only=False)
        listing = await desk.page(cb)
        assert button(listing,"v52:account:303:")
        all_items = await desk.page(button(listing,"v52:adminsvc:any:"))
        search = button(all_items,"v52:svcq:a:any:")
        await desk.page(search)
        message = NS(text="Root scope lookup", reply_text=AsyncMock(return_value=desk.sent))
        update = NS(effective_user=desk.actor, effective_chat=desk.chat, message=message)
        assert await rep_bot._route_v52_fsm_text(update, desk.ctx)
        result = message.reply_text.await_args.kwargs["reply_markup"]
        assert button(result,"v52:account:303:")
        queue = await desk.page(button(all_items,"v52:rq:a_any:"))
        assert button(queue,"v52:adminsvc:any:")
        unauthorized = Desk()
        unauthorized.ctx.bot_data.update(enforce_v52_readiness=True, legacy_only=False)
        denied = await unauthorized.tap(cb)
        assert "v52:account:303" not in str(denied.edit_message_text.await_args)
    asyncio.run(check())
