import asyncio
import socket
import urllib.request
from types import SimpleNamespace

import pytest

import config_delivery_ui


class FakeAdapter:
    def __init__(self, configs):
        self.configs = configs
        self.calls = []

    async def get_client_configs(self, identifier):
        self.calls.append(identifier)
        return self.configs


class FakeFactory:
    def __init__(self, adapter):
        self.adapter = adapter

    def resolve_account_adapter(self, account_id):
        return self.adapter


class FakeMessage:
    def __init__(self):
        self.documents = []
        self.photos = []
        self.texts = []

    async def reply_document(self, *, document, filename, caption=None, **kwargs):
        self.documents.append((filename, document.getvalue(), caption))

    async def reply_photo(self, **kwargs):
        self.photos.append(kwargs)

    async def reply_text(self, text, **kwargs):
        self.texts.append((text, kwargs))


def _callbacks(markup):
    return [item.callback_data for row in markup.inline_keyboard for item in row if item.callback_data]


def test_two_configs_qr_and_long_payload(monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append((args, kwargs))
        raise AssertionError("network access is forbidden")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)

    uri_one = "vless://uuid-one@node.example.invalid:443?security=tls#Phone"
    uri_two = "vmess://encoded-two@node.example.invalid:443#Laptop"
    adapter = FakeAdapter([
        SimpleNamespace(label="Phone", uri=uri_one),
        SimpleNamespace(label="Laptop", uri=uri_two),
    ])
    factory = FakeFactory(adapter)
    account_loader = lambda _id: {"id": 303, "email": "303@example.invalid",
                                   "account_code": "ACC-303"}
    allowed = lambda _ctx, account_id, action: account_id == 303 and action == "view_config"
    ctx = {"actor_tg_id": 101, "persona": "user", "chat_type": "private"}

    page = asyncio.run(config_delivery_ui.show_configs(
        ctx, 303, adapter_factory=factory, account_loader=account_loader,
        authorizer=allowed,
    ))
    assert len(page.configs) == 2
    assert f"<code>{uri_one}</code>" in page.text
    assert f"<code>{uri_two}</code>" in page.text
    callbacks = _callbacks(page.reply_markup)
    qr_callbacks = [item for item in callbacks if item.startswith("v52:qr:303:")]
    assert len(qr_callbacks) == 2 and len(set(qr_callbacks)) == 2
    assert all(len(item.encode("utf-8")) <= 64 for item in callbacks)
    assert "v52:allcfg:303" in callbacks
    assert all(uri_one not in item and uri_two not in item for item in callbacks)

    qr = asyncio.run(config_delivery_ui.deliver_config_qr(
        ctx, 303, 1, adapter_factory=factory, account_loader=account_loader,
        authorizer=allowed, qr_factory=lambda exact_uri: exact_uri.encode("utf-8"),
    ))
    assert qr.status == "ok"
    assert qr.uri == uri_two and qr.qr_data == uri_two
    assert qr.image == uri_two.encode("utf-8")

    invalid = asyncio.run(config_delivery_ui.deliver_config_qr(
        ctx, 303, 9, adapter_factory=factory, account_loader=account_loader,
        authorizer=allowed, qr_factory=lambda value: value.encode(),
    ))
    assert invalid.status == "invalid_index"
    assert "v52:home:user" in _callbacks(invalid.reply_markup)
    assert "v52:cfg:303" in _callbacks(invalid.reply_markup)

    long_uri = "vless://" + ("x" * 4100) + "@long.example.invalid:443"
    adapter.configs = [SimpleNamespace(label="Long", uri=long_uri)]
    message = FakeMessage()
    delivered = asyncio.run(config_delivery_ui.deliver_all_configs(
        ctx, 303, adapter_factory=factory, account_loader=account_loader,
        authorizer=allowed, message=message,
    ))
    assert delivered["status"] == "document"
    assert delivered["payload"] == long_uri.encode("utf-8")
    assert message.documents[0][1] == long_uri.encode("utf-8")

    adapter.calls.clear()
    with pytest.raises(PermissionError):
        asyncio.run(config_delivery_ui.show_configs(
            ctx, 303, adapter_factory=factory, account_loader=account_loader,
            authorizer=lambda *_: False,
        ))
    assert adapter.calls == []
    assert attempts == []


