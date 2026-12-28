"""Offline acceptance for confirmation buttons, using the real callback bridge."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
import time
from types import SimpleNamespace

import pytest

import config
import database
import rep_bot
import subscription_service
from confirmation_service import create_confirmation
from crypto_store import decrypt_secret
from migrations_runner import apply_migrations
from v52_helpers import seed_account, seed_actor


ROOT = 777
OWNER = 101
BOT = 9001
DISABLED_BOT = 9002
OTHER_BOT = 9003


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "confirmations.sqlite3")
    monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setattr(rep_bot, "ADMIN_TELEGRAM_ID", ROOT)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(bytes(range(32))).decode())
    database.init_db()
    with database.get_db() as conn:
        apply_migrations(conn, Path(database.__file__).with_name("migrations"), now=1_800_000_000)
        conn.executemany(
            "INSERT INTO bot_registry(bot_id,is_primary,status,revision) VALUES(?,?,?,1)",
            [(BOT, 1, "active"), (DISABLED_BOT, 0, "disabled"), (OTHER_BOT, 0, "active")],
        )
        conn.execute(
            "UPDATE bot_registry SET verified_at=1800000000,token_cipher='synthetic-primary' WHERE bot_id=?",
            (BOT,),
        )
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(102,'end_user')")
    seed_actor(database, actor_tg_id=OWNER)
    seed_account(database, account_id=303, owner_tg_id=OWNER)


def _press(callback, *, actor=OWNER, bot=BOT, chat_type="private", role="user"):
    pages = []

    async def edit(text, **kwargs):
        pages.append(SimpleNamespace(text=text, markup=kwargs["reply_markup"]))

    async def answer(*args, **kwargs):
        pass

    query = SimpleNamespace(data=callback, edit_message_text=edit, answer=answer, message=None)
    update = SimpleNamespace(
        callback_query=query, effective_message=None, effective_user=SimpleNamespace(id=actor),
        effective_chat=SimpleNamespace(id=actor if chat_type == "private" else -51, type=chat_type),
    )
    context = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._dispatch_v52_callback(update, context, role=role))
    return pages[-1]


def _button(page, prefix):
    match, = [
        button.callback_data for row in page.markup.inline_keyboard for button in row
        if button.callback_data and button.callback_data.startswith(prefix)
    ]
    assert len(match.encode()) <= 64
    return match


def _type_as_root(value):
    pages = []

    async def reply(text, **kwargs):
        pages.append(SimpleNamespace(text=text, markup=kwargs["reply_markup"]))

    message = SimpleNamespace(text=value, reply_text=reply)
    update = SimpleNamespace(
        message=message, effective_user=SimpleNamespace(id=ROOT),
        effective_chat=SimpleNamespace(id=ROOT, type="private"),
    )
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    return pages[-1]


def _select(sql, params=()):
    with database.get_db() as conn:
        return conn.execute(sql, params).fetchone()


def test_delete_uses_issuing_bot_and_cancellation_is_durable(db):
    target = f"v52:bot:del:{DISABLED_BOT}"
    preview = _press(target, actor=ROOT, role="super_admin")
    ok = _button(preview, "v52:ok:")
    no = _button(preview, "v52:no:")

    for source in (
        {"actor": OWNER, "role": "user"}, {"actor": ROOT, "bot": DISABLED_BOT, "role": "super_admin"},
        {"actor": ROOT, "role": "super_admin", "chat_type": "group"},
    ):
        _press(no, **source)
        _press(ok, **source)
        assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (ok[7:],))[0] is None

    assert "لغو شد" in _press(no, actor=ROOT, role="super_admin").text
    assert "لغو شده است" in _press(ok, actor=ROOT, role="super_admin").text
    assert _select("SELECT status FROM bot_registry WHERE bot_id=?", (DISABLED_BOT,))[0] == "disabled"
    assert tuple(_select(
        "SELECT bot_id,target_id,consumed_at IS NOT NULL,operation_id FROM action_confirmations WHERE nonce=?",
        (ok[7:],),
    )) == (BOT, str(DISABLED_BOT), 1, None)

    fresh = _button(_press(target, actor=ROOT, role="super_admin"), "v52:ok:")
    assert "انجام شد" in _press(fresh, actor=ROOT, role="super_admin").text
    assert "قبلاً انجام شده است" in _press(fresh, actor=ROOT, role="super_admin").text
    assert "امکان‌پذیر نیست" in _press(fresh.replace("v52:ok:", "v52:no:"), actor=ROOT, role="super_admin").text
    assert _select("SELECT status FROM bot_registry WHERE bot_id=?", (DISABLED_BOT,)) is None


@pytest.mark.parametrize("action,base", [
    ("rotate", "prot"), ("pause", "ppause"), ("resume", "ppause"),
    ("clear", "pclear"), ("delete", "pdel"), ("remove", "premove"),
])
def test_profile_preview_buttons_execute_one_revision(db, action, base):
    with database.get_db() as conn:
        profile = subscription_service.create_profile(conn, OWNER, "Work", account_id=303)
        if action == "resume":
            conn.execute("UPDATE subscription_profiles SET enabled=0 WHERE profile_id=?", (profile.profile_id,))
    pid = profile.profile_id
    extra = {"pause": ":0", "resume": ":1", "remove": ":303"}.get(action, "")
    preview = _press(f"v52:{base}:{pid}{extra}")
    ok = _button(preview, "v52:ok:")
    no = _button(preview, "v52:no:")
    assert ok[7:] == no[7:]
    before = tuple(_select(
        "SELECT revision,token_version,enabled FROM subscription_profiles WHERE profile_id=?", (pid,)
    ))
    assert "انجام شد" in _press(ok).text
    assert "قبلاً انجام شده است" in _press(ok).text
    row = _select(
        "SELECT revision,token_version,enabled,deleted_at FROM subscription_profiles WHERE profile_id=?", (pid,)
    )
    assert row["revision"] == before[0] + 1
    if action == "rotate":
        assert row["token_version"] == before[1] + 1
        with database.get_db() as conn:
            assert subscription_service.resolve_profile_by_token(conn, profile.token) is None
    if action in {"pause", "resume"}:
        assert row["enabled"] == int(action == "resume")
    if action == "delete":
        assert row["deleted_at"] is not None
    if action in {"clear", "remove"}:
        assert _select("SELECT COUNT(*) FROM subscription_profile_accounts WHERE profile_id=?", (pid,))[0] == 0
        assert _select("SELECT id FROM accounts WHERE id=303")[0] == 303


def test_transfer_revalidates_root_and_transfers_at_most_once(db, monkeypatch):
    monkeypatch.setattr(rep_bot, "_persona_aware_role", lambda *args: ("super_admin", None))
    assert "شناسه عددی" in _press("v52:transfer:303", actor=ROOT, role="super_admin").text
    assert "دلیل انتقال" in _type_as_root("102").text
    assert _select("SELECT COUNT(*) FROM action_confirmations")[0] == 0
    reason = "Synthetic transfer <record>"
    preview = _type_as_root(reason)
    assert "Synthetic transfer &lt;record&gt;" in preview.text
    ok = _button(preview, "v52:ok:")
    _press(ok, actor=ROOT)
    with monkeypatch.context() as scope:
        scope.setattr(config, "ADMIN_TELEGRAM_ID", 778)
        _press(ok, actor=ROOT, role="super_admin")
    assert _select("SELECT owner_tg_id FROM accounts WHERE id=303")[0] == OWNER
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=102")
    _press(ok, actor=ROOT, role="super_admin")
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (ok[7:],))[0] is None
    with database.get_db() as conn:
        conn.execute("UPDATE bot_users SET is_blocked=0 WHERE telegram_id=102")
    assert "انجام شد" in _press(ok, actor=ROOT, role="super_admin").text
    assert "قبلاً انجام شده است" in _press(ok, actor=ROOT, role="super_admin").text
    assert _select("SELECT owner_tg_id FROM accounts WHERE id=303")[0] == 102
    audit = _select("SELECT details_json FROM audit_logs WHERE action='ownership_transfer'")
    assert json.loads(decrypt_secret(audit[0], "hstagent/columns/v1"))["reason"] == reason
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='ownership_transfer'")[0] == 1


def test_concurrent_cancel_and_confirm_have_one_committed_outcome(db):
    with database.get_db() as conn:
        profile = subscription_service.create_profile(conn, OWNER, "Work")
    preview = _press(f"v52:ppause:{profile.profile_id}:0")
    ok, no = _button(preview, "v52:ok:"), _button(preview, "v52:no:")
    start = Barrier(2, timeout=5)

    def click(callback):
        start.wait()
        return _press(callback).text

    with ThreadPoolExecutor(max_workers=2) as workers:
        accepted, cancelled = workers.submit(click, ok), workers.submit(click, no)
        confirmed = "انجام شد" in accepted.result(timeout=10)
        withdrew = "لغو شد" in cancelled.result(timeout=10)
    assert confirmed != withdrew
    assert _select("SELECT enabled FROM subscription_profiles WHERE profile_id=?", (profile.profile_id,))[0] == int(withdrew)
    operation = _select("SELECT operation_id FROM action_confirmations WHERE nonce=?", (ok[7:],))[0]
    assert bool(operation) == confirmed


def test_global_profile_confirmation_belongs_to_issuing_bot(db):
    with database.get_db() as conn:
        profile = subscription_service.create_profile(conn, OWNER, "Work")
    preview = _press(f"v52:ppause:{profile.profile_id}:0", bot=OTHER_BOT)
    ok = _button(preview, "v52:ok:")
    _press(ok, bot=BOT)
    assert _select("SELECT enabled FROM subscription_profiles WHERE profile_id=?", (profile.profile_id,))[0] == 1
    assert "انجام شد" in _press(ok, bot=OTHER_BOT).text
    row = _select("SELECT created_bot_id,enabled FROM subscription_profiles WHERE profile_id=?", (profile.profile_id,))
    assert tuple(row) == (BOT, 0)


@pytest.mark.parametrize("action,target", [
    ("profile.pause", "subscription_profile"), ("rotate_subscription_url", "sub"),
    ("rotate_connection_credentials", "cred"),
])
def test_expired_or_incomplete_confirmation_has_no_effect(db, action, target):
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        preview = create_confirmation(
            conn, actor_tg_id=OWNER, bot_id=BOT, action=action, target_type=target, target_id=303,
            expected_revision=1, payload={}, now=int(time.time()) - 5, ttl_seconds=60 if target in {"sub", "cred"} else 1,
        )
    text = _press(preview["callback_ok"]).text
    assert ("مهلت تأیید" if action == "profile.pause" else "تأیید انجام نشد") in text
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (preview["nonce"],))[0] is None


def test_account_profile_dispatch_keeps_private_account_context(db, monkeypatch):
    import admin_panel
    import v52_router
    from test_cp0166_auth_finance import REP1_TG, _tree

    monkeypatch.setattr(admin_panel, "_get_admin_panel_adapter_factory", lambda context: None)
    card = _press("v52:account:303")
    assert _button(card, "v52:sub:") == "v52:sub:303"
    profiles = _press(_button(card, "v52:sub:"))
    assert "پروفایل‌های اشتراک" in profiles.text
    assert _button(profiles, "v52:account:") == "v52:account:303"
    profile_route = _button(profiles, "v52:profile:")
    assert v52_router.route_callback(profile_route).params["candidate_account_id"] == 303
    profile = _press(profile_route)
    assert _button(profile, "v52:sub:") == "v52:sub:303"
    form = _press(_button(profiles, "v52:pnew:"))
    assert _button(form, "v52:sub:") == "v52:sub:303"
    denied = _press(profile_route, actor=102)
    assert "تعداد حساب‌های عضو" not in denied.text
    assert "پروفایل‌های اشتراک" not in _press("v52:sub:303", actor=102).text
    with database.get_db() as conn:
        _tree(conn)
    rep_card = _press("v52:account:303", actor=REP1_TG, role="rep")
    rep_profiles = _press(_button(rep_card, "v52:sub:"), actor=REP1_TG, role="rep")
    assert _button(rep_profiles, "v52:account:") == "v52:account:303"
    assert "v52:home:rep" in [b.callback_data for row in rep_profiles.markup.inline_keyboard for b in row]
    for page in (card, profiles, profile, form, rep_card, rep_profiles):
        assert all(len(b.callback_data.encode()) <= 64 for row in page.markup.inline_keyboard
                   for b in row if b.callback_data)
