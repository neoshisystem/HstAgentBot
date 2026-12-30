import asyncio
import socket
import urllib.request
from types import SimpleNamespace

from panel_adapters.base import LookupResult
import account_card_service


class FakeAdapter:
    def __init__(self, lookup):
        self.lookup = lookup
        self.calls = []

    async def get_client(self, identifier):
        self.calls.append(identifier)
        if isinstance(self.lookup, Exception):
            raise self.lookup
        return self.lookup


class Factory:
    def __init__(self, adapter):
        self.adapter = adapter
        self.calls = []

    def resolve_account_adapter(self, account_id):
        self.calls.append(account_id)
        return self.adapter


class FailedMessage:
    async def edit_text(self, *args, **kwargs):
        raise RuntimeError("synthetic Telegram edit failure")


def test_root_buttons_and_inplace_refresh(monkeypatch):
    network_attempts = []

    def blocked(*args, **kwargs):
        network_attempts.append((args, kwargs))
        raise AssertionError("network access is forbidden")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)
    monkeypatch.setattr(account_card_service.config, "ADMIN_TELEGRAM_ID", 9001)

    client = SimpleNamespace(
        enabled=True, quota_mode="limited", quota_bytes=10_000,
        used_bytes=2_500, time_mode="limited", expires_at=1_900_000_000,
        observed_at=1_800_000_123, subscription_id="fresh-panel-sub-id",
        adapter_revision="panel-r9",
    )
    adapter = FakeAdapter(LookupResult("found", client))
    factory = Factory(adapter)
    account = {"id": 303, "account_code": "ACC-303",
               "email": "303@example.invalid", "sub_id_cipher": "never-render-this"}

    def authorizer(ctx, account_id, action):
        assert account_id == 303
        if action == "view_config":
            return True
        if action in {"rotate", "renew"}:
            return ctx["actor_tg_id"] == 101 or ctx["actor_tg_id"] == 9001
        return ctx["actor_tg_id"] == 9001

    viewer = asyncio.run(account_card_service.build_account_card(
        {"actor_tg_id": 202, "persona": "user"}, 303,
        adapter_factory=factory, account_loader=lambda _id: account,
        authorizer=authorizer, now=1_800_000_200,
    ))
    assert viewer.status == "fresh"
    assert viewer.observed_at == 1_800_000_123
    assert viewer.snapshot["used_bytes"] == 2_500
    viewer_callbacks = [
        item.callback_data for row in viewer.reply_markup.inline_keyboard for item in row
    ]
    assert "v52:sub:303" in viewer_callbacks
    assert not any(item.startswith(("v52:traffic:", "v52:expiry:", "v52:renew:"))
                   for item in viewer_callbacks)

    owner = asyncio.run(account_card_service.build_account_card(
        {"actor_tg_id": 101, "persona": "user"}, 303,
        adapter_factory=factory, account_loader=lambda _id: account,
        authorizer=authorizer, now=1_800_000_200,
    ))
    owner_callbacks = [
        item.callback_data for row in owner.reply_markup.inline_keyboard for item in row
    ]
    assert "v52:renew:303" in owner_callbacks

    root = asyncio.run(account_card_service.build_account_card(
        {"actor_tg_id": 9001, "persona": "admin"}, 303,
        adapter_factory=factory, account_loader=lambda _id: account,
        authorizer=authorizer, now=1_800_000_200,
    ))
    root_callbacks = [
        item.callback_data for row in root.reply_markup.inline_keyboard for item in row
    ]
    assert "v52:account:access:303" in root_callbacks
    assert "v52:account:access:303" not in viewer_callbacks
    for actor in (9001, 101, 202):
        controls = asyncio.run(account_card_service.build_account_card(
            {"actor_tg_id": actor, "persona": "admin" if actor == 9001 else "user"}, 303,
            adapter_factory=factory, account_loader=lambda _id: account, access_view=True,
            authorizer=authorizer, now=1_800_000_200,
        ))
        callbacks = {b.callback_data for row in controls.reply_markup.inline_keyboard for b in row}
        assert "v52:account:303" in callbacks
        assert ({"v52:traffic:303", "v52:expiry:303"} & callbacks) == (
            {"v52:traffic:303", "v52:expiry:303"} if actor == 9001 else set())
        assert ("v52:rotate:sub:303" in callbacks) == (actor != 202)
    assert "fresh-panel-sub-id" not in root.text
    assert "never-render-this" not in root.text

    unavailable = Factory(FakeAdapter(RuntimeError("panel offline")))
    failed_refresh = asyncio.run(account_card_service.refresh_account_card(
        {"actor_tg_id": 202, "persona": "user"}, 303,
        message=FailedMessage(), adapter_factory=unavailable,
        account_loader=lambda _id: account, authorizer=authorizer,
        now=1_800_000_300,
    ))
    assert failed_refresh["status"] == "unavailable"
    assert failed_refresh["snapshot"]["used_bytes"] is None
    assert failed_refresh["snapshot"]["quota_bytes"] is None
    assert "نامعلوم" in failed_refresh["text"]
    assert "0 B" not in failed_refresh["text"]
    assert failed_refresh["edited"] is False
    assert failed_refresh["render_error"] == "telegram_edit_failed"
    assert network_attempts == []