def test_subscription_fallback_reads_encrypted_account_secret(monkeypatch):
    import base64
    import crypto_store
    import internal_panel_compat

    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"s" * 32).decode())
    monkeypatch.setattr(internal_panel_compat, "get_sub_url",
                        lambda sub_id, account_ref: f"https://panel.invalid/sub/{sub_id}")
    cipher = crypto_store.encrypt_secret("fixture-subscription", "hstagent/columns/v1")
    result = config_delivery_ui._subscription_fallback({"id": 17, "sub_id_cipher": cipher})
    assert result["uri"] == "https://panel.invalid/sub/fixture-subscription"


# --- Two-page delivery: long account id + long cursor, exact scoping ---

_LONG_AID = 999_999_999_999_999_999      # 18 digits, router maximum
_LONG_OTHER = 888_888_888_888_888_888
_LONG_CURSOR = "aB3._~-x" * 5            # exactly 40 chars


def _paged_cfg(tag):
    return SimpleNamespace(
        node_key="node-" + "k" * 96 + tag,
        label=f"Cfg-{tag}",
        uri=f"vless://{tag}@node.example.invalid:443#{tag}",
    )


class _PagedAdapter:
    def __init__(self, pages_a, pages_b):
        self.pages = {"a@example.invalid": pages_a, "b@example.invalid": pages_b}
        self.calls = []

    async def get_client_configs(self, email):
        self.calls.append(("all", email, None))
        items, cursor = self.pages[email][None]
        return {"items": items, "next_cursor": cursor}

    async def get_client_configs_page(self, email, cursor=None):
        self.calls.append(("page", email, cursor))
        items, next_cursor = self.pages[email][cursor]  # KeyError on replay/tamper
        return {"items": items, "next_cursor": next_cursor}


class _RecordingFactory:
    def __init__(self, adapter):
        self.adapter = adapter
        self.resolved = []

    def resolve_account_adapter(self, account_id):
        self.resolved.append(account_id)
        return self.adapter


def _paged_fixture():
    configs_a = [_paged_cfg(tag) for tag in ("A1", "A2", "A3", "A4")]
    configs_b = [_paged_cfg("B1"), _paged_cfg("B2")]
    adapter = _PagedAdapter(
        {None: (configs_a[:2], _LONG_CURSOR), _LONG_CURSOR: (configs_a[2:], None)},
        {None: (configs_b, None)},
    )
    accounts = {
        _LONG_AID: {"id": _LONG_AID, "email": "a@example.invalid",
                    "account_code": "ACC-A", "enable": 1, "total_gb": 1,
                    "expiry_time": 1_900_000_000},
        _LONG_OTHER: {"id": _LONG_OTHER, "email": "b@example.invalid",
                      "account_code": "ACC-B", "enable": 1, "total_gb": 1,
                      "expiry_time": 1_900_000_000},
    }
    return configs_a, configs_b, adapter, accounts


def _button_callback(markup, text_part):
    return next(
        item.callback_data
        for row in markup.inline_keyboard for item in row
        if text_part in item.text
    )


def _assert_callbacks_bounded(markup, secrets):
    import v52_router

    for callback in _callbacks(markup):
        assert len(callback.encode("utf-8")) <= 64, callback
        assert isinstance(v52_router.route_callback(callback), v52_router.Route), callback
        for secret in secrets:
            assert secret not in callback


