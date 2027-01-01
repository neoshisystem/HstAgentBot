"""Private account/profile forms backed by current ACLs and one-use confirmations."""
import json
import time

import access_service
import confirmation_service
import database
import subscription_service
import v52_router
from operation_service import _atomic
from ui_v52 import button, render_page

ACTIONS = frozenset({"access.set", "access.revoke", "profile.create", "profile.rename"})


def _private(ctx):
    if ctx.get("chat_type") != "private" or ctx.get("chat_id") != ctx.get("actor_tg_id"):
        raise PermissionError("این فرم فقط در گفت‌وگوی خصوصی خودتان مجاز است.")
    return int(ctx["actor_tg_id"]), int(ctx["bot_id"])


def _actor(conn, ctx):
    actor = access_service._actor(ctx)
    member = conn.execute("SELECT is_blocked FROM bot_users WHERE telegram_id=?", (actor["id"],)).fetchone()
    if member is None or bool(member[0]):
        raise PermissionError("حساب فعال و غیرمسدود لازم است.")
    return actor


def _resource(conn, ctx, action, target):
    actor = _actor(conn, ctx)
    if action.startswith("access.") or action == "profile.create" and target:
        row = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (target,)).fetchone()
        permission = "grant" if action.startswith("access.") else "view_config"
        if not access_service._authorize_row(conn, actor, row, permission):
            raise PermissionError("مجوز جاری حساب کافی نیست.")
        return int(row["acl_revision"])
    if action == "profile.rename":
        row, _ = subscription_service._require_profile_access(conn, actor["id"], target)
        return int(row["revision"])
    return 1


def invalidate(conn, actor, bot, now):
    """A newer form invalidates older pending form previews, even in the same second."""
    conn.execute("UPDATE action_confirmations SET consumed_at=? WHERE actor_tg_id=? AND bot_id=? "
                 "AND target_type='account_form' AND consumed_at IS NULL", (now, actor, bot))


def _parent(action, target):
    if action == "profile.create" and target:
        return f"v52:sub:{target}"
    return "v52:profiles" if action.startswith("profile.") else f"v52:grants:{target}"


def begin(ctx, action, target, *, level=None):
    actor, bot = _private(ctx)
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        revision = _resource(conn, ctx, action, target)
        invalidate(conn, actor, bot, now)
    v52_router.DEFAULT_FSM.set(ctx, "account_form", payload={"action": action, "target": target,
                                "level": level, "revision": revision},
                              parent_callback=_parent(action, target), now=now)
    if isinstance(ctx.get("user_data"), dict):
        ctx["user_data"]["_account_form_active"] = True


def preview(ctx, payload, value):
    actor, bot = _private(ctx)
    action, target = payload["action"], int(payload["target"])
    values = {}
    if action == "access.set":
        if not value.isdecimal() or int(value) <= 0 or int(value) == actor:
            raise ValueError("شناسهٔ مثبت دریافت‌کنندهٔ دیگر لازم است.")
        values = {"grantee": int(value), "level": payload["level"]}
    else:
        values = {"name": subscription_service._validate_name(value)}
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        revision = _resource(conn, ctx, action, target)
        if revision != payload["revision"]:
            raise ValueError("اطلاعات فرم تغییر کرده است؛ پیش‌نمایش تازه بسازید.")
        invalidate(conn, actor, bot, now)
        confirmation = confirmation_service.create_confirmation(conn, actor_tg_id=actor, bot_id=bot,
            action=action, target_type="account_form", target_id=target, expected_revision=revision,
            payload=values, now=now)
    return _preview_page(ctx, action, target, values, confirmation)


def _preview_page(ctx, action, target, values, confirmation):
    text = f"عملیات: {action}\nحساب یا پروفایل: {target}\n"
    text += f"دریافت‌کننده: {values['grantee']}\nسطح: {values.get('level', 'لغو')}" if "grantee" in values else f"نام: {values['name']}"
    return render_page("پیش‌نمایش", text, persona=ctx.get("persona", "user"), page_kind="preview",
                       parent_callback=_parent(action, target),
                       rows=[[button("تأیید", confirmation["callback_ok"]), button("لغو", confirmation["callback_no"])]])


def preview_revoke(ctx, target, grantee):
    actor, bot = _private(ctx)
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        revision = _resource(conn, ctx, "access.revoke", target)
        grant = conn.execute("SELECT 1 FROM account_access_grants WHERE account_id=? AND grantee_tg_id=? AND revoked_at IS NULL", (target, grantee)).fetchone()
        if grant is None:
            raise ValueError("مجوز فعال پیدا نشد.")
        invalidate(conn, actor, bot, now)
        values = {"grantee": grantee}
        confirmation = confirmation_service.create_confirmation(conn, actor_tg_id=actor, bot_id=bot,
            action="access.revoke", target_type="account_form", target_id=target, expected_revision=revision,
            payload=values, now=now)
    if isinstance(ctx.get("user_data"), dict):
        ctx["user_data"]["_account_form_active"] = True
    return _preview_page(ctx, "access.revoke", target, values, confirmation)


def confirm(ctx, nonce):
    actor, bot = _private(ctx)
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        row = conn.execute("SELECT * FROM action_confirmations WHERE nonce=? AND actor_tg_id=? AND bot_id=? AND target_type='account_form'", (nonce, actor, bot)).fetchone()
        if row is None or row["action"] not in ACTIONS:
            raise PermissionError("تأیید متعلق به این فرم نیست.")
        action, target = row["action"], int(row["target_id"])
        _actor(conn, ctx)
        if row["consumed_at"] is None:
            revision = _resource(conn, ctx, action, target)
            if revision != int(row["expected_revision"]):
                raise ValueError("پیش‌نمایش قدیمی است؛ فرم را دوباره باز کنید.")
        consumed = confirmation_service.consume_confirmation(conn, nonce=nonce, actor_tg_id=actor, bot_id=bot,
            action=action, target_type="account_form", target_id=target,
            expected_revision=int(row["expected_revision"]), now=now)
        if not consumed["replayed"]:
            values = json.loads(row["payload_json"])
            if action == "access.set":
                access_service.set_grant(ctx, target, values["grantee"], values["level"], now=now, conn=conn)
            elif action == "access.revoke":
                access_service.revoke_grant(ctx, target, values["grantee"], now=now, conn=conn)
            elif action == "profile.create":
                subscription_service.create_profile(conn, actor, values["name"], account_id=target or None, now=now)
            else:
                subscription_service.rename_profile(conn, actor, target, values["name"], expected_revision=int(row["expected_revision"]))
    return render_page("ثبت شد", "درخواست تأییدشده ثبت شده است.", persona=ctx.get("persona", "user"), parent_callback=_parent(action, target))
