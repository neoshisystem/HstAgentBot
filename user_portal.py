"""
user_portal.py - End-User Interactive Portal for HstAgentBot
Provides a 100% inline keyboard-driven interface for End-Users:
1. [📱 سرویس‌های من] (مشاهده وضعیت، تمدید با کیف پول، لینک، QR، بازنشانی و حذف اتصال)
2. [🛒 خرید سرویس جدید] (انتخاب تعرفه و خرید خودکار از موجودی کیف پول)
3. [🔗 اتصال اکانت قبلی به تلگرام] (اتصال بدون نیاز به تایپ کامند)
4. [💳 کیف پول من و شارژ حساب] (موجودی، افزایش موجودی کارت‌به‌کارت و سوابق)
5. [📋 تعرفه‌ها و قیمت‌ها]
"""

import logging
import asyncio
import os
import re
import sqlite3
import sys
import time
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import database
from financial_service import wallet_display_for_context, wallet_display_lines
from v52_ui_policy import available_menu_rows
import nlp_matcher
import finance_manager
import sub_manager
from xui_result import XUIResult, classify_xui_result

from server_integrations import load_integration
xui_manager = load_integration("xui_manager")

logger = logging.getLogger("UserPortal")


def _v52_ui_enabled() -> bool:
    return database.v52_feature_available()



async def _provision_on_panel(user, context, *, plan_code, gb, days, comment, order_id,
                              for_role="end_user", rep_id=None, owner_tg_id=None,
                              customer_name=None):
    """Create the client on an active panel when the pre-allocated pool is empty.

    Returns a legacy-shaped result so the caller's existing SUCCESS / FAILURE /
    UNKNOWN handling applies unchanged: a proven creation is a success, a proven
    rejection is a definite failure (which refunds), and anything else keeps the
    lock for reconciliation.
    """
    import panel_provisioning_service as provisioning
    if for_role == "rep":
        # CP0166 SVC-07: a deleted/inactive rep cannot provision on a panel,
        # and the actor must own the membership.  Checked before dispatch.
        with database.get_db() as conn:
            rep_row = conn.execute(
                "SELECT telegram_id FROM representatives WHERE id=? AND is_active=1"
                + database.representative_not_deleted_clause(conn),
                (rep_id,)).fetchone()
        if rep_row is None or int(rep_row[0] or 0) != int(user.id):
            return {"status": "failed", "state": "definite_failure", "dispatched": False,
                    "reason": "representative_inactive_or_deleted"}
    try:
        with database.get_db() as conn:
            panel = provisioning.select_panel(
                conn, for_role=for_role, rep_id=rep_id, plan_code=plan_code,
                mintable_only=True, chosen_amount=True)
    except provisioning.ProvisioningError as exc:
        return {"status": "failed", "state": "definite_failure", "dispatched": False,
                "reason": str(exc)}
    try:
        adapter = xui_manager.get_panel_adapter(int(panel["id"]))
    except Exception as exc:
        return {"status": "failed", "state": "definite_failure", "dispatched": False,
                "reason": f"adapter_unavailable:{type(exc).__name__}"}
    try:
        if callable(getattr(adapter, "list_inbounds", None)):
            inbounds = await adapter.list_inbounds()
            inbound_ids = provisioning.resolve_sellable_inbound_ids(panel, inbounds)
        else:
            inbound_ids = provisioning.resolve_inbound_ids(panel)
        email = None
        with database.get_db() as conn:
            outcome = await provisioning.provision_account(
                adapter, conn,
                panel=panel, email=email, gb=float(gb), days=int(days),
                plan_code=plan_code, for_role=for_role, chosen_amount=True,
                owner_tg_id=int(owner_tg_id or user.id), actor_tg_id=int(user.id),
                bot_id=int(getattr(context.bot, "id", 0) or 0),
                seller_key="root" if rep_id is None else f"rep:{int(rep_id)}",
                rep_id=rep_id,
                customer_name=(customer_name if customer_name is not None
                               else getattr(user, "full_name", "") or ""),
                # ``panel_operations.order_id`` is a foreign key into
                # ``payment_orders``; a wallet purchase is keyed by its
                # user_action_intent, so the intent id travels in the comment
                # instead of being written into a column it cannot satisfy.
                order_id=None, inbound_ids=inbound_ids,
                comment=(f"{comment} intent:{order_id}" if order_id else comment),
            )
    except provisioning.ProvisioningError as exc:
        return {"status": "failed", "state": "definite_failure", "dispatched": False,
                "reason": str(exc)}
    except Exception:
        logger.exception("Panel provisioning raised before dispatch")
        return {"status": "unknown", "state": "unknown", "dispatched": True,
                "reason": "provisioning_exception"}
    state = str(outcome.get("state"))
    if state == "success":
        return {"status": "ok", "state": "success", "dispatched": True,
                "email": outcome["ticket"]["email"], "account_code": outcome["ticket"]["email"], "sub_id": outcome["ticket"]["sub_id"],
                "deliverable": outcome["ticket"]["deliverable"], "data": {},
                "panel_id": int(panel["id"]), "account_id": outcome.get("account_id")}
    if state == "definite_failure":
        return {"status": "failed", "state": "definite_failure", "dispatched": True,
                "reason": "panel_rejected_creation"}
    return {"status": "unknown", "state": "unknown", "dispatched": True,
            "reason": "panel_creation_outcome_unknown"}


async def _dispatch_v52_from_portal(update, context, role="end_user", rep=None):
    from rep_bot import _dispatch_v52_callback
    return await _dispatch_v52_callback(update, context, role=role, rep=rep)


async def _show_legacy_reset_preview(update, context, owned_account):
    from account_actions_ui import preview_rotation
    from ui_v52 import render_error
    from rep_bot import _v52_actor_context
    query = update.callback_query
    account_id = owned_account.get("id") if isinstance(owned_account, dict) else None
    try:
        if account_id is None:
            raise ValueError("شناسه داخلی حساب برای پیش‌نمایش در دسترس نیست.")
        page = preview_rotation(_v52_actor_context(update, context, "user"), int(account_id), "sub",
                                parent_callback=f"user:view_acc:{owned_account.get('account_code', '')}")
    except Exception:
        page = render_error("بازنشانی قدیمی اجرا نشد؛ مسیر پیش‌نمایش تازه در دسترس نیست.",
                            persona="user", parent_callback="user:services")
    await query.edit_message_text(page.text, reply_markup=page.reply_markup, parse_mode="HTML")
    await query.answer("پیش‌نمایش؛ هیچ تغییری در پنل انجام نشد.")




_USER_PORTAL_ROLES = frozenset({"end_user", "rep", "super_admin"})

# A higher-privileged actor who switched *down* into the end-user view must always
# be able to climb back out. Without these rows the user portal is a one-way door.
_PERSONA_SWITCH_UP: dict[str, tuple[tuple[str, str], ...]] = {
    "super_admin": (("🧑‍💼 بازگشت به پنل نمایندگی", "v52:persona:rep"),
                    ("👑 بازگشت به مدیریت کل", "v52:persona:admin")),
    "rep": (("🧑‍💼 بازگشت به پنل نمایندگی", "v52:persona:rep"),),
}


def user_portal_access(role: str) -> bool:
    """The end-user view is open to end users and to any higher role viewing as one."""
    return str(role or "").strip().lower() in _USER_PORTAL_ROLES


def persona_switch_rows(base_role: str | None) -> list[list[InlineKeyboardButton]]:
    """Rows that let a super-admin or representative leave the end-user view."""
    return [[InlineKeyboardButton(label, callback_data=callback)]
            for label, callback in _PERSONA_SWITCH_UP.get(str(base_role or "").strip().lower(), [])]


def ensure_portal_customer_rows(user) -> None:
    """Guarantee the personal customer rows the end-user view reads.

    ``ensure_bot_user`` never rewrites an existing role, so a super-admin calling it
    keeps ``super_admin``. The wallet row is required by every wallet/service section.
    """
    if user is None or getattr(user, "id", None) is None:
        return
    try:
        database.ensure_bot_user(user.id, user.username or "", user.full_name or "", role="end_user")
    except Exception:
        logger.exception("user portal customer-row guarantee failed")


def build_user_portal_keyboard(base_role: str | None = None, *, enforce_readiness: bool = False) -> InlineKeyboardMarkup:
    """Build a focused consumer workspace after the v5.2 rollout."""
    if enforce_readiness or _v52_ui_enabled():
        rows = [
            [InlineKeyboardButton("🛒 خرید سرویس", callback_data="v52:service")],
            [InlineKeyboardButton("📱 سرویس‌های من", callback_data="user:services")],
            [InlineKeyboardButton("🛍 فروشگاه کالا", callback_data="user:goods_hub")],
            [InlineKeyboardButton("📋 سفارش‌های من", callback_data="v52:orders")],
            [InlineKeyboardButton("💳 کیف پول", callback_data="user:wallet"),
             InlineKeyboardButton("🎫 پشتیبانی", callback_data="user:support_hub")],
            [InlineKeyboardButton("🎁 دعوت از دوستان", callback_data="user:referral")],
        ]
        rows.extend(persona_switch_rows(base_role))
        return InlineKeyboardMarkup(available_menu_rows(rows, persona="user"))
    rows = [
        [InlineKeyboardButton("📱 سرویس‌های من", callback_data="user:services"),
         InlineKeyboardButton("🛒 خرید سرویس جدید", callback_data="user:buy_service")],
        [InlineKeyboardButton("💳 کیف پول و شارژ حساب", callback_data="user:wallet"),
         InlineKeyboardButton("🔗 اتصال اکانت به تلگرام", callback_data="user:prompt_link")],
        [InlineKeyboardButton("📋 تعرفه‌ها و قیمت‌ها", callback_data="user:pricing")],
        [InlineKeyboardButton("📦 محصولات خریداری‌شده من", callback_data="user:digital_goods:1")],
        [InlineKeyboardButton("🎁 دعوت از دوستان (کد معرف)", callback_data="user:referral")],
    ]
    rows.extend(persona_switch_rows(base_role))
    return InlineKeyboardMarkup(rows)