def test_two_page_delivery_long_ids_and_cursor():
    import v52_router

    configs_a, configs_b, adapter, accounts = _paged_fixture()
    factory = _RecordingFactory(adapter)
    ctx = {"actor_tg_id": 101, "chat_id": 101, "chat_type": "private", "persona": "user"}
    allowed = {_LONG_AID}
    authorizer = lambda _ctx, aid, action: aid in allowed and action == "view_config"
    loader = lambda aid: accounts[aid]
    rendered = []
    qr_factory = lambda uri: rendered.append(uri) or uri.encode("utf-8")
    secrets = [_LONG_CURSOR] + [cfg.uri for cfg in configs_a + configs_b] + \
        [cfg.node_key for cfg in configs_a]

    def press(callback):
        route = v52_router.route_callback(callback)
        assert isinstance(route, v52_router.Route), callback
        handler = getattr(config_delivery_ui, route.handler)
        extra = {"qr_factory": qr_factory} if route.handler == "deliver_config_qr" else {}
        return asyncio.run(handler(
            ctx, adapter_factory=factory, account_loader=loader,
            authorizer=authorizer, **extra, **route.params,
        ))

    # Page 1 renders despite 18-digit id + 40-char cursor (was a 67-byte crash).
    page1 = asyncio.run(config_delivery_ui.show_configs(
        ctx, _LONG_AID, adapter_factory=factory, account_loader=loader,
        authorizer=authorizer,
    ))
    assert [cfg.uri for cfg in page1.configs] == [cfg.uri for cfg in configs_a[:2]]
    _assert_callbacks_bounded(page1.reply_markup, secrets)

    # Page 2 via the emitted next button.
    page2 = press(_button_callback(page1.reply_markup, "صفحه بعد"))
    assert [cfg.uri for cfg in page2.configs] == [cfg.uri for cfg in configs_a[2:]]
    _assert_callbacks_bounded(page2.reply_markup, secrets)
    assert not any("صفحه بعد" in item.text
                   for row in page2.reply_markup.inline_keyboard for item in row)

    # Page-2 QR delivers the exact page-2 config, not page 1's first config.
    qr_a3 = press(_button_callback(page2.reply_markup, "QR · Cfg-A3"))
    assert qr_a3.status == "ok" and qr_a3.uri == configs_a[2].uri
    assert rendered == [configs_a[2].uri]
    _assert_callbacks_bounded(qr_a3.reply_markup, secrets)
    qr_a4 = press(_button_callback(page2.reply_markup, "QR · Cfg-A4"))
    assert qr_a4.status == "ok" and qr_a4.uri == configs_a[3].uri
    assert rendered == [configs_a[2].uri, configs_a[3].uri]

    # Get-all from page 2 (and page 1) returns every config of this account only.
    expected_payload = "\n".join(cfg.uri for cfg in configs_a).encode("utf-8")
    for page in (page2, page1):
        delivered = press(_button_callback(page.reply_markup, "دریافت همه"))
        assert delivered["payload"] == expected_payload
        assert all(cfg.uri.encode() not in delivered["payload"] for cfg in configs_b)
        _assert_callbacks_bounded(delivered["reply_markup"], secrets)
        returned = press(_button_callback(delivered["reply_markup"], "بازگشت"))
        assert returned.configs == page.configs
    assert not any(b.callback_data.startswith("v52:renew:")
                   for row in qr_a3.reply_markup.inline_keyboard for b in row)
    assert {email for _kind, email, _cursor in adapter.calls} == {"a@example.invalid"}

    # Back from page 2 returns to page 1; back from page-2 QR returns to page 2.
    back_page = press(_button_callback(page2.reply_markup, "بازگشت"))
    assert [cfg.uri for cfg in back_page.configs] == [cfg.uri for cfg in configs_a[:2]]
    back_qr = press(_button_callback(qr_a3.reply_markup, "بازگشت"))
    assert [cfg.uri for cfg in back_qr.configs] == [cfg.uri for cfg in configs_a[2:]]


