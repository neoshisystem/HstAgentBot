"""
rep_panel.py - Representative Interactive Dashboard for HstAgentBot
Provides a 100% inline keyboard-driven interface for Representatives:
1. [🆕 صدور اکانت جدید]
2. [📋 سرویس‌های تحت پوشش (صفحه‌بندی)]
3. [جستجوی سرویس]
4. [کیف پول مالی]
5. [رزروهای من]
6. [تعرفهٔ همکاری] & [📊 آمار کلی]
"""

import logging
import asyncio
import os
import sqlite3
import sys
import time
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import database
from v52_ui_policy import available_menu_rows
import message_edit
import nlp_matcher
import profile_360
import finance_manager
from xui_result import XUIResult, classify_xui_result

from server_integrations import load_integration
xui_manager = load_integration("xui_manager")

logger = logging.getLogger("RepPanel")


def _v52_ui_enabled() -> bool:
    return database.v52_feature_available()


_LEGACY_ISSUE_CLOSED = (
    "صدور از مسیر قدیمی بسته شده است؛ خرید نماینده اکنون از فروشگاه v5.2 با "
    "قیمت زنجیره‌ای و بدهی هر لبه انجام می‌شود. هیچ برداشتی انجام نشد."
)


def _legacy_issue_closed() -> bool:
    from legacy_rep_issuance import legacy_issuance_allowed
    return not legacy_issuance_allowed()



async def _dispatch_v52_from_rep(update, context, rep):
    from rep_bot import _dispatch_v52_callback
    return await _dispatch_v52_callback(update, context, role="rep", rep=rep)



def _build_account_keyboard(account_code: str, user_id: int, **kwargs):
    """Build representative account cards from persisted account renewal policies."""
    modes = database.get_account_renewal_modes(account_code, user_id)
    return nlp_matcher.build_account_keyboard(
        account_code,
        on_first_connect=modes["first_connect_mode"],
        rollover_enabled=modes["rollover_enabled"],
        **kwargs,
    )


def _base_role_for(update) -> str:
    """Resolve the actor's permanent role, for persona-switch affordances only."""
    user, chat = getattr(update, "effective_user", None), getattr(update, "effective_chat", None)
    if user is None or chat is None:
        return "rep"
    try:
        role, _ = database.get_user_role(
            user.id, chat.id,
            update.effective_message.message_thread_id if update.effective_message else None,
        )
    except Exception:
        return "rep"
    return str(role or "rep")


def _persona_switch_rows(base_role: str | None) -> list[list[InlineKeyboardButton]]:
    """Rows that let the actor leave the representative view.

    A super-admin parked in the representative workspace must always see the way
    back to global management; a representative only ever needs the user portal.
    """
    rows = []
    if str(base_role or "").strip().lower() == "super_admin":
        rows.append([InlineKeyboardButton("👑 بازگشت به مدیریت کل", callback_data="v52:persona:admin")])
    rows.append([InlineKeyboardButton("👤 ورود به پورتال کاربری", callback_data="v52:persona:user")])
    return rows


def build_rep_main_keyboard(base_role: str | None = None, *, enforce_readiness: bool = False) -> InlineKeyboardMarkup:
    """Build the representative workspace with v5.2 sales, profiles and support."""
    if enforce_readiness or _v52_ui_enabled():
        rows = [
            [InlineKeyboardButton("🆕 صدور سرویس", callback_data="v52:service")],
            [InlineKeyboardButton("📋 سرویس‌های تحت پوشش", callback_data="rep:acc_list:all:1")],
            *([[InlineKeyboardButton("صدور برای مشتری", callback_data="v52:ri")]]
              if str(base_role or "").lower() != "super_admin" else []),
            [InlineKeyboardButton("👤 پروفایل‌ها", callback_data="v52:profiles"),
             InlineKeyboardButton("فروشگاه کالا", callback_data="v52:shop")],
            [InlineKeyboardButton("سفارش‌های فروش", callback_data="v52:salesorders"),
             InlineKeyboardButton("پشتیبانی", callback_data="v52:tickets")],
            [InlineKeyboardButton("دامنه‌ها", callback_data="v52:domains")],
            # --- بخش‌های عملیاتی: ادغام‌شده با منوی قدیمی (نه حذف‌شده) ---
            [InlineKeyboardButton("🔍 جستجو و استعلام اکانت", callback_data="rep:prompt_search"),
             InlineKeyboardButton("💰 کیف پول و صورت‌حساب", callback_data="rep:wallet")],
            [InlineKeyboardButton("رزروها", callback_data="rep:reserves"),
             InlineKeyboardButton("آمار سرویس", callback_data="rep:stats")],
            [InlineKeyboardButton("👥 کاربران و نمایندگان", callback_data="rep:my_network")],
            [InlineKeyboardButton("🏷 تعرفه‌های همکاری", callback_data="rep:pricing")],
        ]
        rows.extend(_persona_switch_rows(base_role))
        return InlineKeyboardMarkup(available_menu_rows(rows, persona="rep"))
    rows = [
        [InlineKeyboardButton("🆕 صدور اکانت جدید", callback_data="rep:new_acc_plans"),
         InlineKeyboardButton("📋 سرویس‌های تحت پوشش", callback_data="rep:acc_list:all:1")],
        [InlineKeyboardButton("🔍 جستجو و استعلام اکانت", callback_data="rep:prompt_search"),
         InlineKeyboardButton("💰 کیف پول و صورت‌حساب", callback_data="rep:wallet")],
        [InlineKeyboardButton("⏳ صف بسته‌های رزرو من", callback_data="rep:reserves"),
         InlineKeyboardButton("📊 آمار کلی اکانت‌ها", callback_data="rep:stats")],
        [InlineKeyboardButton("👥 کاربران و زیرنماینده‌های من", callback_data="rep:my_network")],
        [InlineKeyboardButton("🏷 تعرفه‌های همکاری", callback_data="rep:pricing")],
    ]
    rows.extend(_persona_switch_rows(base_role))
    return InlineKeyboardMarkup(rows)

def build_back_to_rep_keyboard(extra_buttons=None, back_callback="rep:main") -> InlineKeyboardMarkup:
    """Builds two-tier navigation back button returning to previous step or representative dashboard."""
    buttons = []
    if extra_buttons:
        for row in extra_buttons:
            buttons.append(row)
    if back_callback and back_callback != "rep:main":
        buttons.append([
            InlineKeyboardButton("↩️ بازگشت به مرحله قبل", callback_data=back_callback),
            InlineKeyboardButton("🏠 منوی اصلی نماینده", callback_data="rep:main")
        ])
    else:
        buttons.append([InlineKeyboardButton("🏠 بازگشت به پیشخوان نماینده", callback_data="rep:main")])
    return InlineKeyboardMarkup(buttons)