def build_back_to_user_keyboard(extra_buttons=None, back_callback="user:main") -> InlineKeyboardMarkup:
    """Builds two-tier navigation back button returning to previous step or user portal."""
    buttons = []
    if extra_buttons:
        for row in extra_buttons:
            buttons.append(row)
    if back_callback and back_callback != "user:main":
        buttons.append([
            InlineKeyboardButton("↩️ بازگشت به مرحله قبل", callback_data=back_callback),
            InlineKeyboardButton("🏠 منوی اصلی کاربری", callback_data="user:main")
        ])
    else:
        buttons.append([InlineKeyboardButton("🏠 بازگشت به پورتال کاربری", callback_data="user:main")])
    return InlineKeyboardMarkup(buttons)


def _personal_services(update, context):
    actor = update.effective_user.id
    chat = update.effective_chat
    bot_id = getattr(getattr(context, "bot", None), "id", None)
    if (getattr(chat, "type", None) != "private" or chat.id != actor
            or type(bot_id) is not int or bot_id <= 0):
        return None
    from registration_service import RegistrationError
    try:
        return database.get_user_linked_accounts(actor, bot_id)
    except (PermissionError, RegistrationError):
        return None


async def show_user_portal(update: Update, context: ContextTypes.DEFAULT_TYPE, edit_message=False):
    from rep_bot import build_actor_navigation_keyboard
    """Renders or edits the end-user interactive portal."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    role, _ = database.get_user_role(
        user.id, chat.id,
        update.effective_message.message_thread_id if update.effective_message else None,
    )
    if not user_portal_access(role):
        notice = "⛔️ پورتال کاربری فقط برای نقش کاربر نهایی در دسترس است."
        if update.callback_query:
            await update.callback_query.answer(notice, show_alert=True)
        elif update.message:
            await update.message.reply_text(
                notice,
                reply_markup=build_actor_navigation_keyboard(role),
            )
        return
    # A super-admin or representative viewing as an end user still needs personal
    # customer rows; without them every wallet/service section raises.
    ensure_portal_customer_rows(user)

    if database.is_user_blocked(user.id):
        msg = "⛔️ دسترسی حساب شما به این بات توسط مدیریت مسدود شده است."
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return

    wallet = wallet_display_for_context(context, user.id)
    linked_accs = _personal_services(update, context)
    service_count = f"{len(linked_accs)} سرویس" if linked_accs is not None else "در دسترس نیست"

    text = (
        f"👋 **سلام {user.first_name} گرامی، به پورتال هوشمند خوش آمدید.**\n\n"
        f"{wallet_display_lines(wallet)}\n"
        f"• تعداد سرویس‌های متصل: **{service_count}**\n\n"
        "👇 لطفاً بخش مورد نظر خود را انتخاب نمایید:"
    )
    keyboard = build_user_portal_keyboard(base_role=role, enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))
    # The portal menu used to append one «🎫 تیکت {account_code}» button per linked
    # account. That surfaced the raw panel client identifier (e.g.
    # ``default-pane-768db29…``) directly in the main menu and duplicated the
    # «🎫 تیکت‌های من» entry that ``build_user_portal_keyboard`` already provides.
    # Per-service ticketing belongs on the service card (``v52:support:<id>``),
    # so the menu keeps the single, correctly-labelled entry.

    if edit_message and update.callback_query:
        import message_edit
        if message_edit.is_media_message(getattr(update.callback_query, "message", None)):
            await message_edit.render_page(update.callback_query, text=text, parse_mode=ParseMode.MARKDOWN,
                                           reply_markup=keyboard)
            return
        try:
            await update.callback_query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
    elif update.message:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)


async def handle_user_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point: a byte-identical re-render is idempotent, never an error.

    Telegram rejects an ``edit_message_text`` whose text and markup match the
    current message ("Message is not modified"). Pressing the same portal button
    twice is a normal user action, so that specific rejection is swallowed here
    instead of escaping the handler and leaving the user with no feedback.
    """
    try:
        await _handle_user_callbacks_impl(update, context)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def _delivered_goods_scope(conn, update, context):
    """Use the same buyer and tenant boundary as private order history."""
    from checkout_ui import order_scope
    from telegram_identity import placeholders

    user, chat = update.effective_user, update.effective_chat
    bot, merchant, actors = order_scope(conn, {
        "actor_tg_id": user.id, "bot_id": getattr(getattr(context, "bot", None), "id", None),
        "chat_type": chat.type, "chat_id": chat.id,
    })
    marks = placeholders(actors)
    return (
        " FROM payment_orders o "
        "JOIN quotes q ON q.quote_id=o.quote_id "
        "AND q.bot_id=o.bot_id AND q.merchant_key=o.merchant_key AND q.actor_tg_id=o.actor_tg_id "
        "AND q.purpose=o.purpose AND q.amount_toman=o.amount_toman "
        "JOIN digital_products dp ON dp.id=q.product_id "
        "JOIN goods_fulfillments f ON f.order_id=o.order_id "
        "LEFT JOIN digital_inventory di ON di.id=f.inventory_id "
        "WHERE f.state='delivered' AND f.payload_cipher IS NOT NULL "
        "AND o.purpose='digital_product_buy' AND o.status IN ('accepted','completed') "
        f"AND o.bot_id=? AND o.merchant_key=? AND o.actor_tg_id IN ({marks}) "
        "AND ((f.inventory_id IS NOT NULL AND di.status='sold' AND di.order_id=o.order_id "
        "AND di.product_id=q.product_id "
        f"AND di.sold_to_tg_id IN ({marks}) "
        "AND COALESCE(json_extract(q.spec_json,'$.spec.delivery_type'),'auto_inventory')='auto_inventory') "
        "OR (f.inventory_id IS NULL AND json_extract(q.spec_json,'$.spec.delivery_type') "
        "IN ('file_document','manual_fulfill') AND EXISTS(SELECT 1 FROM delivery_outbox d "
        "WHERE d.event_key='digital-order:'||o.order_id "
        "AND d.purpose='digital_goods' AND d.resource_type='goods_order' "
        "AND d.bot_id=o.bot_id AND d.chat_id=o.actor_tg_id AND d.thread_id IS NULL "
        "AND d.state='sent' AND d.message_id>0)))",
        (bot, merchant, *actors, *actors),
    )


async def _show_owned_card(update, context, account):
    import account_card_service
    import admin_panel
    from rep_bot import _v52_actor_context, _send_v52_page, _v52_confirmation_identity
    try:
        ctx = _v52_actor_context(update, context, "user")
        _v52_confirmation_identity(ctx)
        card = await account_card_service.build_account_card(
            ctx, int(account["id"]),
            adapter_factory=admin_panel._get_admin_panel_adapter_factory(context),
            parent_callback="user:services")
        await _send_v52_page(update.callback_query, card)
    except (PermissionError, ValueError, account_card_service.AccountCardError):
        await update.callback_query.answer("کارت سرویس در این گفتگو در دسترس نیست.", show_alert=True)