def test_connection_block_requires_verified_lift():
    import sqlite3
    import json
    import access_service
    from root_account_adjustment import _eligible
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE panel_operations(operation_id,actor_tg_id,bot_id,state,expected_effect_json,account_id,kind)")
    def add(op, mode, state):
        conn.execute("INSERT INTO panel_operations VALUES(?,1,2,?,?,3,'root_account_adjustment')",
                     (op, state, json.dumps({"snapshot": {"connection": mode}})))
    add("one", "suspend", "succeeded")
    add("two", "lift", "definite_failure")
    assert access_service.connection_block(conn, 3) == ("suspend", 1, 2)
    for action in ("rotate", "renew", "transfer", "traffic"):
        assert not access_service._authorize_row(conn, {"root": True}, {"id": 3}, action)
    add("three", "lift", "needs_reconciliation")
    assert access_service.connection_block(conn, 3)[0] == "pending"
    assert access_service.connection_block(conn, 4) is None
    conn.execute("UPDATE panel_operations SET state='succeeded' WHERE operation_id='three'")
    assert access_service.connection_block(conn, 3) is None
    before = dict(enabled=False, time_mode="dated", expires_at=99, used_bytes=0,
                  quota_mode="finite", quota_bytes=4)
    assert _eligible(before, True, 98)
    assert not _eligible(before, True, 99)
    assert not _eligible({**before, "used_bytes": 4}, True, 98)
    assert not _eligible({**before, "used_bytes": False}, True, 98)


def test_delivery_summary_uses_only_typed_initial_aggregate(monkeypatch):
    import json
    import crypto_store
    sealed = {"request": {"spec": {"expires_at": 1900000000, "duration_seconds": 86400}}}
    monkeypatch.setattr(crypto_store, "decrypt_secret", lambda *_: json.dumps(sealed))
    row = dict(request_cipher="synthetic", created_at=1800000000,
               spec_json=json.dumps({"spec": {"plan_name": "A&B", "quota_bytes": 10737418240}}))
    for invalid in (None, False, -1):
        row["evidence_json"] = json.dumps({"initial_used_bytes": invalid})
        assert "مصرف: نامعلوم · مانده: نامعلوم" in account_card_service.purchase_summary(row)
    row["evidence_json"] = json.dumps({"initial_used_bytes": 1073741824})
    summary = account_card_service.purchase_summary(row)
    assert "A&B" in summary and "10.00 GiB" in summary and "9.00 GiB" in summary
    assert "شروع قراردادی: نامعلوم" not in summary


def test_current_aggregate_is_distinct_from_purchase_snapshot():
    for mode, total, used, remaining in [
            ("finite", 1000, 0, "1000 B"), ("finite", 1000, 1200, "0 B"),
            ("unlimited", None, 0, "نامحدود"), ("unknown", 0, None, "نامعلوم"),
            ("finite", 1000, False, "نامعلوم")]:
        client = SimpleNamespace(quota_mode=mode, quota_bytes=total, used_bytes=used,
                                 observed_at=1800000123, enabled=True)
        card = asyncio.run(account_card_service.build_account_card(
            {"actor_tg_id": 101}, 303, adapter_factory=Factory(FakeAdapter(LookupResult("found", client))),
            account_loader=lambda _: {"email": "example.invalid"}, authorizer=lambda *args: True))
        assert f"مانده: {remaining}" in card.text and card.text.count("مصرف:") == 1
        assert "خوانش پنل:" in card.text and "تهران" in card.text
        if mode == "unknown":
            assert "حجم: نامعلوم" in card.text and "0 B" not in card.text