def test_config_delivery_exact_account_scoping_rejections():
    configs_a, configs_b, adapter, accounts = _paged_fixture()
    factory = _RecordingFactory(adapter)
    ctx = {"actor_tg_id": 101, "chat_id": 101, "chat_type": "private", "persona": "user"}
    allowed = {_LONG_AID}
    authorizer = lambda _ctx, aid, action: aid in allowed and action == "view_config"
    loader = lambda aid: accounts[aid]
    rendered = []
    qr_factory = lambda uri: rendered.append(uri) or uri.encode("utf-8")

    page1 = asyncio.run(config_delivery_ui.show_configs(
        ctx, _LONG_AID, adapter_factory=factory, account_loader=loader,
        authorizer=authorizer,
    ))
    next_callback = _button_callback(page1.reply_markup, "صفحه بعد")
    token = next_callback.rsplit(":", 1)[1]

    # Direct access to the other account is rejected before the adapter.
    resolved_before, calls_before = list(factory.resolved), list(adapter.calls)
    for call in (
        lambda: config_delivery_ui.show_configs(
            ctx, _LONG_OTHER, adapter_factory=factory, account_loader=loader,
            authorizer=authorizer),
        lambda: config_delivery_ui.deliver_all_configs(
            ctx, _LONG_OTHER, adapter_factory=factory, account_loader=loader,
            authorizer=authorizer),
        lambda: config_delivery_ui.deliver_config_qr(
            ctx, _LONG_OTHER, 0, adapter_factory=factory, account_loader=loader,
            authorizer=authorizer, qr_factory=qr_factory),
    ):
        with pytest.raises(PermissionError):
            asyncio.run(call())
    assert factory.resolved == resolved_before and adapter.calls == calls_before
    assert rendered == []

    # The page token is bound to its account and actor even for an actor who
    # may view both accounts: replaying it against the other account fails.
    allowed.add(_LONG_OTHER)
    with pytest.raises(config_delivery_ui.ConfigDeliveryError):
        asyncio.run(config_delivery_ui.show_configs(
            ctx, _LONG_OTHER, cursor=token, adapter_factory=factory,
            account_loader=loader, authorizer=authorizer,
        ))
    other_actor = dict(ctx, actor_tg_id=202, chat_id=202)
    with pytest.raises(config_delivery_ui.ConfigDeliveryError):
        asyncio.run(config_delivery_ui.show_configs(
            other_actor, _LONG_AID, cursor=token, adapter_factory=factory,
            account_loader=loader, authorizer=authorizer,
        ))
    # Unknown token fails closed instead of reaching the adapter as a cursor.
    with pytest.raises(config_delivery_ui.ConfigDeliveryError):
        asyncio.run(config_delivery_ui.show_configs(
            ctx, _LONG_AID, cursor="t_" + "0" * 16, adapter_factory=factory,
            account_loader=loader, authorizer=authorizer,
        ))

    # A QR identity minted for account A never resolves under account B.
    page2 = asyncio.run(config_delivery_ui.show_configs(
        ctx, _LONG_AID, cursor=token, adapter_factory=factory,
        account_loader=loader, authorizer=authorizer,
    ))
    qr_callback = _button_callback(page2.reply_markup, "QR · Cfg-A3")
    identity = qr_callback.split(":")[3]
    forged = asyncio.run(config_delivery_ui.deliver_config_qr(
        ctx, _LONG_OTHER, None, config_key=identity, adapter_factory=factory,
        account_loader=loader, authorizer=authorizer, qr_factory=qr_factory,
    ))
    assert forged.status == "invalid_index" and forged.uri is None
    assert rendered == []

    # Loader returning another account's row is rejected before adapter use.
    calls_before = list(adapter.calls)
    with pytest.raises(config_delivery_ui.ConfigDeliveryError):
        asyncio.run(config_delivery_ui.show_configs(
            ctx, _LONG_AID, adapter_factory=factory,
            account_loader=lambda _aid: accounts[_LONG_OTHER],
            authorizer=authorizer,
        ))
    assert adapter.calls == calls_before