async def show_rep_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE, rep: dict, edit_message=False):
    """Renders or edits the representative interactive dashboard."""
    user = update.effective_user
    summary = database.get_rep_financial_summary(rep["id"])
    _, account_count, _ = database.get_rep_accounts_paginated(rep["id"], "all", 1, 1)
    credit_limit = database.get_rep_credit_limit(rep["id"])
    limit_text = f"{credit_limit:,} تومان" if credit_limit > 0 else "نامحدود"
    status_text = "🟢 فعال" if rep.get("is_active", 1) else "🔴 معلق"

    text = (
        f"🤖 **پیشخوان مدیریت نمایندگی: {rep['name']}**\n\n"
        f"• وضعیت پنل: **{status_text}**\n"
        f"• مانده بدهی جاری: **{summary['balance_toman']:,} تومان**\n"
        f"• سقف اعتبار مجاز: **{limit_text}**\n"
        f"• تعداد اکانت‌های تحت پوشش: **{account_count} حساب**\n\n"
        "👇 لطفاً یکی از گزینه‌های زیر را انتخاب فرمایید:"
    )
    keyboard = build_rep_main_keyboard(base_role=_base_role_for(update), enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness")))

    if edit_message and update.callback_query:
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


async def _show_rep_network(update: Update, context: ContextTypes.DEFAULT_TYPE, rep: dict):
    """The representative's own downstream tree: customers and sub-resellers.

    Scoped strictly to ``parent_rep_id = this rep`` and to customers whose
    ``assigned_rep_id`` is this rep, so a representative can never enumerate a
    peer's book. Every row opens that person's 360-degree profile, which carries
    the scoped read-only view.
    """
    query = update.callback_query
    try:
        rep_id = int(rep.get("id") or 0)
    except (TypeError, ValueError):
        rep_id = 0
    customers, children = [], []
    if rep_id > 0:
        try:
            with database.get_db() as conn:
                customers = conn.execute(
                    "SELECT telegram_id, full_name, username FROM bot_users "
                    "WHERE assigned_rep_id=? ORDER BY id DESC LIMIT 25", (rep_id,),
                ).fetchall()
                children = conn.execute(
                    "SELECT id, name, rep_code, tier, telegram_id FROM representatives "
                    "WHERE parent_rep_id=? AND deleted_at IS NULL ORDER BY id LIMIT 25",
                    (rep_id,),
                ).fetchall()
        except Exception:
            logger.debug("Representative network query failed", exc_info=True)

    from rep_admin_ui import sub_rep_status
    status, eligible = sub_rep_status(rep_id)
    lines = ["👥 **کاربران و زیرنماینده‌های من:**", status, ""]
    lines.append(f"🧑‍💼 **زیرنماینده‌های مستقیم در این صفحه ({len(children)}):**")
    rows: list[list[InlineKeyboardButton]] = []
    if children:
        for child in children:
            lines.append(f"   • {child['name']} (`{child['rep_code']}`) | {child['tier']}")
            # A sub-representative opens through their own 360-degree profile, which
            # enforces the same bottom-up rule as any other person. The root-only
            # ``admin:rep_detail:`` button answered «دسترسی مجاز نیست» to the very
            # representative whose own tree it was listing.
            label = f"🧑‍💼 {str(child['name'] or child['id'])[:26]}"
            if child["telegram_id"]:
                rows.append([InlineKeyboardButton(
                    label, callback_data=profile_360.profile_callback(
                        "view", int(child["telegram_id"]), "repnet", str(rep_id)))])
            else:
                lines.append("     (بدون شناسه تلگرام ثبت‌شده؛ پروفایل قابل باز شدن نیست)")
    else:
        lines.append("   • زیرنماینده‌ای ثبت نشده است.")
    lines.append("")
    lines.append(f"👤 **کاربران زیرمجموعه ({len(customers)}):**")
    if customers:
        for customer in customers:
            lines.append(f"   • {customer['full_name'] or '—'} (`{int(customer['telegram_id'])}`)")
            rows.append([InlineKeyboardButton(
                f"👤 {str(customer['full_name'] or customer['telegram_id'])[:26]}",
                callback_data=profile_360.profile_callback(
                    "view", int(customer["telegram_id"]), "repnet", str(rep_id)))])
    else:
        lines.append("   • کاربری ثبت نشده است.")
    if eligible:
        rows.append([InlineKeyboardButton("ساخت زیرنماینده",callback_data=f"v52:repnew:{rep_id}")])
    rows.append([InlineKeyboardButton("🔙 بازگشت به پیشخوان نماینده", callback_data="rep:main")])
    await message_edit.render_page(
        query, text="\n".join(lines), parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(rows))
    await query.answer()


async def handle_rep_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE, rep: dict):
    """Routes and handles all representative inline callbacks (data starting with rep:)."""
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    thread_id = update.effective_message.message_thread_id if update.effective_message else None

    from rep_bot import _v52_guard_rep_issue_callback
    if await _v52_guard_rep_issue_callback(update, context):
        return
    data = query.data or ""
    if data.startswith("v52:"):
        if data == "v52:subreps:1":
            data = "v52:subreps:" + str(int(rep.get("id") or 0))
            query.data = data
        await _dispatch_v52_from_rep(update, context, rep)
        return
    parts = data.split(":")
    action = parts[1] if len(parts)>1 else "main"
    sub_action = parts[2] if len(parts) > 2 else ""
    if action in {"reg_settings", "reg_mode", "reg_toggle_approval", "pending_reg",
                  "reg_approve", "reg_reject", "reg_approve_all"}:
        from rep_bot import _handle_registration_admin
        await _handle_registration_admin(
            update, context, scope="rep", action=action, sub_action=sub_action)
        return
    if action=="cancel_form":
        state=context.user_data.pop("rep_state",None) or {}
        await _cleanup_form_prompt(
            update, context, state,
            preserve_message_id=getattr(getattr(query, "message", None), "message_id", None),
        )
        parent=state.get("return_callback") or "rep:main"
        if not isinstance(parent,str) or not parent.startswith("rep:") or parent in ("rep:cancel_form","rep:retry_form"): parent="rep:main"
        query.data=parent
        await handle_rep_callbacks(update,context,rep)
        return
    if action=="retry_form":
        await query.answer("فرم فعال است؛ مقدار را دوباره ارسال کنید.")
        return
    context.user_data.pop("rep_state",None)

    # 1. Main Dashboard
    if action == "main":
        await show_rep_dashboard(update, context, rep, edit_message=True)
        await query.answer("پیشخوان نماینده")
        return

    # 1.1 My network: downstream customers and sub-resellers
    if action == "my_network":
        await _show_rep_network(update, context, rep)
        return

    # 2. New Account: Plan Selection
    elif action == "new_acc_plans":
        import pricing_service
        if _legacy_issue_closed():
            keyboard = build_back_to_rep_keyboard([[InlineKeyboardButton(
                "صدور سرویس", callback_data="v52:service")]])
            await query.edit_message_text(_LEGACY_ISSUE_CLOSED, reply_markup=keyboard)
            await query.answer("مسیر قدیمی بسته است", show_alert=True)
            return
        if len(parts) > 2 and parts[2].isdigit():
            context.user_data["rep_issue_customer_tg_id"] = int(parts[2])
        show_all = len(parts) > 2 and parts[2] == "all"
        # The plan list still comes from this module's own accessor; the v5.2 layer
        # only adds the category grouping and the representative's own wholesale
        # price, which depends on their tier. A database that predates the catalogue
        # (or a partially provisioned one) degrades to one flat, list-priced group.
        plans = database.get_pricing_plans(active_only=True)
        priced = {}
        try:
            with database.get_db() as conn:
                groups = pricing_service.group_plans_by_category(conn, plans)
                for group in groups:
                    for plan in group["plans"]:
                        priced[plan["plan_code"]] = pricing_service.resolve_effective_plan_price(
                            plan["plan_code"], rep_id=rep["id"], conn=conn)
        except (pricing_service.PricingError, sqlite3.OperationalError):
            groups = [{"category": None, "plans": plans}]
            priced = {}
        lines = [
            "🆕 **صدور اکانت جدید از استخر آزاد:**\n",
        ]
        if show_all or len(groups) <= 1:
            lines.append("پلن مورد نظر خود را جهت تخصیص انتخاب فرمایید:\n")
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
            for plan in group["plans"]:
                resolved = priced.get(plan["plan_code"])
                amount = int(resolved["effective_price"]) if resolved else int(
                    plan.get("rep_price") or 0)
                label = f"{plan['name']} ({amount:,} ت)"
                if resolved and resolved["effective_price"] != resolved["base_price"]:
                    label = f"✨ {plan['name']} ({amount:,} ت)"
                extra_btns.append([InlineKeyboardButton(
                    label,
                    callback_data=f"rep:new_plan_chosen:{plan['plan_code']}"
                )])
        if len(groups) > 1 and not show_all:
            extra_btns.append([InlineKeyboardButton(
                "📦 همه بسته‌ها", callback_data="rep:new_acc_plans:all")])

        keyboard = build_back_to_rep_keyboard(extra_btns)
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("انتخاب پلن")

    # 2.1 Plan chosen: Ask customer name
    elif action == "new_plan_chosen":
        import pricing_service
        if _legacy_issue_closed():
            await query.answer(_LEGACY_ISSUE_CLOSED, show_alert=True)
            return
        plan_code = parts[2] if len(parts) > 2 else "20gb_30d"
        plan = database.get_plan(plan_code)
        if not plan or not plan.get("is_active", 1):
            await query.answer("❌ پلن یافت نشد یا غیرفعال است.", show_alert=True)
            return
        try:
            resolved = pricing_service.resolve_effective_plan_price(
                plan["plan_code"], rep_id=rep["id"])
            intent_id = database.create_rep_action_intent(
                rep_id=rep["id"], actor_tg_id=user.id,
                plan_code=plan["plan_code"], plan_name=plan["name"],
                gb=plan["gb"], days=plan["days"], amount=resolved["effective_price"],
            )
            customer_tg_id = context.user_data.get("rep_issue_customer_tg_id")
            if customer_tg_id:
                from legacy_rep_issuance import resolve_customer, set_intent_customer
                with database.get_db() as conn:
                    resolved_customer, customer_name = resolve_customer(
                        conn, rep["id"], str(customer_tg_id))
                    set_intent_customer(conn, intent_id, rep["id"], user.id, resolved_customer)
                if customer_name:
                    database.set_rep_action_intent_customer_name(
                        intent_id, rep["id"], user.id, customer_name)
        except ValueError as exc:
            await query.answer(f"⛔️ ایجاد درخواست صدور ممکن نشد: {exc}", show_alert=True)
            return

        context.user_data["rep_state"] = {
            "action": "awaiting_new_acc_name",
            "intent_id": intent_id,
            "rep_id": rep["id"],
            "ts": time.time(),
            "return_callback": "rep:new_acc_plans",
        }
        extra_btns = [[InlineKeyboardButton(
            "⏩ بدون نام / رد کردن",
            callback_data=f"rep:issue_acc_direct:{intent_id}:noname"
        )]]
        keyboard = build_back_to_rep_keyboard(extra_btns)
        price_note = f"• هزینه پلن: **{resolved['effective_price']:,} تومان**"
        if resolved["effective_price"] != resolved["base_price"]:
            price_note += (
                f"\n• قیمت پایه همین تعرفه: {resolved['base_price']:,} تومان "
                f"(قیمت سطح «{resolved['tier_title_fa'] or resolved['tier_key']}» اعمال شد)"
            )
        msg = (
            f"👤 **ثبت نام مشتری برای پلن {plan['name']}:**\n\n"
            f"{price_note}\n\n"
            "لطفاً **نام مشتری**، یا «نام | شناسه تلگرام» مشتری منتسب، یا @username او را ارسال کنید؛ یا دکمه «بدون نام / رد کردن» را بزنید:\n"
            "این درخواست تا ۱۵ دقیقه معتبر است و فقط یک بار قابل اجراست."
        )
        await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        _remember_form_prompt(context.user_data["rep_state"], query)
        await query.answer()

    # 2.2 Issue account using one durable representative action intent.
    elif action == "issue_acc_direct":
        intent_id = parts[2] if len(parts) > 2 else ""
        intent = database.get_rep_action_intent(intent_id, rep["id"], user.id)
        if (
            not intent or intent["action_type"] != "issue"
            or intent["status"] != "pending"
            or float(intent["expires_at"]) <= time.time()
        ):
            await query.answer(
                "⛔️ درخواست صدور منقضی شده، قبلاً استفاده شده یا متعلق به شما نیست؛ از منوی صدور دوباره شروع کنید.",
                show_alert=True
            )
            return

        try:
            started = database.begin_rep_action_intent(intent_id, rep["id"], user.id)
        except ValueError as exc:
            await query.answer(f"⛔️ ثبت مالی صدور انجام نشد: {exc}", show_alert=True)
            return
        except Exception:
            logger.exception("Could not claim representative issuance intent %s", intent_id)
            await query.answer("❌ شروع صدور انجام نشد؛ درخواست جدیدی از منوی صدور ایجاد کنید.", show_alert=True)
            return

        if started["status"] != "started":
            messages = {
                "not_found": "⛔️ درخواست صدور معتبر نیست یا متعلق به شما نیست.",
                "already_processed": "⛔️ این درخواست قبلاً اجرا یا برای تطبیق ثبت شده است؛ بدهی مجدد ایجاد نمی‌شود.",
                "expired": "⌛️ درخواست صدور منقضی شده است؛ منوی صدور را دوباره باز کنید.",
                "plan_changed": "⚠️ تعرفه از زمان نمایش منو تغییر کرده است؛ منوی صدور را تازه کنید.",
                "busy": "⏳ این درخواست در حال پردازش است؛ از اجرای مجدد خودداری کنید.",
                "rep_inactive": "⛔️ نمایندگی فعال نیست یا حذف شده است؛ هیچ برداشتی انجام نشد.",
            }
            await query.answer(messages.get(started["status"], "❌ درخواست صدور قابل اجرا نیست."), show_alert=True)
            return

        intent = started["intent"]
        amount = int(intent["amount"])
        gb = float(intent["gb"])
        days = int(intent["days"])
        cust_name = str(intent.get("customer_name") or "")
        lock_key = started["lock_key"]
        lock_token = started["lock_token"]
        new_bal = started["new_balance"]
        scope_for_alloc = rep.get("scope_filter") or "all"

        try:
            from legacy_rep_issuance import issue
            alloc_res = await issue(user, context, intent_id=intent_id, rep_id=rep['id'],
                                    gb=gb, days=days, comment=cust_name, plan_code=intent['plan_code'])
        except Exception:
            logger.exception("Representative allocation outcome is unknown for rep %s", rep["id"])
            try:
                database.mark_rep_action_intent_for_reconciliation(
                    intent_id, rep["id"], user.id, lock_key, lock_token,
                    "X-UI allocation raised an exception; external result must be reconciled",
                )
            except Exception:
                logger.exception("Could not mark representative issuance intent for reconciliation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل نامشخص است؛ پیش‌پرداخت محفوظ و درخواست برای تطبیق مدیریتی قفل شده است.",
                show_alert=True
            )
            return

        if classify_xui_result(alloc_res) == XUIResult.SUCCESS:
            email = alloc_res.get("email")
            if not email:
                try:
                    database.mark_rep_action_intent_for_reconciliation(
                        intent_id, rep["id"], user.id, lock_key, lock_token,
                        "X-UI reported success without an account email",
                    )
                except Exception:
                    logger.exception("Could not mark incomplete representative allocation result (%s)", intent_id)
                await query.answer("⚠️ پنل موفقیت را گزارش کرد اما شناسه اکانت ناقص است؛ پیش‌پرداخت محفوظ و قفل شد.", show_alert=True)
                return

            sub_id = alloc_res.get("sub_id")
            try:
                code = alloc_res.get("account_code") or xui_manager.extract_account_identifier(email) or email
                if not alloc_res.get("account_id"):
                    database.upsert_account_record(
                    rep_id=rep["id"], email=email, account_code=code,
                    customer_name=cust_name, sub_id=sub_id, enable=1,
                    total_gb=gb, expiry_time=alloc_res.get("data", {}).get("expiry_time", 0),
                    owner_tg_id=intent.get("customer_tg_id") or user.id,
                    panel_id=alloc_res.get("panel_id"),
                )
            except Exception:
                logger.exception("X-UI allocated %s but local persistence failed", email)
                try:
                    database.mark_rep_action_intent_for_reconciliation(
                        intent_id, rep["id"], user.id, lock_key, lock_token,
                        f"X-UI created account {email}, but local persistence failed",
                    )
                except Exception:
                    logger.exception("Could not mark local account persistence failure (%s)", intent_id)
                await query.answer(
                    "⚠️ اکانت در پنل ایجاد شد اما ثبت محلی کامل نشد؛ پیش‌پرداخت محفوظ و قفل تطبیق حفظ شد.",
                    show_alert=True
                )
                return

            try:
                database.complete_rep_action_intent(
                    intent_id, rep["id"], user.id, lock_key, lock_token, code, email
                )
            except Exception:
                logger.exception("Could not finalize successful representative intent %s", intent_id)
                try:
                    database.mark_rep_action_intent_for_reconciliation(
                        intent_id, rep["id"], user.id, lock_key, lock_token,
                        f"Account {email} exists in panel and local database, but intent finalization failed",
                    )
                except Exception:
                    logger.exception("Could not mark representative intent finalization failure (%s)", intent_id)
                await query.answer(
                    "⚠️ اکانت ثبت شد اما نهایی‌سازی مالی کامل نشد؛ قفل برای تطبیق مدیریتی حفظ شده است.",
                    show_alert=True
                )
                return

            deliv_text = alloc_res.get("deliverable", "")
            if alloc_res.get('account_id'):
                from telegram.helpers import escape_markdown
                deliv_text = escape_markdown(deliv_text, version=1)
            customer_tg_id = intent.get("customer_tg_id")
            if customer_tg_id and int(customer_tg_id) != user.id:
                # SVC-04: config goes to the customer owner; the rep gets a
                # receipt without the customer's private config.
                delivered = True
                try:
                    await context.bot.send_message(
                        chat_id=int(customer_tg_id), text=deliv_text,
                        parse_mode=ParseMode.MARKDOWN)
                except Exception:
                    delivered = False
                    logger.exception("Customer delivery failed for intent %s", intent_id)
                receipt_text = (
                    f"✅ اکانت برای مشتری صادر شد و مالک آن مشتری است.\n"
                    f"🧾 **فاکتور:** `{amount:,} تومان` | **مانده بدهی جدید:** `{new_bal:,} تومان`\n"
                    + ("کانفیگ برای مشتری ارسال شد." if delivered else
                       "ارسال مستقیم کانفیگ ناموفق بود؛ مشتری از بخش سرویس‌های من به آن دسترسی دارد.")
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except BadRequest:
                    pass
                await query.message.reply_text(receipt_text, parse_mode=ParseMode.MARKDOWN)
                await query.answer("✅ اکانت جدید با موفقیت صادر شد.")
                return
            deliv_text += (
                f"\n\n🧾 **فاکتور:** `{amount:,} تومان`"
                f" | **مانده بدهی جدید:** `{new_bal:,} تومان`"
            )
            keyboard = _build_account_keyboard(
                code, user.id, is_enabled=True, role="rep"
            )
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            await query.message.reply_text(
                deliv_text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard
            )
            await query.answer("✅ اکانت جدید با موفقیت صادر شد.")
        elif classify_xui_result(alloc_res) == XUIResult.FAILURE:
            try:
                new_balance = database.refund_rep_action_intent(
                    intent_id, rep["id"], user.id, lock_key, lock_token,
                    actor_name=user.full_name or "Representative",
                )
            except Exception:
                logger.exception("Representative issuance refund failed; lock retained (%s)", intent_id)
                await query.answer(
                    "⚠️ صدور ناموفق بود اما استرداد ثبت نشد؛ قفل برای تطبیق مدیریتی محفوظ مانده است.",
                    show_alert=True
                )
                return
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            await query.answer(
                f"❌ پنل صدور را رد کرد؛ پیش‌پرداخت {amount:,} تومان مسترد شد. مانده بدهی: {new_balance:,} تومان.",
                show_alert=True
            )
        else:
            try:
                database.mark_rep_action_intent_for_reconciliation(
                    intent_id, rep["id"], user.id, lock_key, lock_token,
                    f"Ambiguous X-UI allocation response: {alloc_res!r}"[:500],
                )
            except Exception:
                logger.exception("Could not mark ambiguous representative allocation (%s)", intent_id)
            await query.answer(
                "⚠️ پاسخ پنل مبهم است؛ پیش‌پرداخت محفوظ و قفل برای تطبیق مدیریتی حفظ شد.",
                show_alert=True
            )

    # 3. Paginated Accounts List
    elif action == "acc_list":
        filter_type = parts[2] if len(parts) > 2 else "all"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1

        if chat.type != "private" or chat.id != user.id:
            await query.answer("فهرست سرویس را در گفت‌وگوی خصوصی باز کنید.", show_alert=True)
            return
        from rep_bot import _v52_actor_context
        ctx = _v52_actor_context(update, context, "rep", rep)
        if filter_type not in {"personal", "all", "active", "critical", "inactive", "any", "reserved"} or not ctx["bot_id"]:
            await query.answer("فهرست را دوباره باز کنید.", show_alert=True)
            return
        from registration_service import registration_tenant
        with database.get_db() as conn:
            if registration_tenant(conn, ctx["bot_id"]) not in (None, rep["id"]):
                raise PermissionError("دامنهٔ نمایندگی معتبر نیست.")
        personal = database.get_user_accounts(user.id, ctx["bot_id"])
        mine = filter_type == "personal"

        from account_card_service import service_filter, SERVICE_FILTERS
        selected = parts[4] if mine and len(parts)>4 else filter_type
        if selected not in SERVICE_FILTERS:
            selected = "active"
        def route(key,n):
            if mine:
                return f"rep:acc_list:personal:{n}" + ("" if key == "active" else ":"+key)
            return f"rep:acc_list:{'all' if key == 'active' else key}:{n}"
        customers, customer_count, chunks = database.get_rep_accounts_paginated(
            rep["id"], page_size=100, exclude_owner=user.id)
        if not mine:
            for chunk in range(2,chunks+1):
                customers.extend(database.get_rep_accounts_paginated(
                    rep["id"],page=chunk,page_size=100,exclude_owner=user.id)[0])
        accs, filters = service_filter(personal if mine else customers, selected, route)
        total = len(accs)
        total_pages = max(1,(total+9)//10)
        page = max(1,min(page,total_pages))
        accs = accs[(page-1)*10:page*10]
        category = "سرویس‌های شخصی" if mine else "سرویس‌های مشتریان"
        from account_card_service import reservation_page, reservation_button, send_service_list
        if filter_type == "reserved":
            from rep_bot import _send_v52_page
            return await _send_v52_page(query, reservation_page(ctx, "r", page), ctx=ctx)

        lines = [
            f"📋 **{category} ({total} اکانت - صفحه {page} از {total_pages}):**\n",
            ("برای مدیریت، سرویس را انتخاب کنید.\n" if accs else
             "در این فیلتر سرویسی پیدا نشد.\n" if filter_type != "all" or customer_count else
             "فعلاً سرویسی تحت پوشش این نمایندگی نیست.\n")
        ]

        acc_buttons = [
            [InlineKeyboardButton(f"👤 سرویس‌های شخصی ({len(personal)})", callback_data="rep:acc_list:personal:1")],
            [InlineKeyboardButton(f"👥 سرویس‌های مشتریان ({customer_count})", callback_data="rep:acc_list:all:1")],
        ]
        acc_buttons.extend(filters)
        desk = "personal" if mine else "all"
        acc_buttons.append([InlineKeyboardButton("🔎 جستجوی سرویس", callback_data=f"v52:svcq:{desk}:{selected}:{page}")])
        row = []
        for a in accs:
            c_name = f" ({a['customer_name']})" if a.get("customer_name") else ""
            status_dot = a["service_badge"]
            from account_card_service import remember_parent
            from rep_bot import _v52_actor_context
            surface = filter_type
            remember_parent(_v52_actor_context(update, context, "rep", rep), a["id"],
                            route(selected,page))
            acc_buttons.append([InlineKeyboardButton(f"{status_dot} {a['account_code']}{c_name}"[:28],
                                                     callback_data=f"v52:account:{int(a['id'])}:summary")])
        if row:
            acc_buttons.append(row)

        acc_buttons.append([reservation_button(ctx, desk if selected=="active" else desk+"_"+selected, page)])
        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=route(selected,page-1)))
        if page < total_pages:
            nav_row.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=route(selected,page+1)))
        if nav_row:
            acc_buttons.append(nav_row)

        if chat.type == "private" and chat.id == user.id:
            acc_buttons.append([InlineKeyboardButton("👤 پورتال کاربری · خریدهای شخصی", callback_data="v52:persona:user")])
        keyboard = build_back_to_rep_keyboard(acc_buttons)
        await send_service_list(query, ctx, accs, lines, keyboard)

    # 3.1 View Specific Account Card
    elif action == "view_acc":
        requested_code = parts[2] if len(parts) > 2 else ""
        if chat.type != "private" or chat.id != user.id:
            await query.answer("مشاهدهٔ سرویس در محدوده ثبت‌شده فقط در گفت‌وگوی خصوصی مجاز است.", show_alert=True)
            return
        import account_card_service
        import admin_panel
        from rep_bot import _v52_actor_context, _send_v52_page
        with database.get_db() as conn:
            matches = conn.execute("SELECT id FROM accounts WHERE rep_id=? AND deleted_at IS NULL "
                                   "AND account_code=? COLLATE NOCASE LIMIT 2",
                                   (rep["id"], requested_code)).fetchall()
        if len(matches) != 1:
            await query.answer("سرویس را از محدوده ثبت‌شده و فهرست فعلی انتخاب کنید.", show_alert=True)
            return
        try:
            card = await account_card_service.build_account_card(
                _v52_actor_context(update, context, "rep", rep), matches[0][0],
                adapter_factory=admin_panel._get_admin_panel_adapter_factory(context),
                parent_callback="rep:acc_list:all:1")
            await _send_v52_page(query, card, ctx=_v52_actor_context(update, context, "rep", rep),
                                 account_id=matches[0][0], service=True)
        except (PermissionError, ValueError, account_card_service.AccountCardError):
            await query.answer("کارت سرویس در این گفتگو در دسترس نیست.", show_alert=True)

    # 4. Search Account Prompt
    elif action == "prompt_search":
        context.user_data["rep_state"] = {
            "action": "awaiting_search_query",
            "rep_id": rep["id"],
            "ts": time.time(),
            "return_callback": "rep:main",
        }
        keyboard = build_back_to_rep_keyboard()
        msg = (
            "🔍 **جستجو و استعلام اکانت:**\n\n"
            "لطفاً کد ۴ رقمی اکانت، نام مشتری یا ایمیل آن را ارسال فرمایید:"
        )
        await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        _remember_form_prompt(context.user_data["rep_state"], query)
        await query.answer()

    # 5. Wallet & Financial View
    elif action in ("wallet", "finance"):
        from financial_service import wallet_display_for_context, wallet_display_lines

        wallet = wallet_display_for_context(context, user.id)
        summary = database.get_rep_financial_summary(rep["id"])
        credit_limit = database.get_rep_credit_limit(rep["id"])
        limit_text = f"{credit_limit:,} تومان" if credit_limit > 0 else "نامحدود"
        recent_tx = database.get_recent_ledger_entries(rep_id=rep["id"], limit=5)

        lines = [
            f"💰 **کیف پول و تراز مالی: {rep['name']}**\n",
            wallet_display_lines(wallet),
            f"• **مانده بدهی جاری:** **{summary['balance_toman']:,} تومان**\n",
            f"• **سقف اعتبار مجاز:** **{limit_text}**\n",
            f"• مجموع فاکتورهای صادره: `{summary['total_debits']:,} تومان`\n",
            f"• مجموع تسویه‌حساب‌های تاییدشده: `{summary['total_credits']:,} تومان`\n",
            f"• مبنای افتتاحیهٔ بدهی: `{summary.get('opening_debt', 0):,} تومان`\n",
            f"• سایر کاهش‌های بدهی: `{summary.get('other_edge_credits', 0):,} تومان`\n",
            "\n🕒 **۵ تراکنش مالی اخیر شما:**"
        ]
        if not recent_tx:
            lines.append("• تراکنشی ثبت نشده است.")
        else:
            for tx in recent_tx:
                sign = finance_manager.ledger_entry_label(tx)
                lines.append(f"• {sign} `{tx['created_at'][:16]}`: **{tx['amount']:,} ت** ({tx['description']})")

        extra_btns = [
            [
                InlineKeyboardButton("📤 ثبت فیش واریزی / تسویه", callback_data="rep_deposit_start"),
                InlineKeyboardButton("📑 تاریخچه فیش‌های من", callback_data="rep:receipts_history")
            ]
        ]
        from settlement_service import current_edge
        try:
            with database.get_db() as conn:
                edge_id = current_edge(conn, rep["id"])["edge_id"]
            extra_btns[0][0] = InlineKeyboardButton("📤 تسویهٔ بدهی و ثبت رسید", callback_data=f"v52:settle:{edge_id}")
        except ValueError:
            extra_btns[0].pop(0)
        keyboard = build_back_to_rep_keyboard(extra_btns)
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("کیف پول و مالی")

    # 5.1 Receipts History
    elif action == "receipts_history":
        rcps = database.get_rep_receipts(rep["id"], limit=10)
        lines = ["📑 **تاریخچه فیش‌های واریزی ارسالی شما:**\n"]
        if not rcps:
            lines.append("• تاکنون فیش واریزی ثبت نکرده‌اید.")
        else:
            for r in rcps:
                status_icon = "⏳ در انتظار" if r["status"] == "pending" else ("✅ تایید شده" if r["status"] == "approved" else "❌ رد شده")
                lines.append(
                    f"• `{r['tracking_code']}` | **{r['amount_toman']:,} ت** | {status_icon}\n"
                    f"  ثبت: `{r['created_at'][:16]}`"
                )
                if r.get("rejection_reason") and r["status"] == "rejected":
                    lines.append(f"  علت رد: _{r['rejection_reason']}_")

        keyboard = build_back_to_rep_keyboard([[InlineKeyboardButton("📤 ثبت فیش واریزی جدید", callback_data="rep_deposit_start")]], back_callback="rep:wallet")
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("تاریخچه فیش‌ها")

    # 6. Reserve Packages Queue
    elif action == "reserves":
        if chat.type != "private" or chat.id != user.id:
            await query.answer("صف رزرو را در گفت‌وگوی خصوصی باز کنید.", show_alert=True)
            return
        from reservation_service import visible_pending
        from rep_bot import _v52_actor_context
        scope = _v52_actor_context(update, context, "rep", rep)
        from account_card_service import reservation_page
        from rep_bot import _send_v52_page
        await _send_v52_page(query, reservation_page(scope, "r", 1), ctx=scope)

    # 6.1 Legacy single-click reservation callbacks are read-only.
    elif action in ("force_res", "cancel_res"):
        await query.answer(
            "⚠️ این دکمه قدیمی است و اجرا نشد. صف رزرو یا کارت اکانت را تازه کنید و مرحله تأیید را انجام دهید.",
            show_alert=True
        )
        return

    # 6.2 First click: display second-stage confirmation without side effects.
    elif action in ("confirm_force_res", "confirm_cancel_res"):
        try:
            res_id = int(parts[2])
        except (IndexError, ValueError):
            await query.answer("شناسه رزرو نامعتبر است.", show_alert=True)
            return
        acc_code = parts[3] if len(parts) > 3 else ""
        res_item = database.get_reservation_by_id(res_id)
        if (
            not res_item or res_item.get("status") != "pending"
            or res_item.get("rep_id") != rep.get("id")
            or str(res_item.get("account_code", "")).lower() != acc_code.lower()
        ):
            await query.answer("⛔️ رزرو در انتظار و متعلق به نمایندگی شما یافت نشد.", show_alert=True)
            return

        if res_item.get("order_id") and action == "confirm_cancel_res":
            await query.answer("عودت این سفارش از مسیر قدیمی نمایندگی مجاز نیست.", show_alert=True)
            return
        if action == "confirm_force_res":
            confirm_keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "بررسی و فعال‌سازی در آستانه" if res_item.get("order_id") else "🚀 تأیید فعال‌سازی فوری (بسته فعلی مصرف می‌شود)",
                    callback_data=f"rep:do_force_res:{res_id}:{acc_code}"
                )],
                [InlineKeyboardButton("❌ انصراف / بازگشت به صف", callback_data="rep:reserves")]
            ])
            confirm_text = (
                f"⚠️ **تأیید فعال‌سازی فوری بسته رزرو**\n\n"
                f"اکانت: {acc_code}\n"
                f"پلن رزرو: **{res_item['plan_name']}** ({res_item['gb']}G / {res_item['days']}D)\n\n"
                "با تأیید، بسته فعلی اکانت کنار گذاشته می‌شود و درخواست تمدید فوراً به پنل ارسال خواهد شد."
            )
            if res_item.get("order_id"):
                confirm_text = (f"بررسی رزرو حساب `{acc_code}`\n"
                          "در صورت رسیدن به آستانه، حجم و زمان قبلی جایگزین و مصرف صفر می‌شود.")
        else:
            confirm_keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    f"🗑 تأیید لغو و عودت {int(res_item.get('charge_amount') or 0):,} تومان",
                    callback_data=f"rep:do_cancel_res:{res_id}:{acc_code}"
                )],
                [InlineKeyboardButton("❌ انصراف / بازگشت به صف", callback_data="rep:reserves")]
            ])
            confirm_text = (
                f"⚠️ **تأیید لغو بسته رزرو و عودت وجه**\n\n"
                f"اکانت: {acc_code}\n"
                f"پلن رزرو: **{res_item['plan_name']}**\n"
                f"مبلغ قابل عودت به تراز نمایندگی: **{int(res_item.get('charge_amount') or 0):,} تومان**\n\n"
                "با تأیید، رزرو لغو و اعتبار نمایندگی به‌روزرسانی می‌شود."
            )
        await query.edit_message_text(
            confirm_text, parse_mode=ParseMode.MARKDOWN,
            reply_markup=confirm_keyboard
        )
        await query.answer("برای اجرای عملیات، تأیید دوم را بزنید.")
        return

    # 6.3 Second click: revalidate identity and pending status before mutation.
    elif action in ("do_force_res", "do_cancel_res"):
        try:
            res_id = int(parts[2])
        except (IndexError, ValueError):
            await query.answer("شناسه رزرو نامعتبر است.", show_alert=True)
            return
        acc_code = parts[3] if len(parts) > 3 else ""
        res_item = database.get_reservation_by_id(res_id)
        if (
            not res_item or res_item.get("status") != "pending"
            or res_item.get("rep_id") != rep.get("id")
            or str(res_item.get("account_code", "")).lower() != acc_code.lower()
        ):
            await query.answer("⛔️ رزرو تغییر کرده یا دیگر در محدوده نمایندگی شما نیست.", show_alert=True)
            return

        if action == "do_force_res":
            import reservation_dispatch
            try:
                request = reservation_dispatch.manual_context(update, context, user, rep)
                result = await reservation_dispatch.activate_manual(res_id, request)
            except Exception:
                await query.answer('فعال‌سازی مجاز یا قابل تأیید نیست؛ وضعیت پنل را بازخوانی کنید.',show_alert=True)
                return
            if result['state']!='success':
                message='هنوز زمان فعال‌سازی نرسیده یا وضعیت قابل تأیید نیست.' if result['state']=='waiting' else 'رزرو در حال پردازش است.' if result['state']=='busy' else 'پنل فعال‌سازی را رد کرد؛ رزرو در صف باقی ماند.' if result['state']=='definite_failure' else 'پاسخ پنل مبهم است؛ رزرو و قفل تطبیق حفظ شدند.'
                if result.get('reason')=='local_finalization_failed': message='پنل بسته را فعال کرد اما ثبت محلی انجام نشد؛ قفل برای بررسی محفوظ است.'
                await query.answer(message,show_alert=True)
                return
            result_msg = f"🚀 بسته رزرو اکانت {acc_code} فعال شد."
        else:
            cancel_result = database.cancel_reservation(
                res_id, actor_id=user.id, actor_name=user.full_name or "Rep"
            )
            if not cancel_result:
                await query.answer("⚠️ رزرو قبلاً تغییر وضعیت داده است یا در حال فعال‌سازی است.", show_alert=True)
                return
            res_data, new_bal = cancel_result
            result_msg = f"🗑 رزرو {acc_code} لغو و {res_data['charge_amount']:,} تومان به تراز نماینده عودت داده شد."

        await query.answer(result_msg, show_alert=True)
        await query.edit_message_text(
            result_msg + "\n\nبرای مشاهده صف به‌روزشده از دکمه زیر استفاده کنید.",
            reply_markup=build_back_to_rep_keyboard([
                [InlineKeyboardButton("⏳ بازخوانی صف رزرو", callback_data="rep:reserves")]
            ])
        )
        return

    # 7. Wholesale Pricing Plans
    elif action == "pricing":
        import pricing_service
        with database.get_db() as conn:
            plans = pricing_service.plan_catalog(conn, audience="rep")
            priced = {plan["plan_code"]: pricing_service.resolve_effective_plan_price(
                plan["plan_code"], rep_id=rep["id"], conn=conn) for plan in plans}
        lines = ["🏷 **تعرفه‌ها و نرخ‌های همکاری نمایندگی:**\n"]
        for p in plans:
            resolved = priced[p["plan_code"]]
            quick_tag = "⚡️ [سریع]" if p["is_quick"] else "📦"
            price_line = f"قیمت خرید شما: **{resolved['effective_price']:,} تومان**"
            if resolved["effective_price"] != resolved["base_price"]:
                if resolved["is_custom_price"]:
                    tier_note = "نرخ اختصاصی سطح شما"
                else:
                    tier_note = f"تخفیف سطح شما: {resolved['discount_percent']:g}%"
                price_line += f" (قیمت پایه {resolved['base_price']:,} ت — {tier_note})"
            try:
                with database.get_db() as conn:
                    selling = pricing_service.rep_selling_price(
                        conn, rep_id=rep["id"], plan_code=p["plan_code"])
                selling_line = f"نرخ فروش شما: `{selling:,} تومان`"
            except Exception:
                selling_line = f"فروش مصوب کاربر: `{p['user_price']:,} تومان`"
            lines.append(
                f"{quick_tag} **{p['name']}**:\n"
                f"   • {price_line} | {selling_line}"
            )
        keyboard = build_back_to_rep_keyboard()
        await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("تعرفه‌ها")

    # 8. Representative Statistics
    elif action == "stats":
        if chat.type != "private" or chat.id != user.id:
            await query.answer("آمار را در گفت‌وگوی خصوصی باز کنید.", show_alert=True)
            return
        summary = database.get_rep_financial_summary(rep["id"])
        _, total_all, _ = database.get_rep_accounts_paginated(rep["id"], "all", 1, 1)
        _, total_act, _ = database.get_rep_accounts_paginated(rep["id"], "active", 1, 1)
        _, total_crit, _ = database.get_rep_accounts_paginated(rep["id"], "critical", 1, 1)
        from reservation_service import visible_pending
        from rep_bot import _v52_actor_context
        scope = _v52_actor_context(update, context, "rep", rep)
        res_list = visible_pending(scope)

        text = (
            f"📊 **آمار کلی اکانت‌های نمایندگی: {rep['name']}**\n\n"
            f"• کل اکانت‌های ثبت‌شده: **{total_all}**\n"
            f"• اکانت‌های فعال: **{total_act}** 🟢\n"
            f"• اکانت‌های بحرانی / منقضی: **{total_crit}** 🔴\n"
            f"• بسته‌های رزرو در انتظار: **{len(res_list)}** ⏳\n\n"
            f"• مانده بدهی تراز: **{summary['balance_toman']:,} تومان**"
        )
        keyboard = build_back_to_rep_keyboard()
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        await query.answer("آمار کلی")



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
        logger.warning("Cannot clean representative form prompt %s: chat or bot unavailable", prompt_msg_id)
        return
    try:
        await bot.delete_message(chat_id=chat.id, message_id=prompt_msg_id)
    except Exception as cleanup_error:
        logger.warning(
            "Could not remove transient representative form prompt %s: %s",
            prompt_msg_id, cleanup_error,
        )


