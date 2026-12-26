"""Current Telegram authority, independent of the selected desk.

Object ownership, seller edges and ticket assignment remain service decisions.
Never infer a grant from a role label supplied by a callback or draft.
"""
import sqlite3

import config
from telegram_identity import retired

DENIED = "دسترسی به این عملیات مجاز نیست. برای بررسی وضعیت /start را بفرستید."
ROOT_FORMS = frozenset({"finance_new_coupon", "inv_structured_item",
                        "finance_new_plan_category", "finance_new_bank_card",
                        "admin_charge_user", "admin_edit_credit"})
ROOT_SCOPES = frozenset({"root", "root DM", "root preview"})
# These routes still require the existing resource-specific service ACL.
RESOURCE_SCOPES = frozenset({
    "owner/root", "actor DM", "actor", "manager/owner/seller/root",
    "owner/seller/root", "payer", "ticket scope", "root/downstream rep",
    "persona", "view_config", "actor+seller", "seller/root DM",
    "assigned seller/root", "same rep/root", "root/same rep",
    "same rep/root DM", "own parent/root", "own parent/root DM",
    "seller route", "reviewer/root", "operator", "view authorized",
    "all actors; private root destination", "message scope", "payer/root",
    "same actor/bot/action/revision", "same actor/bot",
})


def current(conn, uid, *, bot_id=None, root=False, global_profile=False, recovery_target=None,
            registration_only=False):
    import database
    if type(uid) is not int or uid <= 0 or retired(conn, uid):
        raise PermissionError(DENIED)
    if root and uid != config.ADMIN_TELEGRAM_ID:
        raise PermissionError(DENIED)
    row = conn.execute(
        "SELECT is_blocked,registration_status,origin_bot_id FROM bot_users WHERE telegram_id=?",
        (uid,),
    ).fetchone()
    from registration_service import admission_denied
    if admission_denied(conn, uid, bot_id=bot_id, onboarding=registration_only,
                        global_profile=global_profile and not root):
        raise PermissionError(DENIED)
    if bot_id is not None and database._table_present(conn, "bot_registry"):
        if conn.execute("SELECT 1 FROM bot_registry LIMIT 1").fetchone():
            # A global customer profile may be reviewed from another active bot.
            # Its own service enforces issuing-bot confirmation and ownership.
            bot = conn.execute("SELECT status,rep_id,is_primary FROM bot_registry WHERE bot_id=?",
                               (bot_id,)).fetchone()
            if not bot or bot[0] != "active":
                raise PermissionError(DENIED)
            if (root and recovery_target and conn.execute(
                    "SELECT 1 FROM bot_registry WHERE bot_id=? AND is_primary=1 AND status='pending'",
                    (recovery_target,)).fetchone()):
                # Review only. The confirmation service still checks the issuing
                # bot, target, nonce, action and current revision under lock.
                return
            if global_profile and not root and row and not row[2] and bot[1] is None and not bot[2]:
                return
            from registration_service import registration_tenant, RegistrationError
            try:
                tenant = registration_tenant(conn, bot_id)
            except (RegistrationError, ValueError, TypeError) as exc:
                raise PermissionError(DENIED) from exc
            if root and tenant is not None:
                raise PermissionError(DENIED)
            if row and row[2] and row[2] != bot_id and uid != config.ADMIN_TELEGRAM_ID:
                raise PermissionError(DENIED)


def require_root(conn, actor):
    uid = actor.get("actor_tg_id", actor.get("id"))
    if (actor.get("id", uid) != uid or actor.get("chat_id", uid) != uid
            or actor.get("chat_type", "private") != "private"):
        raise PermissionError(DENIED)
    current(conn, uid, root=True, bot_id=actor.get("bot_id"))


def onboarding(update):
    data = getattr(getattr(update, "callback_query", None), "data", None)
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    return (data in ("user:reg_status", "user:referral_code")
            and getattr(chat, "type", None) == "private"
            and getattr(chat, "id", None) == getattr(user, "id", None))


def allowed(update, context, *, route=None, root=False):
    import database
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    uid = getattr(user, "id", None)
    if route is not None:
        if route.scope not in ROOT_SCOPES | RESOURCE_SCOPES:
            return False
        root = root or route.scope in ROOT_SCOPES
        if route.scope.endswith(" DM") and getattr(chat, "type", None) != "private":
            return False
    bot_id = getattr(getattr(context, "bot", None), "id", None)
    if root and (getattr(chat, "type", None) != "private" or getattr(chat, "id", None) != uid
                 or type(bot_id) is not int or bot_id <= 0):
        return False
    try:
        if route is None and not root and onboarding(update):
            if type(bot_id) is not int or bot_id <= 0:
                return False
            with database.get_db() as conn:
                current(conn, uid, bot_id=bot_id, registration_only=True)
            return True
        if not root and database.is_user_blocked(uid):
            return False
        with database.get_db() as conn:
            if root or database._table_present(conn, "bot_registry"):
                # Global profile actions are owner-checked by the subscription
                # service. Each confirmation is still bound to its issuer.
                profile = route is not None and route.handler in {
                    "list_profiles", "show_profile", "preview_enabled", "preview_delete",
                    "begin_rename", "consume_and_dispatch", "cancel_confirmation",
                }
                target = (route.params["bot_id"] if route is not None
                          and route.handler in {"bot_view", "bot_pending_preview"} else None)
                if (route is not None and route.handler in {"consume_and_dispatch", "cancel_confirmation"}
                        and uid == config.ADMIN_TELEGRAM_ID and getattr(chat, "type", None) == "private"
                        and getattr(chat, "id", None) == uid):
                    pending = conn.execute(
                        "SELECT target_id FROM action_confirmations WHERE nonce=? AND actor_tg_id=? "
                        "AND bot_id=? AND action='bot.activate' AND target_type='bot_registry' "
                        "AND consumed_at IS NULL", (route.params["nonce"], uid, bot_id),
                    ).fetchone()
                    if pending:
                        root, target = True, pending[0]
                current(conn, uid, bot_id=bot_id, root=root, global_profile=profile,
                        recovery_target=target)
    except (PermissionError, sqlite3.Error):
        return False
    return True