async def _handle_user_callbacks_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Routes and handles all end-user interactive callbacks (data starting with user:)."""
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat

    # Direct portal calls must enforce the same guard before touching any draft.
    if getattr(context, "bot_data", {}).get("enforce_v52_readiness"):
        from rep_bot import _v52_guard_legacy_service_purchase, _v52_guard_legacy_user_renewal
        if await _v52_guard_legacy_service_purchase(update, context):
            return
        if await _v52_guard_legacy_user_renewal(update, context):
            return

    # Any navigation leaves the private referral input step, including Cancel.
    context.user_data.pop("referral_pending", None)

    from authorization_policy import allowed, onboarding
    if (not allowed(update, context) if onboarding(update) else database.is_user_blocked(user.id)):
        await query.answer("⛔️ دسترسی شما به ربات مسدود شده است.", show_alert=True)
        return

    role, _ = database.get_user_role(
        user.id, chat.id,
        update.effective_message.message_thread_id if update.effective_message else None,
    )
    if not user_portal_access(role):
        await query.answer(
            "⛔️ این مسیر فقط برای حساب‌های کاربر نهایی مجاز است.",
            show_alert=True
        )
        return

    data = query.data or ""
    if data.startswith("v52:"):
        await _dispatch_v52_from_portal(update, context, role="end_user")
        return
    parts = data.split(":")
    action = parts[1] if len(parts)>1 else "main"
    if action=="cancel_form":
        state=context.user_data.pop("user_state",None) or {}
        await _cleanup_form_prompt(
            update, context, state,
            preserve_message_id=getattr(getattr(query, "message", None), "message_id", None),
        )
        parent=state.get("return_callback") or "user:main"
        if not isinstance(parent,str) or not parent.startswith("user:") or parent in ("user:cancel_form","user:retry_form"): parent="user:main"
        query.data=parent
        await handle_user_callbacks(update,context)
        return
    if action=="retry_form":
        await query.answer("فرم فعال است؛ مقدار را دوباره ارسال کنید.")
        return
    context.user_data.pop("user_state",None)

    # Every service-specific user action must be re-authorized against the exact DB owner.
    account_actions = {
        "view_acc", "get_sub_link", "get_qr", "reset_sub",
        "unlink_confirm", "do_unlink", "renew_plans", "confirm_reset_sub", "do_reset_sub"
    }
    owned_account = None
    if action == "do_renew":
        intent_id = parts[2] if len(parts) > 2 else ""
        renew_intent = database.get_user_action_intent(intent_id, user.id)
        if not renew_intent or renew_intent["action_type"] != "renew":
            await query.answer("⛔️ درخواست تمدید معتبر نیست یا متعلق به شما نیست.", show_alert=True)
            return
        try:
            owned_account = database.get_user_owned_account(
                user.id, renew_intent.get("account_code") or renew_intent.get("account_email") or ""
            )
        except ValueError:
            await query.answer("چند حساب هم‌نام است؛ از فهرست حساب‌ها انتخاب کنید.", show_alert=True)
            return
        if (
            not owned_account
            or str(owned_account["account_code"]).lower() != str(renew_intent.get("account_code") or "").lower()
            or str(owned_account["email"]).lower() != str(renew_intent.get("account_email") or "").lower()
        ):
            await query.answer("⛔️ مالکیت سرویس برای این درخواست قابل تأیید نیست.", show_alert=True)
            return
        # Retain the opaque token while normalizing the verified account target.
        parts = [parts[0], parts[1], owned_account["email"], renew_intent["plan_code"], intent_id]
    elif action in account_actions:
        requested_identifier = parts[2] if len(parts) > 2 else (parts[1] if action in {"confirm_reset_sub", "do_reset_sub"} else "")
        try:
            owned_account = database.get_user_owned_account(user.id, requested_identifier)
        except ValueError:
            await query.answer("چند حساب هم‌نام است؛ از فهرست حساب‌ها انتخاب کنید.", show_alert=True)
            return
        if not owned_account:
            await query.answer("⛔️ این سرویس به حساب تلگرام شما متصل نیست.", show_alert=True)
            return
        parts[2] = owned_account["email"]
    if (action in {"reset_sub", "confirm_reset_sub", "do_reset_sub"}
            and (_v52_ui_enabled() or getattr(context, "bot_data", {}).get("enforce_v52_readiness"))):
        await _show_legacy_reset_preview(update, context, owned_account)
        return


    # 1. Main Portal
    if action == "main":
        await show_user_portal(update, context, edit_message=True)
        await query.answer("پورتال کاربری")
        return

    # 2. My Services List
    elif action in {"goods_hub", "support_hub"}:
        if action == "goods_hub":
            title = "فروشگاه کالای دیجیتال"
            buttons = [("کاتالوگ کالا", "v52:shop:catalog"), ("کالاهای من", "user:digital_goods:1")]
        else:
            title = "پشتیبانی"
            buttons = [("تیکت‌های من", "v52:tickets"), ("گزارش تخلف", "v52:abuse")]
        rows = available_menu_rows(
            [[InlineKeyboardButton(label, callback_data=route)] for label, route in buttons], persona="user",
        )
        await query.edit_message_text(title, reply_markup=build_back_to_user_keyboard(rows))
        await query.answer()

    elif action == "services":
        canonical = bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")) or _v52_ui_enabled()
        purchase_path = "v52:service" if canonical else "user:buy_service"
        accs = _personal_services(update, context)
        if accs is None:
            await query.answer("فهرست در دسترس نیست. از گفت‌وگوی خصوصی بات معتبر وارد شوید.", show_alert=True)
            return
        from account_card_service import reservation_button, send_service_list
        from rep_bot import _v52_actor_context
        scope = _v52_actor_context(update, context, "user")
        from account_card_service import service_filter, SERVICE_FILTERS
        selected = parts[3] if len(parts)>3 and parts[3] in SERVICE_FILTERS else "active"
        def route(key,n):
            if key == "active":
                return "user:services" if n == 1 else f"user:services:{n}"
            return f"user:services:{n}:{key}"
        has_services = bool(accs)
        accs, filters = service_filter(accs, selected, route)
        total = len(accs)
        pages = max(1, (total + 9) // 10)
        raw = parts[2] if len(parts) > 2 else "1"
        page = max(1, min(pages, int(raw))) if raw.isdecimal() and len(raw) <= 8 else 1
        accs = accs[(page-1)*10:page*10]
        service_tools = [
            [reservation_button(scope, "u" if selected=="active" else "u_"+selected, page)],
            [InlineKeyboardButton("🔎 جستجوی سرویس", callback_data=f"v52:svcq:u:{selected}:{page}")],
            [InlineKeyboardButton("اتصال حساب", callback_data="user:prompt_link"),
             InlineKeyboardButton("تعرفه‌ها", callback_data="user:pricing")],
        ]
        if canonical:
            service_tools += available_menu_rows(
                [[InlineKeyboardButton("پروفایل اشتراک", callback_data="v52:profiles")]], persona="user",
            )
        if not has_services:
            extra_btns = [[InlineKeyboardButton("خرید سرویس", callback_data=purchase_path)]]
            if canonical:
                extra_btns = available_menu_rows(extra_btns, persona="user")
            purchase = extra_btns[0][0]
            lines = [
                "📱 **سرویس‌های من:**\n",
                "در این بات سرویسی به نام شما پیدا نشد.\n",
                "برای بررسی دسترسی به سرویس قبلی، «اتصال حساب» را بزنید.",
                (f"برای دیدن دلیل، «{purchase.text}» را بزنید." if purchase.callback_data != purchase_path
                 else f"برای دیدن تعرفه‌های قابل خرید، «{purchase.text}» را بزنید."),
            ]
            keyboard = build_back_to_user_keyboard(extra_btns + service_tools)
            await send_service_list(query, scope, accs, lines, keyboard)
            return

        lines = [
            f"📱 **سرویس‌های شما ({total} سرویس) · صفحه {page} از {pages}:**\n",
            "جهت مشاهده وضعیت، تمدید، دریافت لینک یا QR، روی سرویس مورد نظر کلیک فرمایید:\n"
        ]
        extra_btns = filters
        if not total:
            lines[-1] = "نتیجه‌ای در این فیلتر نیست."
        for a in accs:
            c_name = f" ({a['customer_name']})" if a.get("customer_name") else ""
            status_dot = a["service_badge"]
            from account_card_service import remember_parent
            from rep_bot import _v52_actor_context
            remember_parent(scope, a["id"], route(selected,page))
            extra_btns.append([InlineKeyboardButton(f"{status_dot} {a['account_code']}{c_name}"[:28],
                                                    callback_data=f"v52:account:{int(a['id'])}:summary")])
        nav = [InlineKeyboardButton(label, callback_data=route(selected,n))
               for label,n in (("قبلی",page-1),("بعدی",page+1)) if 1 <= n <= pages]
        if nav:
            extra_btns.append(nav)

        keyboard = build_back_to_user_keyboard(extra_btns + service_tools)
        await send_service_list(query, scope, accs, lines, keyboard)

    # 2.1 View Specific Service — beautiful Account Card
    elif action == "view_acc":
        if not owned_account:
            await query.answer("⚠️ اطلاعات این سرویس در دسترس نیست.", show_alert=True)
            return
        await _show_owned_card(update, context, owned_account)

    # Compatibility callbacks never inspect a code across all panels.
    elif action in {"get_sub_link", "get_qr"}:
        await _show_owned_card(update, context, owned_account)

    # 2.4 Reset Sub — persist only a confirmed remote rotation.
    elif action == "reset_sub":
        acc_code = parts[2] if len(parts) > 2 else ""
        lock_key = f"subscription-reset:{str(owned_account['email']).lower()}"
        lock_token = database.acquire_operation_lock(lock_key, ttl_seconds=None)
        if not lock_token:
            await query.answer("⏳ بازنشانی لینک این سرویس در حال انجام یا نیازمند تطبیق است؛ دوباره تلاش نکنید.", show_alert=True)
            return

        try:
            res = await asyncio.to_thread(
                sub_manager.reset_client_subscription, xui_manager, acc_code, scope="all"
            )
        except Exception as exc:
            logger.exception("Subscription reset outcome is unknown for %s", acc_code)
            await query.answer(
                "⚠️ نتیجه بازنشانی پنل مشخص نیست؛ قفل برای بررسی مدیریت نگه داشته شد. فعلاً دوباره اقدام نکنید.",
                show_alert=True,
            )
            return

        if res.get("status") == "unknown":
            await query.answer(
                "⚠️ پاسخ پنل برای مشخص‌کردن وضعیت لینک کافی نیست؛ قفل تطبیق حفظ شد. فعلاً دوباره تلاش نکنید.",
                show_alert=True,
            )
            return
        if res.get("status") not in ("ok", "partial") or not res.get("new_sub_id"):
            database.release_operation_lock(lock_key, lock_token)
            await query.answer(
                f"❌ خطا: {res.get('message', 'بازنشانی تأیید نشد')}",
                show_alert=True,
            )
            return

        try:
            database.upsert_account_record(
                rep_id=owned_account.get("rep_id"),
                email=owned_account["email"],
                account_code=owned_account["account_code"],
                sub_id=res["new_sub_id"],
            )
        except Exception:
            logger.exception(
                "Remote subscription ID rotated for %s but local persistence failed",
                owned_account.get("email"),
            )
            await query.answer(
                "⚠️ شناسه در پنل تغییر کرده اما ثبت محلی کامل نشد؛ قفل تطبیق حفظ شد و بررسی مدیریت لازم است.",
                show_alert=True,
            )
            return

        database.release_operation_lock(lock_key, lock_token)
        if res.get("status") == "ok" and res.get("new_sub_url"):
            msg = (
                f"🔄 **لینک اشتراک اکانت {acc_code} با موفقیت بازنشانی شد!**\\n\\n"
                "لینک قبلی باطل گردید. لینک جدید را جایگزین کنید:\\n\\n"
                f"{res['new_sub_url']}"
            )
            await query.message.reply_text(
                msg, parse_mode=ParseMode.MARKDOWN,
                reply_markup=build_back_to_user_keyboard(back_callback="user:services"),
            )
            await query.answer("لینک ساب بازنشانی شد.")
        else:
            await query.answer(
                "⚠️ شناسه جدید در پنل و دیتابیس ثبت شد، اما لینک عمومی ساخته نشد. تنظیمات دامنه را بررسی کنید.",
                show_alert=True,
            )

    # 2.5 Unlink Confirm
    elif action == "unlink_confirm":
        acc_code = parts[2] if len(parts) > 2 else ""
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ بله، قطع اتصال شود", callback_data=f"user:do_unlink:{acc_code}"),
                InlineKeyboardButton("❌ انصراف", callback_data=f"user:view_acc:{acc_code}")
            ]
        ])
        await query.edit_message_text(
            f"⚠️ **آیا مطمئن هستید که می‌خواهید اتصال اکانت `{acc_code}` از تلگرام شما حذف شود؟**\n\n"
            "(این عمل سرویس شما را متوقف نمی‌کند، فقط اتصال آن از این بات قطع می‌شود.)",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )
        await query.answer()

    elif action == "do_unlink":
        acc_code = parts[2] if len(parts) > 2 else ""
        unlinked = database.unlink_account_owner(acc_code, user.id)
        if not unlinked:
            await query.answer("⛔️ سرویس در اختیار شما نیست یا قبلاً قطع شده است.", show_alert=True)
            return
        await query.answer("✅ اتصال اکانت با موفقیت قطع شد.", show_alert=True)
        await show_user_portal(update, context, edit_message=True)

    # 3. Buy Service (Self-Service)
    elif action == "buy_service":
        import pricing_service
        show_all = len(parts) > 2 and parts[2] == "all"
        wallet = wallet_display_for_context(context, user.id)
        if wallet is None:
            await query.answer("ماندهٔ کیف پول فعلاً قابل بررسی نیست.", show_alert=True)
            return
        wallet_bal = wallet["available"]
        # Every price shown here is the actor's own effective tier price, computed by
        # the same resolver the intent guard re-checks at confirmation time, so a VIP
        # user sees and pays the VIP rate instead of the untiered list price. The plan
        # list itself still comes from this module's own accessor, and a database
        # without the v5.2 catalogue degrades to one flat, list-priced group.
        plans = database.get_pricing_plans(active_only=True)
        priced = {}
        try:
            with database.get_db() as conn:
                groups = pricing_service.group_plans_by_category(conn, plans)
                for group in groups:
                    for plan in group["plans"]:
                        priced[plan["plan_code"]] = pricing_service.resolve_effective_plan_price(
                            plan["plan_code"], user_id=user.id, conn=conn)
        except (pricing_service.PricingError, sqlite3.OperationalError):
            groups = [{"category": None, "plans": plans}]
            priced = {}
        lines = [
            "🛒 **خرید سرویس اینترنت آزاد:**\n",
            f"• موجودی کیف پول شما: **{wallet_bal:,} تومان**\n",
        ]
        if show_all or len(groups) <= 1:
            lines.append("یکی از بسته‌های زیر را جهت فعال‌سازی آنی انتخاب نمایید:\n")
            ordered_groups = [{"category": None, "plans": [p for g in groups for p in g["plans"]]}]
        else:
            lines.append("بسته‌ها بر اساس دسته‌بندی نمایش داده شده‌اند؛ "
                         "برای دیدن همه بسته‌ها یک‌جا، از دکمهٔ «📦 همه بسته‌ها» استفاده کنید.\n")
            ordered_groups = groups
        extra_btns = []
        for group in ordered_groups:
            category = group["category"]
            if category is not None:
                lines.append(f"{category['emoji']} **{category['title_fa']}**")
            row = []
            for plan in group["plans"]:
                resolved = priced.get(plan["plan_code"])
                amount = int(resolved["effective_price"]) if resolved else int(
                    plan.get("user_price") or 0)
                intent_id = database.create_user_action_intent(
                    user_id=user.id, action_type="buy",
                    plan_code=plan["plan_code"], plan_name=plan["name"],
                    gb=plan["gb"], days=plan["days"],
                    amount=amount,
                )
                label = f"{plan['name']} ({amount:,} ت)"
                if resolved and resolved["effective_price"] != resolved["base_price"]:
                    label = f"✨ {plan['name']} ({amount:,} ت)"
                row.append(InlineKeyboardButton(
                    label, callback_data=f"user:confirm_buy:{intent_id}"))
                if len(row) == 2:
                    extra_btns.append(row)
                    row = []
            if row:
                extra_btns.append(row)
        if len(groups) > 1 and not show_all:
            extra_btns.append([InlineKeyboardButton(
                "📦 همه بسته‌ها", callback_data="user:buy_service:all")])

        keyboard = build_back_to_user_keyboard(extra_btns)
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("خرید سرویس")

    # 3.1 Confirm Buy
    elif action == "confirm_buy":
        intent_id = parts[2] if len(parts) > 2 else ""
        intent = database.get_user_action_intent(intent_id, user.id)
        if (
            not intent or intent["action_type"] != "buy"
            or intent["status"] != "pending"
            or float(intent["expires_at"]) <= time.time()
        ):
            await query.answer("⛔️ این درخواست خرید منقضی شده یا قبلاً استفاده شده است؛ منوی خرید را دوباره باز کنید.", show_alert=True)
            return

        wallet = wallet_display_for_context(context, user.id)
        if wallet is None:
            await query.answer("ماندهٔ کیف پول فعلاً قابل بررسی نیست.", show_alert=True)
            return
        wallet_bal = wallet["available"]
        price = int(intent["amount"])
        if wallet_bal < price:
            deficit = price - wallet_bal
            lines = [
                "⚠️ **موجودی کیف پول شما کافی نیست!**\n",
                f"• هزینه پلن انتخابی ({intent['plan_name']}): **{price:,} تومان**",
                f"• موجودی فعلی شما: **{wallet_bal:,} تومان**",
                f"• کسری موجودی: **{deficit:,} تومان**\n",
                "لطفاً ابتدا کیف پول خود را شارژ نمایید:"
            ]
            keyboard = build_back_to_user_keyboard([
                [InlineKeyboardButton("➕ شارژ کیف پول (کارت‌به‌کارت)", callback_data="user_deposit_start")]
            ])
            await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
            await query.answer()
            return

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    f"✅ تایید و خرید ({price:,} تومان)",
                    callback_data=f"user:do_buy:{intent_id}"
                ),
                InlineKeyboardButton("❌ انصراف", callback_data="user:buy_service")
            ],
            [
                InlineKeyboardButton("↩️ بازگشت به مرحله قبل", callback_data="user:buy_service"),
                InlineKeyboardButton("🏠 منوی اصلی کاربری", callback_data="user:main"),
            ],
        ])
        await query.edit_message_text(
            f"🛒 **تایید نهایی خرید:**\n\n"
            f"• بسته: **{intent['plan_name']}** ({intent['gb']} گیگابایت / {intent['days']} روز)\n"
            f"• مبلغ کسر از کیف پول: **{price:,} تومان**\n"
            f"• موجودی پس از خرید: **{wallet_bal - price:,} تومان**\n\n"
            "آیا مایل به تکمیل خرید هستید؟",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )
        await query.answer()


    # 3.2 Execute Buy — durable intent token prevents a callback replay from charging twice.
    elif action == "do_buy":
        intent_id = parts[2] if len(parts) > 2 else ""
        try:
            started = database.begin_user_action_intent(intent_id, user.id, "buy")
        except Exception:
            logger.exception("Could not claim user purchase intent for user %s", user.id)
            await query.answer("❌ شروع تراکنش خرید ممکن نشد؛ لطفاً دوباره منوی خرید را باز کنید.", show_alert=True)
            return

        if started["status"] != "started":
            messages = {
                "not_found": "⛔️ درخواست خرید پیدا نشد یا متعلق به شما نیست.",
                "wrong_action": "⛔️ نوع درخواست خرید معتبر نیست.",
                "already_processed": "⛔️ این درخواست قبلاً اجرا یا برای بررسی ثبت شده است؛ برداشت مجدد انجام نمی‌شود.",
                "expired": "⌛️ درخواست خرید منقضی شده است؛ منوی خرید را دوباره باز کنید.",
                "plan_changed": "⚠️ تعرفه پس از نمایش منو تغییر کرده است؛ لطفاً منوی خرید را تازه کنید.",
                "busy": "⏳ درخواست دیگری در حال پردازش است؛ پس از پایان آن منوی خرید را دوباره باز کنید.",
                "not_owned": "⛔️ مالکیت سرویس برای این درخواست قابل تأیید نیست.",
            }
            if started["status"] == "insufficient_funds":
                msg = f"❌ موجودی کافی نیست (موجودی: {started['balance']:,} ت | موردنیاز: {started['required']:,} ت)."
            else:
                msg = messages.get(started["status"], "❌ درخواست خرید قابل اجرا نیست.")
            await query.answer(msg, show_alert=True)
            return

        intent = started["intent"]
        price = int(intent["amount"])
        gb = float(intent["gb"])
        days = int(intent["days"])
        lock_key = started["lock_key"]
        lock_token = started["lock_token"]
        new_bal = started["new_balance"]
        comment = f"User_{user.id}_{user.first_name or ''}"[:30]
        try:
            alloc_res = await asyncio.to_thread(
                xui_manager.allocate_pool_client, gb, days, comment=comment, scope="all"
            )
        except Exception:
            logger.exception("User purchase outcome is unknown for user %s", user.id)
            try:
                database.mark_user_action_intent_for_reconciliation(
                    intent_id, user.id, lock_key, lock_token,
                    "X-UI allocation raised an exception; external outcome must be reconciled",
                )
            except Exception:
                logger.exception("Could not mark user purchase intent for reconciliation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل نامشخص است. مبلغ محفوظ مانده و درخواست برای تطبیق مدیریتی قفل شده است.",
                show_alert=True
            )
            return

        # The pre-allocated pool cannot serve this call (no binding was even
        # resolved). Fall back to creating the client on a real panel, which is
        # the only path that can actually deliver the service.
        if classify_xui_result(alloc_res) == XUIResult.FAILURE and alloc_res.get("dispatched") is False:
            alloc_res = await _provision_on_panel(
                user, context, plan_code=intent.get("plan_code"), gb=gb, days=days,
                comment=comment, order_id=intent_id,
            )

        if classify_xui_result(alloc_res) == XUIResult.SUCCESS:
            email = alloc_res.get("email")
            sub_id = alloc_res.get("sub_id")
            if not email:
                logger.error("X-UI reports success but has no email for user purchase %s: %r", user.id, alloc_res)
                try:
                    database.mark_user_action_intent_for_reconciliation(
                        intent_id, user.id, lock_key, lock_token,
                        "X-UI reported allocation success without an account email",
                    )
                except Exception:
                    logger.exception("Could not mark incomplete purchase result for reconciliation (%s)", intent_id)
                await query.answer("⚠️ پنل موفقیت را گزارش کرد اما شناسه اکانت ناقص است؛ مبلغ محفوظ و عملیات قفل شد.", show_alert=True)
                return

            try:
                code = alloc_res.get("account_code") or xui_manager.extract_account_identifier(email) or email
                # The panel-provisioning path already persisted the account row
                # before dispatch; only the pool path needs it created here.
                if not database.account_exists_for_email(email):
                    database.upsert_account_record(
                        rep_id=None,
                        email=email,
                        account_code=code,
                        customer_name=user.full_name or "EndUser",
                        sub_id=sub_id,
                        enable=1,
                        total_gb=gb,
                        expiry_time=alloc_res.get("data", {}).get("expiry_time", 0),
                        owner_tg_id=user.id
                    )
            except Exception:
                logger.exception("X-UI allocated account %s but local persistence failed", email)
                try:
                    database.mark_user_action_intent_for_reconciliation(
                        intent_id, user.id, lock_key, lock_token,
                        f"X-UI created account {email}, but local account persistence failed",
                    )
                except Exception:
                    logger.exception("Could not mark local persistence failure for reconciliation (%s)", intent_id)
                await query.answer(
                    "⚠️ اکانت در پنل ایجاد شده اما ثبت محلی کامل نشد؛ مبلغ محفوظ و عملیات قفل شد.",
                    show_alert=True
                )
                return

            try:
                database.complete_user_action_intent(
                    intent_id, user.id, lock_key, lock_token,
                    result_note=f"Allocated account {code}",
                    account_code=code, account_email=email,
                )
            except Exception:
                logger.exception("Could not finalize successful purchase intent %s", intent_id)
                try:
                    database.mark_user_action_intent_for_reconciliation(
                        intent_id, user.id, lock_key, lock_token,
                        f"X-UI account {code} and local record exist, but intent finalization failed",
                        account_code=code, account_email=email,
                    )
                except Exception:
                    logger.exception("Could not mark unfinalized successful purchase for reconciliation (%s)", intent_id)
                await query.answer("⚠️ اکانت ثبت شد اما نهایی‌سازی تراکنش کامل نشد؛ عملیات برای تطبیق مدیریتی قفل باقی ماند.", show_alert=True)
                return

            sub_url = alloc_res.get("data", {}).get("sub_link") or sub_manager.get_subscription_url(sub_id or "")
            from telegram.helpers import escape_markdown
            direct_configs = str(alloc_res.get("deliverable") or "")
            delivered_link = (
                f"🔗 **لینک اختصاصی شما:**\n{sub_url}\n\n"
                if sub_url else
                ("🔗 **کانفیگ اتصال:**\n" + escape_markdown(direct_configs, version=1) + "\n\n" if direct_configs else
                 "⚠️ لینک عمومی سابسکریپشن در تنظیمات سرور تعریف نشده است. برای دریافت لینک با پشتیبانی تماس بگیرید.\n\n")
            )
            deliv_text = (
                f"🎉 **سرویس شما با موفقیت فعال و متصل شد!**\n\n"
                f"• کد شناسه سرویس: {code}\n"
                f"• حجم: **{int(gb)} گیگابایت** | مدت: **{days} روز**\n"
                f"• کسر از کیف پول: {price:,} تومان | مانده کیف پول: {new_bal:,} تومان\n\n"
                f"{delivered_link}"
                "💡 شناسه سرویس را برای پیگیری‌های بعدی نگهداری کنید."
            )
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            if sub_url:
                try:
                    qr_bytes = sub_manager.generate_qr_code(sub_url)
                    await query.message.reply_photo(
                        photo=qr_bytes, caption=deliv_text,
                        parse_mode=ParseMode.MARKDOWN,
                        reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))
                    )
                except Exception:
                    logger.exception("Could not deliver purchase QR for %s; sending text fallback", code)
                    await query.message.reply_text(
                        deliv_text, parse_mode=ParseMode.MARKDOWN,
                        reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))
                    )
            else:
                await query.message.reply_text(
                    deliv_text, parse_mode=ParseMode.MARKDOWN,
                    reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))
                )
            await query.answer("🎉 خرید با موفقیت انجام شد!")
            # The first successful purchase of an invited user pays the referrer
            # once; the reward row is the idempotency key, so a later purchase
            # credits nothing.
            try:
                import registration_service
                reward = registration_service.pay_first_purchase_reward(
                    user.id, order_amount=price, order_id=intent_id,
                    actor_id=user.id, actor_name="ReferralReward",
                )
                if reward.get("status") == "credited":
                    from rep_bot import _notify_referrer_of_reward
                    await _notify_referrer_of_reward(context, reward, user.id)
            except Exception:
                logger.exception("Could not pay the referral first-purchase reward")
        elif classify_xui_result(alloc_res) == XUIResult.FAILURE:
            try:
                database.refund_user_wallet_and_release_operation_lock(
                    user_id=user.id,
                    amount=price,
                    description="استرداد وجه به دلیل شکست قطعی تخصیص اکانت",
                    actor_id=user.id,
                    actor_name="SystemRefund",
                    lock_key=lock_key,
                    token=lock_token,
                    intent_id=intent_id,
                )
            except Exception:
                logger.exception(
                    "User purchase refund failed; persistent operation lock retained for reconciliation (user=%s)",
                    user.id,
                )
                await query.answer(
                    "⚠️ صدور ناموفق بود اما استرداد در دیتابیس ثبت نشد؛ قفل عملیات برای بررسی مدیریت محفوظ مانده است.",
                    show_alert=True,
                )
                return
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            if alloc_res.get("dispatched") is False:
                # Nothing ever reached the panel, so this is a clean rejection and
                # the rollback above is complete. Say so instead of implying a lock.
                failure_text = (
                    f"❌ سرویس صادر نشد (درخواست هرگز به پنل ارسال نشد).\n"
                    f"• مبلغ **{price:,} تومان** کامل به کیف پول شما بازگشت داده شد.\n"
                    + wallet_display_lines(wallet_display_for_context(context, user.id))
                )
            else:
                failure_text = (
                    f"❌ صدور سرویس توسط پنل رد شد.\n"
                    f"• مبلغ **{price:,} تومان** به کیف پول بازگشت داده شد.\n"
                    + wallet_display_lines(wallet_display_for_context(context, user.id))
                )
            await query.message.reply_text(
                failure_text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=build_back_to_user_keyboard(back_callback="user:wallet"),
            )
            await query.answer("صدور سرویس ناموفق بود؛ مبلغ بازگشت داده شد.", show_alert=True)
        else:
            logger.error("Ambiguous X-UI allocation response for user %s: %r", user.id, alloc_res)
            try:
                database.mark_user_action_intent_for_reconciliation(
                    intent_id, user.id, lock_key, lock_token,
                    f"Ambiguous X-UI allocation response: {alloc_res!r}"[:500],
                )
            except Exception:
                logger.exception("Could not mark ambiguous purchase intent for reconciliation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل برای تایید یا رد خرید کافی نیست؛ مبلغ محفوظ و عملیات قفل شده است.",
                show_alert=True
            )

    # 4. User Wallet View
    elif action == "wallet":
        from financial_service import wallet_display
        from quote_service import _bot_context
        try:
            with database.get_db() as conn:
                conn.execute("BEGIN")
                merchant = (_bot_context(conn, context.bot.id)["merchant_key"]
                            if database._table_present(conn, "bot_registry") and
                            conn.execute("SELECT 1 FROM bot_registry LIMIT 1").fetchone() else "root")
                wallet = wallet_display(conn, merchant, user.id)
        except (ValueError, OSError, sqlite3.Error):
            await query.edit_message_text(
                "ماندهٔ کیف پول در حال حاضر قابل بررسی نیست. دوباره تلاش کنید.",
                reply_markup=build_back_to_user_keyboard(),
            )
            await query.answer()
            return
        locked = wallet["held"]
        lines = [
            f"💳 **کیف پول من: {user.first_name}**\n",
            f"• کل دارایی: **{wallet['total']:,} تومان**",
            f"• موجودی قابل برداشت: **{wallet['available']:,} تومان**",
        ]
        if locked:
            lines.append(f"• مبلغ محفوظ در تراکنش معلق: **{locked:,} تومان**")
        lines.append("")
        lines.append(
            "با شارژ کیف پول می‌توانید در هر زمان به سادگی اقدام به خرید سرویس جدید "
            "یا تمدید سرویس‌های فعلی خود نمایید."
        )
        if locked:
            lines.append(
                "\nℹ️ مبلغ محفوظ فعلاً قابل خرج نیست؛ "
                "برای مشاهده جزئیات روی «⏳ تراکنش‌های معلق» بزنید."
            )
        extra_btns = [
            [
                InlineKeyboardButton("➕ افزایش موجودی (کارت‌به‌کارت)", callback_data="user_deposit_start"),
                InlineKeyboardButton("📑 سوابق پرداخت من", callback_data="user:receipts")
            ]
        ]
        if locked:
            extra_btns.append([
                InlineKeyboardButton("⏳ تراکنش‌های معلق و مبلغ محفوظ", callback_data="user:pending")
            ])
        keyboard = build_back_to_user_keyboard(extra_btns)
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("کیف پول")

    # 3.9 Registration status, referral code capture and the invite page
    elif action in {"reg_status", "referral", "referral_list", "referral_code"}:
        import registration_service
        import registration_ui

        if action == "reg_status":
            with database.get_db() as conn:
                row = conn.execute(
                    "SELECT registration_status FROM bot_users WHERE telegram_id=?",
                    (int(user.id),),
                ).fetchone()
            status = str(row["registration_status"]) if row is not None else "approved"
            text, markup = registration_ui.build_registration_status_page(status)
            await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
            await query.answer("وضعیت عضویت")
            return

        if action == "referral_code":
            if chat.type != "private":
                await query.answer("کد معرف را در گفتگوی خصوصی وارد کنید.", show_alert=True)
                return
            context.user_data["referral_pending"] = {
                "bot_id": int(context.bot.id), "actor_id": int(user.id),
                "chat_id": int(chat.id), "expires_at": int(time.time()) + 60}
            text, markup = registration_ui.build_referral_code_prompt()
            await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
            await query.answer("کد معرف را ارسال کنید")
            return

        if action == "referral_list":
            with database.get_db() as conn:
                conn.execute("BEGIN")
                total = registration_service.referral_stats(conn, user.id)["invited"]
                pages = max(1, (total + 9) // 10)
                try:
                    page = max(1, min(int(parts[2]) if len(parts) > 2 else 1, pages))
                except ValueError:
                    page = 1
                referrals = registration_service.list_referrals(conn, user.id, limit=10, offset=(page-1)*10)
            text, markup = registration_ui.build_referral_list_page(referrals, page=page, pages=pages)
            await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
            await query.answer("دوستان دعوت‌شده")
            return

        bot_username = ""
        try:
            bot_username = str(getattr(context.bot, "username", "") or "")
        except Exception:
            bot_username = ""
        if not bot_username:
            try:
                with database.get_db() as conn:
                    row = conn.execute(
                        "SELECT username FROM bot_registry WHERE bot_id=?",
                        (int(getattr(context.bot, "id", 0) or 0),),
                    ).fetchone()
                bot_username = str(row["username"]) if row is not None else ""
            except Exception:
                bot_username = ""
        with database.get_db() as conn:
            code = registration_service.generate_referral_code(conn, user.id)
            stats = registration_service.referral_stats(conn, user.id)
            plan = registration_service.reward_plan(conn)
            conn.commit()
        link = registration_service.invite_link(bot_username, code)
        text, markup = registration_ui.build_referral_page(
            code=code, link=link, stats=stats, reward_plan=plan)
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
        await query.answer("دعوت از دوستان")

    # 4.0 Escrowed / unresolved transactions — the customer must never think the
    # money simply vanished; show exactly what is held and how to get it back.
    elif action == "pending":
        rows = database.get_user_pending_intents(user.id)
        lines = ["⏳ **تراکنش‌های معلق و مبلغ محفوظ شما:**\n"]
        if not rows:
            lines.append("• در حال حاضر هیچ تراکنش معلقی ندارید؛ کل موجودی شما قابل برداشت است.")
        else:
            total = sum(int(r["amount"]) for r in rows)
            lines.append(f"• مجموع مبلغ محفوظ: **{total:,} تومان**\n")
            for r in rows:
                label = "خرید" if r["action_type"] == "buy" else "تمدید"
                state = ("در انتظار تعیین تکلیف مدیریت" if r["status"] == "needs_reconciliation"
                         else "در حال پردازش")
                lines.append(
                    f"• `{str(r['intent_id'])[:8]}` | {label} **{r['plan_name']}**\n"
                    f"   مبلغ: **{int(r['amount']):,} تومان** | وضعیت: {state}\n"
                    f"   تاریخ: `{str(r['created_at'])[:16]}`"
                )
            lines.append(
                "\nℹ️ مبلغ این تراکنش‌ها کسر شده اما سرویس آن هنوز نهایی نشده است. "
                "اگر سرویس شما صادر نشده باشد، مدیریت مبلغ را به کیف پول بازمی‌گرداند."
            )
        keyboard = build_back_to_user_keyboard(
            [[InlineKeyboardButton("🔄 بررسی مجدد وضعیت", callback_data="user:pending")]],
            back_callback="user:wallet",
        )
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("تراکنش‌های معلق")

    # 4.1 User Receipts
    elif action == "receipts":
        from html import escape
        from finance_manager import receipt_status_label
        from checkout_ui import receipt_reference, reference_copy_row
        from purchase_references import display

        if chat.type != "private" or chat.id != user.id:
            await query.answer("سوابق رسید فقط در گفت‌وگوی خصوصی خودتان نمایش داده می‌شود.", show_alert=True)
            return
        bot_id = getattr(getattr(context, "bot", None), "id", None)
        if bot_id:
            from checkout_ui import order_scope
            from telegram_identity import placeholders
            try:
                with database.get_db() as conn:
                    conn.execute("BEGIN")
                    if database._table_present(conn, "bot_registry") and conn.execute(
                        "SELECT 1 FROM bot_registry LIMIT 1"
                    ).fetchone():
                        bot, merchant, actors = order_scope(conn, {
                            "actor_tg_id": user.id, "chat_id": chat.id, "chat_type": chat.type, "bot_id": bot_id,
                        })
                        rows = conn.execute(
                            "SELECT r.* FROM payment_receipts r WHERE r.merchant_key=? "
                            f"AND r.user_id IN ({placeholders(actors)}) AND ((r.order_id IS NOT NULL AND r.bot_id=?) OR "
                            "(?='root' AND r.order_id IS NULL AND r.role='end_user' "
                            "AND (r.bot_id IS NULL OR r.bot_id=?) "
                            "AND EXISTS (SELECT 1 FROM receipt_notification_outbox n "
                            "WHERE n.receipt_id=r.id AND n.source_bot_id=?))) "
                            "ORDER BY r.created_at DESC,r.id DESC LIMIT 10",
                            (merchant, *actors, bot, merchant, bot, bot),
                        ).fetchall()
                        rcps = [dict(row) for row in rows]
                    else:
                        rcps = database.get_user_receipts(user.id, limit=10)
            except (ValueError, PermissionError, OSError, sqlite3.Error):
                await query.answer("سوابق رسید در این بات قابل بررسی نیست.", show_alert=True)
                return
        else:
            # Transport-less legacy callers still use the pre-registry reader.
            rcps = database.get_user_receipts(user.id, limit=10)
        lines = ["📑 <b>سوابق پرداخت‌ها و فیش‌های واریزی شما:</b>"]
        rows = []
        if not rcps:
            lines.append("• تاکنون هیچ تراکنش واریزی ثبت نکرده‌اید.")
        for receipt in rcps:
            reference = receipt_reference(dict(receipt))
            code = escape(display(reference))
            date = escape(str(receipt["created_at"])[:16])
            status = escape(receipt_status_label(receipt["status"]))
            lines.append(f"• <code>{code}</code> | <b>{receipt['amount_toman']:,} تومان</b> | {status}\n  تاریخ: {date}")
            if copy := reference_copy_row("کپی کد", reference):
                rows.append(copy)
            if receipt.get("order_id"):
                rows.append([InlineKeyboardButton(
                    "پشتیبانی رسید", callback_data=f"v52:sreceipt:1:{receipt['id']}",
                )])
        rows.append([InlineKeyboardButton("شارژ کیف پول", callback_data="user_deposit_start")])
        keyboard = build_back_to_user_keyboard(rows, back_callback="user:wallet")
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=keyboard)
        await query.answer("سوابق پرداخت")

    # 5. Account activation and existing-access prompt
    elif action == "prompt_link":
        if chat.type != "private" or chat.id != user.id:
            await query.answer("این مسیر در گفت‌وگوی خصوصی فعال است.", show_alert=True)
            return
        from account_link_service import SUPPORT_NOTICE

        context.user_data["user_state"] = {
            "action": "awaiting_link_code",
            "user_id": user.id,
            "actor_tg_id": user.id,
            "bot_id": getattr(getattr(context, "bot", None), "id", None),
            "ts": time.time(),
            "return_callback": "user:main",
        }
        await query.edit_message_text(
            "برای بررسی دسترسی قبلی، شناسهٔ سرویس را بفرستید.\n" + SUPPORT_NOTICE,
            reply_markup=build_back_to_user_keyboard(),
        )
        _remember_form_prompt(context.user_data["user_state"], query)
        await query.answer()

    # 6. Pricing Plans for Users
    elif action == "pricing":
        import pricing_service
        with database.get_db() as conn:
            plans = pricing_service.plan_catalog(conn, audience="end_user")
            priced = {plan["plan_code"]: pricing_service.resolve_effective_plan_price(
                plan["plan_code"], user_id=user.id, conn=conn) for plan in plans}
        lines = ["📋 **لیست تعرفه‌های اینترنت پرسرعت:**\n"]
        for p in plans:
            resolved = priced[p["plan_code"]]
            price_line = f"قیمت: **{resolved['effective_price']:,} تومان**"
            if resolved["effective_price"] != resolved["base_price"]:
                price_line += (
                    f" (قیمت پایه {resolved['base_price']:,} ت — "
                    f"تخفیف سطح شما: {resolved['discount_percent']:g}%)"
                    if not resolved["is_custom_price"] else
                    f" (قیمت اختصاصی سطح شما؛ قیمت پایه {resolved['base_price']:,} ت)")
            lines.append(
                f"• **{p['name']}**:\n"
                f"   حجم: `{int(p['gb'])} گیگابایت` | مدت: `{int(p['days'])} روز` | {price_line}\n"
            )
        keyboard = build_back_to_user_keyboard([
            [InlineKeyboardButton("🛒 خرید سرویس", callback_data="user:buy_service")]
        ])
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("تعرفه‌ها")

    # 6.1 Digital Purchases History
    elif action == "digital_goods":
        if len(parts) != 3 or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 9:
            await query.answer("شماره صفحه معتبر نیست.", show_alert=True)
            return
        page = max(1, int(parts[2]))
        per_page = 10
        try:
            with database.get_db() as conn:
                conn.execute("BEGIN")
                scope, bindings = _delivered_goods_scope(conn, update, context)
                total = conn.execute("SELECT COUNT(*)" + scope, bindings).fetchone()[0]
                page = min(page, max(1, (total + per_page - 1) // per_page))
                items = conn.execute(
                    "SELECT di.id,o.order_id,dp.title" + scope +
                    " ORDER BY o.created_at DESC,di.id DESC,o.order_id DESC LIMIT ? OFFSET ?",
                    (*bindings, per_page, (page - 1) * per_page),
                ).fetchall()
        except (PermissionError, ValueError, sqlite3.OperationalError):
            await query.answer("فهرست فقط در گفت‌وگوی خصوصی بات مجاز در دسترس است.", show_alert=True)
            return
        total_pages = max(1, (total + per_page - 1) // per_page)
        lines = ["📦 **محصولات خریداری‌شده من:**\n"]
        extra_btns = []
        if not items:
            lines.append("کالایی با تحویل تأییدشده برای نمایش در این بات پیدا نشد.")
        else:
            lines.append(f"تعداد کل: {total} | صفحهٔ {page} از {total_pages}\n")
            for item in items:
                title = str(item["title"] or "بدون نام")
                from telegram.helpers import escape_markdown
                lines.append(f"• {escape_markdown(title, version=1)}")
                if item["id"] is not None:
                    callback = f"user:digital_goods_detail:{int(item['id'])}:{page}"
                elif re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", item["order_id"]):
                    callback = f"user:dg_order:{item['order_id']}:{page}"
                else:
                    continue
                extra_btns.append([InlineKeyboardButton(f"🔐 {title[:30]}", callback_data=callback)])
            # Pagination
            nav = []
            if page > 1:
                nav.append(InlineKeyboardButton("◀️ قبل", callback_data=f"user:digital_goods:{page-1}"))
            if page < total_pages:
                nav.append(InlineKeyboardButton("بعد ▶️", callback_data=f"user:digital_goods:{page+1}"))
            if nav:
                extra_btns.append(nav)
        lines.append("\nبرای پیگیری کالای تحویل‌نشده یا سابقهٔ قدیمی، با پشتیبانی تماس بگیرید.")
        keyboard = build_back_to_user_keyboard(extra_btns, back_callback="user:goods_hub" if _v52_ui_enabled() or getattr(context, "bot_data", {}).get("enforce_v52_readiness") else "user:main")
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer()

    elif action in {"digital_goods_detail", "dg_order", "dg_guide", "dga", "dgg"}:
        from_order = action in {"dga", "dgg"}
        key = parts[2] if len(parts) >= 3 else ""
        show_guide = action in {"dg_guide", "dgg"}
        page = parts[3] if len(parts) >= 4 else "1"
        guide_page = parts[4] if show_guide and len(parts) == 5 else ""
        inventory_detail = action == "digital_goods_detail"
        if inventory_detail:
            key_ok = re.fullmatch(r"[0-9]{1,19}", key) and int(key) <= 2**63 - 1
        else:
            key_ok = re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key)
        valid_route = (len(parts) == 5 and re.fullmatch(r"[0-9]{1,3}", guide_page)
                       if show_guide else len(parts) in (3, 4))
        if not valid_route or not key_ok or not re.fullmatch(r"[0-9]{1,9}", page):
            await query.answer("شناسه یا صفحه معتبر نیست.", show_alert=True)
            return
        origin = max(1, int(page))
        from crypto_store import decrypt_secret
        from goods_service import compose_delivery_text, delivered_validity
        import json

        try:
            with database.get_db() as conn:
                conn.execute("BEGIN")
                scope, bindings = _delivered_goods_scope(conn, update, context)
                selector = (" AND di.id=?" if inventory_detail else " AND o.order_id=?" if from_order
                            else " AND f.inventory_id IS NULL AND o.order_id=?")
                columns = {column["name"] for column in conn.execute("PRAGMA table_info(digital_products)")}
                guide = "dp.usage_guide" if "usage_guide" in columns else "''"
                row = conn.execute(
                    f"SELECT o.order_id,o.actor_tg_id,dp.title,{guide} AS usage_guide,"
                    "json_extract(q.spec_json,'$.spec.delivery_type') AS kind,"
                    "CASE WHEN json_extract(q.spec_json,'$.spec.delivery_type')='file_document' "
                    "THEN NULL ELSE f.payload_cipher END AS payload_cipher" + scope + selector,
                    (*bindings, int(key) if inventory_detail else key),
                ).fetchone()
                if row is None:
                    raise PermissionError
                file_guide = (str(row["usage_guide"] or "").strip()
                              if row["kind"] == "file_document" and row["actor_tg_id"] == user.id else "")
                if show_guide and not file_guide:
                    raise PermissionError
                validity = delivered_validity(conn, row["order_id"], now=int(time.time()))
                if row["kind"] == "file_document":
                    block = "سند به حساب ثبت‌شده برای سفارش ارسال شده است. برای دسترسی به پیام تحویل، گفت‌وگو یا پشتیبانی را بررسی کنید."
                else:
                    payload = decrypt_secret(row["payload_cipher"], "hstagent/columns/v1")
                    try:
                        data = json.loads(payload)
                    except (json.JSONDecodeError, TypeError):
                        data = payload
                    block = "\n".join(f"{k}: {v}" for k, v in data.items()) if isinstance(data, dict) else str(data)
        except (PermissionError, ValueError, sqlite3.OperationalError):
            await query.answer("تحویل قابل تأیید نیست. در صورت نیاز با پشتیبانی پیگیری کنید.", show_alert=True)
            return
        guide_route = "dgg" if from_order else "dg_guide"
        detail_route = "dga" if from_order else "dg_order"
        if show_guide:
            pages = [file_guide[i:i + 1500] for i in range(0, len(file_guide), 1500)]
            number = max(1, min(int(guide_page), len(pages)))
            navigation = [
                InlineKeyboardButton(label, callback_data=f"user:{guide_route}:{key}:{origin}:{target}")
                for target, label in ((number - 1, "قبلی"), (number + 1, "بعدی"))
                if 1 <= target <= len(pages)
            ]
            keyboard = build_back_to_user_keyboard([navigation] if navigation else [],
                                                   back_callback=f"user:{detail_route}:{key}:{origin}")
            await query.edit_message_text(
                f"راهنمای جاری محصول ({number}/{len(pages)})\n\n{pages[number - 1]}",
                parse_mode=None, reply_markup=keyboard,
            )
            await query.answer()
            return

        from html import escape

        heading = f"<b>{escape(str(row['title'] or 'محصول'))}</b>\n{validity}\nوضعیت سرویس خارجی: تأیید نشده"
        html_text = heading + "\n\n" + compose_delivery_text("جزئیات تحویل", block,
                                                             usage_guide="" if row["kind"] == "file_document" else str(row["usage_guide"] or ""))
        if len(html_text.encode("utf-16-le")) // 2 > 4096:
            html_text = heading + "\n\nبرای محتوای کامل، پیام تحویل را ببینید یا با پشتیبانی تماس بگیرید."
        extra = [[InlineKeyboardButton("راهنمای کامل محصول", callback_data=f"user:{guide_route}:{key}:{origin}:1")]] if file_guide else []
        parent = f"v52:orders:{origin}:{key}" if from_order else f"user:digital_goods:{origin}"
        keyboard = build_back_to_user_keyboard(extra, back_callback=parent)
        await query.edit_message_text(
            html_text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        await query.answer()

    # 7. Renew Account Via Wallet Selection
    elif action == "renew_plans":
        if _v52_ui_enabled() and owned_account.get("rep_id") is not None:
            await query.answer("⛔️ سرویس متصل به نماینده فقط برای مشاهده و دریافت اطلاعات است؛ تمدید باید از مسیر نماینده انجام شود.", show_alert=True)
            return
        acc_code = owned_account["account_code"]
        import pricing_service
        wallet = wallet_display_for_context(context, user.id)
        if wallet is None:
            await query.answer("ماندهٔ کیف پول فعلاً قابل بررسی نیست.", show_alert=True)
            return
        wallet_bal = wallet["available"]
        with database.get_db() as conn:
            plans = pricing_service.plan_catalog(conn, audience="end_user")
            priced = {plan["plan_code"]: pricing_service.resolve_effective_plan_price(
                plan["plan_code"], user_id=user.id, conn=conn) for plan in plans}
        lines = [
            f"⚡️ **تمدید سرویس {acc_code} با کیف پول:**\n",
            f"• موجودی کیف پول: **{wallet_bal:,} تومان**\n",
            "پلن تمدید مورد نظر را انتخاب فرمایید:\n"
        ]
        extra_btns = []
        row = []
        for p in plans:
            resolved = priced[p["plan_code"]]
            intent_id = database.create_user_action_intent(
                user_id=user.id,
                action_type="renew",
                plan_code=p["plan_code"],
                plan_name=p["name"],
                gb=p["gb"],
                days=p["days"],
                amount=resolved["effective_price"],
                account_code=owned_account["account_code"],
                account_email=owned_account["email"],
            )
            label = f"{p['name']} ({resolved['effective_price']:,} ت)"
            if resolved["effective_price"] != resolved["base_price"]:
                label = f"✨ {p['name']} ({resolved['effective_price']:,} ت)"
            row.append(InlineKeyboardButton(
                label,
                callback_data=f"user:do_renew:{intent_id}"
            ))
            if len(row) == 2:
                extra_btns.append(row)
                row = []
        if row:
            extra_btns.append(row)

        keyboard = build_back_to_user_keyboard(extra_btns)
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer()

    # 7.1 Execute Renew with Wallet — intent token resolves the canonical owned account.
    elif action == "do_renew":
        intent_id = parts[4] if len(parts) > 4 else ""
        acc_code = owned_account["email"]
        try:
            started = database.begin_user_action_intent(intent_id, user.id, "renew")
        except Exception:
            logger.exception("Could not claim user renewal intent for %s", intent_id)
            await query.answer("❌ شروع تراکنش تمدید ممکن نشد؛ لطفاً منوی تمدید را دوباره باز کنید.", show_alert=True)
            return

        if started["status"] != "started":
            messages = {
                "not_found": "⛔️ درخواست تمدید پیدا نشد یا متعلق به شما نیست.",
                "wrong_action": "⛔️ نوع درخواست تمدید معتبر نیست.",
                "already_processed": "⛔️ این درخواست تمدید قبلاً اجرا یا برای بررسی ثبت شده است؛ برداشت مجدد انجام نمی‌شود.",
                "expired": "⌛️ درخواست تمدید منقضی شده است؛ منوی تمدید را دوباره باز کنید.",
                "plan_changed": "⚠️ تعرفه پس از نمایش منو تغییر کرده است؛ لطفاً منوی تمدید را تازه کنید.",
                "busy": "⏳ عملیات دیگری روی این سرویس در جریان است؛ منوی تمدید را پس از پایان آن دوباره باز کنید.",
                "not_owned": "⛔️ مالکیت سرویس برای این درخواست قابل تأیید نیست.",
            }
            if started["status"] == "insufficient_funds":
                msg = f"❌ موجودی کافی نیست (موجودی: {started['balance']:,} ت | موردنیاز: {started['required']:,} ت)."
            else:
                msg = messages.get(started["status"], "❌ درخواست تمدید قابل اجرا نیست.")
            await query.answer(msg, show_alert=True)
            return

        intent = started["intent"]
        plan_name = intent["plan_name"]
        price = int(intent["amount"])
        lock_key = started["lock_key"]
        lock_token = started["lock_token"]
        new_bal = started["new_balance"]

        try:
            renew_res = await asyncio.to_thread(
                xui_manager.renew_client,
                acc_code, float(intent["gb"]), int(intent["days"]),
                comment=None, rollover=True, countdown="auto", scope="all", by_code_only=True
            )
        except Exception:
            logger.exception("User renewal outcome is unknown for %s", acc_code)
            try:
                database.mark_user_action_intent_for_reconciliation(
                    intent_id, user.id, lock_key, lock_token,
                    "X-UI renewal raised an exception; external outcome must be reconciled",
                )
            except Exception:
                logger.exception("Could not mark renewal intent for reconciliation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل نامشخص است؛ مبلغ محفوظ و عملیات برای تطبیق مدیریتی قفل شده است.",
                show_alert=True
            )
            return

        if classify_xui_result(renew_res) == XUIResult.SUCCESS:
            try:
                database.complete_user_action_intent(
                    intent_id, user.id, lock_key, lock_token,
                    result_note=f"Renewed account {intent['account_code']}",
                )
            except Exception:
                logger.exception("Could not finalize successful renewal intent %s", intent_id)
                try:
                    database.mark_user_action_intent_for_reconciliation(
                        intent_id, user.id, lock_key, lock_token,
                        f"X-UI renewal succeeded for {intent['account_code']}, but intent finalization failed",
                    )
                except Exception:
                    logger.exception("Could not mark unfinalized renewal for reconciliation (%s)", intent_id)
                await query.answer("⚠️ تمدید در پنل انجام شد اما نهایی‌سازی تراکنش کامل نشد؛ عملیات برای بررسی قفل باقی ماند.", show_alert=True)
                return
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            await query.message.reply_text(
                f"✅ **سرویس {acc_code} با موفقیت تمدید شد!**\n\n"
                f"• بسته: **{plan_name}**\n"
                f"• کسر از کیف پول: {price:,} تومان\n"
                f"• موجودی باقیمانده: {new_bal:,} تومان",
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))
            )
            await query.answer("سرویس با موفقیت تمدید شد.")
        elif classify_xui_result(renew_res) == XUIResult.FAILURE:
            try:
                database.refund_user_wallet_and_release_operation_lock(
                    user_id=user.id,
                    amount=price,
                    description=f"استرداد به دلیل شکست قطعی تمدید {acc_code}",
                    actor_id=user.id,
                    actor_name="RenewRefund",
                    lock_key=lock_key,
                    token=lock_token,
                    intent_id=intent_id,
                )
            except Exception:
                logger.exception(
                    "User renewal refund failed; persistent operation lock retained for reconciliation (account=%s)",
                    acc_code,
                )
                await query.answer(
                    "⚠️ تمدید ناموفق بود اما استرداد در دیتابیس ثبت نشد؛ قفل عملیات برای بررسی مدیریت محفوظ مانده است.",
                    show_alert=True,
                )
                return
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            if renew_res.get("dispatched") is False:
                renew_failure = (
                    f"❌ تمدید انجام نشد (درخواست هرگز به پنل ارسال نشد).\n"
                    f"• مبلغ **{price:,} تومان** کامل به کیف پول شما بازگشت داده شد.\n"
                    + wallet_display_lines(wallet_display_for_context(context, user.id))
                )
            else:
                renew_failure = (
                    f"❌ پنل تمدید را رد کرد.\n"
                    f"• مبلغ **{price:,} تومان** به کیف پول بازگشت داده شد.\n"
                    + wallet_display_lines(wallet_display_for_context(context, user.id))
                )
            await query.message.reply_text(
                renew_failure,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=build_back_to_user_keyboard(back_callback="user:services"),
            )
            await query.answer("تمدید ناموفق بود؛ مبلغ بازگشت داده شد.", show_alert=True)
        else:
            logger.error("Ambiguous X-UI renewal response for %s: %r", acc_code, renew_res)
            try:
                database.mark_user_action_intent_for_reconciliation(
                    intent_id, user.id, lock_key, lock_token,
                    f"Ambiguous X-UI renewal response: {renew_res!r}"[:500],
                )
            except Exception:
                logger.exception("Could not mark ambiguous renewal intent for reconciliation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل برای تایید یا رد تمدید کافی نیست؛ مبلغ محفوظ و عملیات قفل شده است.",
                show_alert=True
            )




async def _cleanup_form_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict,
    preserve_message_id: int | None = None,
) -> None:
    """Delete only the transient prompt message owned by the current FSM."""
    prompt_msg_id = state.pop("prompt_msg_id", None)
    if prompt_msg_id is None or str(prompt_msg_id) == str(preserve_message_id):
        return
    chat = getattr(update, "effective_chat", None)
    bot = getattr(context, "bot", None)
    if not chat or not bot:
        logger.warning("Cannot clean end-user form prompt %s: chat or bot unavailable", prompt_msg_id)
        return
    try:
        await bot.delete_message(chat_id=chat.id, message_id=prompt_msg_id)
    except Exception as cleanup_error:
        logger.warning(
            "Could not remove transient end-user form prompt %s: %s",
            prompt_msg_id, cleanup_error,
        )


def _remember_form_prompt(state: dict, query) -> None:
    """Store the ID of the exact message that the form prompt was rendered into."""
    message = getattr(query, "message", None)
    message_id = getattr(message, "message_id", None)
    if message_id is not None:
        state["prompt_msg_id"] = message_id



def _user_fsm_parent(state):
    candidate = str(state.get("return_callback") or "user:services") if isinstance(state, dict) else "user:services"
    if not candidate.startswith("user:") or len(candidate) > 80 or any(ord(ch) < 32 for ch in candidate):
        return "user:services"
    return candidate


def build_fsm_validation_keyboard(role: str = "user", state=None) -> InlineKeyboardMarkup:
    # End-user forms intentionally never expose admin/root navigation callbacks.
    parent = _user_fsm_parent(state)
    rows = [[
        InlineKeyboardButton("⬅️ تلاش مجدد", callback_data="user:retry_form"),
        InlineKeyboardButton("🔎 جستجوی دوباره", callback_data="user:prompt_link"),
        InlineKeyboardButton("❌ انصراف از فرم", callback_data="user:cancel_form"),
    ]]
    if parent != "user:main":
        rows.append([InlineKeyboardButton("↩️ بازگشت", callback_data=parent),
                     InlineKeyboardButton("🏠 خانه", callback_data="user:main")])
    else:
        rows.append([InlineKeyboardButton("🏠 خانه", callback_data="user:main")])
    return InlineKeyboardMarkup(rows)


async def _reply_fsm_validation_error(update, context, state, message: str) -> bool:
    attempts = int(state.get("attempts", 0)) + 1
    state["attempts"] = attempts
    state["ts"] = time.time()
    parent = _user_fsm_parent(state)
    if attempts >= 3:
        context.user_data.pop("user_state", None)
        await update.message.reply_text(
            f"❌ فرم پس از ۳ تلاش ناموفق بسته شد.\n{message}",
            reply_markup=build_back_to_user_keyboard(back_callback=parent),
        )
    else:
        await update.message.reply_text(
            f"⚠️ {message}\nتلاش {attempts} از ۳؛ فرم همچنان فعال است.",
            reply_markup=build_fsm_validation_keyboard("user", state),
        )
    return True


async def _process_user_text_input_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Process end-user text only in the matching bot-scoped form state."""
    user = update.effective_user
    user_state = context.user_data.get("user_state")
    if not user_state:
        return False
    if not isinstance(user_state, dict):
        context.user_data.pop("user_state", None)
        await update.message.reply_text("⛔️ وضعیت فرم معتبر نیست؛ از پورتال کاربری دوباره شروع کنید.",
                                        reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))))
        return True

    active_bot_id = getattr(getattr(context, "bot", None), "id", None)
    state_bot_id = user_state.get("bot_id")
    if state_bot_id is not None and active_bot_id is not None and int(state_bot_id) != int(active_bot_id):
        context.user_data.pop("user_state", None)
        await update.message.reply_text(
            "⛔️ این فرم در بات دیگری آغاز شده است؛ از پورتال همین بات دوباره شروع کنید.",
            reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))),
        )
        return True

    state_actor_id = user_state.get("actor_tg_id")
    if state_actor_id is not None and str(state_actor_id) != str(getattr(user, "id", None)):
        context.user_data.pop("user_state", None)
        await update.message.reply_text(
            "⛔️ این فرم به کاربر دیگری تعلق دارد؛ از پورتال همین حساب دوباره شروع کنید.",
            reply_markup=build_user_portal_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))),
        )
        return True

    parent = _user_fsm_parent(user_state)
    if time.time() - float(user_state.get("ts", 0) or 0) > 60:
        context.user_data.pop("user_state", None)
        await update.message.reply_text(
            "⏱ مهلت زمانی تکمیل این فرم به پایان رسیده است. برای شروع دوباره، فرم را از منو باز کنید.",
            reply_markup=build_back_to_user_keyboard(back_callback=parent),
        )
        return True

    msg_text = (getattr(update.message, "text", None) or "").strip()
    action = user_state.get("action")
    if msg_text.lower() in ("cancel", "انصراف", "لغو"):
        context.user_data.pop("user_state", None)
        await update.message.reply_text(
            "❌ عملیات لغو شد.",
            reply_markup=build_back_to_user_keyboard(back_callback=parent),
        )
        return True

    if action == "awaiting_link_code":
        from account_link_service import SUPPORT_NOTICE
        import access_ui

        chat = getattr(update, "effective_chat", None)
        context.user_data.pop("user_state", None)
        if (getattr(chat, "type", None) != "private" or getattr(chat, "id", None) != user.id
                or user_state.get("actor_tg_id") != user.id
                or not active_bot_id or user_state.get("bot_id") != active_bot_id):
            await update.message.reply_text(
                SUPPORT_NOTICE, reply_markup=build_back_to_user_keyboard(back_callback=parent),
            )
            return True
        page = access_ui.show_link_candidates(
            {"actor_tg_id": user.id, "bot_id": active_bot_id, "chat_type": chat.type, "chat_id": chat.id},
            msg_text, persona="user", parent_callback=parent,
        )
        await update.message.reply_text(page.text, reply_markup=page.reply_markup, parse_mode="HTML")
        return True

    # Search, deposit and sub-profile state names are not implicitly accepted here.
    # They must be routed by their owning handler; an unknown/foreign state exits home.
    context.user_data.pop("user_state", None)
    await update.message.reply_text(
        "⛔️ مرحله فرم دیگر معتبر نیست؛ از پورتال کاربری دوباره شروع کنید.",
        reply_markup=build_back_to_user_keyboard(back_callback="user:main"),
    )
    return True


async def process_user_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Process end-user FSM input, cleaning the exact prompt only on success or exit."""
    state = context.user_data.get("user_state")
    attempts_before = state.get("attempts", 0) if isinstance(state, dict) else 0
    result = await _process_user_text_input_impl(update, context)
    if isinstance(state, dict):
        state_is_active = context.user_data.get("user_state") is state
        accepted_input = result is True and state.get("attempts", 0) == attempts_before
        if not state_is_active or accepted_input:
            await _cleanup_form_prompt(update, context, state)
    return result