def _remember_form_prompt(state: dict, query) -> None:
    """Store the ID of the exact message that the form prompt was rendered into."""
    message = getattr(query, "message", None)
    message_id = getattr(message, "message_id", None)
    if message_id is not None:
        state["prompt_msg_id"] = message_id



def _fsm_parent_callback(state, role):
    expected = "rep:" if role == "rep" else "user:"
    candidate = str(state.get("return_callback") or expected + "main") if isinstance(state, dict) else expected + "main"
    if not candidate.startswith(expected) or len(candidate) > 80 or any(ord(ch) < 32 for ch in candidate):
        return expected + "main"
    return candidate


def build_fsm_validation_keyboard(role: str, state=None) -> InlineKeyboardMarkup:
    selected = "rep" if str(role).lower() == "rep" else "user"
    parent = _fsm_parent_callback(state, selected)
    retry = "rep:retry_form" if selected == "rep" else "user:prompt_link"
    cancel = "rep:cancel_form" if selected == "rep" else "user:main"
    home = "rep:main" if selected == "rep" else "user:main"
    rows = [[
        InlineKeyboardButton("⬅️ تلاش مجدد", callback_data=retry),
        InlineKeyboardButton("❌ انصراف", callback_data=cancel),
    ]]
    if parent != home:
        rows.append([InlineKeyboardButton("↩️ بازگشت", callback_data=parent),
                     InlineKeyboardButton("🏠 خانه", callback_data=home)])
    else:
        rows.append([InlineKeyboardButton("🏠 خانه", callback_data=home)])
    return InlineKeyboardMarkup(rows)


