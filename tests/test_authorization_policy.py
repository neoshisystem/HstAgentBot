"""Offline authorization contracts using the real callback bridge."""
import asyncio
from types import SimpleNamespace

import pytest

import database
import rep_bot
import ui_v52
from test_callback_confirmations import BOT, OWNER, ROOT, DISABLED_BOT, db
from test_user_callback_routing import make_update


def snapshot():
    with database.get_db() as conn:
        return list(conn.iterdump())


def request(actor, data, bot=BOT):
    update, query, message = make_update(data, user_id=actor)
    update.effective_chat.id = actor
    message.chat = update.effective_chat
    message.message_id = 31
    ctx = SimpleNamespace(bot=SimpleNamespace(id=bot), bot_data={}, user_data={})
    return update, ctx


@pytest.mark.parametrize("data", ["v52:couponnew", "v52:shop:stock:wiz:5"])
def test_wizard_access(db, data):
    for who, bot, allowed in [(OWNER, BOT, False), (ROOT, DISABLED_BOT, False),
                              (ROOT, BOT, True)]:
        update, ctx = request(who, data, bot)
        before = snapshot()
        asyncio.run(rep_bot.handle_callback(update, ctx))
        assert bool(ui_v52.wizard_state(ctx.user_data)) is allowed
        assert snapshot() == before


@pytest.mark.parametrize("status", ["pending_approval", "rejected", "awaiting_referral"])
def test_registration_hold_at_entry(db, monkeypatch, status):
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET registration_status=? WHERE telegram_id=?", (status, OWNER))
    update, ctx = request(OWNER, "user:wallet")
    seen = []

    async def handler(*args, **kwargs):
        seen.append(True)

    monkeypatch.setattr(rep_bot.user_portal, "handle_user_callbacks", handler)
    before = snapshot()
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert not seen
    assert snapshot() == before


def test_revoked_operator_at_write(db):
    with database.get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO bot_users(telegram_id,role,is_blocked) VALUES(?, 'end_user',1)", (ROOT,))
    before = snapshot()
    with pytest.raises(PermissionError):
        database.update_user_wallet_manual(OWNER, 10, "fixture", ROOT)
    assert snapshot() == before


def test_pending_direct_receipt_retry_and_scope(db):
    params = dict(user_id=OWNER, role="end_user", amount_toman=200,
                  photo_id="fixture", source_bot_id=BOT)
    first = database.submit_payment_receipt(**params)
    before = snapshot()
    assert database.submit_payment_receipt(**params)["id"] == first["id"]
    with pytest.raises(ValueError):
        database.submit_payment_receipt(**dict(params, amount_toman=201))
    with pytest.raises(PermissionError):
        database.approve_payment_receipt(first["id"], OWNER)
    assert snapshot() == before
    assert database.submit_payment_receipt(**dict(params, user_id=102))["id"] != first["id"]


@pytest.mark.parametrize("flow,values", [
    ("admin_charge_user", {"user_id": OWNER, "amount": 100}),
    ("admin_edit_credit", {"rep_id": 202, "limit": 100}),
    ("finance_new_coupon", {"code": "FIXTURE", "discount_value": 10,
                            "budget_toman": 200, "max_uses": 1}),
    ("inv_structured_item", {"product_id": 5, "username": "fixture"}),
])
def test_commit_rechecks_operator_under_lock(db, flow, values):
    import admin_panel
    import finance_admin_ui
    import inventory_admin_ui

    state = ui_v52.start_wizard({}, flow, return_callback="admin:main", seed=values)
    state["step"] = len(ui_v52.flow_by_key(flow).steps)
    before = snapshot()
    with pytest.raises(PermissionError):
        ui_v52.wizard_confirm(state, {"id": OWNER, "is_root": True, "bot_id": BOT})
    assert snapshot() == before


def test_pending_text_and_photo_do_not_resume_wallet(db):
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET registration_status='pending_approval' WHERE telegram_id=?", (OWNER,))
    update, ctx = request(OWNER, "")
    update.message.text = "200"
    update.message.photo = [SimpleNamespace(file_id="fixture")]
    update.message.caption = "200"
    before = snapshot()
    asyncio.run(rep_bot.handle_message(update, ctx))
    asyncio.run(rep_bot.handle_photo(update, ctx))
    assert snapshot() == before


@pytest.mark.parametrize("change", ["blocked", "different_bot", "demoted", "stale", "authorized"])
def test_wallet_wizard_confirmation_revalidates(db, monkeypatch, change):
    import admin_panel
    import config

    update, ctx = request(ROOT, "admin:main")
    state = admin_panel._start_admin_wizard(ctx, update.callback_query, "admin_charge_user",
                                            "admin:main", seed={"user_id": OWNER, "current_balance": 0})
    ui_v52.wizard_apply_text(state, "50")
    version = state["version"]
    if change == "blocked":
        with database.get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO bot_users(telegram_id,is_blocked) VALUES(?,1)", (ROOT,))
    elif change == "different_bot":
        ctx.bot.id = DISABLED_BOT
    elif change == "demoted":
        monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", ROOT + 1)
    elif change == "stale":
        version = "retired"
    before = snapshot()
    balance = database.get_user_wallet_balance(OWNER)
    asyncio.run(ui_v52.wizard_handle_callback(update, ctx, "confirm", (version,)))
    if change == "authorized":
        assert database.get_user_wallet_balance(OWNER) == balance + 50
        assert ui_v52.wizard_state(ctx.user_data) is None
    else:
        assert snapshot() == before


def test_wrong_origin_and_unknown_scope_denied(db):
    import authorization_policy
    update, ctx = request(OWNER, "user:main")
    assert not authorization_policy.allowed(update, ctx, route=SimpleNamespace(scope="unclassified"))
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET origin_bot_id=? WHERE telegram_id=?", (DISABLED_BOT, OWNER))
    before = snapshot()
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert update.callback_query.answers[-1] == (authorization_policy.DENIED, True)
    assert snapshot() == before


def test_invalid_identity_has_no_legacy_or_current_authority(db):
    import authorization_policy
    for uid in (None, 0, -1, True):
        assert database.is_user_blocked(uid)
        update, ctx = request(uid, "user:main")
        assert not authorization_policy.allowed(update, ctx)
        assert not authorization_policy.allowed(update, ctx, root=True)


def test_registration_continuation_is_private_and_not_a_general_grant(db):
    import authorization_policy as policy
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET registration_status='awaiting_referral' WHERE telegram_id=?", (OWNER,))
    update, ctx = request(OWNER, "user:referral_code")
    assert policy.allowed(update, ctx)
    ctx.bot.id = DISABLED_BOT
    assert not policy.allowed(update, ctx)
    ctx.bot.id = BOT
    update.effective_chat.type = "group"
    assert not policy.allowed(update, ctx)
    update.effective_chat.type = "private"
    update.callback_query.data = "user:wallet"
    assert not policy.allowed(update, ctx)
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (OWNER,))
    update.callback_query.data = "user:referral_code"
    assert not policy.allowed(update, ctx)