def test_qr_selection_survives_reorder_or_fails_closed():
    configs_a, _configs_b, adapter, accounts = _paged_fixture()
    factory = _RecordingFactory(adapter)
    ctx = {"actor_tg_id": 101, "chat_id": 101, "chat_type": "private", "persona": "user"}
    authorizer = lambda _ctx, aid, action: aid == _LONG_AID and action == "view_config"
    loader = lambda aid: accounts[aid]
    rendered = []
    qr_factory = lambda uri: rendered.append(uri) or uri.encode("utf-8")

    page1 = asyncio.run(config_delivery_ui.show_configs(
        ctx, _LONG_AID, adapter_factory=factory, account_loader=loader,
        authorizer=authorizer,
    ))
    token = _button_callback(page1.reply_markup, "صفحه بعد").rsplit(":", 1)[1]
    page2 = asyncio.run(config_delivery_ui.show_configs(
        ctx, _LONG_AID, cursor=token, adapter_factory=factory,
        account_loader=loader, authorizer=authorizer,
    ))
    identity = _button_callback(page2.reply_markup, "QR · Cfg-A3").split(":")[3]

    # Reorder across pages between render and press: still exactly A3.
    adapter.pages["a@example.invalid"] = {
        None: ([configs_a[2], configs_a[1]], _LONG_CURSOR),
        _LONG_CURSOR: ([configs_a[0], configs_a[3]], None),
    }
    qr = asyncio.run(config_delivery_ui.deliver_config_qr(
        ctx, _LONG_AID, None, config_key=identity, page_token=token,
        adapter_factory=factory, account_loader=loader, authorizer=authorizer,
        qr_factory=qr_factory,
    ))
    assert qr.status == "ok" and qr.uri == configs_a[2].uri
    assert rendered == [configs_a[2].uri]

    # Deleted between render and press: fail closed, never a substitute.
    adapter.pages["a@example.invalid"] = {
        None: (configs_a[:2], _LONG_CURSOR),
        _LONG_CURSOR: ([configs_a[3]], None),
    }
    gone = asyncio.run(config_delivery_ui.deliver_config_qr(
        ctx, _LONG_AID, None, config_key=identity, page_token=token,
        adapter_factory=factory, account_loader=loader, authorizer=authorizer,
        qr_factory=qr_factory,
    ))
    assert gone.status == "invalid_index" and gone.uri is None
    assert rendered == [configs_a[2].uri]


@pytest.mark.parametrize("count", [4, 10])
def test_config_pages_and_lossless_single_file(count):
    import v52_router
    ctx = dict(actor_tg_id=12, bot_id=31, chat_id=12, chat_type="private", persona="user")
    values = ["vless://" + str(i) + "x" * (250 if i == 0 else 247) for i in range(count)]
    configs = [dict(uri=value, inbound_remark="تهران", node_name="غرب") for value in values]
    options = dict(adapter_factory=FakeFactory(FakeAdapter(configs)),
                   account_loader=lambda aid: dict(id=aid, email="a@test.invalid"),
                   authorizer=lambda _, aid, action: action == "view_config")
    seen = []
    cursor = None
    while True:
        page = asyncio.run(config_delivery_ui.show_configs(ctx, 303, cursor=cursor, **options))
        assert len(page.configs) <= 4 and "تهران · غرب" in page.text
        _assert_callbacks_bounded(page.reply_markup, values)
        seen.extend(c["uri"] for c in page.configs)
        if not cursor:
            msg = FakeMessage()
            route = v52_router.route_callback(_button_callback(page.reply_markup, "فایل کانفیگ"))
            result = asyncio.run(config_delivery_ui.deliver_config_qr(ctx, message=msg, **options, **route.params))
            assert result.status == "document" and msg.documents[0][1] == values[0].encode()
            assert not msg.photos
            with pytest.raises(config_delivery_ui.ConfigDeliveryError):
                asyncio.run(config_delivery_ui.deliver_config_qr({**ctx, "bot_id": 32}, **options, **route.params))
            copies = [b.copy_text.text for row in page.reply_markup.inline_keyboard for b in row
                      if getattr(b, "copy_text", None)]
            import telegram
            if hasattr(telegram, "CopyTextButton"):
                assert copies == values[1:4]
        if len(seen) >= count:
            break
        cursor = _button_callback(page.reply_markup, "صفحه بعد").split(":")[-1]
    assert seen == values
    result = asyncio.run(config_delivery_ui.deliver_all_configs(ctx, 303, **options))
    assert result["payload"] == "\n".join(values).encode()
    qr = asyncio.run(config_delivery_ui.show_configs(ctx, 303, cursor="qr", **options))
    assert all(value not in qr.text for value in values)