async def _reply_fsm_validation_error(update, context, state, message: str) -> bool:
    attempts = int(state.get("attempts", 0)) + 1
    state["attempts"] = attempts
    state["ts"] = time.time()
    parent = _fsm_parent_callback(state, "rep")
    if attempts >= 3:
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            f"❌ فرم پس از ۳ تلاش ناموفق بسته شد.\n{message}",
            reply_markup=build_back_to_rep_keyboard(back_callback=parent),
        )
    else:
        await update.message.reply_text(
            f"⚠️ {message}\nتلاش {attempts} از ۳؛ فرم همچنان فعال است.",
            reply_markup=build_fsm_validation_keyboard("rep", state),
        )
    return True


def _service_matches(ctx, term="", selected=None, desk=None, status="any"):
    """Private account picker. The shared card reauthorizes each selection."""
    import access_service
    from account_card_service import require_current
    needle = term.strip().casefold()
    if (not needle and selected is None) or ctx["chat_type"] != "private" or ctx["chat_id"] != ctx["actor_tg_id"]:
        return []
    exact, partial = [], []
    from account_card_service import admin_accounts
    candidates = admin_accounts(ctx) if desk == "a" else [
        row for row in access_service.list_visible_accounts(ctx) if "id" in row]
    if status != "any":
        from account_card_service import service_filter
        candidates, _ = service_filter(candidates, status, None)
    for row in candidates:
        if desk and desk != "a" and (row["owner_tg_id"] == ctx["actor_tg_id"]) != (desk != "all"):
            continue
        owner = row["owner_tg_id"] == ctx["actor_tg_id"]
        if desk != "a" and not owner and (ctx["persona"] != "rep" or not ctx["rep_id"] or row["rep_id"] != ctx["rep_id"]):
            continue
        values = [str(row.get(k) or "").casefold() for k in ("account_code", "email", "customer_name")]
        if (row["id"] not in selected if selected is not None else not any(needle in value for value in values)):
            continue
        try:
            require_current(ctx, row)
        except (PermissionError, ValueError):
            continue
        label = str(row["account_code"] or row["email"])[:36]
        (exact if selected is None and needle in values else partial).append((row["id"], label))
    return exact or partial


def service_results(ctx, token, page, matches=None, options=None):
    from account_card_service import remember_parent
    from ui_v52 import render_page, button
    key = (ctx["bot_id"], ctx["actor_tg_id"], ctx["persona"], ctx.get("rep_id"), token)
    cache = ctx["user_data"].setdefault("service_search_pages", {})
    if matches is None:
        if key not in cache:
            raise PermissionError("جستجو منقضی شد.")
        ids, options = cache[key]
        matches = _service_matches(ctx, selected=ids, **options["filters"])
    else:
        options = options or {"filters":{}, "parent":None}
        cache[key] = ({aid for aid, _ in matches}, options)
        while len(cache) > 5:
            cache.pop(next(iter(cache)))
    pages = max(1, (len(matches)+9)//10)
    page = max(1, min(page, pages))
    prefix = f"v52:findsvc:{token}:"
    rows = []
    for aid, label in matches[(page-1)*10:page*10]:
        remember_parent(ctx, aid, prefix+str(page))
        rows.append([button(label, f"v52:account:{aid}:summary")])
    nav = [button(title, prefix+str(n)) for title,n in (("قبلی",page-1),("بعدی",page+1)) if 1 <= n <= pages]
    return render_page("سرویس را انتخاب کنید.", f"{len(matches)} نتیجه · صفحه {page} از {pages}",
                       persona=ctx["persona"], rows=rows+([nav] if nav else []), parent_callback=options["parent"])


async def service_search(update, ctx, term, options=None):
    import secrets
    from account_card_service import carry_parent
    matches = _service_matches(ctx, term, **(options or {}).get("filters",{}))
    if not matches:
        return False
    page = service_results(ctx, secrets.token_hex(6), 1, matches, options)
    sent = await update.message.reply_text(page.text, parse_mode="HTML", reply_markup=page.reply_markup,
                                           protect_content=True)
    for aid, _ in matches[:10]:
        carry_parent(ctx, aid, sent)
    return True


async def _process_rep_text_input_impl(update: Update, context: ContextTypes.DEFAULT_TYPE, rep: dict) -> bool:
    """Process only this representative's form state; every failure exits safely."""
    rep_state = context.user_data.get("rep_state")
    if not rep_state:
        return False
    if not isinstance(rep_state, dict):
        context.user_data.pop("rep_state", None)
        await update.message.reply_text("⛔️ وضعیت فرم معتبر نیست؛ از پیشخوان نمایندگی دوباره شروع کنید.",
                                        reply_markup=build_rep_main_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))))
        return True

    parent = _fsm_parent_callback(rep_state, "rep")
    active_bot_id = getattr(getattr(context, "bot", None), "id", None)
    state_bot_id = rep_state.get("bot_id")
    if state_bot_id is not None and active_bot_id is not None and int(state_bot_id) != int(active_bot_id):
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            "⛔️ این فرم در بات دیگری آغاز شده است؛ از پیشخوان همین بات دوباره شروع کنید.",
            reply_markup=build_rep_main_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))),
        )
        return True

    state_actor_id = rep_state.get("actor_tg_id")
    if state_actor_id is not None and str(state_actor_id) != str(getattr(update.effective_user, "id", None)):
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            "⛔️ این فرم به کاربر دیگری تعلق دارد؛ از پیشخوان همین حساب دوباره شروع کنید.",
            reply_markup=build_rep_main_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))),
        )
        return True

    try:
        state_rep_id = int(rep_state.get("rep_id") or -1)
        active_rep_id = int(rep.get("id") or -2)
    except (TypeError, ValueError):
        state_rep_id, active_rep_id = -1, -2
    if state_rep_id != active_rep_id:
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            "⛔️ زمینه این درخواست متعلق به نمایندگی دیگری است یا دیگر معتبر نیست؛ از پیشخوان نمایندگی دوباره شروع کنید.",
            reply_markup=build_rep_main_keyboard(enforce_readiness=bool(getattr(context, "bot_data", {}).get("enforce_v52_readiness"))),
        )
        return True

    if time.time() - float(rep_state.get("ts", 0) or 0) > 900:
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            "⏱ مهلت زمانی تکمیل این فرم به پایان رسیده است. برای شروع دوباره، فرم را از منو باز کنید.",
            reply_markup=build_back_to_rep_keyboard(back_callback=parent),
        )
        return True

    msg_text = (getattr(update.message, "text", None) or "").strip()
    action = rep_state.get("action")
    if msg_text.lower() in ("cancel", "انصراف", "لغو"):
        context.user_data.pop("rep_state", None)
        await update.message.reply_text(
            "❌ عملیات لغو شد.",
            reply_markup=build_back_to_rep_keyboard(back_callback=parent),
        )
        return True

    if action == "awaiting_new_acc_name":
        from rep_bot import _v52_corefinance_unavailable, _REP_ISSUE_UNAVAILABLE
        if _v52_corefinance_unavailable(context):
            await update.message.reply_text(_REP_ISSUE_UNAVAILABLE,
                                            reply_markup=build_back_to_rep_keyboard(back_callback=parent))
            return True
        if not msg_text:
            return await _reply_fsm_validation_error(update, context, rep_state, "نام مشتری نمی‌تواند خالی باشد.")
        intent_id = str(rep_state.get("intent_id") or "")
        try:
            intent = database.get_rep_action_intent(intent_id, rep["id"], update.effective_user.id)
        except Exception:
            intent = None
        if not intent or intent.get("status") != "pending":
            context.user_data.pop("rep_state", None)
            await update.message.reply_text(
                "❌ درخواست صدور منقضی شده یا دیگر معتبر نیست؛ از منوی صدور دوباره شروع کنید.",
                reply_markup=build_back_to_rep_keyboard(back_callback="rep:new_acc_plans"),
            )
            return True
        try:
            from legacy_rep_issuance import resolve_customer, set_intent_customer
            with database.get_db() as conn:
                customer_tg_id, customer_name = resolve_customer(conn, rep["id"], msg_text)
                if customer_tg_id:
                    set_intent_customer(conn, intent_id, rep["id"],
                                        update.effective_user.id, customer_tg_id)
            saved = database.set_rep_action_intent_customer_name(
                intent_id, rep["id"], update.effective_user.id, customer_name or msg_text
            )
        except (TypeError, ValueError) as exc:
            return await _reply_fsm_validation_error(update, context, rep_state, f"ثبت نام مشتری انجام نشد: {exc}")
        except Exception:
            return await _reply_fsm_validation_error(update, context, rep_state, "ثبت نام مشتری موقتاً ممکن نشد؛ دوباره تلاش کنید.")
        if not saved:
            return await _reply_fsm_validation_error(
                update, context, rep_state, "ثبت نام مشتری برای این درخواست ممکن نشد؛ ورودی را اصلاح کنید."
            )
        context.user_data.pop("rep_state", None)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                f"✅ تایید صدور با هزینه {intent['amount']:,} تومان",
                callback_data=f"rep:issue_acc_direct:{intent_id}"
            )],
            [InlineKeyboardButton("❌ انصراف", callback_data="rep:new_acc_plans")],
        ])
        await update.message.reply_text(
            f"👤 **نام مشتری:** {msg_text}\n"
            f"📦 **پلن:** {intent['plan_name']} ({intent['gb']} گیگ / {intent['days']} روز)\n"
            f"💳 **هزینه:** {intent['amount']:,} تومان\n\n"
            "برای ادامه، صدور را تایید کنید. این درخواست یک شناسه یک‌بارمصرف دارد.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        )
        return True

    if action == "awaiting_search_query":
        if not msg_text:
            return await _reply_fsm_validation_error(update, context, rep_state, "کد اکانت یا ایمیل برای جستجو خالی است.")
        from rep_bot import _v52_actor_context
        ctx = _v52_actor_context(update, context, "rep", rep)
        error = "سرویس در محدوده ثبت‌شده نمایندگی شما یافت نشد. کد یا ایمیل دقیق را در گفت‌وگوی خصوصی بفرستید."
        if ctx["chat_type"] != "private" or ctx["chat_id"] != ctx["actor_tg_id"]:
            return await _reply_fsm_validation_error(update, context, rep_state, error)
        if not await service_search(update, ctx, msg_text):
            return await _reply_fsm_validation_error(update, context, rep_state, error)
        context.user_data.pop("rep_state", None)
        return True

    # Unknown/stale FSM states must never consume text or leave a dead-end form open.
    context.user_data.pop("rep_state", None)
    await update.message.reply_text(
        "⛔️ مرحله فرم دیگر معتبر نیست؛ از منوی نمایندگی دوباره شروع کنید.",
        reply_markup=build_back_to_rep_keyboard(back_callback="rep:main"),
    )
    return True


async def process_rep_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, rep: dict) -> bool:
    """Process representative FSM input and clean only its owned prompt on exit."""
    state = context.user_data.get("rep_state")
    attempts_before = state.get("attempts", 0) if isinstance(state, dict) else 0
    result = await _process_rep_text_input_impl(update, context, rep)
    if isinstance(state, dict):
        state_is_active = context.user_data.get("rep_state") is state
        accepted_input = result is True and state.get("attempts", 0) == attempts_before
        if not state_is_active or accepted_input:
            await _cleanup_form_prompt(update, context, state)
    return result

