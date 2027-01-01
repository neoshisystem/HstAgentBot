import os
import re
import sys
import sqlite3
import asyncio
import inspect
import hmac
import logging
import math
import json
import secrets
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

logger = logging.getLogger("Database")

from config import (
    DB_PATH,
    REPRESENTATIVES,
    ADMIN_TELEGRAM_ID,
    MAIN_GROUP_ID,
    OPERATIONAL_LOGS_TOPIC_ID,
    BACKUPS_TOPIC_ID,
    ADMIN_DM_LOGS_TOPIC_ID,
    INVENTORY_STAGING_RETENTION_KEY,
    parse_inventory_staging_retention,
)
from private_db_paths import ensure_db_parent
MY_PROJECT_GROUP_ID = int(MAIN_GROUP_ID)

from server_integrations import load_integration
xui_manager = load_integration("xui_manager")


DEFAULT_PLANS = [
    ("20gb_30d", "۲۰ گیگ ۱ ماهه", 20.0, 30, 300000, 450000, 1, 1),
    ("30gb_30d", "۳۰ گیگ ۱ ماهه", 30.0, 30, 350000, 550000, 1, 2),
    ("50gb_60d", "۵۰ گیگ ۲ ماهه", 50.0, 60, 650000, 1000000, 1, 3),
    ("10gb_30d", "۱۰ گیگ ۱ ماهه", 10.0, 30, 45000, 80000, 0, 4),
    ("40gb_30d", "۴۰ گیگ ۱ ماهه", 40.0, 30, 120000, 200000, 0, 5),
    ("60gb_60d", "۶۰ گیگ ۲ ماهه", 60.0, 60, 185000, 310000, 0, 6),
    ("80gb_60d", "۸۰ گیگ ۲ ماهه", 80.0, 60, 235000, 390000, 0, 7),
    ("100gb_90d", "۱۰۰ گیگ ۳ ماهه", 100.0, 90, 290000, 480000, 0, 8),
    ("150gb_90d", "۱۵۰ گیگ ۳ ماهه", 150.0, 90, 410000, 680000, 0, 9),
]

# --------------------------------------------------------------------------- #
# v5.2 plan catalogue: categories, audience and tariff kind
#
# ``pricing_plans`` gained ``category_key``/``plan_kind``/``for_end_users``/
# ``for_reps`` after the migration count was frozen at 18, so the columns and the
# two catalogue tables are created lazily and idempotently by
# :func:`ensure_plan_catalog_schema` — exactly the way
# ``ensure_ticket_statuses_table`` and ``ensure_product_usage_guide_column``
# already extend the schema. No nineteenth migration file exists.
#
# The ``plan_kind`` registry itself lives in :mod:`pricing_service`, which owns
# every pricing rule; keeping one copy means the validator and the menu can never
# disagree about which kinds exist.
# --------------------------------------------------------------------------- #

#: ``(category_key, emoji, Persian title, sort order)`` for the seeded catalogue.
DEFAULT_PLAN_CATEGORIES: tuple[tuple[str, str, str, int], ...] = (
    ("economic", "🚀", "سرویس‌های اقتصادی (Economic)", 1),
    ("vip", "💎", "سرویس‌های ویژه (VIP)", 2),
    ("gaming", "🎮", "سرویس‌های گیمینگ و پینگ پایین", 3),
    ("high_volume", "♾", "سرویس‌های حجم/زمان بالا", 4),
)

#: The seeded category each ``DEFAULT_PLANS`` code is linked to.
DEFAULT_PLAN_CATEGORY_OF: dict[str, str] = {
    "10gb_30d": "economic", "20gb_30d": "economic", "30gb_30d": "economic",
    "40gb_30d": "vip", "50gb_60d": "vip", "60gb_60d": "vip",
    "80gb_60d": "high_volume", "100gb_90d": "high_volume", "150gb_90d": "high_volume",
}

#: ``(actor_type, tier_code, title_fa, rank, discount_bps)`` for the seeded ladder.
#: ``end_user``/``rep`` both start at ``normal`` (0%); the paid rungs exist so the
#: staging deployment can exercise a real tier discount end to end.
DEFAULT_TIER_LADDER: tuple[tuple[str, str, str, int, int], ...] = (
    ("end_user", "normal", "عادی", 0, 0),
    ("end_user", "vip", "کاربر ویژه VIP", 3, 1500),
    ("rep", "normal", "نماینده عادی", 0, 0),
    ("rep", "silver", "نماینده نقره‌ای", 1, 1000),
    ("rep", "gold", "نماینده طلایی", 2, 2000),
)

#: ``(tier_key, role_scope, plan_code, custom_price_toman)`` sample overrides.
DEFAULT_TIER_PLAN_PRICES: tuple[tuple[str, str, str, int], ...] = (
    ("vip", "end_user", "20gb_30d", 380000),
    ("gold", "rep", "20gb_30d", 250000),
)

#: The sample sub-representative seeded under ``root_admin_rep`` so the four-level
#: hierarchy (super admin / master rep / sub-rep / end user) is exercisable.
SAMPLE_SUB_REP_CODE = "sub_rep_tehran"
SAMPLE_SUB_REP_NAME = "زیرنمایندگی تهران (نمونه)"

#: ``(product_code, category title, title, description, delivery_type, rep, user,
#: usage guide, inventory items)`` sample products, seeded per product code.
DEFAULT_STORE_SAMPLES: tuple[tuple[str, str, str, str, str, int, int, str, tuple[str, ...]], ...] = (
    (
        "sample-crunchyroll-1m", "سرویس‌های اشتراکی",
        "اکانت اشتراکی کرانچیرول ۱ ماهه",
        "اکانت قانونی کرانچیرول با پروفایل اختصاصی؛ مناسب تماشای انیمه بدون تبلیغ.",
        "auto_inventory", 180000, 260000,
        "۱) پس از خرید، نام کاربری و رمز از همین ربات برای شما ارسال می‌شود.\n"
        "۲) وارد crunchyroll.com شوید و با اطلاعات ارسالی وارد حساب شوید.\n"
        "۳) پروفایل اختصاصی خود را انتخاب کنید و رمز پروفایل را تغییر دهید.\n"
        "۴) از تغییر رمز کل حساب خودداری کنید؛ در این صورت گارانتی باطل می‌شود.",
        (
            "user: crunchy_sample_01@example.com\npass: CrSample-01\nprofile: Profile 1",
            "user: crunchy_sample_02@example.com\npass: CrSample-02\nprofile: Profile 2",
            "user: crunchy_sample_03@example.com\npass: CrSample-03\nprofile: Profile 3",
        ),
    ),
    (
        "sample-win11-pro", "لایسنس نرم‌افزار",
        "لایسنس ویندوز ۱۱ اورجینال",
        "کلید فعال‌سازی رتایل ویندوز ۱۱ پرو، قابل استفاده روی یک سیستم.",
        "auto_inventory", 900000, 1250000,
        "۱) کلید ارسال‌شده را کپی کنید.\n"
        "۲) Settings → System → Activation → Change product key را باز کنید.\n"
        "۳) کلید را وارد کرده و Activate را بزنید.\n"
        "۴) در صورت خطای «کلید قبلاً استفاده شده»، با پشتیبانی تیکت بزنید.",
        (
            "key: W269N-WFGWX-YVC9B-4J6C9-T83GX",
            "key: MHWJQ-NM8P2-4F2XK-9W4CV-7QY6B",
            "key: NPPR9-FWDCX-D2C8J-H872K-2YT43",
        ),
    ),
)

DEFAULT_SETTINGS = [
    (INVENTORY_STAGING_RETENTION_KEY, "inherit", "نگهداری staging موجودی (ثانیه)",
     "مدت نگهداری پس از پایان معتبر. inherit از ENV می‌خواند. صفر یعنی بدون انتظار اضافه پس از انقضای پیش‌نمایش."),
    ("rollover_max_gb", "2.0", "سقف رول‌اوور حجم (GB)", "سقف حجم مجاز باقیمانده برای تمدید مستقیم تجمیعی به گیگابایت"),
    ("rollover_max_days", "2.0", "سقف رول‌اوور زمان (روز)", "سقف زمان مجاز باقیمانده برای تمدید مستقیم تجمیعی به روز (معادل ۴۸ ساعت)"),
    ("reserve_trigger_gb", "0.15", "آستانه فعال‌سازی رزرو (GB)", "آستانه اتمام حجم جهت فعال‌سازی خودکار بسته رزرو به گیگابایت"),
    ("reserve_lead_sec", "600", "آستانه زمانی رزرو (ثانیه)", "فعال‌سازی پیش از انقضا؛ حداقل برابر فاصله بررسی دیده‌بان"),
    ("watchdog_interval_sec", "300", "فاصله بررسی دیده‌بان (ثانیه)", "فاصله زمانی اجرای دیده‌بان بسته رزرو به ثانیه (پیش‌فرض ۳۰۰ ثانیه)"),
    ("renewal_lock_ttl_sec", "20", "قفل ضد دابل‌کلیک (ثانیه)", "زمان قفل ضد کلیک تکراری به ثانیه"),
    ("pool_warning_threshold", "10", "آستانه هشدار استخر آزاد", "حداقل تعداد اکانت‌های آماده استخر آزاد قبل از هشدار"),
    ("critical_audit_gb", "2.0", "آستانه حجم اکانت بحرانی (GB)", "حداکثر حجم باقیمانده برای قرارگیری در گزارش بحرانی"),
    ("critical_audit_days", "3.0", "آستانه زمان اکانت بحرانی (روز)", "حداکثر روز باقیمانده برای قرارگیری در گزارش بحرانی"),
    ("main_group_id", str(MAIN_GROUP_ID), "شناسه گروه اصلی", "شناسه عددی سوپرگروه اصلی سامانه"),
    ("operational_logs_topic_id", str(OPERATIONAL_LOGS_TOPIC_ID), "تاپیک لاگ عمومی", "شناسه تاپیک لاگ‌های عمومی سامانه"),
    ("rep_logs_topic_id", "0", "تاپیک لاگ نمایندگی", "شناسه تاپیک اختصاصی لاگ‌های نماینده"),
    ("backups_topic_id", str(BACKUPS_TOPIC_ID), "تاپیک بکاپ‌ها", "شناسه تاپیک آپلود خودکار فایل‌های پشتیبان"),
    ("admin_dm_topic_id", str(ADMIN_DM_LOGS_TOPIC_ID), "تاپیک پیوی ادمین", "شناسه تاپیک میرور گزارشات در پیوی ادمین"),
    ("registration_mode", "open", "حالت ثبت‌نام کاربران", "open (باز) | approval_required (نیازمند تایید مدیریت) | referral_only (فقط با کد معرف)"),
    ("referral_requires_approval", "0", "تایید مدیریت پس از کد معرف", "اگر ۱ باشد کاربر دارای کد معرف معتبر باز هم نیازمند تایید مدیریت است"),
    ("referral_signup_bonus", "0", "هدیه ثبت‌نام معرف (تومان)", "مبلغ ثابت واریز به کیف پول معرف پس از تایید عضویت زیرمجموعه"),
    ("referral_first_purchase_bonus", "0", "هدیه اولین خرید معرف (تومان)", "مبلغ ثابت واریز به کیف پول معرف پس از اولین خرید موفق زیرمجموعه"),
    ("referral_purchase_reward_percent", "0", "درصد پاداش خرید معرف", "درصدی از مبلغ اولین خرید زیرمجموعه که به کیف پول معرف واریز می‌شود"),
    ("referral_budget_toman", "0", "بودجهٔ کل پاداش معرف (تومان)", "سقف متناهی کل برنامهٔ معرف؛ صفر یعنی پاداش معرف غیرفعال است"),
    ("referral_reward_cap_toman", "0", "سقف هر پاداش معرف (تومان)", "حداکثر مبلغ هر پاداش معرف؛ صفر یعنی پاداش معرف غیرفعال است"),
    ("referral_referrer_cap_toman", "0", "سقف پاداش هر معرف (تومان)", "حداکثر مجموع پاداش یک معرف؛ صفر یعنی سقف جداگانه ندارد"),
    # The v5.2 feature flags and the profile cap are written by the bootstrap and
    # the policy registry with a value only, so they used to reach the settings
    # centre with no Persian title and no explanation. Listing them here gives the
    # operator a readable name, a practical description and a readable value.
    ("v52_ui_enabled", "0", "رابط کاربری نسخهٔ ۵.۲",
     "با فعال بودن (۱) منوها و صفحات نسخهٔ ۵.۲ — پروفایل ۳۶۰ درجه، فروشگاه دیجیتال، سطوح قیمت‌گذاری و وضعیت‌های پویا — نمایش داده می‌شود؛ با غیرفعال کردن (۰) رابط قدیمی برمی‌گردد"),
    ("v52_persona_switcher_enabled", "1", "جابه‌جایی بین میزکار مدیر کل، نمایندگی و کاربر",
     "با فعال بودن (۱) مدیر کل می‌تواند از منوی اصلی بین سه میزکار جابه‌جا شود؛ با غیرفعال کردن (۰) این دکمه‌ها پنهان می‌شوند"),
    ("sub_profile_limit", "5", "سقف پروفایل جانبی هر اکانت",
     "حداکثر تعداد پروفایل (کاربر) قابل ایجاد روی هر اکانت سرویس؛ مقدار ۰ یعنی بدون محدودیت"),
    ("pending_receipts_topic_id", "0", "تاپیک فیش‌ها و امور مالی", "شناسه تاپیک تایید فیش‌ها و عملیات مالی"),
    ("support_tickets_topic_id", "0", "تاپیک تیکت‌ها و گزارش تخلف", "شناسه تاپیک تیکت‌ها و گزارش تخلف"),
    ("admin_telegram_id", str(ADMIN_TELEGRAM_ID), "شناسه تلگرام ادمین کل", "شناسه عددی ادمین اصلی سیستم"),
    ("error_logs_topic_id", "0", "تاپیک رادار خطاهای سیستمی", "شناسه تاپیک رادار خطاهای سیستمی — خطاهای پیش‌بینی‌نشده اینجا ثبت می‌شوند"),
    ("dm_alert_new_ticket", "0", "ارسال اعلان تیکت جدید به پی‌وی (DM)", "اگر ۱ باشد، هنگام ثبت تیکت جدید یک کپی به پی‌وی ادمین ارسال می‌شود"),
    ("dm_alert_new_receipt", "0", "ارسال اعلان فیش واریزی به پی‌وی (DM)", "اگر ۱ باشد، هنگام ثبت فیش واریزی یک کپی به پی‌وی ادمین ارسال می‌شود"),
]


def _insert_audit(cur, rep_id, account_code, email, action, actor_id, actor_name, details, result_status):
    """Keep audit details encrypted or record the event with metadata alone."""
    import audit_service
    import crypto_store

    columns = {row[1] for row in cur.connection.execute("PRAGMA table_info(audit_logs)")}
    details_status = "schema_unavailable"
    if "details_cipher" in columns:
        details_status = None
        try:
            if details is not None:
                crypto_store.load_master_key()
        except crypto_store.CryptoStoreError:
            details_status = "key_unavailable"

    if details_status is not None:
        metadata = {"action": str(action), "result": str(result_status), "details_status": details_status}
        cur.execute(
            "INSERT INTO audit_logs(rep_id,account_code,email,action,actor_id,actor_name,details_json,result_status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                rep_id, str(account_code or ""), str(email or ""), str(action),
                int(actor_id or 0), actor_name, json.dumps(metadata, ensure_ascii=False), str(result_status),
            ),
        )
        return int(cur.lastrowid)

    return audit_service.record_audit(
        action=str(action),
        actor_id=int(actor_id or 0),
        actor_name=actor_name,
        details=details,
        rep_id=rep_id,
        account_code=account_code,
        email=email,
        result_status=str(result_status),
        connection=cur.connection,
    )


def _record_rep_ledger_entry(cur, rep_id, account_code, email, plan_code, tx_type, amount, description, actor_id, actor_name):
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Financial ledger amount must be a positive integer")
    if tx_type not in ("debit", "credit"):
        raise ValueError("Unsupported representative transaction type")
    rep = cur.execute(
        "SELECT balance_toman, credit_limit_toman, is_active, "
        f"{_representative_deleted_at_expr(cur.connection)} AS deleted_at "
        "FROM representatives WHERE id = ?",
        (rep_id,)
    ).fetchone()
    if not rep:
        raise ValueError("Representative not found")
    current = int(rep["balance_toman"] or 0)
    if tx_type == "debit":
        if not bool(rep["is_active"]) or rep["deleted_at"] is not None:
            raise ValueError("Representative is inactive; new debits are not allowed")
        limit = int(rep["credit_limit_toman"] if rep["credit_limit_toman"] is not None else 5_000_000)
        if limit > 0 and current + amount > limit:
            raise ValueError(
                f"Representative credit limit exceeded: current={current}, charge={amount}, limit={limit}"
            )
    new_balance = current + amount if tx_type == "debit" else current - amount
    cur.execute("""
        INSERT INTO financial_ledger
        (rep_id, account_code, email, plan_code, transaction_type, amount, balance_after, description, actor_id, actor_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        rep_id, str(account_code or ""), str(email or ""), str(plan_code or ""),
        tx_type, amount, new_balance, description, actor_id, actor_name
    ))
    cur.execute("UPDATE representatives SET balance_toman = ? WHERE id = ?", (new_balance, rep_id))
    return new_balance


def _financial_cutover_recorded(conn):
    return _table_present(conn, "system_settings") and conn.execute(
        "SELECT 1 FROM system_settings WHERE key IN "
        "('v52.bootstrap.financial_cutoff','v52.bootstrap.financial_admission') LIMIT 1",
    ).fetchone() is not None


def _post_root_wallet_adjustment(conn, user_id, delta, description, actor_id, business_key,
                                 *, expected_balance=None):
    from financial_service import post_entry, _wallet_balance, _sync_projection_cache, wallet_available_for_refund
    from telegram_identity import current

    user_id = current(conn, user_id)
    direction = "credit" if delta > 0 else "debit"
    prior = conn.execute(
        "SELECT balance_after, user_id, actor_id, transaction_type, amount, description, "
        "merchant_key, ledger_scope, rep_id, edge_id, order_id, operation_id, reversal_of "
        "FROM financial_ledger WHERE business_key=?", (business_key,),
    ).fetchone()
    if prior is not None:
        if tuple(prior)[1:] != (
            user_id, actor_id, direction, abs(delta), description,
            "root", "wallet", None, None, None, None, None,
        ):
            raise ValueError("این تأیید قبلاً برای ثبت دیگری مصرف شده است.")
        return int(prior[0])

    balance = _wallet_balance(conn, "root", user_id)
    cached = conn.execute("SELECT balance_toman FROM user_wallets WHERE user_id=?", (user_id,)).fetchone()
    if (int(cached[0]) if cached is not None else 0) != balance:
        raise ValueError("ماندهٔ کیف پول به تطبیق مالی نیاز دارد.")
    if expected_balance is not None and balance != expected_balance:
        raise ValueError("مانده تغییر کرده است. پیش‌نمایش را دوباره باز کنید.")
    if delta < 0 and -delta > wallet_available_for_refund(conn, "root", user_id):
        raise ValueError("ماندهٔ قابل برداشت برای این کسر کافی نیست.")
    post_entry(conn, rep_id=None, user_id=user_id, transaction_type=direction,
               amount=abs(delta), balance_after=balance + delta, description=description,
               actor_id=actor_id, business_key=business_key, merchant_key="root", ledger_scope="wallet")
    return _sync_projection_cache(conn, ledger_scope="wallet", merchant_key="root", user_id=user_id)


def _credit_user_wallet(cur, user_id, amount, description, actor_id, actor_name, *, business_key=None):
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Wallet credit amount must be a positive integer")
    if _financial_cutover_recorded(cur.connection):
        if not business_key:
            raise ValueError("پس از گذار مالی، ثبت اعتبار به مرجع پایدار نیاز دارد.")
        return _post_root_wallet_adjustment(cur.connection, user_id, amount, description, actor_id, business_key)
    cur.execute("""
        INSERT INTO user_wallets (user_id, balance_toman, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            balance_toman = user_wallets.balance_toman + excluded.balance_toman,
            updated_at = CURRENT_TIMESTAMP
    """, (user_id, amount))
    row = cur.execute("SELECT balance_toman FROM user_wallets WHERE user_id = ?", (user_id,)).fetchone()
    new_balance = int(row["balance_toman"])
    cur.execute("""
        INSERT INTO financial_ledger
        (rep_id, user_id, transaction_type, amount, balance_after, description, actor_id, actor_name)
        VALUES (NULL, ?, 'credit', ?, ?, ?, ?, ?)
    """, (user_id, amount, new_balance, description, actor_id, actor_name))
    return new_balance


def _table_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def representative_not_deleted_clause(conn, alias=""):
    """``deleted_at`` fence that also works on a pre-migration database.

    ``representatives.deleted_at`` arrives with migration 005, but the
    legacy issuance/sync paths must keep draining before that migration is
    applied (and ``init_db`` must not pre-create the column, or migration
    005 would fail on a duplicate column).  Before the migration no rep can
    be tombstoned, so the fence is vacuous; afterwards it is exact.
    """
    if "deleted_at" not in _table_columns(conn, "representatives"):
        return ""
    prefix = f"{alias}." if alias else ""
    return f" AND {prefix}deleted_at IS NULL"


def _representative_deleted_at_expr(conn):
    return "deleted_at" if "deleted_at" in _table_columns(conn, "representatives") else "NULL"


def _enforce_private_db_parents(db_path):
    """Clear inherited special bits from already-private DB directories.

    ``ensure_db_parent`` creates missing directories with mode 0o700, but a
    setgid parent (common for shared tmp/workspace trees) makes the new
    directory 0o2700: the group still has no access, yet the directory is
    not the private 0o700 the database contract promises and new files
    inherit the parent group.  Only directories that are already exactly
    owner-only (0o700 permission bits) are touched, walking up while that
    holds; a deliberately group-accessible directory is left alone.
    """
    parent = os.path.dirname(os.path.abspath(db_path))
    while True:
        try:
            info = os.stat(parent)
        except OSError:
            return
        mode = info.st_mode & 0o7777
        if mode & 0o777 != 0o700:
            return
        if mode != 0o700:
            if info.st_uid != os.geteuid():
                return
            try:
                os.chmod(parent, 0o700)
            except OSError:
                return
        upper = os.path.dirname(parent)
        if upper == parent:
            return
        parent = upper


@contextmanager
def get_db():
    """Yield a configured SQLite connection and always close it.

    The context commits on success and rolls back on failure. Callers may still
    explicitly commit within the context when a result must be durable before
    a subsequent operation.
    """
    db_path = DB_PATH
    if db_path and db_path != ":memory:":
        ensure_db_parent(db_path)
        _enforce_private_db_parents(db_path)
        try:
            fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        
        # 1. Representatives table (Multi-Rep architecture)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS representatives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            telegram_id INTEGER,
            group_id INTEGER,
            topic_id INTEGER,
            scope_filter TEXT NOT NULL,
            balance_toman INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)
        
        # 2. Scoped Accounts table
        cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER DEFAULT NULL,
            account_code TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            customer_name TEXT,
            sub_id TEXT,
            enable INTEGER DEFAULT 1,
            total_gb REAL DEFAULT 0,
            expiry_time INTEGER DEFAULT 0,
            owner_tg_id INTEGER DEFAULT NULL,
            first_connect_mode INTEGER DEFAULT 0,
            rollover_enabled INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id) ON DELETE SET NULL
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_rep_code ON accounts(rep_id, account_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_email ON accounts(email)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_owner ON accounts(owner_tg_id)")
        # UI telemetry never establishes presence in a full sync (tombstone eligibility).
        cur.execute("""CREATE TABLE IF NOT EXISTS service_telemetry (
            account_id INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL,
            binding TEXT NOT NULL, state_json TEXT NOT NULL)""")
        # Panel-sync observations are schema, not sync-time DDL: creating the
        # table here means a sync never has to take a write lock for DDL
        # before its BEGIN IMMEDIATE persistence transaction (SVC-39).
        cur.execute("""
        CREATE TABLE IF NOT EXISTS account_sync_observations (
            account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
            observed_at INTEGER NOT NULL,
            state_json TEXT
        )
        """)
        if "state_json" not in _table_columns(conn, "account_sync_observations"):
            cur.execute("ALTER TABLE account_sync_observations ADD COLUMN state_json TEXT")
        
        # 3. Audit Logs table (compliance and history)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER,
            account_code TEXT,
            email TEXT,
            action TEXT NOT NULL,
            actor_id INTEGER NOT NULL,
            actor_name TEXT,
            details_json TEXT,
            result_status TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        
        # 4. Bot Users table (End-Users & RBAC)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS bot_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER UNIQUE NOT NULL,
            role TEXT NOT NULL DEFAULT 'end_user', -- 'admin', 'rep', 'end_user'
            rep_id INTEGER,
            username TEXT,
            full_name TEXT,
            is_blocked INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        
        # 5. Pricing Plans table
        cur.execute("""
        CREATE TABLE IF NOT EXISTS pricing_plans (
            plan_code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            rep_price INTEGER NOT NULL,
            user_price INTEGER NOT NULL,
            is_quick INTEGER DEFAULT 0,
            sort_order INTEGER DEFAULT 0
        )
        """)
        
        # 6. Financial Ledger table
        cur.execute("""
        CREATE TABLE IF NOT EXISTS financial_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER DEFAULT NULL,
            user_id INTEGER DEFAULT NULL,
            account_code TEXT,
            email TEXT,
            plan_code TEXT,
            transaction_type TEXT NOT NULL, -- 'debit', 'credit', 'adjust'
            amount INTEGER NOT NULL,
            balance_after INTEGER NOT NULL,
            description TEXT NOT NULL,
            actor_id INTEGER NOT NULL,
            actor_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        
        # 7. User Settings (e.g. On First Connect toggle per user/session)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            first_connect_mode INTEGER DEFAULT 0
        )
        """)

        # 8. Dynamic System Settings (hot-reloadable system config)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            label TEXT,
            description TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # 9. Reserved Packages Queue (anti-debt early renewal buffer)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS reserved_packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER,
            account_code TEXT NOT NULL,
            email TEXT NOT NULL,
            plan_code TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            on_first_connect INTEGER DEFAULT 0,
            charge_amount INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,
            actor_name TEXT,
            status TEXT DEFAULT 'pending', -- 'pending', 'activated', 'cancelled'
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            activated_at TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_reserved_status_acc ON reserved_packages(status, account_code)")

        # 10. Card-to-Card System Settings
        cur.execute("""
        CREATE TABLE IF NOT EXISTS card_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            card_number TEXT NOT NULL,
            card_holder TEXT NOT NULL,
            bank_name TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)
        cur.execute("""
        INSERT OR IGNORE INTO card_settings (id, card_number, card_holder, bank_name)
        VALUES (1, '6037-9918-0000-0000', 'مدیریت حساب', 'بانک ملی')
        """)

        # 11. End-User Personal Wallets
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_wallets (
            user_id INTEGER PRIMARY KEY,
            balance_toman INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # 12. Payment Receipts (Dual-role Card-to-Card verification queue)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS payment_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tracking_code TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL, -- 'rep' or 'end_user'
            rep_id INTEGER,
            amount_toman INTEGER NOT NULL,
            receipt_photo_id TEXT,
            receipt_note TEXT,
            status TEXT DEFAULT 'pending', -- 'pending', 'approved', 'rejected'
            rejection_reason TEXT,
            reviewed_by INTEGER,
            reviewed_at TIMESTAMP,
            cancelled_by INTEGER,
            cancelled_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_receipts_status ON payment_receipts(status)")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS receipt_file_fingerprints (
            receipt_id INTEGER PRIMARY KEY REFERENCES payment_receipts(id) ON DELETE CASCADE,
            source_bot_id INTEGER NOT NULL CHECK(source_bot_id>0),
            merchant_key TEXT NOT NULL,
            sha256 BLOB NOT NULL CHECK(typeof(sha256)='blob' AND length(sha256)=32)
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_receipt_file_fingerprints_hash "
                    "ON receipt_file_fingerprints(sha256,receipt_id)")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS legacy_receipt_confirmations (
            nonce TEXT PRIMARY KEY,
            receipt_id INTEGER NOT NULL REFERENCES payment_receipts(id) ON DELETE CASCADE,
            actor_tg_id INTEGER NOT NULL,
            bot_id INTEGER NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('approve','reject')),
            reason TEXT,
            expires_at INTEGER NOT NULL,
            consumed_at INTEGER
        )
        """)

        # Durable delivery state for each submitted receipt's admin notification.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS receipt_notification_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_id INTEGER NOT NULL UNIQUE,
            source_bot_id INTEGER,
            recipient_chat_id INTEGER,
            recipient_thread_id INTEGER,
            finance_chat_id INTEGER,
            finance_thread_id INTEGER,
            sender_name TEXT NOT NULL DEFAULT '',
            sender_username TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'sent', 'superseded')),
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_until REAL,
            delivery_method TEXT,
            last_error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            delivered_at TIMESTAMP,
            FOREIGN KEY (receipt_id) REFERENCES payment_receipts(id) ON DELETE CASCADE
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_receipt_notification_outbox_due "
            "ON receipt_notification_outbox(status, next_attempt_at, lease_until, id)"
        )

        cur.execute("""
            CREATE TABLE IF NOT EXISTS receipt_message_copies(
                receipt_id INTEGER NOT NULL REFERENCES payment_receipts(id),
                bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                is_photo INTEGER NOT NULL, displayed_status TEXT NOT NULL DEFAULT 'pending',
                last_attempt_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(bot_id,chat_id,message_id)
            )
        """)
        if "last_attempt_at" not in {row[1] for row in cur.execute("PRAGMA table_info(receipt_message_copies)")}:
            cur.execute("ALTER TABLE receipt_message_copies ADD COLUMN last_attempt_at INTEGER NOT NULL DEFAULT 0")

        # 13. Cross-process operation locks for sensitive portal actions
        cur.execute("""
            CREATE TABLE IF NOT EXISTS receipt_bank_evidence(
                reference_hash TEXT PRIMARY KEY,
                receipt_id INTEGER NOT NULL UNIQUE REFERENCES payment_receipts(id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS additional_payment_drafts(
                nonce TEXT PRIMARY KEY REFERENCES action_confirmations(nonce) ON DELETE CASCADE,
                evidence_cipher TEXT NOT NULL
            )
        """)
        cur.execute("""CREATE TABLE IF NOT EXISTS financial_review_targets(
            token TEXT PRIMARY KEY, kind TEXT NOT NULL, resource_key TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, UNIQUE(kind,resource_key))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS refund_review_drafts(
            nonce TEXT PRIMARY KEY REFERENCES action_confirmations(nonce) ON DELETE CASCADE,
            evidence_cipher TEXT NOT NULL)""")
        cur.execute("""CREATE TABLE IF NOT EXISTS refund_bank_references(
            reference_hash TEXT PRIMARY KEY, refund_id TEXT NOT NULL UNIQUE REFERENCES refund_requests(refund_id))""")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS operation_locks (
            lock_key TEXT PRIMARY KEY,
            token TEXT NOT NULL,
            expires_at REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_action_intents (
            intent_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            action_type TEXT NOT NULL CHECK (action_type IN ('buy', 'renew')),
            account_code TEXT,
            account_email TEXT,
            plan_code TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            operation_lock_key TEXT,
            operation_lock_token TEXT,
            result_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_action_intents_user_status "
            "ON user_action_intents(user_id, status, expires_at)"
        )
        cur.execute("""
        CREATE TABLE IF NOT EXISTS rep_action_intents (
            intent_id TEXT PRIMARY KEY,
            rep_id INTEGER NOT NULL,
            actor_tg_id INTEGER NOT NULL,
            action_type TEXT NOT NULL CHECK (action_type IN ('issue')),
            plan_code TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            customer_name TEXT NOT NULL DEFAULT '',
            account_code TEXT,
            account_email TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            operation_lock_key TEXT,
            operation_lock_token TEXT,
            result_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_rep_action_intents_owner_status "
            "ON rep_action_intents(rep_id, actor_tg_id, status, expires_at)"
        )
        cur.execute("""
        CREATE TABLE IF NOT EXISTS rep_renewal_intents (
            intent_id TEXT PRIMARY KEY,
            rep_id INTEGER NOT NULL,
            actor_tg_id INTEGER NOT NULL,
            account_code TEXT NOT NULL,
            account_email TEXT NOT NULL,
            plan_code TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            confirmation_id TEXT,
            status TEXT NOT NULL DEFAULT 'processing',
            operation_lock_key TEXT NOT NULL,
            operation_lock_token TEXT NOT NULL,
            result_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES representatives(id)
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_rep_renewal_intents_owner_status "
            "ON rep_renewal_intents(rep_id, actor_tg_id, status, created_at)"
        )
        cur.execute("""
        CREATE TABLE IF NOT EXISTS account_renewal_confirmations (
            intent_id TEXT PRIMARY KEY,
            actor_id INTEGER NOT NULL,
            actor_role TEXT NOT NULL CHECK (actor_role IN ('rep', 'super_admin')),
            rep_id INTEGER,
            account_code TEXT NOT NULL,
            account_email TEXT NOT NULL,
            plan_code TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            gb REAL NOT NULL,
            days INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            operation_ref_type TEXT,
            operation_ref_id TEXT,
            operation_lock_key TEXT,
            operation_lock_token TEXT,
            result_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_account_renewal_confirmations_actor_status "
            "ON account_renewal_confirmations(actor_id, status, expires_at)"
        )

        # Migrations check
        cols_acc = [c[1] for c in cur.execute("PRAGMA table_info(accounts)").fetchall()]
        if "owner_tg_id" not in cols_acc:
            cur.execute("ALTER TABLE accounts ADD COLUMN owner_tg_id INTEGER DEFAULT NULL")
            cols_acc.append("owner_tg_id")
        for column_name, column_definition in (
            ("first_connect_mode", "INTEGER DEFAULT 0"),
            ("rollover_enabled", "INTEGER DEFAULT 1"),
        ):
            if column_name not in cols_acc:
                cur.execute(
                    f"ALTER TABLE accounts ADD COLUMN {column_name} {column_definition}"
                )
                cols_acc.append(column_name)

        cols_rep = [c[1] for c in cur.execute("PRAGMA table_info(representatives)").fetchall()]
        if "balance_toman" not in cols_rep:
            cur.execute("ALTER TABLE representatives ADD COLUMN balance_toman INTEGER DEFAULT 0")
        if "credit_limit_toman" not in cols_rep:
            cur.execute("ALTER TABLE representatives ADD COLUMN credit_limit_toman INTEGER DEFAULT 5000000")

        # --- S51 registration / referral schema ---------------------------------
        # Added through the idempotent PRAGMA+ALTER path on purpose: a nineteenth
        # migration file would change the frozen schema_migrations count that the
        # v5.2 acceptance tests assert.
        cols_users = [c[1] for c in cur.execute("PRAGMA table_info(bot_users)").fetchall()]
        migrate_admission = "registration_decided_at" not in cols_users
        for column_name, column_definition in (
            # Every pre-existing row must stay usable, so the default is approved.
            ("registration_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("referral_code", "TEXT"),
            ("referred_by_user_id", "INTEGER"),
            ("referred_by_code", "TEXT"),
            ("origin_bot_id", "INTEGER"),
            ("assigned_rep_id", "INTEGER"),
            ("registration_decided_at", "TIMESTAMP"),
            ("registration_decided_by", "INTEGER"),
        ):
            if column_name not in cols_users:
                cur.execute(
                    f"ALTER TABLE bot_users ADD COLUMN {column_name} {column_definition}"
                )
                cols_users.append(column_name)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_bot_users_registration "
            "ON bot_users(registration_status, origin_bot_id)"
        )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_bot_users_referral_code "
            "ON bot_users(referral_code) WHERE referral_code IS NOT NULL"
        )
        # Every row that exists before the registration policy is switched on is
        # treated as already decided, so an existing customer is never re-queued.
        if migrate_admission:
            cur.execute(
                "UPDATE bot_users SET registration_decided_at=COALESCE(created_at,CURRENT_TIMESTAMP) "
                "WHERE registration_decided_at IS NULL AND registration_status='approved'"
            )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS removed_memberships (
                telegram_id INTEGER PRIMARY KEY, is_blocked INTEGER NOT NULL,
                registration_status TEXT NOT NULL, origin_bot_id INTEGER, assigned_rep_id INTEGER,
                referred_by_user_id INTEGER, referred_by_code TEXT
            )
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS referral_rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_user_id INTEGER NOT NULL,
            referred_user_id INTEGER NOT NULL,
            reward_type TEXT NOT NULL,
            amount_toman INTEGER NOT NULL DEFAULT 0,
            order_id TEXT,
            ledger_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(referrer_user_id, referred_user_id, reward_type)
        )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_referral_rewards_referrer "
            "ON referral_rewards(referrer_user_id, created_at)"
        )
        # Internal, admin-only notes attached to a customer or representative
        # profile. Created through the idempotent path on purpose: a nineteenth
        # migration file would change the frozen schema_migrations count that the
        # v5.2 acceptance tests assert.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS profile_admin_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject_tg_id INTEGER NOT NULL,
                author_tg_id INTEGER NOT NULL,
                author_name TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_profile_notes_subject "
            "ON profile_admin_notes(subject_tg_id, created_at)"
        )
        # Per-tenant registration policy. 'inherit' falls back to the parent scope
        # so an existing deployment keeps its behaviour until it is set explicitly.
        # ``bot_registry`` is created by migration 006, which runs *after* init_db,
        # so the column is added only when the table already exists.
        def _add_column_if_present(table: str, column: str, definition: str) -> None:
            exists = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists is None:
                return
            present = [c[1] for c in cur.execute(f"PRAGMA table_info({table})").fetchall()]
            if column not in present:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

        _add_column_if_present("bot_registry", "registration_mode", "TEXT NOT NULL DEFAULT 'inherit'")
        _add_column_if_present("representatives", "registration_mode", "TEXT NOT NULL DEFAULT 'inherit'")

        cols_plans = [c[1] for c in cur.execute("PRAGMA table_info(pricing_plans)").fetchall()]
        if "is_active" not in cols_plans:
            cur.execute("ALTER TABLE pricing_plans ADD COLUMN is_active INTEGER DEFAULT 1")

        cols_confirmations = [c[1] for c in cur.execute("PRAGMA table_info(account_renewal_confirmations)").fetchall()]
        for col, sql_type in (
            ("operation_ref_type", "TEXT"),
            ("operation_ref_id", "TEXT"),
            ("operation_lock_key", "TEXT"),
            ("operation_lock_token", "TEXT"),
            ("result_note", "TEXT"),
        ):
            if col not in cols_confirmations:
                cur.execute(f"ALTER TABLE account_renewal_confirmations ADD COLUMN {col} {sql_type}")

        cols_rep_renewals = [c[1] for c in cur.execute("PRAGMA table_info(rep_renewal_intents)").fetchall()]
        if "confirmation_id" not in cols_rep_renewals:
            cur.execute("ALTER TABLE rep_renewal_intents ADD COLUMN confirmation_id TEXT")

        cols_receipts = [c[1] for c in cur.execute("PRAGMA table_info(payment_receipts)").fetchall()]
        if "cancelled_by" not in cols_receipts:
            cur.execute("ALTER TABLE payment_receipts ADD COLUMN cancelled_by INTEGER")
        if "cancelled_at" not in cols_receipts:
            cur.execute("ALTER TABLE payment_receipts ADD COLUMN cancelled_at TIMESTAMP")

        cols_receipt_outbox = [c[1] for c in cur.execute("PRAGMA table_info(receipt_notification_outbox)")]
        for name in ("source_bot_id", "finance_chat_id", "finance_thread_id"):
            if name not in cols_receipt_outbox:
                cur.execute(f"ALTER TABLE receipt_notification_outbox ADD COLUMN {name} INTEGER")

        led_info = cur.execute("PRAGMA table_info(financial_ledger)").fetchall()
        rep_col = next((c for c in led_info if c[1] == "rep_id"), None)
        if rep_col and rep_col[3] == 1:  # notnull is set
            cur.execute("""
            CREATE TABLE financial_ledger_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rep_id INTEGER DEFAULT NULL,
                user_id INTEGER DEFAULT NULL,
                account_code TEXT,
                email TEXT,
                plan_code TEXT,
                transaction_type TEXT NOT NULL,
                amount INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                description TEXT NOT NULL,
                actor_id INTEGER NOT NULL,
                actor_name TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (rep_id) REFERENCES representatives(id)
            )
            """)
            cur.execute("""
            INSERT INTO financial_ledger_migration (id, rep_id, account_code, email, plan_code, transaction_type, amount, balance_after, description, actor_id, actor_name, created_at)
            SELECT id, rep_id, account_code, email, plan_code, transaction_type, amount, balance_after, description, actor_id, actor_name, created_at FROM financial_ledger
            """)
            cur.execute("DROP TABLE financial_ledger")
            cur.execute("ALTER TABLE financial_ledger_migration RENAME TO financial_ledger")
        else:
            cols_led = [c[1] for c in led_info]
            if "user_id" not in cols_led:
                cur.execute("ALTER TABLE financial_ledger ADD COLUMN user_id INTEGER DEFAULT NULL")

        # Indexes are created only after legacy financial_ledger columns/table are migrated.
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ledger_rep ON financial_ledger(rep_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ledger_user ON financial_ledger(user_id)")

        # Seed default settings
        for s in DEFAULT_SETTINGS:
            cur.execute("""
            INSERT INTO system_settings (key, value, label, description)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                label = excluded.label,
                description = excluded.description
            """, s)

        # Seed default representative(s) if configured
        if REPRESENTATIVES:
            for rep_key, rep_info in REPRESENTATIVES.items():
                cur.execute("""
                INSERT INTO representatives (id, rep_code, name, telegram_id, group_id, topic_id, scope_filter, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(rep_code) DO UPDATE SET
                    telegram_id = excluded.telegram_id,
                    group_id = excluded.group_id,
                    topic_id = excluded.topic_id,
                    scope_filter = excluded.scope_filter
                """, (
                    rep_info["id"],
                    rep_info["code"],
                    rep_info["name"],
                    rep_info["telegram_id"],
                    rep_info.get("allowed_group_id", rep_info.get("group_id", 0)),
                    rep_info.get("allowed_topic_id", rep_info.get("topic_id", 0)),
                    rep_info["scope_filter"]
                ))
            
        seed_plans = cur.execute(
            "INSERT INTO system_settings(key,value) VALUES('v52.seed.initial_pricing_plans','1') "
            "ON CONFLICT(key) DO NOTHING"
        )
        if seed_plans.rowcount:
            cur.executemany("""
                INSERT INTO pricing_plans
                    (plan_code,name,gb,days,rep_price,user_price,is_quick,sort_order)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(plan_code) DO NOTHING
            """, DEFAULT_PLANS)

        conn.commit()

        # Versioned schema rollout is opt-in.  The legacy schema transaction
        # must be fully committed before the migration runner starts.
        if os.getenv("V52_MIGRATIONS_ENABLED", "").strip().lower() in {
            "1", "true", "yes", "on"
        }:
            if conn.in_transaction:
                raise RuntimeError("v5.2 migrations require a committed schema transaction")
            from migrations_runner import apply_migrations

            migration_dir = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "migrations"
            )
            apply_migrations(conn, migration_dir, now=int(time.time()))

        from domain_service import ensure_domain_columns
        ensure_domain_columns(conn)

        # Objects added after the migration count was frozen at 18. They are still
        # created lazily by the code that reads them (a restored backup or an audit
        # clone never runs ``init_db``), but creating them here too means a plain
        # service restart leaves the live database fully provisioned instead of
        # waiting for the first ticket page, product edit or import preview to do it.
        # No nineteenth migration file exists, so the frozen count is untouched.
        from purchase_references import provision as provision_purchase_references
        provision_purchase_references(conn)
        from radar_incidents import ensure_schema as ensure_radar_schema
        ensure_radar_schema(conn)
        from reservation_service import ensure_schema
        ensure_schema(conn)
        ensure_ticket_statuses_table(conn)
        import inventory_import_service
        inventory_import_service.ensure_staging_table(conn)
        ensure_product_usage_guide_column(conn)
        ensure_plan_catalog_schema(conn)
        ensure_tier_plan_prices_table(conn)
        import checkout_promotions
        checkout_promotions.ensure_schema(conn)
        import referral_reward_pipeline
        referral_reward_pipeline.ensure_schema(conn)
        if os.getenv("HSTAGENTBOT_SEED_STAGING_SAMPLES", "").strip().lower() in {
            "1", "true", "yes", "on"
        }:
            _seed_default_sample_ecosystem(conn)
        conn.commit()


# --------------------------------------------------------------------------- #
# v5.2 plan catalogue, tier price matrix and staging sample ecosystem
# --------------------------------------------------------------------------- #

def _table_present(conn, name: str) -> bool:
    """True when ``name`` exists; used to stay safe on a legacy or partial schema."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (str(name),)
    ).fetchone() is not None


def _ensure_column(conn, table: str, column: str, ddl: str) -> bool:
    """Add ``column`` to ``table`` when it is missing; return ``True`` when added.

    The migration count is frozen at 18, so a column that arrives after that freeze
    is added here instead of in a migration file. The ``PRAGMA`` lookup makes a
    second call a no-op and leaves an existing operator value untouched. A table
    that does not exist in this (minimal) database is skipped rather than created:
    the caller's own DDL owns that. The caller owns the commit.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table)):
        raise ValueError(f"unsafe table name: {table!r}")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(column)):
        raise ValueError(f"unsafe column name: {column!r}")
    columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    if not columns or column in columns:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


def ensure_plan_catalog_schema(conn) -> None:
    """Create the plan-category catalogue and the four v5.2 plan columns.

    ``pricing_plans`` is created by ``init_db`` and migration 004; the category,
    kind and audience columns arrived after the migration count was frozen at 18.
    Every statement here is guarded, so a second call is a no-op and an existing
    operator value is never overwritten. The caller owns the commit.
    """
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(pricing_plans)")}
    if columns:
        if "category_key" not in columns:
            conn.execute(
                "ALTER TABLE pricing_plans ADD COLUMN category_key TEXT NOT NULL DEFAULT ''")
        if "start_policy" not in columns:
            conn.execute("ALTER TABLE pricing_plans ADD COLUMN start_policy TEXT NOT NULL DEFAULT 'immediate' CHECK(start_policy IN ('immediate','first_usage'))")
        if "plan_kind" not in columns:
            conn.execute(
                "ALTER TABLE pricing_plans ADD COLUMN plan_kind TEXT NOT NULL DEFAULT 'fixed'")
        if "for_end_users" not in columns:
            conn.execute(
                "ALTER TABLE pricing_plans ADD COLUMN for_end_users INTEGER NOT NULL DEFAULT 1")
        if "for_reps" not in columns:
            conn.execute(
                "ALTER TABLE pricing_plans ADD COLUMN for_reps INTEGER NOT NULL DEFAULT 1")
    # A percentage coupon stores its rate here and keeps ``discount_toman`` as the
    # cap, so the table's ``CHECK(discount_toman>0)`` still holds and no rebuild (or
    # 19th migration) is needed. ``0`` means "this is a fixed-amount coupon".
    _ensure_column(conn, "coupons", "discount_percent", "INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS plan_categories ("
        " category_key TEXT PRIMARY KEY,"
        " title_fa TEXT NOT NULL,"
        " emoji TEXT NOT NULL DEFAULT '',"
        " sort_order INTEGER NOT NULL DEFAULT 0,"
        " is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN(0,1)))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS plan_category_links ("
        " plan_code TEXT NOT NULL REFERENCES pricing_plans(plan_code),"
        " category_key TEXT NOT NULL REFERENCES plan_categories(category_key),"
        " is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN(0,1)),"
        " PRIMARY KEY(plan_code, category_key))"
    )


def ensure_tier_plan_prices_table(conn) -> None:
    """Create the tier-specific plan price matrix.

    A tier's flat ``discount_bps`` cannot express "this plan costs exactly X for
    this tier", which is what a negotiated wholesale rate actually is. The matrix
    is keyed by ``(tier_key, role_scope, plan_code)`` so the same tier code can
    hold a different rate for representatives and end users. The caller owns the
    commit.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tier_plan_prices ("
        " tier_key TEXT NOT NULL,"
        " role_scope TEXT NOT NULL CHECK(role_scope IN('rep','end_user')),"
        " plan_code TEXT NOT NULL REFERENCES pricing_plans(plan_code),"
        " custom_price_toman INTEGER NOT NULL CHECK(custom_price_toman>=0),"
        " updated_at INTEGER NOT NULL DEFAULT 0,"
        " PRIMARY KEY(tier_key, role_scope, plan_code))"
    )


def _seed_default_sample_ecosystem(conn) -> dict:
    """Provision fixtures for an explicitly selected staging environment."""
    seeded = {"plan_categories": 0, "plan_links": 0, "plan_panels": 0,
              "tiers": 0, "tier_plan_prices": 0, "store_products": 0,
              "store_inventory": 0, "coupons": 0, "sub_reps": 0}
    now = int(time.time())
    from crypto_store import encrypt_secret

    # 1. Plan categories and the link between each default plan and its category.
    for category_key, emoji, title_fa, sort_order in DEFAULT_PLAN_CATEGORIES:
        cursor = conn.execute(
            "INSERT INTO plan_categories(category_key,title_fa,emoji,sort_order,is_active) "
            "VALUES(?,?,?,?,1) ON CONFLICT(category_key) DO NOTHING",
            (category_key, title_fa, emoji, int(sort_order)),
        )
        seeded["plan_categories"] += max(cursor.rowcount, 0)
    for plan_code, category_key in DEFAULT_PLAN_CATEGORY_OF.items():
        if not _table_present(conn, "pricing_plans"):
            break
        linked = conn.execute(
            "SELECT 1 FROM plan_category_links WHERE plan_code=?", (plan_code,)
        ).fetchone()
        if linked is not None:
            continue
        exists = conn.execute(
            "SELECT 1 FROM pricing_plans WHERE plan_code=?", (plan_code,)
        ).fetchone()
        if exists is None:
            continue
        conn.execute(
            "INSERT INTO plan_category_links(plan_code,category_key,is_primary) "
            "VALUES(?,?,1) ON CONFLICT(plan_code,category_key) DO NOTHING",
            (plan_code, category_key),
        )
        conn.execute(
            "UPDATE pricing_plans SET category_key=? WHERE plan_code=? AND (category_key IS NULL OR category_key='')",
            (category_key, plan_code),
        )
        seeded["plan_links"] += 1

    if _table_present(conn, "plan_panels") and _table_present(conn, "panels"):
        from bootstrap_v52 import seed_default_panel_offers

        panel = conn.execute("SELECT id FROM panels WHERE is_default=1").fetchone()
        if panel is not None:
            seeded["plan_panels"] = seed_default_panel_offers(conn, int(panel["id"]))

    # 3. Default tier ladder. A tier that already exists is left alone unless it
    #    is *provably untouched*: every configurable field still sits at its zero
    #    default (discount, cashback, credit limit, sales floor, test quota) and
    #    the rank still matches the seeded one. Only then does the seeded title and
    #    discount land, which is what makes the VIP/Gold ladder testable on a
    #    deployment whose tiers were never configured. A row an operator has
    #    touched fails the guard and is preserved exactly as it is.
    for actor_type, tier_code, title_fa, rank, discount_bps in DEFAULT_TIER_LADDER:
        if not _table_present(conn, "tier_policies"):
            break
        cursor = conn.execute(
            "INSERT INTO tier_policies(actor_type,tier_code,title_fa,rank,discount_bps,"
            "cashback_bps,daily_test_quota,default_credit_limit,min_monthly_sales_toman) "
            "VALUES(?,?,?,?,?,0,1,0,0) ON CONFLICT(actor_type,tier_code) DO NOTHING",
            (actor_type, tier_code, title_fa, int(rank), int(discount_bps)),
        )
        if cursor.rowcount == 1:
            seeded["tiers"] += 1
            continue
        conn.execute(
            "UPDATE tier_policies SET title_fa=?,discount_bps=? "
            "WHERE actor_type=? AND tier_code=? AND rank=? AND discount_bps=0 "
            "AND cashback_bps=0 AND daily_test_quota=1 AND default_credit_limit=0 "
            "AND min_monthly_sales_toman=0",
            (title_fa, int(discount_bps), actor_type, tier_code, int(rank)),
        )

    # 4. Two sample tier-specific plan prices, only while the matrix is untouched.
    matrix_empty = (
        _table_present(conn, "tier_plan_prices")
        and _table_present(conn, "pricing_plans")
        and int(conn.execute("SELECT COUNT(*) FROM tier_plan_prices").fetchone()[0]) == 0
    )
    if matrix_empty:
        for tier_key, role_scope, plan_code, price in DEFAULT_TIER_PLAN_PRICES:
            exists = conn.execute(
                "SELECT 1 FROM pricing_plans WHERE plan_code=?", (plan_code,)).fetchone()
            if exists is None:
                continue
            cursor = conn.execute(
                "INSERT INTO tier_plan_prices(tier_key,role_scope,plan_code,"
                "custom_price_toman,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(tier_key,role_scope,plan_code) DO NOTHING",
                (tier_key, role_scope, plan_code, int(price), now),
            )
            seeded["tier_plan_prices"] += max(cursor.rowcount, 0)

    # 5. Digital store samples, seeded per product.
    #
    #    The guard used to be all-or-nothing ("the store has no product at all"),
    #    which silently skipped the whole sample catalogue on any deployment where
    #    an operator had already created a single product — the live staging
    #    database had exactly one operator product, so the samples never landed and
    #    the store, its inventory and the auto-delivery path stayed untestable.
    #    Each sample is now inserted on its own ``product_code`` with
    #    ``ON CONFLICT DO NOTHING``, so an operator product is never touched, and
    #    the sample inventory is written only for a sample product that has none.
    if all(_table_present(conn, name) for name in
           ("digital_products", "digital_inventory", "digital_categories")):
        # A restored/test database may have the migration-owned store tables but
        # not the lazy post-migration helper column yet. ``init_db`` installs it
        # before seeding; mirror that sequence for direct, read-only seed callers.
        ensure_product_usage_guide_column(conn)
        # The sample inventory is secret-bearing, so it needs the column master key.
        # A deployment without one (a CI runner, a plain ``init_db`` smoke test) must
        # still get a fully provisioned database: the catalogue is sample data, so it
        # is skipped with a warning instead of aborting the whole bootstrap.
        if not _store_samples_encryptable():
            logger.warning(
                "Sample store catalogue skipped: BACKUP_ENCRYPTION_KEY is not configured")
        else:
            for (product_code, category_title, title, description, delivery_type,
                 rep_price, user_price, usage_guide, items) in DEFAULT_STORE_SAMPLES:
                category_id = _ensure_digital_category(conn, category_title)
                cursor = conn.execute(
                    "INSERT INTO digital_products(product_code,category_id,title,description,"
                    "delivery_type,rep_price,user_price,stock_warning_threshold,is_active,"
                    "sort_order,usage_guide) VALUES(?,?,?,?,?,?,?,3,1,0,?) "
                    "ON CONFLICT(product_code) DO NOTHING",
                    (product_code, category_id, title, description, delivery_type,
                     int(rep_price), int(user_price), usage_guide),
                )
                seeded["store_products"] += max(cursor.rowcount, 0)
                row = conn.execute(
                    "SELECT id FROM digital_products WHERE product_code=?", (product_code,)
                ).fetchone()
                if row is None:
                    continue
                product_id = int(row["id"])
                # Never top up an existing product's stock: a replay must not add a
                # second batch of secrets to a product the operator has sold from.
                stocked = int(conn.execute(
                    "SELECT COUNT(*) FROM digital_inventory WHERE product_id=?",
                    (product_id,)).fetchone()[0])
                if stocked:
                    continue
                for index, secret in enumerate(items):
                    conn.execute(
                        "INSERT INTO digital_inventory(product_id,secret_cipher,notes,status,"
                        "created_at) VALUES(?,?,'','available',?)",
                        (product_id, encrypt_secret(str(secret), "hstagent/columns/v1"),
                         now + index),
                    )
                    seeded["store_inventory"] += 1

    # 6. One sample coupon, only while no coupon exists.
    if _table_present(conn, "coupons"):
        coupon_count = int(conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0])
        if coupon_count == 0:
            cursor = conn.execute(
                "INSERT INTO coupons(code,issuer_key,discount_toman,budget_toman,used_toman,"
                "max_uses,expires_at,is_active) VALUES('WELCOME10','root',10000,1000000,0,100,?,1) "
                "ON CONFLICT(code) DO NOTHING",
                (now + 90 * 86400,),
            )
            seeded["coupons"] += max(cursor.rowcount, 0)

    # 7. A sample sub-representative under the master representative.
    #
    #    The hierarchy has four levels (super admin, master rep, sub-rep, end user)
    #    and the staging deployment only ever had ``root_admin_rep``, so the
    #    sub-rep surfaces — the scoped profile controls, the tree page, the
    #    per-edge ledger — had no subject to render. The child is created once,
    #    under the root, and its financial edge is written through the canonical
    #    ``link_rep_edge`` so the price chain resolves exactly as it does for a
    #    representative promoted through the UI.
    if (_table_present(conn, "representatives") and _table_present(conn, "rep_edges")
            and _table_present(conn, "bot_users")):
        root_rep = conn.execute(
            "SELECT id FROM representatives WHERE rep_code='root_admin_rep' "
            "AND deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()
        if root_rep is not None:
            root_rep_id = int(root_rep["id"])
            child = conn.execute(
                "SELECT 1 FROM representatives WHERE parent_rep_id=? "
                "AND deleted_at IS NULL LIMIT 1", (root_rep_id,)).fetchone()
            if child is None:
                cursor = conn.execute(
                    "INSERT INTO representatives(rep_code,name,telegram_id,group_id,topic_id,"
                    "scope_filter,balance_toman,is_active,parent_rep_id,tier,billing_mode,"
                    "can_create_sub_reps,max_sub_reps,custom_prefix,markup_bps) "
                    "VALUES(?,?,NULL,NULL,NULL,'',0,1,?,'normal','credit',0,0,'',0) "
                    "ON CONFLICT(rep_code) DO NOTHING",
                    (SAMPLE_SUB_REP_CODE, SAMPLE_SUB_REP_NAME, root_rep_id),
                )
                if cursor.rowcount == 1:
                    seeded["sub_reps"] += 1
                    import rep_tree_service
                    rep_tree_service.link_rep_edge(
                        conn, int(cursor.lastrowid), root_rep_id, now=now)
    return seeded


def _store_samples_encryptable() -> bool:
    """True when the column master key is usable, so sample secrets can be stored."""
    try:
        from crypto_store import encrypt_secret
        encrypt_secret("hstagent-sample-probe", "hstagent/columns/v1")
    except Exception:
        return False
    return True


def _ensure_digital_category(conn, title: str) -> int:
    """Return the id of the store category with this title, creating it once."""
    row = conn.execute(
        "SELECT id FROM digital_categories WHERE title=? ORDER BY id LIMIT 1", (title,)
    ).fetchone()
    if row is not None:
        return int(row["id"])
    cursor = conn.execute(
        "INSERT INTO digital_categories(title,description,sort_order,is_active) "
        "VALUES(?,'',0,1)", (title,))
    return int(cursor.lastrowid)


def bootstrap_v52_installation(*, bot_id: int, username: str, token: str, offline_cutover: bool = False) -> dict:
    """Idempotently seed v5.2 policies, the primary bot, root identity and default panel."""
    if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id <= 0:
        raise ValueError("Telegram getMe bot_id must be a positive integer")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("BOT_TOKEN is required for v5.2 bootstrap")
    if str(os.getenv("V52_MIGRATIONS_ENABLED", "")).strip().lower() not in {
        "1", "true", "yes", "on"
    }:
        raise RuntimeError("v5.2 migrations must be enabled before installation bootstrap")

    from crypto_store import encrypt_secret, decrypt_secret
    from policy_registry import seed_approved_policies, seed_tier_defaults, seed_feature_defaults
    import identity_service
    import bootstrap_profiles

    root_id = int(ADMIN_TELEGRAM_ID or 0)
    if root_id <= 0:
        raise RuntimeError("ADMIN_TELEGRAM_ID must be configured before v5.2 bootstrap")
    token_value = token.strip()
    token_cipher = encrypt_secret(token_value, "hstagent/columns/v1")
    now = int(time.time())

    from bootstrap_v52 import bootstrap_installation_panel, prepare_financial_activation

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        seed_approved_policies(conn)
        seed_tier_defaults(conn)
        seed_feature_defaults(conn)

        default_panel_id = bootstrap_installation_panel(conn, now)["panel_id"]

        existing = conn.execute(
            "SELECT bot_id,is_primary,token_cipher,status FROM bot_registry WHERE bot_id=?",
            (bot_id,),
        ).fetchone()
        if existing is None:
            primary = conn.execute(
                "SELECT bot_id FROM bot_registry WHERE is_primary=1 ORDER BY bot_id LIMIT 1"
            ).fetchone()
            if primary is not None:
                raise RuntimeError("a different primary bot is already registered; refusing to replace it")
            conn.execute(
                "INSERT INTO bot_registry(bot_id,rep_id,is_primary,token_cipher,username,status,verified_at,revision) "
                "VALUES(?,NULL,1,?,?,'active',?,1)",
                (bot_id, token_cipher, str(username or "").strip(), now),
            )
        else:
            if not bool(existing["is_primary"]) or str(existing["status"]).lower() != "active":
                raise RuntimeError("Telegram getMe identity conflicts with an existing non-active primary record")
            try:
                saved_token = decrypt_secret(str(existing["token_cipher"]), "hstagent/columns/v1")
            except Exception:
                raise RuntimeError("the existing primary bot credential cannot be verified") from None
            if not hmac.compare_digest(token_value, saved_token):
                raise RuntimeError("BOT_TOKEN does not match the registered primary bot")

        identity = identity_service.ensure_personal_identity(conn, root_id)
        profiles = bootstrap_profiles.backfill_profiles(conn)
        prepare_financial_activation(conn, offline_cutover=offline_cutover, now=now)
        conn.commit()

    return {
        "bot_id": bot_id, "primary_registered": True,
        "root_rep_id": int(identity["root_rep_id"]),
        "profiles_created": int(profiles["profiles_created"]),
        "default_panel_id": default_panel_id,
    }


def update_panel_connection(panel_id: int, raw_url: str, api_token: str, *, http_confirmed: bool = False) -> dict:
    """Store a normalized panel URL and its encrypted credential.

    The credential is classified first (API token, ``username:password`` or a
    JSON object) so ``panels.auth_type`` always names the scheme the adapter must
    use. The raw secret is never echoed back in the result.
    """
    from crypto_store import encrypt_secret
    from panel_adapters.credentials import classify_panel_credential
    from panel_adapters.url_parser import parse_panel_url

    if isinstance(panel_id, bool) or not isinstance(panel_id, int) or panel_id <= 0:
        raise ValueError("panel_id must be a positive integer")
    if not isinstance(api_token, str) or not api_token.strip():
        raise ValueError("panel API token is required")
    credential = classify_panel_credential(api_token)
    endpoint = parse_panel_url(raw_url)
    endpoint.require_http_confirmation(http_confirmed)
    cipher = encrypt_secret(credential.secret, "hstagent/columns/v1")
    with get_db() as conn:
        row = conn.execute("SELECT id FROM panels WHERE id=?", (panel_id,)).fetchone()
        if row is None:
            raise ValueError("panel does not exist")
        available = {str(c["name"]) for c in conn.execute("PRAGMA table_info(panels)").fetchall()}
        updates = {}
        if "raw_url" in available:
            updates["raw_url"] = endpoint.normalized_url
        if "base_url" in available:
            updates["base_url"] = endpoint.normalized_url
        if "base_path" in available:
            updates["base_path"] = endpoint.base_path
        if "auth_cipher" in available:
            updates["auth_cipher"] = cipher
        if "api_token_cipher" in available:
            updates["api_token_cipher"] = cipher
        if "auth_type" in available:
            updates["auth_type"] = credential.kind
        if not ({"raw_url", "base_url"} & available) or not ({"auth_cipher", "api_token_cipher"} & available):
            raise RuntimeError("panel schema has no supported URL/encrypted-token columns")
        if "revision" in available:
            updates["revision"] = int(row["id"])  # overwritten atomically below
            conn.execute("UPDATE panels SET revision=revision+1 WHERE id=?", (panel_id,))
            updates.pop("revision", None)
        if "updated_at" in available:
            updates["updated_at"] = int(time.time())
        assignments = ",".join(f"{column}=?" for column in updates)
        conn.execute(f"UPDATE panels SET {assignments} WHERE id=?", (*updates.values(), panel_id))
        lifecycle = conn.execute("SELECT lifecycle FROM panels WHERE id=?", (panel_id,)).fetchone()
    return {"panel_id": panel_id, "url": endpoint.normalized_url,
            "lifecycle": str(lifecycle["lifecycle"]), "credential_saved": True,
            "auth_type": credential.kind, "transport_security": endpoint.transport_security,
            "http_warning_fa": endpoint.http_warning_fa()}


def set_panel_lifecycle(panel_id: int, lifecycle: str, *, expected_revision: int | None = None) -> dict:
    """Set the canonical lifecycle; activation requires saved connection details.

    The stored CHECK enum is ``('active','capacity','drain','maintenance')``, which
    is narrower than the five UI states. ``sold_out`` is the stored ``capacity``
    state and ``hidden`` is the separate ``is_hidden`` flag, so neither can raise a
    CHECK violation from the lifecycle buttons.
    """
    allowed = {"active", "sold_out", "hidden", "drain", "maintenance"}
    if isinstance(panel_id, bool) or not isinstance(panel_id, int) or panel_id <= 0:
        raise ValueError("panel_id must be a positive integer")
    state = str(lifecycle or "").strip().lower()
    if state not in allowed:
        raise ValueError("unsupported panel lifecycle")
    stored_states = {"active": "active", "sold_out": "capacity",
                     "drain": "drain", "maintenance": "maintenance"}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM panels WHERE id=?", (panel_id,)).fetchone()
        if row is None:
            raise ValueError("panel does not exist")
        if expected_revision is not None and int(row["revision"]) != int(expected_revision):
            raise ValueError("panel configuration changed after the connection test; test again")
        keys = set(row.keys())
        # "hidden" is a visibility flag, not a lifecycle: keep the current state.
        stored = stored_states.get(state)
        if stored is None:
            stored = str(row["lifecycle"]) if "lifecycle" in keys else "maintenance"
        if state == "active":
            raw_url = row["raw_url"] if "raw_url" in keys else row["base_url"] if "base_url" in keys else ""
            cipher = row["auth_cipher"] if "auth_cipher" in keys else row["api_token_cipher"] if "api_token_cipher" in keys else ""
            if not raw_url or not cipher:
                raise ValueError("configure the panel URL and encrypted API token before activation")
        updates = ["lifecycle=?"]
        values: list = [stored]
        if "is_hidden" in keys:
            updates.append("is_hidden=?")
            values.append(1 if state == "hidden" else 0)
        if "revision" in keys:
            updates.append("revision=revision+1")
        if "updated_at" in keys:
            updates.append("updated_at=?")
            values.append(int(time.time()))
        values.append(panel_id)
        conn.execute(f"UPDATE panels SET {','.join(updates)} WHERE id=?", tuple(values))
    return {"panel_id": panel_id, "lifecycle": state, "stored_lifecycle": stored}


# --- Dynamic System Settings Management ---

def get_setting(key: str, default=None, cast_type=None, *, conn=None):
    with (get_db() if conn is None else nullcontext(conn)) as conn:
        row = conn.cursor().execute("SELECT value FROM system_settings WHERE key = ?", (key,)).fetchone()
        if not row or row[0] is None:
            return default
        val = row[0]
        if cast_type is not None:
            try:
                if cast_type is bool:
                    return str(val).lower() in ("1", "true", "yes")
                return cast_type(val)
            except Exception:
                return default
        return val

def _runtime_readiness(conn):
    from pathlib import Path
    from urllib.parse import urlsplit
    from readiness_service import deployment_readiness

    build_file = Path(__file__).with_name(".build_info")
    commit = build_file.read_text(encoding="ascii").strip() if build_file.is_file() else os.getenv("BUILD_COMMIT")
    host = urlsplit(os.getenv("SUB_GATEWAY_BASE_URL", "")).hostname
    return deployment_readiness(
        conn, manifest_path=os.getenv("V52_READINESS_MANIFEST"), commit=commit,
        targets={"host": host, "panel_version": os.getenv("V52_PANEL_VERSION"),
                 "xray_version": os.getenv("V52_XRAY_VERSION")},
    )


def v52_ui_requested() -> bool:
    setting = get_setting("v52_ui_enabled", None)
    if setting is None:
        setting = os.getenv("V52_UI_ENABLED", "0")
    return str(setting).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def v52_feature_available(feature=None) -> bool:
    try:
        if not v52_ui_requested():
            return False
        with get_db() as conn:
            features = _runtime_readiness(conn)["features"]
    except (OSError, ValueError, sqlite3.Error):
        return False
    selected = features.values() if feature is None else (features[feature],)
    return any(item["enabled_effective"] for item in selected)



def set_setting(key: str, value, actor_id=0, actor_name="admin"):
    str_val = str(value).strip()
    if key in {"critical_audit_days","critical_audit_gb"}:
        from decimal import Decimal, InvalidOperation
        try:
            number = Decimal(str_val)
            scale = 86400 if key.endswith("days") else 1024**3
            if not number.is_finite() or not 0 <= number < (2**63-1)//scale or (number and number*scale < 1):
                raise InvalidOperation
        except InvalidOperation:
            raise ValueError("آستانه باید عدد نامنفی با دقت حداقل یک ثانیه یا یک بایت باشد.") from None
    if key == INVENTORY_STAGING_RETENTION_KEY and str_val != "inherit":
        str_val = str(parse_inventory_staging_retention(str_val))
    if key in GROUP_ID_SETTING_KEYS:
        # A bare ``100…`` id is a supergroup id missing its minus; storing it raw
        # makes every send target a chat that does not exist.
        str_val = str(normalize_group_chat_id(str_val))
    with get_db() as conn:
        if key in {"reserve_lead_sec", "reserve_trigger_gb", "watchdog_interval_sec"}:
            from reservation_service import thresholds
            conn.execute("BEGIN IMMEDIATE")
            thresholds(conn, {key: str_val})
        if key in {"v52_ui_enabled", "v52_multi_bot_enabled"} and str_val.lower() in {
            "1", "true", "yes", "on", "enabled"
        }:
            conn.execute("BEGIN IMMEDIATE")
            features = _runtime_readiness(conn)["features"]
            selected = ("multibot",) if key == "v52_multi_bot_enabled" else tuple(features)
            if not any(features[name]["enabled_effective"] for name in selected):
                reasons = ", ".join(f"{name}={features[name]['reasons']}" for name in selected)
                raise ValueError(f"v5.2 readiness blocked: {reasons}")
        cur = conn.cursor()
        if key in {"v52_ui_enabled", "v52_multi_bot_enabled"}:
            cur.execute("INSERT INTO system_settings(key,value) VALUES(?,?) ON CONFLICT(key) "
                        "DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP", (key, str_val))
        else:
            cur.execute("UPDATE system_settings SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?", (str_val, key))
        conn.commit()
    log_audit(
        rep_id=None, account_code=None, email=None, action="update_setting",
        actor_id=actor_id, actor_name=actor_name, details={"key": key, "new_value": str_val},
        result_status="success"
    )
    return str_val

GROUP_ID_SETTING_KEYS = frozenset({
    "main_group_id", "sandbox_group_id", "end_user_sandbox_group_id",
})


def normalize_group_chat_id(value) -> int:
    """Return Telegram's signed group form; ``1004377897090`` -> ``-1004377897090``.

    Kept in ``database`` so the settings writer can canonicalise on save without
    importing the forum manager (which owns the Telegram-facing copy).
    """
    if isinstance(value, bool) or value is None:
        raise ValueError("group id must be an integer")
    text = str(value).strip().replace(" ", "")
    if not text:
        raise ValueError("group id must be an integer")
    try:
        number = int(text)
    except (TypeError, ValueError):
        raise ValueError("group id must be an integer") from None
    return 0 if number == 0 else -abs(number)


def get_main_group_id() -> int:
    """Canonical main supergroup id, read from settings and never trusted raw."""
    raw = get_setting("main_group_id", str(MAIN_GROUP_ID))
    try:
        return normalize_group_chat_id(raw)
    except ValueError:
        return 0


def account_exists_for_email(email: str) -> bool:
    """True when a non-deleted local account already carries this identifier."""
    identifier = str(email or "").strip()
    if not identifier:
        return False
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM accounts WHERE LOWER(email)=LOWER(?) AND deleted_at IS NULL",
            (identifier,),
        ).fetchone()
    return row is not None


def credit_referral_reward(
    referrer_user_id: int, referred_user_id: int, reward_type: str, amount_toman: int,
    description: str, *, order_id: str | None = None, actor_id: int = 0,
    actor_name: str = "ReferralReward", conn=None,
) -> dict:
    """One Root-program wallet credit and its reward marker in the caller transaction."""
    from contextlib import nullcontext
    from operation_service import _atomic
    import registration_service
    if type(amount_toman) is not int or amount_toman <= 0:
        return {"status":"skipped","reason":"reward_amount_is_zero"}
    referrer,referred=int(referrer_user_id),int(referred_user_id)
    from telegram_identity import current
    with (get_db() if conn is None else nullcontext(conn)) as db,_atomic(db):
        referrer, referred = current(db, referrer), current(db, referred)
        if referrer == referred:
            raise ValueError("referrer and referred must belong to different identities")
        prior=db.execute("SELECT amount_toman,ledger_id FROM referral_rewards WHERE referrer_user_id=? AND referred_user_id=? AND reward_type=?",
                         (referrer,referred,reward_type)).fetchone()
        if prior:
            return {"status":"already_paid","amount_toman":int(prior[0]),"ledger_id":prior[1]}
        columns={r[1] for r in db.execute("PRAGMA table_info(financial_ledger)")}
        if {"ledger_scope","business_key","edge_id"} <= columns:
            from financial_service import _wallet_balance, post_entry, _sync_projection_cache
            ledger_order = order_id if db.execute("SELECT 1 FROM payment_orders WHERE order_id=?", (order_id,)).fetchone() else None
            balance=_wallet_balance(db,"root",referrer)+amount_toman
            ledger_id=post_entry(db,rep_id=None,user_id=referrer,transaction_type="credit",amount=amount_toman,
                balance_after=balance,description=description,actor_id=int(actor_id or referred),
                business_key=f"referral:{reward_type}:{referrer}:{referred}",merchant_key="root",ledger_scope="wallet",order_id=ledger_order)
            _sync_projection_cache(db,ledger_scope="wallet",merchant_key="root",user_id=referrer)
        else:
            balance=_credit_user_wallet(db.cursor(),referrer,amount_toman,description,int(actor_id),actor_name)
            ledger_id=db.execute("SELECT id FROM financial_ledger WHERE user_id=? ORDER BY id DESC LIMIT 1",(referrer,)).fetchone()[0]
        if not registration_service.record_reward(db,referrer_user_id=referrer,referred_user_id=referred,
                reward_type=reward_type,amount_toman=amount_toman,ledger_id=ledger_id,order_id=order_id):
            raise RuntimeError("referral reward could not be recorded")
        return {"status":"credited","amount_toman":amount_toman,"new_balance":balance,"ledger_id":ledger_id}


def list_unresolved_user_action_intents(limit: int = 30, user_id: int | None = None) -> list:
    """Purchase/renewal intents still holding a customer's money.

    ``processing`` means the panel call was never resolved; ``needs_reconciliation``
    means the outcome is genuinely ambiguous. Both keep the debit and the
    operation lock, so they are the queue the admin must settle by hand.
    """
    try:
        with get_db() as conn:
            params: list = []
            where = "i.status IN ('processing', 'needs_reconciliation')"
            if user_id is not None:
                where += " AND i.user_id = ?"
                params.append(int(user_id))
            params.append(max(1, int(limit)))
            rows = conn.execute(
                "SELECT i.intent_id, i.user_id, i.action_type, i.plan_name, i.plan_code, "
                "i.gb, i.days, i.amount, i.status, i.result_note, i.created_at, "
                "i.operation_lock_key, "
                "COALESCE(u.full_name, '') AS full_name, COALESCE(u.username, '') AS username "
                "FROM user_action_intents i "
                "LEFT JOIN bot_users u ON u.telegram_id = i.user_id "
                f"WHERE {where} ORDER BY i.created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def get_unresolved_user_action_intent(intent_id: str) -> dict | None:
    """One unresolved intent with its payer identity, for the admin card."""
    key = str(intent_id or "").strip()
    if not key:
        return None
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT i.*, COALESCE(u.full_name, '') AS full_name, "
                "COALESCE(u.username, '') AS username "
                "FROM user_action_intents i "
                "LEFT JOIN bot_users u ON u.telegram_id = i.user_id "
                "WHERE i.intent_id = ? "
                "AND i.status IN ('processing', 'needs_reconciliation')",
                (key,),
            ).fetchone()
            return dict(row) if row else None
    except sqlite3.OperationalError:
        return None


def apply_forum_topic_settings(mapping) -> int:
    """Persist provisioned topic thread ids without touching unrelated settings."""
    if not isinstance(mapping, dict):
        raise ValueError("topic settings mapping must be a dict")
    written = 0
    with get_db() as conn:
        cur = conn.cursor()
        for key, value in mapping.items():
            thread_id = int(value)
            if thread_id <= 0:
                continue
            cur.execute(
                "UPDATE system_settings SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?",
                (str(thread_id), str(key)),
            )
            written += cur.rowcount
        conn.commit()
    return written


def get_all_settings():
    with get_db() as conn:
        rows = conn.cursor().execute("SELECT * FROM system_settings ORDER BY key ASC").fetchall()
        return [dict(r) for r in rows]

# --- Reserved Packages Queue Management ---

def create_reservation(
    rep_id, account_code, email, plan_code, plan_name, gb, days, on_first_connect,
    charge_amount, actor_id, actor_name, confirmation_id=None, actor_role=None,
    confirmation_rep_id=None,
):
    """Create one pending reservation and charge the representative in one transaction."""
    charge_amount = int(charge_amount)
    if charge_amount < 0:
        raise ValueError("Reservation charge cannot be negative")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        confirmation_amount = None
        if confirmation_id:
            plan_row = cur.execute(
                "SELECT rep_price FROM pricing_plans WHERE plan_code=?",
                (str(plan_code),),
            ).fetchone()
            if not plan_row:
                raise ValueError("Quick-renew plan no longer exists")
            confirmation_amount = int(plan_row["rep_price"])
            _validate_account_renewal_confirmation_for_claim(
                cur, confirmation_id, actor_id, actor_role or "",
                rep_id, account_code, email, plan_code, plan_name, gb, days,
                confirmation_amount, confirmation_rep_id=confirmation_rep_id,
            )
        existing = cur.execute("""
            SELECT id FROM reserved_packages
            WHERE status = 'pending' AND LOWER(account_code) = LOWER(?)
            LIMIT 1
        """, (account_code,)).fetchone()
        if existing:
            raise ValueError("A pending reservation already exists for this account")

        if rep_id is not None and charge_amount > 0:
            rep = cur.execute(
                "SELECT balance_toman, credit_limit_toman FROM representatives WHERE id = ?",
                (rep_id,)
            ).fetchone()
            if not rep:
                raise ValueError("Representative not found")
            current_debt = int(rep["balance_toman"] or 0)
            credit_limit = int(rep["credit_limit_toman"] if rep["credit_limit_toman"] is not None else 5000000)
            if credit_limit > 0 and current_debt + charge_amount > credit_limit:
                raise ValueError("Representative credit limit would be exceeded")

        cur.execute("""
            INSERT INTO reserved_packages
            (rep_id, account_code, email, plan_code, plan_name, gb, days, on_first_connect, charge_amount, actor_id, actor_name, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
        """, (
            rep_id, account_code, email, plan_code, plan_name, float(gb), int(days),
            int(on_first_connect), charge_amount, actor_id, actor_name
        ))
        res_id = cur.lastrowid

        if rep_id is not None and charge_amount > 0:
            new_balance = _record_rep_ledger_entry(
                cur, rep_id, account_code, email, plan_code, "debit", charge_amount,
                f"رزرو بسته {plan_name}", actor_id, actor_name
            )
        else:
            new_balance = 0

        if confirmation_id:
            cur.execute("""
                UPDATE account_renewal_confirmations
                SET status='reserved', operation_ref_type='reservation',
                    operation_ref_id=?, operation_lock_key=NULL, operation_lock_token=NULL,
                    result_note='Reservation created and representative charge committed',
                    updated_at=CURRENT_TIMESTAMP
                WHERE intent_id=? AND actor_id=? AND status='pending'
            """, (str(res_id), str(confirmation_id), int(actor_id)))
            if cur.rowcount != 1:
                raise RuntimeError("Could not atomically claim quick-renew confirmation for reservation")

        _insert_audit(
            cur, rep_id, account_code, email, "create_reservation",
            actor_id, actor_name,
            {"res_id": res_id, "plan_code": plan_code, "plan_name": plan_name,
             "gb": gb, "days": days, "charge": charge_amount, "balance_after": new_balance},
            "success"
        )
        return res_id
def get_pending_reservation(account_code: str):
    if not account_code:
        return None
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("""
        SELECT * FROM reserved_packages
        WHERE status = 'pending' AND (LOWER(account_code) = ? OR LOWER(email) LIKE ?)
        ORDER BY id DESC LIMIT 1
        """, (account_code.lower(), f"%{account_code.lower()}%")).fetchone()
        return dict(row) if row else None

def get_reservation_by_id(res_id: int):
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT * FROM reserved_packages WHERE id = ?", (res_id,)).fetchone()
        return dict(row) if row else None

def get_all_pending_reservations():
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT r.*, rep.name as rep_name
        FROM reserved_packages r
        LEFT JOIN representatives rep ON r.rep_id = rep.id
        WHERE r.status = 'pending'
        ORDER BY r.id ASC
        """).fetchall()
        return [dict(r) for r in rows]

def activate_reservation(res_id: int, actor_id=0, actor_name="system"):
    """Mark a pending reservation activated once; return None on stale/replayed IDs."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT * FROM reserved_packages WHERE id = ? AND status = 'pending'",
            (res_id,)
        ).fetchone()
        if not row:
            return None
        if dict(row).get("order_id"):
            raise ValueError("رزرو سفارش فقط با بازخوانی تأییدشده فعال می‌شود.")
        cur.execute("""
            UPDATE reserved_packages
            SET status = 'activated', activated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
        """, (res_id,))
        if cur.rowcount != 1:
            return None
        data = dict(row)
        data["status"] = "activated"
        _insert_audit(
            cur, rep_id=row["rep_id"], account_code=row["account_code"], email=row["email"],
            action="activate_reservation", actor_id=actor_id, actor_name=actor_name,
            details={"res_id": res_id, "plan_code": row["plan_code"], "plan_name": row["plan_name"]},
            result_status="success"
        )
        return data
def resolve_reservation_activation(
    res_id: int, actor_id: int, actor_name: str, resolution: str, evidence_note: str
) -> dict:
    """Resolve an ambiguous reservation activation and consume its exact persistent lock."""
    res_id = int(res_id)
    choice = str(resolution or "").strip().upper()
    note = str(evidence_note or "").strip()
    if choice not in ("APPLIED", "NOT_APPLIED"):
        raise ValueError("Resolution must be APPLIED or NOT_APPLIED")
    prefix = "APPLIED:" if choice == "APPLIED" else "NOT_APPLIED:"
    if not note.startswith(prefix) or len(note) < len(prefix) + 15:
        raise ValueError(f"Evidence must start with {prefix} and contain at least 15 characters after it")

    lock_key = f"reservation-activation:{res_id}"
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT * FROM reserved_packages WHERE id=?", (res_id,)
        ).fetchone()
        if not row:
            raise ValueError("Reservation not found")
        reservation = dict(row)
        if reservation.get("order_id"):
            raise ValueError("تطبیق این سفارش به بازخوانی همان عملیات نیاز دارد.")
        if reservation["status"] not in ("pending", "activated"):
            raise ValueError(f"Reservation is already {reservation['status']} and cannot be activation-resolved")

        lock = cur.execute(
            "SELECT token, created_at FROM operation_locks WHERE lock_key=? AND expires_at>?",
            (lock_key, time.time()),
        ).fetchone()
        if not lock:
            raise ValueError("No active activation lock exists for this reservation")
        claim = None
        if cur.execute("SELECT 1 FROM sqlite_master WHERE name='reservation_activation_claims'").fetchone():
            claim = cur.execute('SELECT * FROM reservation_activation_claims WHERE reservation_id=?', (res_id,)).fetchone()
        if claim is not None:
            owned_account = cur.execute('SELECT token FROM operation_locks WHERE lock_key=?',
                                        (f"account:{claim['account_id']}",)).fetchone()
            if (str(lock['token']) != claim['reservation_token'] or owned_account is None
                    or str(owned_account['token']) != claim['account_token']):
                raise ValueError('Activation lock ownership changed; reconciliation cannot release another operation')
        elif reservation.get('account_id') and cur.execute('SELECT 1 FROM operation_locks WHERE lock_key=?',
                                                         (f"account:{reservation['account_id']}",)).fetchone():
            raise ValueError('Legacy account lock has no ownership proof')
        if choice == "NOT_APPLIED" and reservation["status"] == "activated":
            raise ValueError("Reservation is already marked activated; NOT_APPLIED would contradict local state")

        if choice == "APPLIED" and reservation["status"] == "pending":
            cur.execute("""
                UPDATE reserved_packages
                SET status='activated', activated_at=CURRENT_TIMESTAMP
                WHERE id=? AND status='pending'
            """, (res_id,))
            if cur.rowcount != 1:
                raise RuntimeError("Could not mark reservation activated during reconciliation")

        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (lock_key, lock["token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume exact reservation activation lock")

        if claim is not None:
            cur.execute('DELETE FROM operation_locks WHERE lock_key=? AND token=?',
                        (f"account:{claim['account_id']}", claim['account_token']))
            if cur.rowcount != 1:
                raise RuntimeError('Could not release owned account activation lock')
            cur.execute('DELETE FROM reservation_activation_claims WHERE reservation_id=?', (res_id,))
        if claim is not None and cur.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone():
            operation = cur.execute('SELECT * FROM panel_operations WHERE idempotency_key=?',
                                    (f"reservation:{res_id}:{claim['reservation_token']}",)).fetchone()
            if operation is not None:
                terminal = 'succeeded' if choice == 'APPLIED' else 'definite_failure'
                if operation['state'] in {'succeeded','definite_failure'} and operation['state'] != terminal:
                    raise ValueError('Reservation resolution contradicts its recorded panel operation')
                if choice == 'APPLIED':
                    from panel_effects import account_projection
                    target = json.loads(operation['expected_effect_json'])['target']
                    mapping = account_projection(target)
                    for column,value in mapping.items():
                        cur.execute(f'UPDATE accounts SET {column}=?,revision=revision+1 WHERE id=?', (value,claim['account_id']))
                cur.execute('UPDATE panel_operations SET state=?,lease_until=NULL,evidence_json=?,updated_at=? WHERE operation_id=?',
                            (terminal,json.dumps({'manual_resolution':choice,'reservation_id':res_id}),int(time.time()),operation['operation_id']))
        final_status = "activated" if choice == "APPLIED" else "pending"
        _insert_audit(
            cur, reservation.get("rep_id"), reservation["account_code"], reservation["email"],
            "resolve_reservation_activation", int(actor_id), str(actor_name or "Super Admin"),
            {
                "res_id": res_id, "resolution": choice, "evidence_note": note,
                "lock_key": lock_key, "lock_created_at": lock["created_at"],
                "previous_status": reservation["status"], "final_status": final_status,
            },
            "success",
        )
        return {
            "status": final_status, "reservation_id": res_id,
            "account_code": reservation["account_code"], "lock_key": lock_key,
            "rep_id": reservation.get("rep_id"),
        }


def cancel_reservation(res_id: int, actor_id=0, actor_name="admin"):
    """Cancel one pending reservation and refund its representative atomically."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        activation_lock = cur.execute(
            "SELECT 1 FROM operation_locks WHERE lock_key = ? AND expires_at > ?",
            (f"reservation-activation:{int(res_id)}", time.time())
        ).fetchone()
        if activation_lock:
            return None
        row = cur.execute(
            "SELECT * FROM reserved_packages WHERE id = ? AND status = 'pending'",
            (res_id,)
        ).fetchone()
        if not row:
            return None

        res_data = dict(row)
        if res_data.get("order_id"):
            # Never convert a captured order into a legacy representative credit.
            return None
        cur.execute(
            "UPDATE reserved_packages SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
            (res_id,)
        )
        if cur.rowcount != 1:
            return None

        refund_amount = int(res_data.get("charge_amount") or 0)
        new_bal = 0
        if res_data.get("rep_id") is not None and refund_amount > 0:
            new_bal = _record_rep_ledger_entry(
                cur, rep_id=res_data["rep_id"], account_code=res_data["account_code"],
                email=res_data["email"], plan_code=res_data["plan_code"],
                tx_type="credit", amount=refund_amount,
                description=f"لغو بسته رزرو {res_data['plan_name']} و عودت وجه",
                actor_id=actor_id, actor_name=actor_name
            )
        _insert_audit(
            cur, rep_id=res_data.get("rep_id"), account_code=res_data["account_code"],
            email=res_data["email"], action="cancel_reservation_refund",
            actor_id=actor_id, actor_name=actor_name,
            details={"res_id": res_id, "refund_amount": refund_amount, "new_balance": new_bal},
            result_status="success"
        )
        return res_data, new_bal
def get_pricing_plans(quick_only=False, active_only=False):
    with get_db() as conn:
        cur = conn.cursor()
        clauses = []
        if active_only:
            clauses.append("is_active = 1")
        if quick_only:
            clauses.append("is_quick = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = cur.execute(f"SELECT * FROM pricing_plans {where_sql} ORDER BY sort_order ASC").fetchall()
        return [dict(r) for r in rows]

def toggle_plan_active(plan_code: str) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        p = cur.execute("SELECT is_active FROM pricing_plans WHERE plan_code = ?", (plan_code,)).fetchone()
        curr = p["is_active"] if (p and p["is_active"] is not None) else 1
        new_val = 0 if curr == 1 else 1
        cur.execute("UPDATE pricing_plans SET is_active = ? WHERE plan_code = ?", (new_val, plan_code))
        conn.commit()
        return new_val

def get_plan(plan_code):
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT * FROM pricing_plans WHERE plan_code = ?", (plan_code,)).fetchone()
        return dict(row) if row else None

def update_plan_price(plan_code, rep_price=None, user_price=None):
    if rep_price is not None and int(rep_price) <= 0:
        raise ValueError("Representative price must be positive")
    if user_price is not None and int(user_price) <= 0:
        raise ValueError("User price must be positive")
    with get_db() as conn:
        cur = conn.cursor()
        if rep_price is not None and user_price is not None:
            cur.execute(
                "UPDATE pricing_plans SET rep_price = ?, user_price = ? WHERE plan_code = ?",
                (int(rep_price), int(user_price), plan_code)
            )
        elif rep_price is not None:
            cur.execute("UPDATE pricing_plans SET rep_price = ? WHERE plan_code = ?", (int(rep_price), plan_code))
        elif user_price is not None:
            cur.execute("UPDATE pricing_plans SET user_price = ? WHERE plan_code = ?", (int(user_price), plan_code))
        else:
            raise ValueError("At least one price must be supplied")
        if cur.rowcount != 1:
            return None
    return get_plan(plan_code)
def add_or_update_plan(plan_code, name, gb, days, rep_price, user_price, is_quick=0, *, start_policy=None):
    plan_code = str(plan_code or "").strip()
    name = str(name or "").strip()
    gb = float(gb)
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError("Plan duration must be an integer between 1 and 3650 days")
    rep_price, user_price = int(rep_price), int(user_price)
    if not plan_code or not name or gb <= 0 or rep_price <= 0 or user_price <= 0:
        raise ValueError("Plan code/name, volume, duration and both prices must be valid positive values")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO pricing_plans (plan_code, name, gb, days, rep_price, user_price, is_quick, sort_order)
        VALUES (?, ?, ?, ?, ?, ?, ?, (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM pricing_plans))
        ON CONFLICT(plan_code) DO UPDATE SET
            name = excluded.name,
            gb = excluded.gb,
            days = excluded.days,
            rep_price = excluded.rep_price,
            user_price = excluded.user_price,
            is_quick = excluded.is_quick
        """, (plan_code, name, gb, days, rep_price, user_price, int(bool(is_quick))))
        if start_policy is not None:
            conn.execute("UPDATE pricing_plans SET start_policy=? WHERE plan_code=?", (start_policy, plan_code))
        conn.commit()
        log_audit(
            rep_id=None, account_code=plan_code, email=None, action="add_or_update_plan",
            actor_id=0, actor_name="admin",
            details={"name": name, "gb": gb, "days": days, "rep_price": rep_price, "user_price": user_price, "is_quick": is_quick},
            result_status="success"
        )
        return get_plan(plan_code)
def delete_plan(plan_code: str) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        pending = cur.execute(
            "SELECT 1 FROM reserved_packages WHERE plan_code = ? AND status = 'pending' LIMIT 1",
            (plan_code,)
        ).fetchone()
        if pending:
            raise ValueError("Cannot delete a plan while pending reservations use it")
        cur.execute("DELETE FROM pricing_plans WHERE plan_code = ?", (plan_code,))
        return cur.rowcount == 1
def get_all_reps():
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT r.*, COUNT(a.id) as account_count 
        FROM representatives r 
        LEFT JOIN accounts a ON a.rep_id = r.id 
        GROUP BY r.id
        """).fetchall()
        return [dict(r) for r in rows]

def get_rep_by_id(rep_id):
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT * FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        return dict(row) if row else None

def get_rep_by_code(rep_code):
    if not rep_code:
        return None
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT * FROM representatives WHERE LOWER(rep_code) = ?", (rep_code.lower(),)).fetchone()
        return dict(row) if row else None

def get_all_active_reps():
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT * FROM representatives WHERE is_active = 1"
            + representative_not_deleted_clause(conn)  # CP0166 SVC-07
        ).fetchall()
        return [dict(r) for r in rows]

def add_or_update_rep(rep_code, name, telegram_id, group_id, topic_id, scope_filter):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO representatives(rep_code,name,telegram_id,group_id,topic_id,scope_filter,is_active) "
                     "VALUES(?,?,?,?,?,?,1) ON CONFLICT(rep_code) DO UPDATE SET name=excluded.name,"
                     "telegram_id=excluded.telegram_id,group_id=excluded.group_id,topic_id=excluded.topic_id,scope_filter=excluded.scope_filter",
                     (rep_code,name,telegram_id,group_id,topic_id,scope_filter))
        if _table_present(conn,"rep_edges"):
            import rep_tree_service
            row = conn.execute("SELECT * FROM representatives WHERE rep_code=?",(rep_code,)).fetchone()
            rep_tree_service.link_rep_edge(conn,int(row["id"]),row["parent_rep_id"],
                billing_mode=row["billing_mode"],credit_limit_toman=int(row["credit_limit_toman"] or 0))


def get_bot_users_page(page=1, page_size=10):
    """Count and read one deterministic page from the same SQLite snapshot."""
    size = max(1, min(int(page_size), 100))
    with get_db() as conn:
        conn.execute("BEGIN")
        total = int(conn.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0])
        pages = max(1, (total + size - 1) // size)
        selected = max(1, min(int(page), pages))
        rows = conn.execute("""
            WITH page AS (
                SELECT * FROM bot_users ORDER BY created_at DESC,telegram_id DESC LIMIT ? OFFSET ?
            )
            SELECT u.*, r.name AS rep_name,
                (SELECT COUNT(*) FROM accounts a WHERE a.owner_tg_id=u.telegram_id) AS linked_accounts_count
            FROM page u LEFT JOIN representatives r ON u.rep_id=r.id
            ORDER BY u.created_at DESC,u.telegram_id DESC
        """, (size, (selected-1)*size)).fetchall()
        return [dict(row) for row in rows], total, selected, pages


def get_all_bot_users():
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT u.*, r.name as rep_name, COUNT(a.id) as linked_accounts_count
        FROM bot_users u
        LEFT JOIN representatives r ON u.rep_id = r.id
        LEFT JOIN accounts a ON a.owner_tg_id = u.telegram_id
        GROUP BY u.telegram_id
        ORDER BY u.created_at DESC
        """).fetchall()
        return [dict(r) for r in rows]

def get_account_by_code_or_email(identifier: str) -> dict | None:
    """Return a minimal account DTO; secret columns never cross this reader boundary."""
    value = str(identifier or "").strip()
    if not value:
        return None
    with get_db() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        optional = {
            "owner_tg_id": "NULL AS owner_tg_id",
            "customer_name": "'' AS customer_name",
            "enable": "1 AS enable",
            "total_gb": "0 AS total_gb",
            "expiry_time": "0 AS expiry_time",
            "panel_id": "NULL AS panel_id",
            "revision": "1 AS revision",
        }
        selected = [
            "a.id",
            "a.rep_id",
            "a.account_code",
            "a.email",
        ]
        selected.extend(
            f"a.{name}" if name in columns else expression
            for name, expression in optional.items()
        )
        selected.append("r.name AS rep_name")
        rows = conn.execute(
            "SELECT " + ",".join(selected) + """
            FROM accounts AS a
            LEFT JOIN representatives AS r ON r.id=a.rep_id
            WHERE (LOWER(a.account_code)=LOWER(?) OR LOWER(a.email)=LOWER(?))
            """ + (" AND a.deleted_at IS NULL " if "deleted_at" in columns else "") + """
            ORDER BY a.id
            """,
            (value, value),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError("Account identifier is ambiguous")
        return dict(rows[0]) if rows else None


def read_account_sub_id(account_id: int) -> str | None:
    """Decrypt only a migrated sub_id_cipher; never fall back to legacy plaintext."""
    if isinstance(account_id, bool) or int(account_id) <= 0:
        raise ValueError("account_id must be a positive integer")
    with get_db() as conn:
        row = conn.execute(
            "SELECT sub_id_cipher FROM accounts WHERE id=? AND deleted_at IS NULL",
            (int(account_id),),
        ).fetchone()
    if row is None:
        return None
    cipher = row["sub_id_cipher"] if "sub_id_cipher" in row.keys() else None
    if not cipher:
        raise ValueError("account subscription secret is not migrated; plaintext fallback is disabled")
    from crypto_store import decrypt_secret
    return decrypt_secret(str(cipher), "hstagent/columns/v1")


def reassign_account(account_code, new_rep_id=None, new_owner_tg_id=None, to_pool: bool = False, actor_id: int = 0, actor_name: str = 'Admin'):
    """Atomically assign to a representative, end user, or the free pool; audit the change."""
    if not account_code:
        return {'status': 'error', 'message': 'شناسه اکانت الزامی است.'}
    if to_pool:
        if new_rep_id is not None or new_owner_tg_id is not None:
            return {'status': 'error', 'message': 'برای انتقال به استخر آزاد نباید مقصد دیگری تعیین شود.'}
    elif (new_rep_id is None) == (new_owner_tg_id is None):
        return {'status': 'error', 'message': 'یک مقصد معتبر (نماینده یا کاربر) باید مشخص شود.'}
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('BEGIN IMMEDIATE')
        row = cur.execute('''
            SELECT * FROM accounts
            WHERE LOWER(account_code) = LOWER(?) OR LOWER(email) = LOWER(?)
            LIMIT 1
        ''', (str(account_code), str(account_code))).fetchone()
        if not row:
            return {'status': 'error', 'message': 'اکانت یافت نشد.'}
        old_rep_id = row['rep_id']
        old_owner_tg_id = row['owner_tg_id']
        destination = {'type': 'pool', 'rep_id': None, 'owner_tg_id': None}
        if to_pool:
            cur.execute('UPDATE accounts SET rep_id=NULL, owner_tg_id=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?', (row['id'],))
        elif new_rep_id is not None:
            try:
                target_rep_id = int(new_rep_id)
            except (TypeError, ValueError):
                return {'status': 'error', 'message': 'شناسه نماینده مقصد معتبر نیست.'}
            rep = cur.execute('SELECT id, name FROM representatives WHERE id=? AND is_active=1', (target_rep_id,)).fetchone()
            if not rep:
                return {'status': 'error', 'message': 'نماینده مقصد یافت نشد یا فعال نیست.'}
            cur.execute('UPDATE accounts SET rep_id=?, owner_tg_id=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?', (target_rep_id, row['id']))
            destination = {'type': 'rep', 'rep_id': target_rep_id, 'rep_name': rep['name'], 'owner_tg_id': None}
        else:
            try:
                target_user_id = int(new_owner_tg_id)
            except (TypeError, ValueError):
                return {'status': 'error', 'message': 'Chat ID مقصد معتبر نیست.'}
            if target_user_id <= 0:
                return {'status': 'error', 'message': 'Chat ID مقصد باید عددی مثبت باشد.'}
            user = cur.execute('SELECT telegram_id FROM bot_users WHERE telegram_id=?', (target_user_id,)).fetchone()
            if not user:
                return {'status': 'error', 'message': 'کاربر مقصد در سیستم ثبت نشده است.'}
            cur.execute('UPDATE accounts SET owner_tg_id=?, rep_id=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?', (target_user_id, row['id']))
            destination = {'type': 'user', 'rep_id': None, 'owner_tg_id': target_user_id}
        _insert_audit(
            cur,
            new_rep_id if new_rep_id is not None and not to_pool else old_rep_id,
            row['account_code'], row['email'], 'reassign_account', int(actor_id or 0), actor_name or 'Admin',
            {'from': {'rep_id': old_rep_id, 'owner_tg_id': old_owner_tg_id}, 'to': destination, 'to_pool': bool(to_pool)},
            'success',
        )
        return {'status': 'ok', 'account_code': row['account_code'], 'destination': destination}
def _legacy_account_renewal_busy(conn, lock_key, now):
    """Fence legacy renewal aliases against the canonical account lock."""
    if not lock_key.startswith("account-renewal:"):
        return False
    from operation_service import account_operation_busy

    code = lock_key.removeprefix("account-renewal:")
    rows = conn.execute("SELECT id FROM accounts WHERE LOWER(account_code)=?", (code,)).fetchall()
    return any(account_operation_busy(conn, row[0], code, now) for row in rows)


def acquire_operation_lock(lock_key: str, ttl_seconds: int | None = 300) -> str | None:
    """Acquire a DB-backed operation lease.

    Pass ttl_seconds=None for an unresolved external side effect. Such a lock
    never expires automatically and must be resolved by a Super Admin after
    inspecting the external panel and local state.
    """
    key = str(lock_key or "").strip()
    if not key:
        raise ValueError("Operation lock key is required")
    ttl = None if ttl_seconds is None else max(1, int(ttl_seconds))
    token = uuid.uuid4().hex
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        now = time.time()
        expires_at = 253402300799.0 if ttl is None else now + ttl
        cur.execute("DELETE FROM operation_locks WHERE expires_at <= ?", (now,))
        row = cur.execute(
            "SELECT token FROM operation_locks WHERE lock_key = ?", (key,)
        ).fetchone()
        if row or _legacy_account_renewal_busy(conn, key, now):
            return None
        cur.execute(
            "INSERT INTO operation_locks (lock_key, token, expires_at) VALUES (?, ?, ?)",
            (key, token, expires_at)
        )
        return token


def get_operation_locks() -> list[dict]:
    """List active operation leases and linked recovery intent metadata, never tokens."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT o.lock_key, o.expires_at, o.created_at,
                   COALESCE(i.intent_id, r.intent_id, rr.intent_id, ac.intent_id,
                       CASE WHEN rp.id IS NOT NULL THEN 'reservation:' || CAST(rp.id AS TEXT) END) AS intent_id,
                   COALESCE(i.action_type, r.action_type,
                       CASE WHEN rr.intent_id IS NOT NULL THEN 'renew'
                            WHEN ac.intent_id IS NOT NULL THEN 'admin_renewal'
                            WHEN rp.id IS NOT NULL THEN 'reservation_activation' END) AS action_type,
                   COALESCE(i.user_id, r.actor_tg_id, rr.actor_tg_id, ac.actor_id, rp.actor_id) AS user_id,
                   COALESCE(i.account_code, r.account_code, rr.account_code, ac.account_code, rp.account_code) AS account_code,
                   COALESCE(i.status, r.status, rr.status, ac.status, rp.status) AS intent_status,
                   CASE
                       WHEN r.intent_id IS NOT NULL OR rr.intent_id IS NOT NULL THEN 'representative'
                       WHEN i.intent_id IS NOT NULL THEN 'end_user'
                       WHEN ac.intent_id IS NOT NULL THEN 'super_admin'
                       WHEN rp.id IS NOT NULL AND rp.rep_id IS NOT NULL THEN 'representative'
                       WHEN rp.id IS NOT NULL THEN 'super_admin'
                       ELSE 'unlinked'
                   END AS intent_owner_type,
                   rp.id AS reservation_id
            FROM operation_locks o
            LEFT JOIN user_action_intents i
              ON i.operation_lock_key = o.lock_key
             AND i.operation_lock_token = o.token
            LEFT JOIN rep_action_intents r
              ON r.operation_lock_key = o.lock_key
             AND r.operation_lock_token = o.token
            LEFT JOIN rep_renewal_intents rr
              ON rr.operation_lock_key = o.lock_key
             AND rr.operation_lock_token = o.token
            LEFT JOIN reserved_packages rp
              ON o.lock_key = 'reservation-activation:' || CAST(rp.id AS TEXT)
            LEFT JOIN account_renewal_confirmations ac
              ON ac.operation_lock_key = o.lock_key
             AND ac.operation_lock_token = o.token
             AND ac.operation_ref_type = 'admin_renewal'
             AND ac.status IN ('processing', 'needs_reconciliation')
            WHERE o.expires_at > ?
            ORDER BY o.created_at ASC
        """, (time.time(),)).fetchall()
        return [dict(row) for row in rows]


def resolve_operation_lock(
    lock_key: str, actor_id: int, actor_name: str, evidence_note: str
) -> bool:
    """Release an unresolved operation lock after an administrator records evidence."""
    key = str(lock_key or "").strip()
    note = str(evidence_note or "").strip()
    if not key or len(note) < 15:
        raise ValueError("A lock key and evidence note of at least 15 characters are required")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT lock_key, created_at FROM operation_locks WHERE lock_key = ?",
            (key,)
        ).fetchone()
        if not row:
            return False
        linked_intent = cur.execute("""
            SELECT intent_id, status, 'end_user' AS owner_type, action_type FROM user_action_intents
            WHERE operation_lock_key = ?
              AND operation_lock_token = (
                  SELECT token FROM operation_locks WHERE lock_key = ?
              )
              AND status IN ('processing', 'needs_reconciliation')
            UNION ALL
            SELECT intent_id, status, 'representative' AS owner_type, action_type FROM rep_action_intents
            WHERE operation_lock_key = ?
              AND operation_lock_token = (
                  SELECT token FROM operation_locks WHERE lock_key = ?
              )
              AND status IN ('processing', 'needs_reconciliation')
            UNION ALL
            SELECT intent_id, status, 'representative' AS owner_type, 'renew' AS action_type
            FROM rep_renewal_intents
            WHERE operation_lock_key = ?
              AND operation_lock_token = (
                  SELECT token FROM operation_locks WHERE lock_key = ?
              )
              AND status IN ('processing', 'needs_reconciliation')
            UNION ALL
            SELECT 'reservation:' || CAST(id AS TEXT), status,
                   CASE WHEN rep_id IS NULL THEN 'super_admin' ELSE 'representative' END AS owner_type,
                   'reservation_activation' AS action_type
            FROM reserved_packages
            WHERE ('reservation-activation:' || CAST(id AS TEXT)) = ?
              AND status IN ('pending', 'activated')
            UNION ALL
            SELECT intent_id, status, 'super_admin' AS owner_type, 'admin_renewal' AS action_type
            FROM account_renewal_confirmations
            WHERE operation_lock_key = ?
              AND operation_lock_token = (
                  SELECT token FROM operation_locks WHERE lock_key = ?
              )
              AND operation_ref_type = 'admin_renewal'
              AND status IN ('processing', 'needs_reconciliation')
            LIMIT 1
        """, (key, key, key, key, key, key, key, key, key)).fetchone()
        if linked_intent:
            if linked_intent["action_type"] == "reservation_activation":
                resolve_command = "/resolvereservation"
            elif linked_intent["action_type"] == "admin_renewal":
                resolve_command = "/resolveadminrenewal"
            elif linked_intent["owner_type"] == "end_user":
                resolve_command = "/resolveintent"
            elif linked_intent["action_type"] == "renew":
                resolve_command = "/resolvereprenewal"
            else:
                resolve_command = "/resolverepintent"
            raise ValueError(
                f"Operation lock belongs to {linked_intent['owner_type']} action intent {linked_intent['intent_id']} "
                f"({linked_intent['status']}); use {resolve_command} so ledger and intent state are reconciled together"
            )
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key = ?",
            (key,)
        )
        deleted = cur.rowcount
        if deleted != 1:
            return False
        _insert_audit(
            cur, rep_id=None, account_code="", email="", action="resolve_operation_lock",
            actor_id=actor_id, actor_name=actor_name,
            details={"lock_key": key, "lock_created_at": row["created_at"], "evidence_note": note},
            result_status="success"
        )
        return True


def release_operation_lock(lock_key: str, token: str) -> bool:
    """Release a lease only when the supplied token still owns it."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key = ? AND token = ?",
            (str(lock_key), str(token))
        )
        return cur.rowcount == 1


def acquire_renewal_lock(account_code: str, ttl_seconds: int = 20) -> bool:
    """Prevent concurrent repeated renewal requests for the same account."""
    code = str(account_code or "").strip().lower()
    return bool(acquire_operation_lock(f"renewal:{code}", ttl_seconds))

# --- Financial Ledger & Accounting ---

def record_ledger_entry(rep_id, account_code, email, plan_code, tx_type, amount, description, actor_id, actor_name):
    """Atomically updates representative balance and its ledger entry."""
    if not rep_id:
        if int(amount) <= 0:
            raise ValueError("Financial amount must be positive")
        return 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        new_balance = _record_rep_ledger_entry(
            cur, rep_id, account_code, email, plan_code, tx_type, amount,
            description, actor_id, actor_name
        )
        _insert_audit(
            cur, rep_id, account_code, email, f"financial_{tx_type}",
            actor_id, actor_name,
            {"amount": int(amount), "plan_code": plan_code, "description": description, "balance_after": new_balance},
            "success"
        )
        return new_balance
def register_rep_payment(rep_id, amount, description, actor_id, actor_name, *, edge_id=None, business_key=None):
    from settlement_service import manual_payment
    with get_db() as conn:
        return manual_payment(conn, rep_id=rep_id, amount=amount, description=description,
                              actor_id=actor_id, actor_name=actor_name, edge_id=edge_id,
                              business_key=business_key)

record_payment = register_rep_payment

def record_charge(rep_id, account_code, email, plan_code, amount, description, actor_id=0, actor_name="Admin"):
    return record_ledger_entry(
        rep_id=rep_id,
        account_code=account_code,
        email=email,
        plan_code=plan_code,
        tx_type="debit",
        amount=amount,
        description=description,
        actor_id=actor_id,
        actor_name=actor_name
    )

def get_rep_financial_summary(rep_id):
    with get_db() as conn:
        cur = conn.cursor()
        rep = cur.execute("SELECT * FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        if not rep:
            return None
        total_debits = cur.execute("SELECT COALESCE(SUM(amount), 0) FROM financial_ledger WHERE rep_id = ? AND transaction_type = 'debit'", (rep_id,)).fetchone()[0]
        total_credits = cur.execute("SELECT COALESCE(SUM(amount), 0) FROM financial_ledger WHERE rep_id = ? AND transaction_type = 'credit'", (rep_id,)).fetchone()[0]
        tx_count = cur.execute("SELECT COUNT(*) FROM financial_ledger WHERE rep_id = ?", (rep_id,)).fetchone()[0]
        edges = cur.execute("SELECT id FROM rep_edges WHERE child_rep_id=?", (rep_id,)).fetchall() if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rep_edges'").fetchone() else []
        opening_debt = other_credits = 0
        balance = rep["balance_toman"] or 0
        if edges:
            from financial_service import _edge_debt
            balance = sum(_edge_debt(conn, row[0]) for row in edges)
            totals = cur.execute(
                "SELECT COALESCE(SUM(CASE WHEN transaction_type='debit' THEN amount ELSE 0 END),0),"
                "COALESCE(SUM(CASE WHEN transaction_type='credit' AND (business_key LIKE 'manual-settlement:%' "
                "OR business_key LIKE 'receipt:%:rep-settlement') THEN amount ELSE 0 END),0),"
                "COALESCE(SUM(CASE WHEN transaction_type='credit' AND NOT (COALESCE(business_key,'') LIKE 'manual-settlement:%' "
                "OR COALESCE(business_key,'') LIKE 'receipt:%:rep-settlement') THEN amount ELSE 0 END),0) "
                "FROM financial_ledger WHERE edge_id IN (SELECT id FROM rep_edges WHERE child_rep_id=?) "
                "AND ledger_scope='edge'", (rep_id,),
            ).fetchone()
            total_debits, total_credits, other_credits = totals
            opening_debt = sum((cur.execute("SELECT balance_after FROM financial_ledger WHERE edge_id=? "
                              "AND ledger_scope='edge' AND transaction_type='opening_anchor' ORDER BY id DESC LIMIT 1",
                              (row[0],)).fetchone() or [0])[0] for row in edges)
        return {
            "rep_name": rep["name"],
            "rep_code": rep["rep_code"],
            "balance_toman": balance,
            "opening_debt": opening_debt,
            "other_edge_credits": other_credits,
            "total_debits": total_debits,
            "total_credits": total_credits,
            "tx_count": tx_count
        }

def get_rep_balance(rep_id: int) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        rep = cur.execute("SELECT balance_toman FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        return (rep["balance_toman"] or 0) if rep else 0

def get_recent_ledger_entries(rep_id=None, limit=10):
    with get_db() as conn:
        cur = conn.cursor()
        query = """
        SELECT l.*, 
               r.name as rep_name,
               u.full_name as user_full_name,
               u.username as user_username
        FROM financial_ledger l
        LEFT JOIN representatives r ON l.rep_id = r.id
        LEFT JOIN bot_users u ON l.user_id = u.telegram_id
        """
        if rep_id:
            query += " WHERE l.rep_id = ? ORDER BY l.id DESC LIMIT ?"
            rows = cur.execute(query, (rep_id, limit)).fetchall()
        else:
            query += " ORDER BY l.id DESC LIMIT ?"
            rows = cur.execute(query, (limit,)).fetchall()
        return [dict(r) for r in rows]


# --- Profile 360: lifetime aggregates and internal notes ---------------------

_PROFILE_NOTES_DDL = """
CREATE TABLE IF NOT EXISTS profile_admin_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_tg_id INTEGER NOT NULL,
    author_tg_id INTEGER NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def ensure_profile_notes_table(conn) -> None:
    """Create the internal-notes table on first use.

    ``init_db`` creates it too, but a database restored from a backup, a test
    fixture or an audit clone predates that call. A reader that assumed the
    table exists raised ``OperationalError: no such table`` and turned the whole
    profile page into a crash, so every accessor here guarantees it first.
    """
    conn.execute(_PROFILE_NOTES_DDL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_profile_notes_subject "
        "ON profile_admin_notes(subject_tg_id, created_at)"
    )


_TICKET_STATUSES_DDL = """
CREATE TABLE IF NOT EXISTS ticket_statuses (
    code TEXT PRIMARY KEY,
    title_fa TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '',
    group_key TEXT NOT NULL DEFAULT 'open',
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    is_system INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
)
"""

# The four lifecycle states the operator has always seen. They are seeded as
# system rows so an existing deployment keeps behaving identically, and the root
# can add, rename, recolour, reorder or disable any of them afterwards.
#
# The wording is part of a frozen contract, not free copy: every "open" state
# must read as «باز» and the answered state must mention «پاسخ», because
# ``tests/test_v52_bugfix_s52.py`` asserts exactly that against
# ``support_service.ticket_status_label``. Seeding a different wording silently
# broke that contract, so the labels below are the ones the contract pins.
_TICKET_STATUS_SEED = (
    ("unseen", "باز", "🟢", "open", 10),
    ("escalated", "باز (ارجاع‌شده)", "🟠", "open", 20),
    ("answered", "در حال بررسی / پاسخ‌داده‌شده", "🟡", "answered", 30),
    ("closed", "بسته شده", "🔴", "closed", 40),
)

# Titles an earlier build of this catalog seeded for the two rows whose wording
# violated the contract above. A system row still carrying one of these was never
# renamed by the operator, so reconciling it is safe; a row the root did rename is
# left exactly as the operator left it.
_SUPERSEDED_STATUS_TITLES: dict[str, tuple[str, ...]] = {
    "escalated": ("ارجاع‌شده",),
    "answered": ("در حال بررسی",),
}


def ensure_ticket_statuses_table(conn) -> None:
    """Create and seed the dynamic ticket-status catalog on first use.

    Lazy and idempotent for the same reason as the notes table: a restored
    backup or an audit clone predates ``init_db``. Seeding uses
    ``INSERT OR IGNORE`` so an operator's own edits are never overwritten, and a
    system row that still carries a superseded wording is reconciled to the
    contract wording once — an operator rename is never touched.
    """
    conn.execute(_TICKET_STATUSES_DDL)
    conn.executemany(
        "INSERT OR IGNORE INTO ticket_statuses("
        "code,title_fa,emoji,group_key,sort_order,is_active,is_system,"
        "created_at,updated_at) VALUES(?,?,?,?,?,1,1,0,0)",
        [(code, title, emoji, group, order) for code, title, emoji, group, order
         in _TICKET_STATUS_SEED],
    )
    for code, title, emoji, group, order in _TICKET_STATUS_SEED:
        superseded = _SUPERSEDED_STATUS_TITLES.get(code)
        if not superseded:
            continue
        conn.execute(
            "UPDATE ticket_statuses SET title_fa=?,emoji=?,group_key=?,sort_order=? "
            "WHERE code=? AND is_system=1 AND title_fa IN ("
            + ",".join("?" for _ in superseded) + ")",
            (title, emoji, group, order, code, *superseded),
        )


_DIGITAL_PRODUCT_GUIDE_DDL = (
    "ALTER TABLE digital_products ADD COLUMN usage_guide TEXT NOT NULL DEFAULT ''"
)


def ensure_product_usage_guide_column(conn) -> None:
    """Add ``digital_products.usage_guide`` on first use.

    A nineteenth migration file is not allowed (the schema_migrations count is
    frozen at 18), so the column is added lazily and idempotently. A restored
    backup or an audit clone predates ``init_db`` and needs the same guarantee.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(digital_products)")}
    if not columns:
        return
    if "usage_guide" not in columns:
        conn.execute(_DIGITAL_PRODUCT_GUIDE_DDL)


def get_profile_lifetime_totals(tg_id: int, rep_id: int | None = None) -> dict:
    """Lifetime deposits and purchases for one person, from the append-only ledger.

    A representative's money moves under ``rep_id`` and a customer's under
    ``user_id``, and the same person only ever has one of the two, so summing
    both keys cannot double-count. ``financial_ledger`` is append-only by trigger,
    which makes it the only trustworthy source for a lifetime figure — a wallet
    balance is a snapshot, not a history.
    """
    try:
        subject = int(tg_id)
    except (TypeError, ValueError):
        return {"deposits_toman": 0, "purchases_toman": 0, "net_toman": 0}
    try:
        rep = int(rep_id) if rep_id else 0
    except (TypeError, ValueError):
        rep = 0
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN transaction_type = 'credit' THEN amount END), 0) AS credits,
              COALESCE(SUM(CASE WHEN transaction_type = 'debit'  THEN amount END), 0) AS debits
            FROM financial_ledger
            WHERE (user_id = ? OR (? > 0 AND rep_id = ?))
            """,
            (subject, rep, rep),
        ).fetchone()
    credits = int(row["credits"] or 0)
    debits = int(row["debits"] or 0)
    return {
        "deposits_toman": credits,
        "purchases_toman": debits,
        "net_toman": credits - debits,
    }


def add_profile_note(subject_tg_id: int, author_tg_id: int, author_name: str, body: str) -> int:
    """Append one internal, admin-only note to a profile. Returns its id."""
    text = str(body or "").strip()
    if not text:
        raise ValueError("note body must not be empty")
    with get_db() as conn:
        cur = conn.cursor()
        ensure_profile_notes_table(cur)
        cur.execute(
            "INSERT INTO profile_admin_notes "
            "(subject_tg_id, author_tg_id, author_name, body) VALUES (?, ?, ?, ?)",
            (int(subject_tg_id), int(author_tg_id), str(author_name or "")[:120], text[:2000]),
        )
        conn.commit()
        return int(cur.lastrowid)


def get_profile_notes(subject_tg_id: int, limit: int = 5) -> list:
    """Newest-first internal notes for one profile."""
    with get_db() as conn:
        ensure_profile_notes_table(conn)
        rows = conn.execute(
            "SELECT * FROM profile_admin_notes WHERE subject_tg_id=? "
            "ORDER BY id DESC LIMIT ?",
            (int(subject_tg_id), max(1, int(limit))),
        ).fetchall()
        return [dict(r) for r in rows]


def count_profile_notes(subject_tg_id: int) -> int:
    with get_db() as conn:
        ensure_profile_notes_table(conn)
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM profile_admin_notes WHERE subject_tg_id=?",
            (int(subject_tg_id),),
        ).fetchone()
        return int(row["n"] or 0)

def get_financial_ledger_paginated(
    rep_id=None, page=1, page_size=10, *, scope=None, merchant_key=None, edge_id=None,
) -> tuple[list, int, int]:
    """Read a merchant/edge-scoped ledger page; root-wide access must be explicit.

    scope='rep' includes that merchant's own historical rows and
    identifiable legacy rows. It never widens to another merchant's rows.
    scope='edge' pins one edge's postings owned by the specified historical merchant.
    """
    page_size = max(1, min(int(page_size), 100))
    page = max(1, int(page))
    # Compatibility for the original admin reader: rep_id=None represented
    # the root ledger; all new scoped callers should pass scope explicitly.
    selected_scope = str(scope or ("rep" if rep_id is not None else "root")).strip().lower()
    if selected_scope not in {"root", "rep", "merchant", "edge"}:
        raise ValueError("an explicit root, rep, merchant or edge ledger scope is required")

    params = []
    if selected_scope == "root":
        if rep_id is not None or merchant_key is not None or edge_id is not None:
            raise ValueError("root ledger scope cannot be combined with a narrower selector")
        base_where = "1=1"
    elif selected_scope == "rep":
        if isinstance(rep_id, bool) or rep_id is None or int(rep_id) <= 0:
            raise ValueError("rep scope requires a positive rep_id")
        selected_merchant = f"rep:{int(rep_id)}"
        if merchant_key is not None and str(merchant_key) != selected_merchant:
            raise PermissionError("representative cannot read another merchant")
        base_where = (
            "(l.merchant_key=? OR "
            "(l.rep_id=? AND l.ledger_scope='legacy'))"
        )
        params.extend((selected_merchant, int(rep_id)))
        if edge_id is not None:
            base_where += " AND l.edge_id=? AND l.merchant_key=?"
            params.extend((int(edge_id), selected_merchant))
    elif selected_scope == "merchant":
        selected_merchant = str(merchant_key or "").strip()
        if not selected_merchant or len(selected_merchant) > 200:
            raise ValueError("merchant scope requires a canonical merchant_key")
        if edge_id is not None:
            raise ValueError("merchant scope cannot be widened with an edge selector")
        base_where = "l.merchant_key=?"
        params.append(selected_merchant)
    else:
        if edge_id is None or isinstance(edge_id, bool) or int(edge_id) <= 0:
            raise ValueError("edge scope requires a positive edge_id")
        selected_merchant = str(merchant_key or "").strip()
        if not selected_merchant:
            raise ValueError("edge scope requires the owning merchant_key")
        base_where = "l.edge_id=? AND l.merchant_key=?"
        params.extend((int(edge_id), selected_merchant))

    with get_db() as conn:
        cur = conn.cursor()
        columns = {row["name"] for row in cur.execute("PRAGMA table_info(financial_ledger)")}
        if selected_scope != "root" and not {"merchant_key", "edge_id", "ledger_scope"}.issubset(columns):
            # Pre-W09 databases have no merchant/edge columns. Preserve the
            # historical rep reader only as an own-rep subset; never widen it.
            if selected_scope == "rep" and edge_id is None:
                base_where = "l.rep_id=?"
                params = [int(rep_id)]
            else:
                raise ValueError("scoped ledger schema is unavailable; refusing a broad legacy read")
        opening_expr = "LOWER(COALESCE(l.transaction_type,'')) IN ('opening','opening_anchor','opening_balance')"
        if "business_key" in columns:
            opening_expr += " OR LOWER(COALESCE(l.business_key,'')) LIKE 'opening:%'"
        total = cur.execute(
            f"SELECT COUNT(*) FROM financial_ledger l WHERE {base_where}", tuple(params)
        ).fetchone()[0]
        total_pages = max(1, (int(total) + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        query = f"""
            SELECT l.*,
                   r.name AS rep_name,
                   r.rep_code AS rep_code,
                   u.full_name AS user_full_name,
                   u.username AS user_username,
                   CASE WHEN ({opening_expr}) THEN 1 ELSE 0 END AS is_opening_anchor,
                   CASE WHEN ({opening_expr}) THEN 0 ELSE l.amount END AS sales_amount
            FROM financial_ledger l
            LEFT JOIN representatives r ON l.rep_id=r.id
            LEFT JOIN bot_users u ON l.user_id=u.telegram_id
            WHERE {base_where}
            ORDER BY l.id DESC
            LIMIT ? OFFSET ?
        """
        rows = cur.execute(query, tuple(params + [page_size, offset])).fetchall()
        return [dict(row) for row in rows], int(total), int(total_pages)
def get_user_first_connect_mode(user_id: int) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT first_connect_mode FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
        return bool(row["first_connect_mode"]) if row else False

def set_user_first_connect_mode(user_id: int, enabled: bool) -> bool:
    """Set an explicit per-user renewal mode; replaying the same callback is harmless."""
    value = 1 if bool(enabled) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO user_settings (user_id, first_connect_mode)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET first_connect_mode = excluded.first_connect_mode
        """, (int(user_id), value))
        return bool(value)


def get_account_renewal_modes(
    account_code: str, fallback_user_id: int | None = None
) -> dict:
    """Read renewal policy from the account row, with legacy per-user fallback."""
    identifier = str(account_code or "").strip()
    account = None
    if identifier:
        with get_db() as conn:
            account = conn.execute(
                """
                SELECT first_connect_mode, rollover_enabled
                FROM accounts
                WHERE account_code = ?
                LIMIT 1
                """,
                (identifier,),
            ).fetchone()

    if account is not None:
        return {
            "first_connect_mode": bool(account["first_connect_mode"]),
            "rollover_enabled": bool(account["rollover_enabled"]),
        }

    legacy_first_connect = (
        get_user_first_connect_mode(int(fallback_user_id))
        if fallback_user_id is not None
        else False
    )
    return {
        "first_connect_mode": bool(legacy_first_connect),
        "rollover_enabled": True,
    }


def set_account_first_connect_mode(
    account_code: str, enabled: bool, actor_id: int | None = None
) -> bool:
    """Set the per-account first-connect mode and optionally sync the legacy user setting."""
    identifier = str(account_code or "").strip()
    if not identifier:
        return False
    value = 1 if bool(enabled) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE accounts
            SET first_connect_mode = ?, updated_at = CURRENT_TIMESTAMP
            WHERE account_code = ?
            """,
            (value, identifier),
        )
        updated = cur.rowcount == 1

    if not updated:
        return False
    if actor_id is not None:
        set_user_first_connect_mode(int(actor_id), bool(value))
    return True


def set_account_rollover_mode(account_code: str, enabled: bool) -> bool:
    """Set the per-account rollover policy without touching other accounts."""
    identifier = str(account_code or "").strip()
    if not identifier:
        return False
    value = 1 if bool(enabled) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE accounts
            SET rollover_enabled = ?, updated_at = CURRENT_TIMESTAMP
            WHERE account_code = ?
            """,
            (value, identifier),
        )
        return cur.rowcount == 1


def toggle_user_first_connect_mode(user_id: int) -> bool:
    """Legacy helper retained for non-callback callers."""
    with get_db() as conn:
        cur = conn.cursor()
        curr = get_user_first_connect_mode(user_id)
        new_val = 0 if curr else 1
        cur.execute("""
        INSERT INTO user_settings (user_id, first_connect_mode)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET first_connect_mode = excluded.first_connect_mode
        """, (user_id, new_val))
        conn.commit()
        return bool(new_val)

# --- 3-Layer Access Control (RBAC) & Accounts ---

def get_user_role(user_id: int, chat_id: int, thread_id: int = None) -> tuple[str, dict | None]:
    """
    Returns (role, context_dict)
    Roles:
      'super_admin': Full global access
      'rep': Scoped to rep's accounts
      'end_user': Scoped to personal linked account(s)
      'unauthorized_group': Ignore/silence in group chats
    """
    try:
        user_id = int(user_id)
        chat_id = int(chat_id)
        thread_id = int(thread_id) if thread_id is not None else None
    except (ValueError, TypeError):
        pass

    active_reps = get_all_active_reps()

    # ----------------------------------------------------
    # A) GROUP CHATS & SANDBOX TOPICS (chat_id < 0)
    # ----------------------------------------------------
    if chat_id < 0:
        # 1. End-User Sandbox Topic in My Project
        try:
            sandbox_topic_val = get_setting("end_user_sandbox_topic_id", "55")
            sandbox_topic_id = int(sandbox_topic_val) if sandbox_topic_val else 55
        except (ValueError, TypeError):
            sandbox_topic_id = 55

        sandbox_group_val = get_setting("end_user_sandbox_group_id", str(MY_PROJECT_GROUP_ID))
        try:
            sandbox_group_id = int(sandbox_group_val) if sandbox_group_val else int(MY_PROJECT_GROUP_ID)
        except (ValueError, TypeError):
            sandbox_group_id = int(MY_PROJECT_GROUP_ID)

        if (chat_id == sandbox_group_id or chat_id == MY_PROJECT_GROUP_ID) and thread_id == sandbox_topic_id:
            # Simulate End-User experience for whoever speaks here (even Super Admin)
            return "end_user", None

        # 2. Dedicated representative topic (e.g. topic 20852, topic 54 demo_rep, etc.)
        for r in active_reps:
            if chat_id == r["group_id"] and thread_id == r["topic_id"]:
                # If sender is that representative OR super admin simulating that rep
                if user_id == r["telegram_id"] or user_id == ADMIN_TELEGRAM_ID:
                    return "rep", r
                return "unauthorized_group", None

        # 3. Other group topics:
        if user_id == ADMIN_TELEGRAM_ID:
            return "super_admin", None

        return "unauthorized_group", None

    # ----------------------------------------------------
    # B) PRIVATE DM (chat_id > 0)
    # Authenticate strictly based on user_id
    # ----------------------------------------------------
    # 1. Super Admin in private DM
    if user_id == ADMIN_TELEGRAM_ID:
        return "super_admin", None

    # 2. Representative in private DM
    for r in active_reps:
        if user_id == r["telegram_id"]:
            return "rep", r

    # 3. End-User in private DM
    return "end_user", None

def resolve_account_rep_id(email: str) -> int | None:
    """
    Checks if email belongs to any active representative based on scope_filter.
    Returns rep_id if matched, otherwise None (for admin personal or unassigned accounts).
    """
    if not email:
        return None
    email_lower = str(email).lower()
    active_reps = get_all_active_reps()
    for r in active_reps:
        scope = (r.get("scope_filter") or "").strip().lower()
        if not scope or scope == "all":
            continue
        tokens = [t.strip() for t in scope.split(",") if t.strip()]
        if any(tok in email_lower for tok in tokens):
            return r["id"]
    return None

def get_user_owned_account(user_id: int, account_code_or_email: str) -> dict | None:
    """Return an exact account only when it belongs to the requesting Telegram user."""
    identifier = str(account_code_or_email or "").strip().lower()
    if not identifier:
        return None
    with get_db() as conn:
        active = " AND deleted_at IS NULL" if any(r[1] == "deleted_at" for r in conn.execute("PRAGMA table_info(accounts)")) else ""
        rows = conn.execute("""
            SELECT * FROM accounts
            WHERE owner_tg_id = ? AND (LOWER(account_code) = ? OR LOWER(email) = ?)
            """ + active + """ ORDER BY id
        """, (int(user_id), identifier, identifier)).fetchall()
        if len(rows) > 1:
            raise ValueError("Account identifier is ambiguous")
        return dict(rows[0]) if rows else None


def link_user_to_account(account_code: str, user_tg_id: int, username: str = "", full_name: str = "", allow_reassign: bool = False) -> dict:
    """Link an exact account identifier without allowing cross-user account takeover."""
    identifier = str(account_code or "").strip().lower()
    if not identifier:
        return {"status": "error", "message": "Account identifier is required"}
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        active = " AND deleted_at IS NULL" if any(r[1] == "deleted_at" for r in conn.execute("PRAGMA table_info(accounts)")) else ""
        matches = cur.execute("""
            SELECT * FROM accounts
            WHERE (LOWER(account_code) = ? OR LOWER(email) = ?)
            """ + active + """ ORDER BY id
        """, (identifier, identifier)).fetchall()
        if len(matches) > 1:
            return {"status": "ambiguous", "message": "چند حساب هم‌نام وجود دارد؛ حساب را صریحاً انتخاب کنید."}
        if not matches:
            return {"status": "error", "message": "Account not found"}
        acc = matches[0]
        owner_id = acc["owner_tg_id"]
        if owner_id is not None and int(owner_id) != int(user_tg_id) and not allow_reassign:
            return {"status": "error", "message": "Account is already linked to another Telegram user"}
        cur.execute(
            "UPDATE accounts SET owner_tg_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (int(user_tg_id), acc["id"])
        )
        cur.execute("""
            INSERT INTO bot_users (telegram_id, role, rep_id, username, full_name)
            VALUES (?, 'end_user', ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE bot_users.username END,
                full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE bot_users.full_name END
        """, (int(user_tg_id), acc["rep_id"], username or "", full_name or ""))
        return {"status": "ok", "account": dict(acc)}


def account_in_tenant(account, tenant):
    return tenant is None or account.get("seller_key") == f"rep:{tenant}" or account.get("rep_id") == tenant


def get_user_accounts(user_tg_id: int, bot_id=None) -> list:
    """Current ownership only. The private portal also supplies its issuing bot."""
    with get_db() as conn:
        tenant = None
        if bot_id is not None:
            conn.execute("BEGIN")
            if _table_present(conn, "bot_registry"):
                from authorization_policy import current
                from registration_service import registration_tenant
                current(conn, user_tg_id, bot_id=bot_id)
                tenant = registration_tenant(conn, bot_id)
        cur = conn.cursor()
        active = " AND deleted_at IS NULL" if any(r[1] == "deleted_at" for r in conn.execute("PRAGMA table_info(accounts)")) else ""
        rows = cur.execute("SELECT * FROM accounts WHERE owner_tg_id = ?" + active + " ORDER BY id", (user_tg_id,)).fetchall()
        return [account for account in map(dict, rows) if account_in_tenant(account, tenant)]

get_user_linked_accounts = get_user_accounts

# --- Account Scoping & Syncing ---


def _run_panel_adapter_call(value):
    """Resolve one adapter read without ever running it under a DB write transaction."""
    return asyncio.run(value) if inspect.isawaitable(value) else value


def _require_sync_worker():
    """Keep synchronous inventory work off an active event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError("run inventory sync in a worker or use sync_all_active_reps_async()")


def _panel_account_id(panel_id, email):
    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM accounts WHERE panel_id=? AND LOWER(email)=LOWER(?) "
            "AND deleted_at IS NULL ORDER BY id LIMIT 1",
            (int(panel_id), str(email)),
        ).fetchone()
    return int(row["id"]) if row is not None else None


def _get_panel_adapter(panel_id, *, operation_preflight=None):
    """Build the canonical adapter bound to exactly one persisted panel."""
    from panel_adapters.factory import PanelAdapterFactory
    from panel_adapters.manual_pool import ManualPoolRepository
    from crypto_store import decrypt_secret
    import requests

    def load_panel(selected_id):
        with get_db() as conn:
            row = conn.execute("SELECT * FROM panels WHERE id=?", (int(selected_id),)).fetchone()
            return dict(row) if row is not None else None

    def load_account(account_id):
        with get_db() as conn:
            row = conn.execute(
                "SELECT id,panel_id,deleted_at FROM accounts WHERE id=?",
                (int(account_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    factory = PanelAdapterFactory(
        panel_loader=load_panel,
        account_loader=load_account,
        session_factory=lambda _panel: requests.Session(),
        manual_repository=ManualPoolRepository(DB_PATH),
        decryptor=decrypt_secret,
        manual_decryptor=lambda cipher: decrypt_secret(cipher, "hstagent/columns/v1"),
        # All DB reads above are complete before adapter I/O begins. The adapter
        # still rejects a caller that supplies a transaction-aware probe reporting True.
        transaction_probe=lambda: False,
        account_id_resolver=_panel_account_id,
        operation_preflight=operation_preflight,
    )
    return factory.get_adapter(int(panel_id))


def get_account_panel_binding(*, account_id=None, email=None, account_code=None):
    """Resolve one canonical account/panel pair; never fall back to the default panel."""
    with get_db() as conn:
        if account_id is not None:
            rows = conn.execute(
                "SELECT a.id,a.panel_id,a.email,a.account_code,a.rep_id,a.owner_tg_id,"
                "a.seller_key,a.is_personal_use,a.revision,a.acl_revision,a.rollover_enabled,p.lifecycle,"
                "p.revision AS panel_revision,p.panel_type "
                "FROM accounts a LEFT JOIN panels p ON p.id=a.panel_id "
                "WHERE a.id=? AND a.deleted_at IS NULL",
                (int(account_id),),
            ).fetchall()
        else:
            key_email = str(email or "").strip().lower()
            key_code = str(account_code or "").strip().lower()
            if not key_email and not key_code:
                return None
            rows = conn.execute(
                "SELECT a.id,a.panel_id,a.email,a.account_code,a.rep_id,a.owner_tg_id,"
                "a.seller_key,a.is_personal_use,a.revision,a.acl_revision,a.rollover_enabled,p.lifecycle,"
                "p.revision AS panel_revision,p.panel_type "
                "FROM accounts a LEFT JOIN panels p ON p.id=a.panel_id "
                "WHERE a.deleted_at IS NULL AND "
                "(LOWER(a.email)=? OR LOWER(a.account_code)=?) ORDER BY a.id",
                (key_email, key_code),
            ).fetchall()
        if len(rows) != 1:
            return None
        return dict(rows[0])


def get_panel_adapter_for_account(account_id):
    """Return the adapter bound to the account's immutable panel_id."""
    binding = get_account_panel_binding(account_id=account_id)
    if binding is None or binding.get("panel_id") is None:
        raise ValueError("account has no unique canonical panel binding")
    return _get_panel_adapter(int(binding["panel_id"]))


def _sync_client_value(client, name, default=None):
    if isinstance(client, dict):
        return client.get(name, default)
    return getattr(client, name, default)


def _sync_client_identity(client, expected_panel_id):
    ref = _sync_client_value(client, "ref")
    if not isinstance(ref, (tuple, list)) or len(ref) < 3:
        raise ValueError("panel adapter returned a client without canonical (account,panel,email) identity")
    account_id, panel_id, email = ref[0], ref[1], ref[2]
    # ``0`` is the discovery sentinel emitted by list_clients for a panel client
    # that has no local accounts row yet (an admin attaching an existing panel).
    # A negative or non-integer id is still malformed and rejected.
    if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id < 0:
        raise ValueError("panel adapter returned a client without canonical account_id")
    if isinstance(panel_id, bool) or int(panel_id) != int(expected_panel_id):
        raise ValueError("panel adapter returned a client from another panel")
    if not isinstance(email, str) or not email.strip():
        raise ValueError("panel adapter returned an invalid client email")
    return int(account_id), int(panel_id), email.strip()


def _sync_panel_rows(target_reps):
    """Read every panel through its own adapter, then persist in one short DB transaction.

    This is also the initial inventory import for a newly attached panel. It must
    run with no active representatives so existing clients can be discovered and
    stored as unassigned platform-pool accounts (``rep_id IS NULL``).
    """
    with get_db() as conn:
        panel_ids = [
            int(row["id"]) for row in conn.execute("SELECT id FROM panels ORDER BY id").fetchall()
        ]

    if not panel_ids:
        return {"status": "error", "count": 0, "ambiguous": 0, "unmatched": 0,
                "message": "No registered panels are available for adapter sync"}

    versions = {}
    panel_versions = {}
    panel_clients = {}
    skipped_panels = []
    for panel_id in panel_ids:
        try:
            with get_db() as conn:
                versions[panel_id] = {str(r['email']).casefold(): tuple(r) for r in conn.execute('SELECT * FROM accounts WHERE panel_id=?', (panel_id,))}
                panel_row = conn.execute('SELECT * FROM panels WHERE id=?', (panel_id,)).fetchone()
                panel_versions[panel_id] = tuple(panel_row) if panel_row else None
            adapter = _get_panel_adapter(panel_id)
            clients = _run_panel_adapter_call(adapter.list_clients())
            if not isinstance(clients, list):
                raise TypeError("panel adapter list_clients must return a list")
            panel_clients[panel_id] = clients
        except Exception as exc:
            # A panel that is not configured yet (no URL or credential) or is
            # temporarily unreachable must not abort the import of every other
            # panel. Record it and continue; only an all-panel failure is fatal.
            skipped_panels.append({"panel_id": panel_id, "reason": type(exc).__name__})

    if not panel_clients:
        return {"status": "error", "count": 0, "ambiguous": 0, "unmatched": 0,
                "skipped": skipped_panels,
                "message": "no panel could be read through its adapter "
                           f"({len(skipped_panels)} skipped)"}

    rep_scopes = []
    for rep in target_reps:
        scope = str(rep.get("scope_filter") or "").strip().lower()
        tokens = [token.strip() for token in scope.split(",") if token.strip()]
        rep_scopes.append((rep, scope, tokens))

    count = ambiguous = unmatched = tombstoned = needs_review = 0
    # Observation schema normally comes from init_db.  Only a database that
    # was never initialised needs the fallback DDL, in its own short
    # transaction; the sync transaction below must not carry DDL (SVC-39),
    # and a sync waiting on a writer must wait at BEGIN IMMEDIATE, not on
    # an unconditional CREATE TABLE that blocks first.
    with get_db() as schema_conn:
        observation_columns = _table_columns(schema_conn, "account_sync_observations")
    if not {"account_id", "observed_at", "state_json"} <= observation_columns:
        with get_db() as schema_conn:
            schema_conn.execute('CREATE TABLE IF NOT EXISTS account_sync_observations (account_id INTEGER PRIMARY KEY REFERENCES accounts(id), observed_at INTEGER NOT NULL, state_json TEXT)')
            if 'state_json' not in _table_columns(schema_conn, "account_sync_observations"):
                schema_conn.execute('ALTER TABLE account_sync_observations ADD COLUMN state_json TEXT')
            schema_conn.commit()
    with get_db() as conn:
        # Network reads have completed. No panel request is allowed below BEGIN IMMEDIATE.
        conn.execute("BEGIN IMMEDIATE")
        pending_sales = set()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='panel_operations'").fetchone():
            pending_sales = {(row["panel_id"], row["email"].casefold()) for row in conn.execute(
                "SELECT a.panel_id,a.email FROM panel_operations p JOIN accounts a ON a.id=p.account_id "
                "WHERE p.state IN ('prepared','dispatching','needs_reconciliation')"
            )}
        for panel_id, clients in panel_clients.items():
            current_panel = conn.execute('SELECT * FROM panels WHERE id=?', (panel_id,)).fetchone()
            if current_panel is None or tuple(current_panel) != panel_versions[panel_id]:
                continue
            for client in clients:
                try:
                    account_id, client_panel_id, email = _sync_client_identity(client, panel_id)
                except (TypeError, ValueError):
                    continue
                email_l = email.casefold()
                if (panel_id, email_l) in pending_sales:
                    continue
                existing_row = conn.execute('SELECT * FROM accounts WHERE panel_id=? AND email=? COLLATE NOCASE', (panel_id,email)).fetchone()
                before = versions[panel_id].get(email_l)
                if (existing_row is not None and existing_row['deleted_at'] is not None
                        or (tuple(existing_row) if existing_row else None) != before
                        or (existing_row is not None and account_id > 0 and existing_row['id'] != account_id)):
                    continue
                observed_at = _sync_client_value(client, 'observed_at', 0)
                observed_at = observed_at if type(observed_at) is int and observed_at >= 0 else 0
                prior_observation = conn.execute('SELECT observed_at FROM account_sync_observations WHERE account_id=?', (existing_row['id'],)).fetchone() if existing_row else None
                if prior_observation is not None and observed_at < prior_observation[0]:
                    continue
                prior_row = conn.execute(
                    "SELECT id,rep_id,account_code,customer_name,enable,total_gb,"
                    "expiry_time,owner_tg_id,seller_key,is_personal_use "
                    "FROM accounts WHERE panel_id=? AND LOWER(email)=LOWER(?) "
                    "AND deleted_at IS NULL ORDER BY id",
                    (panel_id, email),
                ).fetchone()
                prior = dict(prior_row) if prior_row is not None else None

                candidates = []
                for rep_item, scope, tokens in rep_scopes:
                    # A scope token owns a client only as a delimited prefix
                    # (token, token-..., token_..., token@...), never as an
                    # arbitrary substring of someone else's identifier.
                    if scope == "all" or any(
                            email_l == token or email_l.startswith(
                                tuple(token + sep for sep in ("-", "_", ".", "@")))
                            for token in tokens):
                        candidates.append(rep_item)

                previous_rep_id = prior.get("rep_id") if prior else None
                if len(candidates) == 1:
                    selected_rep_id = int(candidates[0]["id"])
                elif len(candidates) > 1:
                    candidate_ids = {int(item["id"]) for item in candidates}
                    if previous_rep_id in candidate_ids:
                        selected_rep_id = previous_rep_id
                    else:
                        ambiguous += 1
                        continue
                elif prior is not None:
                    # A previously imported account may no longer match the
                    # current representative scope.
                    unmatched += 1
                    selected_rep_id = previous_rep_id
                else:
                    # No rep owns this discovered client. Persist it as an unassigned
                    # pool/account row instead of dropping it or aborting the panel sync.
                    unmatched += 1
                    selected_rep_id = None

                quota_mode = _sync_client_value(client, "quota_mode", "unknown")
                quota_bytes = _sync_client_value(client, "quota_bytes")
                time_mode_pre = _sync_client_value(client, "time_mode", "unknown")
                if prior is None and (quota_mode == "unknown" or time_mode_pre == "unknown"):
                    # Unknown quota/time must never become a fake unlimited
                    # account (0 elsewhere means unlimited); leave the client
                    # for explicit operator review instead of importing it.
                    needs_review += 1
                    continue
                if quota_mode == "finite" and isinstance(quota_bytes, int) and not isinstance(quota_bytes, bool):
                    total_gb = max(0, quota_bytes) / (1024 ** 3)
                elif quota_mode == "unlimited":
                    total_gb = 0.0
                else:
                    total_gb = float(prior.get("total_gb") or 0) if prior else 0.0

                enabled_raw = _sync_client_value(client, "enabled")
                enabled = int(bool(enabled_raw)) if enabled_raw is not None else int(prior.get("enable", 1) if prior else 1)
                time_mode = _sync_client_value(client, "time_mode", "unknown")
                expires_at = _sync_client_value(client, "expires_at")
                if time_mode == "dated" and isinstance(expires_at, int) and not isinstance(expires_at, bool):
                    expiry_time = max(0, expires_at) * 1000
                elif time_mode == "unlimited":
                    expiry_time = 0
                elif time_mode == "on_hold":
                    expiry_time = -1
                else:
                    expiry_time = int(prior.get("expiry_time") or 0) if prior else 0

                sub_id = _sync_client_value(client, "subscription_id")
                sub_id_cipher = None
                if isinstance(sub_id, str) and sub_id:
                    from crypto_store import encrypt_secret
                    sub_id_cipher = encrypt_secret(sub_id, "hstagent/columns/v1")
                account_code = str(prior.get("account_code") or email) if prior else email
                observed_name = _sync_client_value(client, "customer_name") or _sync_client_value(client, "comment") or ""
                customer_name = str(prior.get("customer_name") or observed_name or "")[:100] if prior else str(observed_name or "")[:100]
                observed_owner = _sync_client_value(client, "owner_tg_id") or _sync_client_value(client, "tg_id")
                owner_tg_id = prior.get("owner_tg_id") if prior and prior.get("owner_tg_id") else (
                    int(observed_owner) if type(observed_owner) is int and observed_owner > 0 else None)
                seller_key = (prior.get("seller_key") if prior and prior.get("rep_id") is not None else
                              (f"rep:{selected_rep_id}" if selected_rep_id is not None else "root"))

                # A discovered client (account_id 0) has no local row yet: pass
                # NULL so the INTEGER PRIMARY KEY AUTOINCREMENT column assigns
                # the real id. An already-bound client keeps its explicit id and
                # assignment through ON CONFLICT(panel_id,email).
                insert_id = account_id if account_id > 0 else None
                conn.execute(
                    "INSERT INTO accounts(id,rep_id,account_code,email,customer_name,sub_id_cipher,enable,"
                    "total_gb,expiry_time,owner_tg_id,panel_id,seller_key,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                    "ON CONFLICT(panel_id,email COLLATE NOCASE) DO UPDATE SET "
                    "account_code=CASE WHEN accounts.account_code='' THEN excluded.account_code ELSE accounts.account_code END, "
                    "customer_name=CASE WHEN excluded.customer_name<>'' THEN excluded.customer_name ELSE accounts.customer_name END, "
                    "sub_id=CASE WHEN excluded.sub_id_cipher IS NOT NULL THEN NULL ELSE accounts.sub_id END, "
                    "sub_id_cipher=COALESCE(excluded.sub_id_cipher,accounts.sub_id_cipher), "
                    "rep_id=CASE WHEN accounts.rep_id IS NULL THEN excluded.rep_id ELSE accounts.rep_id END, "
                    "owner_tg_id=CASE WHEN accounts.owner_tg_id IS NULL THEN excluded.owner_tg_id ELSE accounts.owner_tg_id END, "
                    "seller_key=CASE WHEN accounts.rep_id IS NULL AND excluded.rep_id IS NOT NULL THEN excluded.seller_key ELSE accounts.seller_key END, "
                    "enable=excluded.enable,total_gb=excluded.total_gb,expiry_time=excluded.expiry_time, "
                    "revision=accounts.revision+1,updated_at=CURRENT_TIMESTAMP",
                    (insert_id, selected_rep_id, account_code, email, customer_name, sub_id_cipher,
                     enabled, total_gb, expiry_time, owner_tg_id, panel_id, seller_key),
                )
                synced = conn.execute('SELECT id,revision FROM accounts WHERE panel_id=? AND email=? COLLATE NOCASE AND deleted_at IS NULL', (panel_id,email)).fetchone()
                if synced is None:
                    continue
                metadata = {k: _sync_client_value(client,k) for k in ('quota_mode','quota_bytes','used_bytes','time_mode','expires_at','enabled','on_hold_expiry_ms','disable_reason','inbound_ids','protocol')}
                metadata['account_revision'] = synced['revision']
                conn.execute('INSERT INTO account_sync_observations(account_id,observed_at,state_json) VALUES(?,?,?) ON CONFLICT(account_id) DO UPDATE SET observed_at=excluded.observed_at,state_json=excluded.state_json', (synced['id'],observed_at,json.dumps(metadata,sort_keys=True)))
                count += 1
            # Tombstone clients that vanished from a successfully read panel:
            # only rows previously observed by sync, with no in-flight
            # operation, and unchanged since the pre-read snapshot.
            present = set()
            for client in clients:
                try:
                    present.add(_sync_client_identity(client, panel_id)[2].casefold())
                except (TypeError, ValueError):
                    continue
            for row in conn.execute(
                    "SELECT a.id,a.email FROM accounts a "
                    "JOIN account_sync_observations o ON o.account_id=a.id "
                    "WHERE a.panel_id=? AND a.deleted_at IS NULL", (panel_id,)).fetchall():
                email_l = str(row["email"]).casefold()
                if email_l in present or (panel_id, email_l) in pending_sales:
                    continue
                current = conn.execute('SELECT * FROM accounts WHERE id=?', (row["id"],)).fetchone()
                if current is None or tuple(current) != versions[panel_id].get(email_l):
                    continue
                conn.execute(
                    "UPDATE accounts SET deleted_at=CURRENT_TIMESTAMP,enable=0,"
                    "revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=? AND deleted_at IS NULL",
                    (row["id"],))
                conn.execute(
                    "UPDATE account_sync_observations SET state_json=? WHERE account_id=?",
                    (json.dumps({"state": "absent_from_panel", "panel_id": panel_id}, sort_keys=True),
                     row["id"]))
                tombstoned += 1

    return {"status": "success", "count": count, "ambiguous": ambiguous,
            "unmatched": unmatched, "tombstoned": tombstoned,
            "needs_review": needs_review, "skipped": skipped_panels,
            "message": "Reconciliation completed through panel-scoped adapters without network in a DB transaction"}



class _LegacyPanelListAdapter:
    """Read-only adapter for pre-panel-registry databases during staged migration."""
    def __init__(self, integration):
        self._integration = integration

    def list_clients(self):
        session_factory = getattr(self._integration, "get_session", None)
        base_url = getattr(self._integration, "BASE_URL", None)
        if not callable(session_factory) or not isinstance(base_url, str) or not base_url:
            raise RuntimeError("legacy panel read adapter is unavailable")
        response = session_factory().get(
            f"{base_url.rstrip('/')}/panel/api/clients/list", timeout=20
        )
        if not getattr(response, "ok", False):
            raise RuntimeError("legacy panel returned a non-success status")
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("obj"), list):
            raise RuntimeError("legacy panel response has no client list")
        return [item for item in payload["obj"] if isinstance(item, dict) and item.get("email")]

    def account_code(self, email):
        parser = getattr(self._integration, "extract_account_identifier", None)
        return parser(email) if callable(parser) else email


def _has_panel_registry():
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panels'"
        ).fetchone() is not None


def _sync_legacy_schema(target_reps):
    """Read a legacy default panel before DB mutation; never hold a transaction over I/O."""
    # This adapter writes the pre-v5.2 UNIQUE(email) schema. Never let it run
    # against migration-003's panel-scoped account key.
    with get_db() as schema_conn:
        legacy_rows = schema_conn.execute("SELECT * FROM accounts").fetchall()
        legacy_versions = {str(r["email"]).strip().lower(): tuple(r) for r in legacy_rows}
        account_columns = {
            str(row["name"])
            for row in schema_conn.execute("PRAGMA table_info(accounts)").fetchall()
        }
    if "panel_id" in account_columns:
        return {
            "status": "error",
            "count": 0,
            "ambiguous": 0,
            "unmatched": 0,
            "message": "Legacy account sync is disabled for panel-scoped schema; use _sync_panel_rows",
        }

    if not target_reps:
        return {"status": "success", "count": 0, "ambiguous": 0, "unmatched": 0,
                "message": "No active representatives"}
    adapter = _LegacyPanelListAdapter(xui_manager)
    try:
        clients = adapter.list_clients()
    except Exception as exc:
        return {"status": "error", "count": 0, "ambiguous": 0, "unmatched": 0,
                "message": f"Legacy panel adapter read failed ({type(exc).__name__})"}

    with get_db() as conn:
        rows = legacy_rows
        existing = {str(row["email"]).strip().lower(): dict(row) for row in rows}

    scopes = []
    for rep in target_reps:
        scope = str(rep.get("scope_filter") or "").strip().lower()
        scopes.append((rep, scope, [token.strip() for token in scope.split(",") if token.strip()]))

    records = []
    ambiguous = unmatched = 0
    for client in clients:
        email = str(client.get("email") or "").strip()
        if not email:
            continue
        key = email.lower()
        comment = str(client.get("comment") or "")
        candidates = [
            rep for rep, scope, tokens in scopes
            if scope == "all" or any(token in key or token in comment.lower() for token in tokens)
        ]
        previous = existing.get(key)
        previous_rep = previous.get("rep_id") if previous else None
        if len(candidates) == 1:
            selected_rep = int(candidates[0]["id"])
        elif len(candidates) > 1:
            ids = {int(item["id"]) for item in candidates}
            if previous_rep in ids:
                selected_rep = int(previous_rep)
            else:
                ambiguous += 1
                continue
        else:
            unmatched += 1
            if previous is None:
                continue
            selected_rep = previous_rep

        try:
            total_gb = round(float(client.get("totalGB") or 0) / (1024 ** 3), 2)
            expiry = int(client.get("expiryTime") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        records.append((
            selected_rep, adapter.account_code(email) or email, email, comment,
            str(client.get("subId") or ""), 1 if client.get("enable", True) else 0,
            total_gb, expiry,
            client.get("tgId") or (previous.get("owner_tg_id") if previous else None),
        ))

    count = 0
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for item in records:
            current = conn.execute('SELECT * FROM accounts WHERE email=? COLLATE NOCASE', (item[2],)).fetchone()
            if (tuple(current) if current else None) != legacy_versions.get(item[2].lower()):
                continue
            if current is not None and 'deleted_at' in current.keys() and current['deleted_at'] is not None:
                continue
            conn.execute(
                "INSERT INTO accounts(rep_id,account_code,email,customer_name,sub_id,enable,"
                "total_gb,expiry_time,owner_tg_id,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(email) DO UPDATE SET "
                "account_code=excluded.account_code,customer_name=excluded.customer_name,"
                "sub_id=excluded.sub_id,enable=excluded.enable,total_gb=excluded.total_gb,"
                "expiry_time=excluded.expiry_time,updated_at=CURRENT_TIMESTAMP",
                item,
            )
            count += 1
    return {"status": "success", "count": count, "ambiguous": ambiguous,
            "unmatched": unmatched,
            "message": "Legacy panel adapter completed its read before persistence"}


def sync_rep_accounts(rep_code=None):
    """Refresh one representative through registered adapters or the legacy read adapter."""
    _require_sync_worker()
    with get_db() as conn:
        not_deleted = representative_not_deleted_clause(conn)
        if rep_code:
            rows = conn.execute(
                "SELECT id,scope_filter FROM representatives "
                f"WHERE rep_code=? AND is_active=1{not_deleted}",
                (str(rep_code),),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT id,scope_filter FROM representatives WHERE is_active=1{not_deleted}"
            ).fetchall()
        target_reps = [dict(row) for row in rows]
    result = _sync_legacy_schema(target_reps) if not _has_panel_registry() else _sync_panel_rows(target_reps)
    return int(result.get("count", 0)) if result.get("status") == "success" else 0


def sync_all_active_reps_detailed() -> dict:
    """Reconcile via panel-scoped adapters; legacy databases use a read-only transition adapter."""
    _require_sync_worker()
    reps = get_all_active_reps()
    return _sync_legacy_schema(reps) if not _has_panel_registry() else _sync_panel_rows(reps)


async def sync_all_active_reps_async() -> dict:
    """Run adapter reads and the ensuing SQLite work outside the bot event loop."""
    return await asyncio.to_thread(sync_all_active_reps_detailed)


def sync_all_active_reps() -> int:
    """Backward-compatible wrapper for callers that only need a count."""
    result = sync_all_active_reps_detailed()
    return int(result.get("count", 0)) if result.get("status") == "success" else 0


def upsert_account_record(
    rep_id,
    email,
    account_code,
    customer_name="",
    sub_id="",
    enable=1,
    total_gb=0,
    expiry_time=0,
    owner_tg_id=None,
    panel_id=None,
):
    """Upsert an account safely on both legacy and panel-scoped schemas.

    The original positional signature remains compatible.  On migration-003
    databases, callers should supply panel_id; a missing value is inferred
    only when the email identifies one existing row or exactly one default
    panel is configured.
    """
    email_value = str(email)
    account_code_value = str(account_code)

    with get_db() as conn:
        account_columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
        }

        # Preserve the historical UNIQUE(email) behavior before migration 003.
        if "panel_id" not in account_columns:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO accounts (
                    rep_id, account_code, email, customer_name, sub_id, enable,
                    total_gb, expiry_time, owner_tg_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(email) DO UPDATE SET
                    rep_id = excluded.rep_id,
                    account_code = excluded.account_code,
                    customer_name = CASE
                        WHEN excluded.customer_name != '' THEN excluded.customer_name
                        ELSE accounts.customer_name END,
                    sub_id = CASE
                        WHEN excluded.sub_id != '' THEN excluded.sub_id
                        ELSE accounts.sub_id END,
                    enable = excluded.enable,
                    total_gb = CASE
                        WHEN excluded.total_gb > 0 THEN excluded.total_gb
                        ELSE accounts.total_gb END,
                    expiry_time = excluded.expiry_time,
                    owner_tg_id = CASE
                        WHEN excluded.owner_tg_id IS NOT NULL THEN excluded.owner_tg_id
                        ELSE accounts.owner_tg_id END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    rep_id, account_code_value, email_value, customer_name, sub_id,
                    enable, total_gb, expiry_time, owner_tg_id,
                ),
            )
            return

        # Migration 003 changes the logical key to (panel_id, email NOCASE).
        # The write lock makes the existence check and UPDATE/INSERT one
        # atomic operation even when multiple workers reconcile concurrently.
        conn.execute("BEGIN IMMEDIATE")
        selected_panel_id = panel_id

        if selected_panel_id is not None:
            if isinstance(selected_panel_id, bool):
                raise ValueError("panel_id must be a positive integer")
            try:
                selected_panel_id = int(selected_panel_id)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("panel_id must be a positive integer") from None
            if selected_panel_id <= 0:
                raise ValueError("panel_id must be a positive integer")
            panel = conn.execute(
                "SELECT 1 FROM panels WHERE id=?",
                (selected_panel_id,),
            ).fetchone()
            if panel is None:
                raise ValueError("panel_id does not identify an existing panel")
        else:
            matching_rows = conn.execute(
                """
                SELECT id, panel_id
                FROM accounts
                WHERE email = ? COLLATE NOCASE
                ORDER BY id
                """,
                (email_value,),
            ).fetchall()
            if len(matching_rows) > 1:
                raise ValueError(
                    "account email is ambiguous across panels; pass panel_id explicitly"
                )
            if len(matching_rows) == 1:
                selected_panel_id = matching_rows[0]["panel_id"]
            else:
                panels_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panels'"
                ).fetchone()
                default_panels = (
                    conn.execute(
                        "SELECT id FROM panels WHERE is_default=1 ORDER BY id"
                    ).fetchall()
                    if panels_table is not None else []
                )
                if len(default_panels) > 1:
                    raise ValueError(
                        "multiple default panels are configured; pass panel_id explicitly"
                    )
                if len(default_panels) == 1:
                    selected_panel_id = int(default_panels[0]["id"])
                # No default panel: NULL panel_id is allowed by migration 003.
                # We still serialize and manually upsert this NULL-scoped row.

        if selected_panel_id is None:
            where_sql = "panel_id IS NULL AND email = ? COLLATE NOCASE"
            where_params = (email_value,)
        else:
            where_sql = "panel_id = ? AND email = ? COLLATE NOCASE"
            where_params = (selected_panel_id, email_value)

        from crypto_store import encrypt_secret
        sub_id_cipher = encrypt_secret(str(sub_id), "hstagent/columns/v1") if sub_id else None
        cur = conn.execute(
            f"""
            UPDATE accounts
            SET rep_id = ?,
                account_code = ?,
                customer_name = CASE WHEN ? != '' THEN ? ELSE accounts.customer_name END,
                sub_id = CASE WHEN ? IS NOT NULL THEN NULL ELSE accounts.sub_id END,
                sub_id_cipher = COALESCE(?,accounts.sub_id_cipher),
                enable = ?,
                total_gb = CASE WHEN ? > 0 THEN ? ELSE accounts.total_gb END,
                expiry_time = ?,
                owner_tg_id = CASE
                    WHEN ? IS NOT NULL THEN ?
                    ELSE accounts.owner_tg_id END,
                updated_at = CURRENT_TIMESTAMP
            WHERE {where_sql}
            """,
            (
                rep_id,
                account_code_value,
                customer_name, customer_name,
                sub_id_cipher, sub_id_cipher,
                enable,
                total_gb, total_gb,
                expiry_time,
                owner_tg_id, owner_tg_id,
                *where_params,
            ),
        )
        if cur.rowcount == 0:
            conn.execute(
                """
                INSERT INTO accounts (
                    rep_id, account_code, email, customer_name, sub_id_cipher, enable,
                    total_gb, expiry_time, owner_tg_id, panel_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    rep_id, account_code_value, email_value, customer_name, sub_id_cipher,
                    enable, total_gb, expiry_time, owner_tg_id, selected_panel_id,
                ),
            )

def is_account_in_rep_scope(rep_id, query):
    """Resolve an exact account identifier only within the representative's scope."""
    q = str(query or "").strip().lower()
    if not q:
        return None
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM accounts
            WHERE rep_id = ? AND (
                LOWER(email) = ? OR
                LOWER(account_code) = ? OR
                LOWER(sub_id) = ?
            )
            LIMIT 1
        """, (rep_id, q, q, q)).fetchone()
        return dict(row) if row else None

def log_audit(rep_id, account_code, email, action, actor_id, actor_name, details, result_status):
    with get_db() as conn:
        _insert_audit(conn.cursor(), rep_id, account_code, email, action, actor_id, actor_name, details, result_status)


# ==========================================
# Phase 4: Financial & Dual-Wallet Operations
# ==========================================

CARD_NUMBER_FALLBACK = "6037-9918-0000-0000"


def _decrypt_card_number(cipher) -> str:
    """Authenticate and decrypt one stored card number; empty on any failure."""
    try:
        from crypto_store import decrypt_secret
        return str(decrypt_secret(str(cipher), "hstagent/columns/v1") or "").strip()
    except Exception:
        logger.exception("Stored bank-card number could not be decrypted")
        return ""


def primary_root_card(conn) -> dict | None:
    """The highest-priority active root card in ``bank_cards``, or ``None``.

    ``bank_cards`` is the store the payment rail actually charges against
    (``payment_service.select_card``), so it is the authoritative source for the
    card every surface displays. ``None`` means the table is absent, empty, or
    holds only a card whose number cannot be authenticated — never a silent
    empty string.
    """
    if not _table_present(conn, "bank_cards"):
        return None
    row = conn.execute(
        "SELECT id,card_number_cipher,card_holder,bank_name FROM bank_cards "
        "WHERE is_active=1 AND merchant_key='root' ORDER BY priority ASC,id ASC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    number = _decrypt_card_number(row["card_number_cipher"])
    if not number:
        return None
    return {
        "bank_card_id": int(row["id"]),
        "card_number": number,
        "card_holder": str(row["card_holder"] or ""),
        "bank_name": str(row["bank_name"] or ""),
    }


def get_card_info() -> dict:
    """The one canonical root card, from ``bank_cards`` with a legacy fallback.

    Two stores used to answer this question independently: ``card_settings`` (the
    singleton every menu read) and ``bank_cards`` (the table the payment rail
    charges against). Editing one left the other stale, so the card an operator
    typed and the card a payer was told to use could differ. ``bank_cards`` now
    wins, and ``update_card_info`` keeps both in step.
    """
    with get_db() as conn:
        card = primary_root_card(conn)
        if card is not None:
            return {**card, "source": "bank_cards"}
        row = conn.execute(
            "SELECT card_number, card_holder, bank_name, updated_at "
            "FROM card_settings WHERE id = 1"
        ).fetchone()
        if row is not None:
            legacy_number = str(row["card_number"] or "").strip()
            if legacy_number and legacy_number != "[REDACTED]":
                return {
                    "bank_card_id": None,
                    "card_number": legacy_number,
                    "card_holder": str(row["card_holder"] or ""),
                    "bank_name": str(row["bank_name"] or ""),
                    "updated_at": row["updated_at"],
                    "source": "card_settings",
                }
    return {"bank_card_id": None, "card_number": CARD_NUMBER_FALLBACK,
            "card_holder": "مدیریت حساب", "bank_name": "بانک ملی", "source": "default"}


def add_bank_card(card_number, card_holder, bank_name, *, actor_id):
    """Create a new root card without editing an existing destination."""
    import config
    from crypto_store import CryptoStoreError, decrypt_secret, encrypt_secret
    if actor_id != config.ADMIN_TELEGRAM_ID:
        raise PermissionError("افزودن کارت فقط برای مدیر کل مجاز است.")
    number = str(card_number).strip()
    if not number.isdecimal() or not 12 <= len(number) <= 19 or not str(card_holder).strip() or not str(bank_name).strip():
        raise ValueError("اطلاعات کارت بانکی کامل و معتبر نیست.")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        for row in cur.execute("SELECT id,card_number_cipher FROM bank_cards WHERE merchant_key='root'").fetchall():
            try:
                existing = decrypt_secret(row["card_number_cipher"], "hstagent/columns/v1")
            except CryptoStoreError:
                raise ValueError("بررسی تکراری نبودن کارت در دسترس نیست.") from None
            if existing == number:
                return int(row["id"])
        cur.execute("INSERT INTO bank_cards(merchant_key,card_number_cipher,card_holder,bank_name,target_scope,priority,daily_limit_toman,is_active) "
                    "VALUES('root',?,?,?,'all',1,0,1)",
                    (encrypt_secret(number, "hstagent/columns/v1"), str(card_holder).strip(), str(bank_name).strip()))
        card_id = cur.lastrowid
        _insert_audit(cur, None, "", "", "bank_card_created", actor_id, "Admin",
                      {"card_id":card_id, "last_four":number[-4:]}, "recorded")
        return card_id


def update_card_info(card_number: str, card_holder: str, bank_name: str):
    """Use the encrypted payment store once the payment schema is available."""
    number = str(card_number or "").strip()
    if not number:
        raise ValueError("card_number is required")
    holder = str(card_holder or "").strip()
    bank = str(bank_name or "").strip()
    with get_db() as conn:
        encrypted_store = "merchant_key" in {
            row[1] for row in conn.execute("PRAGMA table_info(bank_cards)")
        }
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO card_settings (id, card_number, card_holder, bank_name, updated_at)
        VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET
            card_number = excluded.card_number,
            card_holder = excluded.card_holder,
            bank_name = excluded.bank_name,
            updated_at = CURRENT_TIMESTAMP
        """, ("[REDACTED]" if encrypted_store else number, holder, bank))
        if encrypted_store:
            from crypto_store import encrypt_secret
            cipher = encrypt_secret(number, "hstagent/columns/v1")
            existing = cur.execute(
                "SELECT id FROM bank_cards WHERE merchant_key='root' "
                "ORDER BY priority ASC,id ASC LIMIT 1"
            ).fetchone()
            if existing is None:
                cur.execute(
                    "INSERT INTO bank_cards(merchant_key,card_number_cipher,card_holder,"
                    "bank_name,target_scope,priority,daily_limit_toman,is_active) "
                    "VALUES('root',?,?,?,'all',1,0,1)",
                    (cipher, holder, bank))
            else:
                cur.execute(
                    "UPDATE bank_cards SET card_number_cipher=?,card_holder=?,bank_name=?,"
                    "is_active=1 WHERE id=?",
                    (cipher, holder, bank, int(existing["id"])))
        conn.commit()

def get_user_wallet_balance(user_id: int) -> int:
    from telegram_identity import current

    with get_db() as conn:
        row = conn.execute("SELECT balance_toman FROM user_wallets WHERE user_id = ?",
                           (current(conn, user_id),)).fetchone()
        return row["balance_toman"] if row else 0


def get_user_locked_amount(user_id: int) -> int:
    """Wallet debits still escrowed by an unresolved purchase/renewal intent.

    ``begin_user_action_intent`` debits the wallet before the panel is contacted,
    so an intent that never reached a terminal state is money the customer has
    paid but cannot spend. The wallet view must show it separately.
    """
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS locked FROM user_action_intents "
                "WHERE user_id = ? AND status IN ('processing', 'needs_reconciliation')",
                (int(user_id),),
            ).fetchone()
            return int(row["locked"] or 0) if row else 0
    except sqlite3.OperationalError:
        # A pre-v5.2 database has no intent table, so nothing can be escrowed.
        return 0


def get_user_pending_intents(user_id: int, limit: int = 20) -> list:
    """Unresolved purchase/renewal intents that still hold the customer's money."""
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT intent_id, action_type, plan_name, gb, days, amount, status, "
                "result_note, created_at FROM user_action_intents "
                "WHERE user_id = ? AND status IN ('processing', 'needs_reconciliation') "
                "ORDER BY created_at DESC LIMIT ?",
                (int(user_id), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []

def record_user_payment(user_id: int, amount: int, description: str, actor_id: int, actor_name: str = "") -> int:
    """Credit a user wallet and ledger in one serialized SQLite transaction."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        return _credit_user_wallet(cur, user_id, amount, description, actor_id, actor_name)



def create_user_action_intent(
    user_id: int,
    action_type: str,
    plan_code: str,
    plan_name: str,
    gb: float,
    days: int,
    amount: int,
    account_code: str = "",
    account_email: str = "",
    ttl_seconds: int = 900,
) -> str:
    """Create one opaque, expiring idempotency key for a single user menu action."""
    action = str(action_type or "").strip().lower()
    if action not in ("buy", "renew"):
        raise ValueError("Unsupported user action type")
    amount, days, gb = int(amount), int(days), float(gb)
    if amount <= 0 or days <= 0 or gb <= 0 or not str(plan_code or "").strip():
        raise ValueError("A valid plan snapshot and positive price are required")
    code = str(account_code or "").strip()
    email = str(account_email or "").strip()
    if action == "renew" and (not code or not email):
        raise ValueError("Renewal intent requires the canonical account code and email")

    intent_id = secrets.token_hex(16)
    expires_at = time.time() + max(60, int(ttl_seconds))
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO user_action_intents
            (intent_id, user_id, action_type, account_code, account_email,
             plan_code, plan_name, gb, days, amount, status, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """, (
            intent_id, int(user_id), action, code or None, email or None,
            str(plan_code), str(plan_name), gb, days, amount, expires_at
        ))
    return intent_id


def get_user_action_intent(intent_id: str, user_id: int) -> dict | None:
    """Fetch an intent only for its owning Telegram user; never expose lock tokens."""
    key = str(intent_id or "").strip()
    if not key:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM user_action_intents WHERE intent_id = ? AND user_id = ?",
            (key, int(user_id))
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result.pop("operation_lock_token", None)
        return result


def begin_user_action_intent(
    intent_id: str,
    user_id: int,
    expected_action: str,
) -> dict:
    """Atomically consume an intent, acquire its durable lock and debit the wallet.

    A consumed token is never executable again. A new menu creates a new token,
    allowing a deliberate later purchase or renewal of the same plan.
    """
    key = str(intent_id or "").strip()
    action = str(expected_action or "").strip().lower()
    if not key or action not in ("buy", "renew"):
        raise ValueError("A valid intent token and action are required")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT * FROM user_action_intents WHERE intent_id = ? AND user_id = ?",
            (key, int(user_id))
        ).fetchone()
        if not row:
            return {"status": "not_found"}
        intent = dict(row)
        if intent["action_type"] != action:
            return {"status": "wrong_action"}
        if intent["status"] != "pending":
            return {"status": "already_processed", "intent_status": intent["status"]}
        now = time.time()
        if float(intent["expires_at"]) <= now:
            cur.execute(
                "UPDATE user_action_intents SET status = 'expired', updated_at = CURRENT_TIMESTAMP "
                "WHERE intent_id = ? AND status = 'pending'",
                (key,)
            )
            return {"status": "expired"}

        plan = cur.execute(
            "SELECT name, gb, days, user_price, is_active FROM pricing_plans WHERE plan_code = ?",
            (intent["plan_code"],)
        ).fetchone()
        # The guard exists to prove the plan did not change between the menu and
        # the confirmation. It used to compare against the raw list price, which
        # made every tier-discounted purchase fail with «plan_changed»: a VIP user
        # was shown the tier price and then rejected for not paying the untiered
        # one. The comparison is therefore against the actor's *effective* price,
        # computed by the same helper the menu used.
        expected_amount = int(plan["user_price"]) if plan is not None else 0
        if plan is not None:
            import pricing_service
            try:
                expected_amount = int(pricing_service.resolve_effective_plan_price(
                    str(intent["plan_code"]), user_id=int(user_id),
                    conn=cur.connection)["effective_price"])
            except (pricing_service.PricingError, sqlite3.OperationalError):
                expected_amount = int(plan["user_price"])
        if (
            not plan
            or not int(plan["is_active"] or 0)
            or int(expected_amount) != int(intent["amount"])
            or str(plan["name"]) != str(intent["plan_name"])
            or float(plan["gb"]) != float(intent["gb"])
            or int(plan["days"]) != int(intent["days"])
        ):
            cur.execute(
                "UPDATE user_action_intents SET status = 'cancelled', result_note = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE intent_id = ? AND status = 'pending'",
                ("Plan changed or became inactive after the menu was displayed", key)
            )
            return {"status": "plan_changed"}

        if action == "renew":
            owner = cur.execute("""
                SELECT 1 FROM accounts
                WHERE owner_tg_id = ?
                  AND LOWER(account_code) = LOWER(?)
                  AND LOWER(email) = LOWER(?)
                LIMIT 1
            """, (
                int(user_id), str(intent["account_code"] or ""),
                str(intent["account_email"] or "")
            )).fetchone()
            if not owner:
                cur.execute(
                    "UPDATE user_action_intents SET status = 'cancelled', result_note = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE intent_id = ? AND status = 'pending'",
                    ("Account ownership changed or could not be re-verified", key)
                )
                return {"status": "not_owned"}
            lock_key = f"account-renewal:{str(intent['account_code']).lower()}"
        else:
            lock_key = f"user-buy:{int(user_id)}"

        # The lock and wallet mutation are in this same transaction. A second
        # intent that collides with an active operation is cancelled; it must
        # not unexpectedly execute later from a stale button.
        cur.execute("DELETE FROM operation_locks WHERE expires_at <= ?", (now,))
        existing = cur.execute(
            "SELECT 1 FROM operation_locks WHERE lock_key = ?", (lock_key,)
        ).fetchone()
        if existing or _legacy_account_renewal_busy(conn, lock_key, now):
            cur.execute(
                "UPDATE user_action_intents SET status = 'cancelled', result_note = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE intent_id = ? AND status = 'pending'",
                ("Another operation currently owns the account/user lock; reopen the menu", key)
            )
            return {"status": "busy"}

        wallet = cur.execute(
            "SELECT balance_toman FROM user_wallets WHERE user_id = ?",
            (int(user_id),)
        ).fetchone()
        current = int(wallet["balance_toman"] or 0) if wallet else 0
        amount = int(intent["amount"])
        if current < amount:
            return {"status": "insufficient_funds", "balance": current, "required": amount}

        new_balance = current - amount
        cur.execute("""
            UPDATE user_wallets SET balance_toman = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND balance_toman >= ?
        """, (new_balance, int(user_id), amount))
        if cur.rowcount != 1:
            return {"status": "insufficient_funds", "balance": current, "required": amount}

        cur.execute("""
            INSERT INTO financial_ledger
            (rep_id, user_id, account_code, email, plan_code, transaction_type,
             amount, balance_after, description, actor_id, actor_name)
            VALUES (NULL, ?, ?, ?, ?, 'debit', ?, ?, ?, ?, 'User')
        """, (
            int(user_id), intent["account_code"], intent["account_email"],
            intent["plan_code"], amount,
            new_balance,
            (f"خرید سرویس {intent['plan_name']}" if action == "buy" else
             f"تمدید سرویس {intent['account_code']} ({intent['plan_name']})"),
            int(user_id)
        ))

        from referral_reward_pipeline import ensure_schema as ensure_referral_schema
        ledger_id = cur.lastrowid
        ensure_referral_schema(conn)
        cur.execute("INSERT INTO referral_legacy_debits(intent_id,ledger_id) VALUES(?,?)", (key, ledger_id))

        lock_token = uuid.uuid4().hex
        cur.execute(
            "INSERT INTO operation_locks (lock_key, token, expires_at) VALUES (?, ?, ?)",
            (lock_key, lock_token, 253402300799.0)
        )
        cur.execute("""
            UPDATE user_action_intents
            SET status = 'processing', operation_lock_key = ?, operation_lock_token = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE intent_id = ? AND user_id = ? AND status = 'pending'
        """, (lock_key, lock_token, key, int(user_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not atomically claim the user action intent")

        intent["status"] = "processing"
        return {
            "status": "started",
            "intent": intent,
            "lock_key": lock_key,
            "lock_token": lock_token,
            "new_balance": new_balance,
        }


def _verify_user_action_lock(cur, intent_id: str, user_id: int, lock_key: str, token: str):
    intent = cur.execute(
        "SELECT * FROM user_action_intents WHERE intent_id = ? AND user_id = ?",
        (str(intent_id), int(user_id))
    ).fetchone()
    if not intent or intent["status"] != "processing":
        raise ValueError("User action intent is not in processing state")
    if str(intent["operation_lock_key"] or "") != str(lock_key):
        raise ValueError("User action intent lock key mismatch")
    if not secrets.compare_digest(str(intent["operation_lock_token"] or ""), str(token)):
        raise ValueError("User action intent lock ownership mismatch")
    lock = cur.execute(
        "SELECT token FROM operation_locks WHERE lock_key = ?", (str(lock_key),)
    ).fetchone()
    if not lock or not secrets.compare_digest(str(lock["token"]), str(token)):
        raise ValueError("Operation lock ownership mismatch")
    return intent


def _bind_completed_user_account(cur, intent, user_id, account_code, account_email):
    """Attach the exact locally-owned delivery before freezing its reward."""
    if account_code is None and account_email is None:
        return
    if not account_code or not account_email:
        raise ValueError("Both account identifiers are required")
    account = cur.execute("SELECT owner_tg_id FROM accounts WHERE account_code=? AND email=?",
                          (str(account_code), str(account_email))).fetchone()
    if account is None or account[0] != int(user_id):
        raise ValueError("Completed account is not owned by the intent's user")
    if intent["account_code"] and (intent["account_code"] != account_code or intent["account_email"] != account_email):
        raise ValueError("Completed account differs from the frozen intent")
    cur.execute("UPDATE user_action_intents SET account_code=?,account_email=? WHERE intent_id=? AND user_id=?",
                (str(account_code),str(account_email),intent["intent_id"],int(user_id)))


def complete_user_action_intent(
    intent_id: str, user_id: int, lock_key: str, token: str, result_note: str = "", *,
    account_code: str | None = None, account_email: str | None = None,
) -> bool:
    """Atomically mark a user action successful and release its exact owned lock."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent = _verify_user_action_lock(cur, intent_id, user_id, lock_key, token)
        _bind_completed_user_account(cur, intent, user_id, account_code, account_email)
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key = ? AND token = ?",
            (str(lock_key), str(token))
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release the owned operation lock")
        cur.execute("""
            UPDATE user_action_intents
            SET status = 'succeeded', operation_lock_key = NULL,
                operation_lock_token = NULL, result_note = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE intent_id = ? AND user_id = ? AND status = 'processing'
        """, (str(result_note or "")[:500], str(intent_id), int(user_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize the user action intent")
        from referral_reward_pipeline import stage_purchase
        stage_purchase(conn, int(user_id), str(intent_id), actor_id=int(user_id))
        return True


def mark_user_action_intent_for_reconciliation(
    intent_id: str, user_id: int, lock_key: str, token: str, result_note: str, *,
    account_code: str | None = None, account_email: str | None = None,
) -> bool:
    """Mark an uncertain external outcome without releasing its persistent lock."""
    note = str(result_note or "").strip()
    if len(note) < 5:
        raise ValueError("A reconciliation note is required")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent = _verify_user_action_lock(cur, intent_id, user_id, lock_key, token)
        _bind_completed_user_account(cur, intent, user_id, account_code, account_email)
        cur.execute("""
            UPDATE user_action_intents
            SET status = 'needs_reconciliation', result_note = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE intent_id = ? AND user_id = ? AND status = 'processing'
        """, (note[:500], str(intent_id), int(user_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not mark user action for reconciliation")
        return True


def _validate_account_renewal_confirmation_for_claim(
    cur, confirmation_id: str, actor_id: int, actor_role: str, rep_id: int | None,
    account_code: str, account_email: str, plan_code: str, plan_name: str,
    gb: float, days: int, amount: int, confirmation_rep_id: int | None = None,
) -> dict:
    key = str(confirmation_id or "").strip()
    role = str(actor_role or "").strip().lower()
    expected_rep_id = rep_id if confirmation_rep_id is None else confirmation_rep_id
    row = cur.execute("""
        SELECT * FROM account_renewal_confirmations
        WHERE intent_id=? AND actor_id=?
    """, (key, int(actor_id))).fetchone()
    if not row:
        raise ValueError("Quick-renew confirmation not found for this actor")
    intent = dict(row)
    if intent["status"] != "pending":
        raise ValueError(f"Quick-renew confirmation is already {intent['status']}")
    if float(intent["expires_at"]) <= time.time():
        raise ValueError("Quick-renew confirmation expired")
    if intent["actor_role"] != role:
        raise ValueError("Quick-renew confirmation role mismatch")
    if (intent.get("rep_id") is None) != (expected_rep_id is None):
        raise ValueError("Quick-renew representative context mismatch")
    if intent.get("rep_id") is not None and int(intent["rep_id"]) != int(expected_rep_id):
        raise ValueError("Quick-renew representative mismatch")
    if (
        str(intent["account_code"]).lower() != str(account_code).lower()
        or str(intent["account_email"]).lower() != str(account_email).lower()
        or str(intent["plan_code"]) != str(plan_code)
        or str(intent["plan_name"]) != str(plan_name)
        or float(intent["gb"]) != float(gb)
        or int(intent["days"]) != int(days)
        or int(intent["amount"]) != int(amount)
    ):
        raise ValueError("Quick-renew account or plan snapshot mismatch")
    plan = cur.execute("""
        SELECT name, gb, days, rep_price, is_active
        FROM pricing_plans WHERE plan_code=?
    """, (str(plan_code),)).fetchone()
    if (
        not plan or not int(plan["is_active"] or 0)
        or str(plan["name"]) != str(plan_name)
        or float(plan["gb"]) != float(gb)
        or int(plan["days"]) != int(days)
        or int(plan["rep_price"]) != int(amount)
    ):
        raise ValueError("Quick-renew plan changed or is inactive")
    return intent


def begin_rep_renewal_intent(
    rep_id: int,
    actor_tg_id: int,
    account_code: str,
    account_email: str,
    plan_code: str,
    plan_name: str,
    gb: float,
    days: int,
    amount: int,
    confirmation_id: str | None = None,
    actor_role: str = "rep",
) -> dict:
    """Atomically precharge a representative and bind the exact account renewal lock to a durable intent."""
    rep_id, actor_tg_id = int(rep_id), int(actor_tg_id)
    code = str(account_code or "").strip()
    email = str(account_email or "").strip()
    plan_code, plan_name = str(plan_code or "").strip(), str(plan_name or "").strip()
    gb, days, amount = float(gb), int(days), int(amount)
    if not code or not email or not plan_code or not plan_name or gb <= 0 or days <= 0 or amount <= 0:
        raise ValueError("A complete positive representative renewal snapshot is required")

    intent_id = secrets.token_hex(16)
    lock_key = f"account-renewal:{code.lower()}"
    lock_token = uuid.uuid4().hex
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        now = time.time()
        cur.execute("DELETE FROM operation_locks WHERE expires_at <= ?", (now,))
        if confirmation_id:
            _validate_account_renewal_confirmation_for_claim(
                cur, confirmation_id, actor_tg_id, actor_role, rep_id,
                code, email, plan_code, plan_name, gb, days, amount,
            )
        if cur.execute(
            "SELECT 1 FROM operation_locks WHERE lock_key=?", (lock_key,)
        ).fetchone() or _legacy_account_renewal_busy(conn, lock_key, now):
            return {"status": "busy"}

        new_balance = _record_rep_ledger_entry(
            cur, rep_id, code, email, plan_code, "debit", amount,
            f"پیش‌پرداخت تمدید {plan_name} (در انتظار تأیید پنل)",
            actor_tg_id, "Representative",
        )
        cur.execute(
            "INSERT INTO operation_locks (lock_key, token, expires_at) VALUES (?, ?, ?)",
            (lock_key, lock_token, 253402300799.0),
        )
        cur.execute("""
            INSERT INTO rep_renewal_intents
            (intent_id, rep_id, actor_tg_id, account_code, account_email,
             plan_code, plan_name, gb, days, amount, confirmation_id, status,
             operation_lock_key, operation_lock_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'processing', ?, ?)
        """, (
            intent_id, rep_id, actor_tg_id, code, email, plan_code, plan_name,
            gb, days, amount, confirmation_id, lock_key, lock_token,
        ))
        if confirmation_id:
            cur.execute("""
                UPDATE account_renewal_confirmations
                SET status='processing', operation_ref_type='rep_renewal',
                    operation_ref_id=?, operation_lock_key=?, operation_lock_token=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE intent_id=? AND actor_id=? AND status='pending'
            """, (intent_id, lock_key, lock_token, str(confirmation_id), actor_tg_id))
            if cur.rowcount != 1:
                raise RuntimeError("Could not atomically claim quick-renew confirmation")
        _insert_audit(
            cur, rep_id, code, email, "rep_renewal_intent_started",
            actor_tg_id, "Representative",
            {"intent_id": intent_id, "plan_code": plan_code, "amount": amount,
             "balance_after": new_balance, "lock_key": lock_key},
            "success",
        )
        return {
            "status": "started", "intent_id": intent_id, "rep_id": rep_id,
            "lock_key": lock_key, "lock_token": lock_token,
            "new_balance": new_balance,
        }


def begin_admin_renewal_confirmation(
    confirmation_id: str, actor_id: int, actor_role: str, confirmation_rep_id: int | None,
    account_code: str, account_email: str, plan_code: str, plan_name: str,
    gb: float, days: int, amount: int,
) -> dict:
    """Atomically claim a Super Admin quick-renew confirmation and its persistent operation lock."""
    key = str(confirmation_id or "").strip()
    code = str(account_code or "").strip()
    lock_key = f"account-renewal:{code.lower()}"
    lock_token = uuid.uuid4().hex
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        _validate_account_renewal_confirmation_for_claim(
            cur, key, actor_id, actor_role, None, code, account_email,
            plan_code, plan_name, gb, days, amount,
            confirmation_rep_id=confirmation_rep_id,
        )
        now = time.time()
        cur.execute("DELETE FROM operation_locks WHERE expires_at <= ?", (now,))
        if (cur.execute("SELECT 1 FROM operation_locks WHERE lock_key=?", (lock_key,)).fetchone()
                or _legacy_account_renewal_busy(conn, lock_key, now)):
            return {"status": "busy"}
        cur.execute(
            "INSERT INTO operation_locks (lock_key, token, expires_at) VALUES (?, ?, ?)",
            (lock_key, lock_token, 253402300799.0),
        )
        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status='processing', operation_ref_type='admin_renewal',
                operation_ref_id=?, operation_lock_key=?, operation_lock_token=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND actor_id=? AND status='pending'
        """, (key, lock_key, lock_token, key, int(actor_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not atomically claim Super Admin renewal confirmation")
        _insert_audit(
            cur, None, code, account_email, "admin_renewal_confirmation_started",
            int(actor_id), "Super Admin",
            {"confirmation_id": key, "plan_code": plan_code, "amount": int(amount), "lock_key": lock_key},
            "success",
        )
        return {"status": "started", "confirmation_id": key, "lock_key": lock_key, "lock_token": lock_token}


def _verify_admin_renewal_confirmation_lock(cur, confirmation_id: str, actor_id: int):
    row = cur.execute("""
        SELECT * FROM account_renewal_confirmations
        WHERE intent_id=? AND actor_id=? AND actor_role='super_admin'
          AND operation_ref_type='admin_renewal'
          AND status IN ('processing', 'needs_reconciliation')
    """, (str(confirmation_id), int(actor_id))).fetchone()
    if not row:
        raise ValueError("No unresolved Super Admin renewal confirmation was found")
    intent = dict(row)
    lock = cur.execute(
        "SELECT token, created_at FROM operation_locks WHERE lock_key=?",
        (intent["operation_lock_key"],),
    ).fetchone()
    if not lock or not secrets.compare_digest(str(lock["token"]), str(intent["operation_lock_token"] or "")):
        raise ValueError("Super Admin renewal confirmation's exact operation lock is missing or ownership differs")
    return intent, lock


def complete_admin_renewal_confirmation(
    confirmation_id: str, actor_id: int, result_note: str = "X-UI renewal succeeded"
) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, _ = _verify_admin_renewal_confirmation_lock(cur, confirmation_id, actor_id)
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release exact Super Admin renewal lock")
        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status='succeeded', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(result_note)[:500], str(confirmation_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize Super Admin renewal confirmation")
        _insert_audit(
            cur, None, intent["account_code"], intent["account_email"],
            "admin_renewal_confirmation_succeeded", int(actor_id), "Super Admin",
            {"confirmation_id": str(confirmation_id), "lock_key": intent["operation_lock_key"]},
            "success",
        )
        return True


def fail_admin_renewal_confirmation(
    confirmation_id: str, actor_id: int, result_note: str
) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, _ = _verify_admin_renewal_confirmation_lock(cur, confirmation_id, actor_id)
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release exact Super Admin renewal lock")
        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status='failed', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(result_note)[:500], str(confirmation_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize Super Admin renewal failure")
        _insert_audit(
            cur, None, intent["account_code"], intent["account_email"],
            "admin_renewal_confirmation_failed", int(actor_id), "Super Admin",
            {"confirmation_id": str(confirmation_id), "lock_key": intent["operation_lock_key"],
             "result_note": str(result_note)[:500]},
            "success",
        )
        return True


def mark_admin_renewal_confirmation_for_reconciliation(
    confirmation_id: str, actor_id: int, note: str
) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, _ = _verify_admin_renewal_confirmation_lock(cur, confirmation_id, actor_id)
        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status='needs_reconciliation', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(note or "Ambiguous Super Admin renewal")[:500], str(confirmation_id)))
        return cur.rowcount == 1


def resolve_admin_renewal_confirmation(
    confirmation_id: str, actor_id: int, actor_name: str, resolution: str, evidence_note: str
) -> dict:
    key = str(confirmation_id or "").strip()
    choice = str(resolution or "").strip().upper()
    note = str(evidence_note or "").strip()
    if choice not in ("APPLIED", "NOT_APPLIED"):
        raise ValueError("Resolution must be APPLIED or NOT_APPLIED")
    prefix = "APPLIED:" if choice == "APPLIED" else "NOT_APPLIED:"
    if not note.startswith(prefix) or len(note) < len(prefix) + 15:
        raise ValueError(f"Evidence must start with {prefix} and contain at least 15 characters after it")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, lock = _verify_admin_renewal_confirmation_lock(cur, key, actor_id)
        status = "succeeded" if choice == "APPLIED" else "failed"
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume exact Super Admin renewal lock")
        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status=?, result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (status, note[:500], key))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize Super Admin renewal resolution")
        _insert_audit(
            cur, None, intent["account_code"], intent["account_email"],
            "resolve_admin_renewal_confirmation", int(actor_id), str(actor_name or "Super Admin"),
            {"confirmation_id": key, "resolution": choice, "evidence_note": note,
             "lock_key": intent["operation_lock_key"], "lock_created_at": lock["created_at"]},
            "success",
        )
        return {"status": status, "lock_key": intent["operation_lock_key"], "account_code": intent["account_code"]}


def _sync_linked_renewal_confirmation(cur, intent: dict, status: str, result_note: str | None = None):
    confirmation_id = intent.get("confirmation_id")
    if not confirmation_id:
        return
    cur.execute("""
        UPDATE account_renewal_confirmations
        SET status=?, result_note=?, updated_at=CURRENT_TIMESTAMP
        WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
    """, (str(status), str(result_note or "")[:500], str(confirmation_id)))
    if cur.rowcount != 1:
        raise RuntimeError("Could not synchronize linked quick-renew confirmation state")


def _verify_rep_renewal_lock(cur, intent_id: str, rep_id: int, actor_tg_id: int):
    row = cur.execute("""
        SELECT * FROM rep_renewal_intents
        WHERE intent_id=? AND rep_id=? AND actor_tg_id=?
    """, (str(intent_id), int(rep_id), int(actor_tg_id))).fetchone()
    if not row or row["status"] not in ("processing", "needs_reconciliation"):
        raise ValueError("Representative renewal intent is not unresolved")
    intent = dict(row)
    lock = cur.execute(
        "SELECT token, created_at FROM operation_locks WHERE lock_key=?",
        (intent["operation_lock_key"],),
    ).fetchone()
    if not lock or not secrets.compare_digest(str(lock["token"]), str(intent["operation_lock_token"])):
        raise ValueError("Representative renewal intent's exact operation lock is missing or ownership differs")
    return intent, lock


def complete_rep_renewal_intent(
    intent_id: str, rep_id: int, actor_tg_id: int, result_note: str = "X-UI renewal succeeded"
) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, lock = _verify_rep_renewal_lock(cur, intent_id, rep_id, actor_tg_id)
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release exact representative renewal lock")
        cur.execute("""
            UPDATE rep_renewal_intents
            SET status='succeeded', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(result_note)[:500], str(intent_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative renewal intent")
        _sync_linked_renewal_confirmation(cur, intent, "succeeded", result_note)
        _insert_audit(
            cur, int(rep_id), intent["account_code"], intent["account_email"],
            "rep_renewal_intent_succeeded", int(actor_tg_id), "Representative",
            {"intent_id": str(intent_id), "plan_code": intent["plan_code"],
             "amount": int(intent["amount"]), "lock_key": intent["operation_lock_key"]},
            "success",
        )
        return True


def refund_rep_renewal_intent(
    intent_id: str, rep_id: int, actor_tg_id: int, reason: str
) -> dict:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, lock = _verify_rep_renewal_lock(cur, intent_id, rep_id, actor_tg_id)
        new_balance = _record_rep_ledger_entry(
            cur, int(rep_id), intent["account_code"], intent["account_email"],
            intent["plan_code"], "credit", int(intent["amount"]),
            str(reason or "استرداد پیش‌پرداخت تمدید"), int(actor_tg_id), "Representative",
        )
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release exact representative renewal lock")
        cur.execute("""
            UPDATE rep_renewal_intents
            SET status='refunded', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(reason or "Definite X-UI failure")[:500], str(intent_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative renewal refund")
        _sync_linked_renewal_confirmation(cur, intent, "refunded", reason)
        _insert_audit(
            cur, int(rep_id), intent["account_code"], intent["account_email"],
            "rep_renewal_intent_refunded", int(actor_tg_id), "Representative",
            {"intent_id": str(intent_id), "plan_code": intent["plan_code"],
             "amount": int(intent["amount"]), "new_balance": new_balance,
             "lock_key": intent["operation_lock_key"]},
            "success",
        )
        return {"status": "refunded", "new_balance": new_balance, "amount": int(intent["amount"])}


def mark_rep_renewal_for_reconciliation(
    intent_id: str, rep_id: int, actor_tg_id: int, note: str
) -> bool:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent, _ = _verify_rep_renewal_lock(cur, intent_id, rep_id, actor_tg_id)
        cur.execute("""
            UPDATE rep_renewal_intents
            SET status='needs_reconciliation', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (str(note or "Ambiguous renewal result")[:500], str(intent_id)))
        if cur.rowcount != 1:
            return False
        _sync_linked_renewal_confirmation(cur, intent, "needs_reconciliation", note)
        return True


def resolve_rep_renewal_intent(
    intent_id: str, actor_id: int, actor_name: str, resolution: str, evidence_note: str
) -> dict:
    key = str(intent_id or "").strip()
    choice = str(resolution or "").strip().upper()
    note = str(evidence_note or "").strip()
    if not key:
        raise ValueError("Representative renewal intent ID is required")
    if choice not in ("APPLIED", "REFUND_NOT_APPLIED"):
        raise ValueError("Resolution must be APPLIED or REFUND_NOT_APPLIED")
    prefix = "APPLIED:" if choice == "APPLIED" else "REFUND_NOT_APPLIED:"
    if not note.startswith(prefix) or len(note) < len(prefix) + 15:
        raise ValueError(f"Evidence must start with {prefix} and contain at least 15 characters after it")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("""
            SELECT * FROM rep_renewal_intents
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (key,)).fetchone()
        if not row:
            raise ValueError("No unresolved representative renewal intent with that ID was found")
        intent = dict(row)
        lock = cur.execute(
            "SELECT token, created_at FROM operation_locks WHERE lock_key=?",
            (intent["operation_lock_key"],),
        ).fetchone()
        if not lock or not secrets.compare_digest(str(lock["token"]), str(intent["operation_lock_token"])):
            raise ValueError("Representative renewal intent's exact operation lock is missing or ownership differs")

        new_balance = None
        if choice == "REFUND_NOT_APPLIED":
            new_balance = _record_rep_ledger_entry(
                cur, int(intent["rep_id"]), intent["account_code"], intent["account_email"],
                intent["plan_code"], "credit", int(intent["amount"]),
                "استرداد پس از تطبیق مدیریتی؛ تمدید خارجی انجام نشده است",
                int(actor_id), str(actor_name or "Super Admin"),
            )
            status, audit_action = "refunded", "resolve_rep_renewal_intent_refund"
        else:
            status, audit_action = "succeeded", "resolve_rep_renewal_intent_applied"

        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (intent["operation_lock_key"], intent["operation_lock_token"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume representative renewal lock")
        cur.execute("""
            UPDATE rep_renewal_intents
            SET status=?, result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (status, note[:500], key))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative renewal resolution")
        _sync_linked_renewal_confirmation(cur, intent, status, note)
        _insert_audit(
            cur, int(intent["rep_id"]), intent["account_code"], intent["account_email"],
            audit_action, int(actor_id), str(actor_name or "Super Admin"),
            {"intent_id": key, "actor_tg_id": int(intent["actor_tg_id"]),
             "plan_code": intent["plan_code"], "amount": int(intent["amount"]),
             "resolution": choice, "evidence_note": note,
             "lock_key": intent["operation_lock_key"], "lock_created_at": lock["created_at"],
             "new_balance": new_balance},
            "success",
        )
        return {
            "status": status, "rep_id": int(intent["rep_id"]),
            "amount": int(intent["amount"]), "new_balance": new_balance,
            "lock_key": intent["operation_lock_key"],
        }


def create_account_renewal_confirmation(
    actor_id: int,
    actor_role: str,
    rep_id: int | None,
    account_code: str,
    account_email: str,
    plan_code: str,
    plan_name: str,
    gb: float,
    days: int,
    amount: int,
    ttl_seconds: int = 600,
) -> str:
    """Create a one-time confirmation token for a quick-renew button."""
    role = str(actor_role or "").strip().lower()
    code = str(account_code or "").strip()
    email = str(account_email or "").strip()
    plan_code = str(plan_code or "").strip()
    gb, days, amount = float(gb), int(days), int(amount)
    if role not in ("rep", "super_admin"):
        raise ValueError("Only representatives and Super Admin can create quick-renew confirmations")
    if role == "rep" and rep_id is None:
        raise ValueError("Representative renewal confirmation requires a representative ID")
    if not code or not email or not plan_code or gb <= 0 or days <= 0 or amount <= 0:
        raise ValueError("Valid account and plan snapshot are required")
    token = secrets.token_hex(16)
    with get_db() as conn:
        cur = conn.cursor()
        plan = cur.execute("""
            SELECT name, gb, days, rep_price, is_active
            FROM pricing_plans WHERE plan_code = ?
        """, (plan_code,)).fetchone()
        if (
            not plan or not int(plan["is_active"] or 0)
            or str(plan["name"]) != str(plan_name)
            or float(plan["gb"]) != gb or int(plan["days"]) != days
            or int(plan["rep_price"]) != amount
        ):
            raise ValueError("Plan is not active or its current values differ from the displayed plan")
        if role == "rep":
            owned = cur.execute("""
                SELECT 1 FROM accounts
                WHERE rep_id = ?
                  AND (LOWER(account_code) = LOWER(?) OR LOWER(email) = LOWER(?))
                LIMIT 1
            """, (int(rep_id), code, email)).fetchone()
            if not owned:
                raise ValueError("Account is no longer within this representative's scope")
        cur.execute("""
            INSERT INTO account_renewal_confirmations
            (intent_id, actor_id, actor_role, rep_id, account_code, account_email,
             plan_code, plan_name, gb, days, amount, status, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """, (
            token, int(actor_id), role, int(rep_id) if rep_id is not None else None,
            code, email, plan_code, str(plan_name), gb, days, amount,
            time.time() + max(60, int(ttl_seconds))
        ))
    return token


def get_account_renewal_confirmation(intent_id: str, actor_id: int) -> dict | None:
    token = str(intent_id or "").strip()
    if not token:
        return None
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM account_renewal_confirmations
            WHERE intent_id = ? AND actor_id = ?
        """, (token, int(actor_id))).fetchone()
        return dict(row) if row else None


def consume_account_renewal_confirmation(
    intent_id: str, actor_id: int, actor_role: str, rep_id: int | None
) -> dict:
    """Atomically consume a one-time confirmation after role/scope checks."""
    token = str(intent_id or "").strip()
    role = str(actor_role or "").strip().lower()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("""
            SELECT * FROM account_renewal_confirmations
            WHERE intent_id = ? AND actor_id = ?
        """, (token, int(actor_id))).fetchone()
        if not row:
            return {"status": "not_found"}
        intent = dict(row)
        if intent["actor_role"] != role:
            return {"status": "wrong_role"}
        if intent.get("rep_id") is not None and int(intent["rep_id"]) != int(rep_id or -1):
            return {"status": "wrong_representative"}
        if intent["status"] != "pending":
            return {"status": "already_processed", "intent_status": intent["status"]}
        if float(intent["expires_at"]) <= time.time():
            cur.execute("""
                UPDATE account_renewal_confirmations
                SET status='expired', updated_at=CURRENT_TIMESTAMP
                WHERE intent_id=? AND status='pending'
            """, (token,))
            return {"status": "expired"}

        plan = cur.execute("""
            SELECT name, gb, days, rep_price, is_active
            FROM pricing_plans WHERE plan_code = ?
        """, (intent["plan_code"],)).fetchone()
        if (
            not plan or not int(plan["is_active"] or 0)
            or str(plan["name"]) != str(intent["plan_name"])
            or float(plan["gb"]) != float(intent["gb"])
            or int(plan["days"]) != int(intent["days"])
            or int(plan["rep_price"]) != int(intent["amount"])
        ):
            cur.execute("""
                UPDATE account_renewal_confirmations
                SET status='cancelled', updated_at=CURRENT_TIMESTAMP
                WHERE intent_id=? AND status='pending'
            """, (token,))
            return {"status": "plan_changed"}

        cur.execute("""
            UPDATE account_renewal_confirmations
            SET status='consumed', updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND actor_id=? AND status='pending'
        """, (token, int(actor_id)))
        if cur.rowcount != 1:
            return {"status": "already_processed", "intent_status": "consumed"}
        intent["status"] = "consumed"
        return {"status": "consumed", "intent": intent}


def create_rep_action_intent(
    rep_id: int,
    actor_tg_id: int,
    plan_code: str,
    plan_name: str,
    gb: float,
    days: int,
    amount: int,
    ttl_seconds: int = 900,
) -> str:
    """Create one expiring representative issuance intent for one confirmation flow."""
    plan_code = str(plan_code or "").strip()
    gb, days, amount = float(gb), int(days), int(amount)
    if not plan_code or gb <= 0 or days <= 0 or amount <= 0:
        raise ValueError("A valid positive representative plan snapshot is required")
    intent_id = secrets.token_hex(16)
    with get_db() as conn:
        cur = conn.cursor()
        rep = cur.execute(
            "SELECT is_active,"
            f"{_representative_deleted_at_expr(conn)} AS deleted_at,telegram_id "
            "FROM representatives WHERE id = ?",
            (int(rep_id),),
        ).fetchone()
        if (not rep or not bool(rep["is_active"]) or rep["deleted_at"] is not None
                or int(rep["telegram_id"] or 0) != int(actor_tg_id)):
            raise ValueError("Representative is inactive, deleted or not owned by the actor")
        cur.execute("""
            INSERT INTO rep_action_intents
            (intent_id, rep_id, actor_tg_id, action_type, plan_code, plan_name,
             gb, days, amount, status, expires_at)
            VALUES (?, ?, ?, 'issue', ?, ?, ?, ?, ?, 'pending', ?)
        """, (
            intent_id, int(rep_id), int(actor_tg_id), plan_code, str(plan_name),
            gb, days, amount, time.time() + max(60, int(ttl_seconds))
        ))
    return intent_id


def set_rep_action_intent_customer_name(
    intent_id: str, rep_id: int, actor_tg_id: int, customer_name: str
) -> bool:
    """Update the display/customer comment only while the intent remains pending."""
    name = str(customer_name or "").strip()[:100]
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE rep_action_intents
            SET customer_name = ?, updated_at = CURRENT_TIMESTAMP
            WHERE intent_id = ? AND rep_id = ? AND actor_tg_id = ? AND status = 'pending'
        """, (name, str(intent_id), int(rep_id), int(actor_tg_id)))
        return cur.rowcount == 1


def get_rep_action_intent(intent_id: str, rep_id: int, actor_tg_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM rep_action_intents
            WHERE intent_id = ? AND rep_id = ? AND actor_tg_id = ?
        """, (str(intent_id or ""), int(rep_id), int(actor_tg_id))).fetchone()
        if not row:
            return None
        result = dict(row)
        result.pop("operation_lock_token", None)
        return result


def begin_rep_action_intent(intent_id: str, rep_id: int, actor_tg_id: int) -> dict:
    """Atomically validate plan/rep, debit ledger and acquire a durable operation lock."""
    key = str(intent_id or "").strip()
    if not key:
        return {"status": "not_found"}
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("""
            SELECT * FROM rep_action_intents
            WHERE intent_id = ? AND rep_id = ? AND actor_tg_id = ?
        """, (key, int(rep_id), int(actor_tg_id))).fetchone()
        if not row:
            return {"status": "not_found"}
        intent = dict(row)
        if intent["status"] != "pending":
            return {"status": "already_processed", "intent_status": intent["status"]}
        now = time.time()
        if float(intent["expires_at"]) <= now:
            cur.execute(
                "UPDATE rep_action_intents SET status='expired', updated_at=CURRENT_TIMESTAMP "
                "WHERE intent_id=? AND status='pending'", (key,)
            )
            return {"status": "expired"}

        plan = cur.execute("""
            SELECT name, gb, days, rep_price, is_active FROM pricing_plans
            WHERE plan_code = ?
        """, (intent["plan_code"],)).fetchone()
        # Same reasoning as the end-user guard: compare against the representative's
        # effective tier price, not the raw wholesale list price, or a gold/silver
        # representative is shown their tier rate and then rejected for it.
        expected_amount = int(plan["rep_price"]) if plan is not None else 0
        if plan is not None:
            import pricing_service
            try:
                expected_amount = int(pricing_service.resolve_effective_plan_price(
                    str(intent["plan_code"]), rep_id=int(rep_id),
                    conn=cur.connection)["effective_price"])
            except (pricing_service.PricingError, sqlite3.OperationalError):
                expected_amount = int(plan["rep_price"])
        if (
            not plan or not int(plan["is_active"] or 0)
            or int(expected_amount) != int(intent["amount"])
            or str(plan["name"]) != str(intent["plan_name"])
            or float(plan["gb"]) != float(intent["gb"])
            or int(plan["days"]) != int(intent["days"])
        ):
            cur.execute(
                "UPDATE rep_action_intents SET status='cancelled', result_note=?, "
                "updated_at=CURRENT_TIMESTAMP WHERE intent_id=? AND status='pending'",
                ("Plan changed or became inactive after the menu was displayed", key)
            )
            return {"status": "plan_changed"}

        rep_row = cur.execute(
            "SELECT is_active,"
            f"{_representative_deleted_at_expr(conn)} AS deleted_at,telegram_id "
            "FROM representatives WHERE id = ?",
            (int(rep_id),),
        ).fetchone()
        if (not rep_row or not bool(rep_row["is_active"])
                or rep_row["deleted_at"] is not None
                or int(rep_row["telegram_id"] or 0) != int(actor_tg_id)):
            cur.execute(
                "UPDATE rep_action_intents SET status='cancelled', result_note=?, "
                "updated_at=CURRENT_TIMESTAMP WHERE intent_id=? AND status='pending'",
                ("Representative became inactive/deleted before issuance", key)
            )
            return {"status": "rep_inactive"}
        lock_key = f"rep-issue-intent:{key}"
        cur.execute("DELETE FROM operation_locks WHERE expires_at <= ?", (now,))
        if cur.execute(
            "SELECT 1 FROM operation_locks WHERE lock_key=?", (lock_key,)
        ).fetchone():
            return {"status": "busy"}

        new_balance = _record_rep_ledger_entry(
            cur,
            int(rep_id),
            "",
            "",
            intent["plan_code"],
            "debit",
            int(intent["amount"]),
            f"پیش‌پرداخت صدور {intent['plan_name']} (در انتظار تأیید پنل)",
            int(actor_tg_id),
            "Representative",
        )
        _insert_audit(
            cur, int(rep_id), "", "", "rep_issue_intent_started",
            int(actor_tg_id), "Representative",
            {"intent_id": key, "plan_code": intent["plan_code"], "amount": int(intent["amount"]),
             "balance_after": new_balance},
            "success"
        )
        lock_token = uuid.uuid4().hex
        cur.execute(
            "INSERT INTO operation_locks (lock_key, token, expires_at) VALUES (?, ?, ?)",
            (lock_key, lock_token, 253402300799.0)
        )
        cur.execute("""
            UPDATE rep_action_intents
            SET status='processing', operation_lock_key=?, operation_lock_token=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND rep_id=? AND actor_tg_id=? AND status='pending'
        """, (lock_key, lock_token, key, int(rep_id), int(actor_tg_id)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not atomically claim representative action intent")
        intent["status"] = "processing"
        return {
            "status": "started", "intent": intent, "lock_key": lock_key,
            "lock_token": lock_token, "new_balance": new_balance,
        }


def _verify_rep_action_lock(cur, intent_id: str, rep_id: int, actor_tg_id: int, lock_key: str, token: str):
    intent = cur.execute("""
        SELECT * FROM rep_action_intents
        WHERE intent_id=? AND rep_id=? AND actor_tg_id=?
    """, (str(intent_id), int(rep_id), int(actor_tg_id))).fetchone()
    if not intent or intent["status"] != "processing":
        raise ValueError("Representative action intent is not processing")
    if str(intent["operation_lock_key"] or "") != str(lock_key):
        raise ValueError("Representative intent lock key mismatch")
    if not secrets.compare_digest(str(intent["operation_lock_token"] or ""), str(token)):
        raise ValueError("Representative intent lock ownership mismatch")
    lock = cur.execute("SELECT token FROM operation_locks WHERE lock_key=?", (str(lock_key),)).fetchone()
    if not lock or not secrets.compare_digest(str(lock["token"]), str(token)):
        raise ValueError("Operation lock ownership mismatch")
    return intent


def complete_rep_action_intent(
    intent_id: str, rep_id: int, actor_tg_id: int, lock_key: str, token: str,
    account_code: str, account_email: str,
) -> bool:
    """Finalize a successful representative issuance and release the exact lock."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent = _verify_rep_action_lock(cur, intent_id, rep_id, actor_tg_id, lock_key, token)
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?", (str(lock_key), str(token))
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not release representative issuance lock")
        cur.execute("""
            UPDATE rep_action_intents
            SET status='succeeded', account_code=?, account_email=?,
                operation_lock_key=NULL, operation_lock_token=NULL,
                result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status='processing'
        """, (
            str(account_code), str(account_email),
            f"Issued account {account_code}"[:500], str(intent_id)
        ))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative issuance intent")
        _insert_audit(
            cur, int(rep_id), str(account_code), str(account_email), "rep_issue_intent_succeeded",
            int(actor_tg_id), "Representative",
            {"intent_id": str(intent_id), "plan_code": intent["plan_code"], "amount": int(intent["amount"])},
            "success"
        )
        return True


def mark_rep_action_intent_for_reconciliation(
    intent_id: str, rep_id: int, actor_tg_id: int,
    lock_key: str, token: str, result_note: str,
) -> bool:
    note = str(result_note or "").strip()
    if len(note) < 5:
        raise ValueError("A reconciliation note is required")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        _verify_rep_action_lock(cur, intent_id, rep_id, actor_tg_id, lock_key, token)
        cur.execute("""
            UPDATE rep_action_intents
            SET status='needs_reconciliation', result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status='processing'
        """, (note[:500], str(intent_id)))
        return cur.rowcount == 1


def resolve_rep_action_intent(
    intent_id: str,
    actor_id: int,
    actor_name: str,
    resolution: str,
    evidence_note: str,
) -> dict:
    """Evidence-gated resolution of an uncertain representative issuance."""
    key = str(intent_id or "").strip()
    choice = str(resolution or "").strip().upper()
    note = str(evidence_note or "").strip()
    if not key:
        raise ValueError("Representative intent ID is required")
    if choice not in ("APPLIED", "REFUND_NOT_APPLIED"):
        raise ValueError("Resolution must be APPLIED or REFUND_NOT_APPLIED")
    prefix = "APPLIED:" if choice == "APPLIED" else "REFUND_NOT_APPLIED:"
    if not note.startswith(prefix) or len(note) < len(prefix) + 15:
        raise ValueError(
            f"Evidence must start with {prefix} and contain at least 15 characters after it"
        )

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("""
            SELECT * FROM rep_action_intents
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (key,)).fetchone()
        if not row:
            raise ValueError("No unresolved representative intent with that ID was found")
        intent = dict(row)
        lock_key = str(intent.get("operation_lock_key") or "")
        lock_token = str(intent.get("operation_lock_token") or "")
        lock = cur.execute(
            "SELECT token, created_at FROM operation_locks WHERE lock_key=?", (lock_key,)
        ).fetchone()
        if not lock_key or not lock_token or not lock or not secrets.compare_digest(str(lock["token"]), lock_token):
            raise ValueError("Representative intent's exact operation lock is missing or ownership differs")

        new_balance = None
        if choice == "REFUND_NOT_APPLIED":
            new_balance = _record_rep_ledger_entry(
                cur,
                int(intent["rep_id"]),
                "",
                "",
                intent["plan_code"],
                "credit",
                int(intent["amount"]),
                "استرداد پس از تطبیق مدیریتی؛ صدور خارجی انجام نشده است",
                int(actor_id),
                str(actor_name or "Super Admin"),
            )
            new_status = "refunded"
            audit_action = "resolve_rep_action_intent_refund"
        else:
            new_status = "succeeded"
            audit_action = "resolve_rep_action_intent_applied"

        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key=? AND token=?",
            (lock_key, lock_token)
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume representative intent lock")

        cur.execute("""
            UPDATE rep_action_intents
            SET status=?, operation_lock_key=NULL, operation_lock_token=NULL,
                result_note=?, updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status IN ('processing', 'needs_reconciliation')
        """, (new_status, note[:500], key))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative intent resolution")

        _insert_audit(
            cur,
            int(intent["rep_id"]),
            str(intent.get("account_code") or ""),
            str(intent.get("account_email") or ""),
            audit_action,
            int(actor_id),
            str(actor_name or "Super Admin"),
            {
                "intent_id": key,
                "actor_tg_id": int(intent["actor_tg_id"]),
                "plan_code": intent["plan_code"],
                "amount": int(intent["amount"]),
                "resolution": choice,
                "evidence_note": note,
                "lock_key": lock_key,
                "lock_created_at": lock["created_at"],
                "new_balance": new_balance,
            },
            "success",
        )
        return {
            "status": new_status,
            "rep_id": int(intent["rep_id"]),
            "amount": int(intent["amount"]),
            "new_balance": new_balance,
            "lock_key": lock_key,
        }


def refund_rep_action_intent(
    intent_id: str, rep_id: int, actor_tg_id: int,
    lock_key: str, token: str, actor_name: str = "Representative",
) -> int:
    """Atomically credit back a definite failed representative precharge and consume intent."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent = _verify_rep_action_lock(cur, intent_id, rep_id, actor_tg_id, lock_key, token)
        new_balance = _record_rep_ledger_entry(
            cur, int(rep_id), "", "", intent["plan_code"], "credit",
            int(intent["amount"]),
            f"استرداد پیش‌پرداخت پس از شکست قطعی صدور {intent['plan_code']}",
            int(actor_tg_id), str(actor_name or "Representative"),
        )
        cur.execute("DELETE FROM operation_locks WHERE lock_key=? AND token=?", (str(lock_key), str(token)))
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume representative issuance lock")
        cur.execute("""
            UPDATE rep_action_intents
            SET status='refunded', operation_lock_key=NULL, operation_lock_token=NULL,
                result_note='Definite external allocation failure; precharge refunded',
                updated_at=CURRENT_TIMESTAMP
            WHERE intent_id=? AND status='processing'
        """, (str(intent_id),))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize representative issuance refund")
        _insert_audit(
            cur, int(rep_id), "", "", "rep_issue_intent_refunded",
            int(actor_tg_id), str(actor_name or "Representative"),
            {"intent_id": str(intent_id), "amount": int(intent["amount"]), "new_balance": new_balance},
            "success"
        )
        return new_balance


def mark_rep_action_intent_for_reconciliation_from_admin(
    intent_id: str, rep_id: int, actor_tg_id: int, lock_key: str, token: str, note: str
):
    return mark_rep_action_intent_for_reconciliation(
        intent_id, rep_id, actor_tg_id, lock_key, token, note
    )


def resolve_user_action_intent(
    intent_id: str,
    actor_id: int,
    actor_name: str,
    resolution: str,
    evidence_note: str,
) -> dict:
    """Resolve an uncertain user action with evidence and atomic wallet/lock semantics.

    APPLIED keeps the existing debit and marks the action succeeded.
    REFUND_NOT_APPLIED credits the wallet, writes the ledger and marks the action
    refunded. Both paths consume the exact operation-lock token in one transaction.
    """
    key = str(intent_id or "").strip()
    choice = str(resolution or "").strip().upper()
    note = str(evidence_note or "").strip()
    if not key:
        raise ValueError("A user action intent ID is required")
    if choice not in ("APPLIED", "REFUND_NOT_APPLIED"):
        raise ValueError("Resolution must be APPLIED or REFUND_NOT_APPLIED")
    expected_prefix = "APPLIED:" if choice == "APPLIED" else "REFUND_NOT_APPLIED:"
    if not note.startswith(expected_prefix) or len(note) < len(expected_prefix) + 15:
        raise ValueError(
            f"Evidence must start with {expected_prefix} and contain at least 15 characters after it"
        )

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        intent_row = cur.execute("""
            SELECT * FROM user_action_intents
            WHERE intent_id = ? AND status IN ('processing', 'needs_reconciliation')
        """, (key,)).fetchone()
        if not intent_row:
            raise ValueError("No unresolved user action intent with that ID was found")
        intent = dict(intent_row)
        lock_key = str(intent.get("operation_lock_key") or "")
        lock_token = str(intent.get("operation_lock_token") or "")
        if not lock_key or not lock_token:
            raise ValueError("The unresolved intent has no matching operation-lock ownership data")

        lock = cur.execute(
            "SELECT token, created_at FROM operation_locks WHERE lock_key = ?",
            (lock_key,)
        ).fetchone()
        if not lock or not secrets.compare_digest(str(lock["token"]), lock_token):
            raise ValueError("The intent's exact operation lock is missing or has different ownership")

        new_balance = None
        if choice == "REFUND_NOT_APPLIED":
            new_balance = _credit_user_wallet(
                cur,
                int(intent["user_id"]),
                int(intent["amount"]),
                "استرداد پس از تطبیق مدیریتی؛ عملیات خارجی انجام نشده است",
                int(actor_id),
                str(actor_name or "Super Admin"),
                business_key=f"legacy-user-refund:{key}",
            )
            new_status = "refunded"
            audit_action = "resolve_user_action_intent_refund"
        else:
            new_status = "succeeded"
            audit_action = "resolve_user_action_intent_applied"

        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key = ? AND token = ?",
            (lock_key, lock_token)
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not consume the exact user action operation lock")

        cur.execute("""
            UPDATE user_action_intents
            SET status = ?, operation_lock_key = NULL, operation_lock_token = NULL,
                result_note = ?, updated_at = CURRENT_TIMESTAMP
            WHERE intent_id = ? AND status IN ('processing', 'needs_reconciliation')
        """, (new_status, note[:500], key))
        if cur.rowcount != 1:
            raise RuntimeError("Could not finalize the user action intent resolution")

        if new_status == "succeeded":
            from referral_reward_pipeline import stage_purchase
            stage_purchase(conn, int(intent["user_id"]), key, actor_id=int(actor_id))

        _insert_audit(
            cur,
            rep_id=None,
            account_code=str(intent.get("account_code") or ""),
            email=str(intent.get("account_email") or ""),
            action=audit_action,
            actor_id=int(actor_id),
            actor_name=str(actor_name or "Super Admin"),
            details={
                "intent_id": key,
                "user_id": int(intent["user_id"]),
                "action_type": intent["action_type"],
                "plan_code": intent["plan_code"],
                "amount": int(intent["amount"]),
                "resolution": choice,
                "evidence_note": note,
                "lock_key": lock_key,
                "lock_created_at": lock["created_at"],
                "new_balance": new_balance,
            },
            result_status="success",
        )
        return {
            "status": new_status,
            "user_id": int(intent["user_id"]),
            "amount": int(intent["amount"]),
            "new_balance": new_balance,
            "lock_key": lock_key,
        }


def refund_user_wallet_and_release_operation_lock(
    user_id: int,
    amount: int,
    description: str,
    actor_id: int,
    actor_name: str,
    lock_key: str,
    token: str,
    intent_id: str | None = None,
) -> int:
    """Atomically refund a user and consume the exact operation-lock token.

    If the refund or lock resolution fails, the transaction rolls back and the
    persistent lock remains available for audited reconciliation. Reusing a
    consumed token cannot issue a second refund.
    """
    amount = int(amount)
    key = str(lock_key or "").strip()
    lock_token = str(token or "")
    if amount <= 0:
        raise ValueError("Refund amount must be a positive integer")
    if not key or not lock_token:
        raise ValueError("Operation lock key and token are required")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        if intent_id is not None:
            intent = _verify_user_action_lock(cur, intent_id, user_id, key, lock_token)
            if int(intent["amount"]) != amount:
                raise ValueError("Refund amount does not match the consumed user action intent")
        else:
            lock = cur.execute(
                "SELECT token FROM operation_locks WHERE lock_key = ?",
                (key,),
            ).fetchone()
            if not lock or not secrets.compare_digest(str(lock["token"]), lock_token):
                raise ValueError("Operation lock ownership mismatch; refund was not applied")

        new_balance = _credit_user_wallet(
            cur, user_id, amount, description, actor_id, actor_name,
            business_key=f"legacy-user-refund:{intent_id}" if intent_id is not None else None,
        )
        cur.execute(
            "DELETE FROM operation_locks WHERE lock_key = ? AND token = ?",
            (key, lock_token),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Could not atomically resolve the owned operation lock")
        if intent_id is not None:
            cur.execute("""
                UPDATE user_action_intents
                SET status = 'refunded', operation_lock_key = NULL,
                    operation_lock_token = NULL, result_note = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE intent_id = ? AND user_id = ? AND status = 'processing'
            """, (
                str(description or "Refunded after definite external failure")[:500],
                str(intent_id), int(user_id)
            ))
            if cur.rowcount != 1:
                raise RuntimeError("Could not finalize refunded user action intent")
        return new_balance
def deduct_user_wallet(user_id: int, amount: int, description: str, plan_code: str = "", account_code: str = "", email: str = "") -> tuple[bool, int]:
    """Atomically debit a positive amount; return (success, resulting balance)."""
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Wallet debit amount must be a positive integer")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("SELECT balance_toman FROM user_wallets WHERE user_id = ?", (user_id,)).fetchone()
        current = int(row["balance_toman"] or 0) if row else 0
        if current < amount:
            return False, current
        new_balance = current - amount
        cur.execute("""
            UPDATE user_wallets SET balance_toman = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND balance_toman >= ?
        """, (new_balance, user_id, amount))
        if cur.rowcount != 1:
            return False, current
        cur.execute("""
            INSERT INTO financial_ledger
            (rep_id, user_id, account_code, email, plan_code, transaction_type, amount, balance_after, description, actor_id, actor_name)
            VALUES (NULL, ?, ?, ?, ?, 'debit', ?, ?, ?, ?, 'User')
        """, (user_id, account_code, email, plan_code, amount, new_balance, description, user_id))
        return True, new_balance
def create_payment_receipt(user_id: int, role: str, amount_toman: int, rep_id: int | None = None, photo_id: str | None = None, note: str | None = None) -> str:
    """Create a receipt and return the one canonical persisted tracking code."""
    amount_toman = int(amount_toman)
    if amount_toman <= 0:
        raise ValueError("Receipt amount must be a positive integer")
    if role not in ("rep", "end_user"):
        raise ValueError("Invalid receipt role")
    if role == "rep" and rep_id is None:
        raise ValueError("Representative receipt requires a representative ID")
    from authorization_policy import current
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        current(conn, user_id)
        for _ in range(8):
            code = f"RCP-{secrets.randbelow(100_000_000):08d}"
            try:
                cur.execute("""
                    INSERT INTO payment_receipts
                    (tracking_code, user_id, role, rep_id, amount_toman, receipt_photo_id, receipt_note, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                """, (code, user_id, role, rep_id, amount_toman, photo_id, note))
                return code
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not allocate a unique payment receipt tracking code")

def _insert_receipt_notification_outbox_cur(
    cur, receipt_id: int, recipient_chat_id=None, recipient_thread_id=None,
    sender_name: str = "", sender_username: str = "", source_bot_id: int | None = None,
):
    """Insert the single canonical admin notification row for a submitted receipt."""
    cur.execute("""
        INSERT OR IGNORE INTO receipt_notification_outbox
        (receipt_id, source_bot_id, recipient_chat_id, recipient_thread_id, sender_name, sender_username,
         status, attempts, next_attempt_at)
        VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, 0)
    """, (
        int(receipt_id),
        source_bot_id,
        int(recipient_chat_id) if recipient_chat_id else None,
        int(recipient_thread_id) if recipient_thread_id else None,
        str(sender_name or "")[:200],
        str(sender_username or "")[:100],
    ))
    row = cur.execute(
        "SELECT * FROM receipt_notification_outbox WHERE receipt_id = ?",
        (int(receipt_id),)
    ).fetchone()
    if not row:
        raise RuntimeError("Receipt notification outbox row was not persisted")
    if source_bot_id is not None and row["source_bot_id"] not in (None, source_bot_id):
        raise PermissionError("Receipt photo belongs to a different bot")
    return dict(row)


def submit_payment_receipt(
    user_id: int,
    role: str,
    amount_toman: int,
    photo_id: str,
    rep_id: int | None = None,
    receipt_id_or_code=None,
    note: str | None = None,
    recipient_chat_id=None,
    recipient_thread_id=None,
    sender_name: str = "",
    sender_username: str = "",
    source_bot_id: int | None = None,
    photo_fingerprint: bytes | None = None,
) -> dict:
    """Persist a submitted receipt and its admin notification in one SQLite transaction.

    The existing FSM receipt is attached to its photo atomically with its outbox row.
    A direct-photo submission creates both rows atomically. Replays with the same
    Telegram file_id are idempotent; a different photo cannot silently replace a
    receipt that has already been submitted.
    """
    user_id = int(user_id)
    amount_toman = int(amount_toman)
    role = str(role or "").strip()
    photo_id = str(photo_id or "").strip()
    if amount_toman <= 0:
        raise ValueError("Receipt amount must be a positive integer")
    if role not in ("rep", "end_user"):
        raise ValueError("Invalid receipt role")
    if role == "rep" and rep_id is None:
        raise ValueError("Representative receipt requires a representative ID")
    if not photo_id:
        raise ValueError("A Telegram receipt photo file_id is required")
    if source_bot_id is not None and (type(source_bot_id) is not int or source_bot_id <= 0):
        raise ValueError("Receipt source bot must be a positive Telegram ID")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        if receipt_id_or_code is None:
            # A retried direct submission has no FSM receipt id. Scope the
            # Telegram file reference to this sender, source bot and desk.
            prior = cur.execute("""
                SELECT r.* FROM payment_receipts r
                JOIN receipt_notification_outbox n ON n.receipt_id=r.id
                WHERE r.user_id=? AND r.role=? AND r.rep_id IS ?
                  AND r.receipt_photo_id=? AND n.source_bot_id IS ?
                  AND r.status='pending' ORDER BY r.id DESC LIMIT 1
            """, (user_id, role, rep_id, photo_id, source_bot_id)).fetchone()
            if prior is not None:
                if prior["amount_toman"] != amount_toman:
                    raise ValueError("Receipt already submitted with a different amount")
                return dict(prior)
            from authorization_policy import current
            current(conn, user_id, bot_id=source_bot_id)
            receipt_id = None
            for _ in range(8):
                code = f"RCP-{secrets.randbelow(100_000_000):08d}"
                try:
                    cur.execute("""
                        INSERT INTO payment_receipts
                        (tracking_code, user_id, role, rep_id, amount_toman,
                         receipt_photo_id, receipt_note, status)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                    """, (code, user_id, role, rep_id, amount_toman, photo_id, note))
                    receipt_id = cur.lastrowid
                    break
                except sqlite3.IntegrityError:
                    continue
            if receipt_id is None:
                raise RuntimeError("Could not allocate a unique payment receipt tracking code")
        else:
            if isinstance(receipt_id_or_code, int) or str(receipt_id_or_code).isdigit():
                row = cur.execute(
                    "SELECT * FROM payment_receipts WHERE id = ?",
                    (int(receipt_id_or_code),)
                ).fetchone()
            else:
                row = cur.execute(
                    "SELECT * FROM payment_receipts WHERE tracking_code = ?",
                    (str(receipt_id_or_code),)
                ).fetchone()
            if not row:
                raise ValueError("Receipt not found")
            existing = dict(row)
            if int(existing["user_id"]) != user_id:
                raise PermissionError("Receipt does not belong to this user")
            if existing["role"] != role:
                raise PermissionError("Receipt role does not match the active user role")
            if role == "rep" and int(existing.get("rep_id") or -1) != int(rep_id):
                raise PermissionError("Receipt does not belong to this representative")
            if existing["status"] != "pending":
                raise ValueError("Receipt is no longer pending")
            existing_photo = existing.get("receipt_photo_id")
            if existing_photo and str(existing_photo) != photo_id:
                raise ValueError("A different photo is already attached to this receipt")
            receipt_id = int(existing["id"])
            if not existing_photo:
                from authorization_policy import current
                current(conn, user_id, bot_id=source_bot_id)
                cur.execute("""
                    UPDATE payment_receipts
                    SET receipt_photo_id = ?, receipt_note = ?,
                        amount_toman = CASE WHEN amount_toman = 0 THEN ? ELSE amount_toman END
                    WHERE id = ? AND user_id = ? AND status = 'pending'
                      AND receipt_photo_id IS NULL
                """, (photo_id, note, amount_toman, receipt_id, user_id))
                if cur.rowcount != 1:
                    raise RuntimeError("Receipt changed while attaching its submitted photo")

        stored = cur.execute(
            "SELECT * FROM payment_receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
        if not stored or stored["status"] != "pending" or not stored["receipt_photo_id"]:
            raise RuntimeError("Submitted receipt could not be verified after persistence")

        route = _insert_receipt_notification_outbox_cur(
            cur,
            receipt_id=receipt_id,
            recipient_chat_id=recipient_chat_id,
            recipient_thread_id=recipient_thread_id,
            sender_name=sender_name,
            sender_username=sender_username,
            source_bot_id=source_bot_id,
        )
        if photo_fingerprint is not None and source_bot_id is not None and route["source_bot_id"] == source_bot_id:
            from receipt_file_evidence import remember
            # Legacy deposits and settlements both display the global bank card.
            remember(cur, receipt_id=receipt_id, bot_id=source_bot_id,
                     merchant_key="root", fingerprint=photo_fingerprint)
        return dict(stored)


def get_receipt_notification_outbox(receipt_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM receipt_notification_outbox WHERE receipt_id = ?",
            (int(receipt_id),)
        ).fetchone()
        return dict(row) if row else None


def claim_next_receipt_notification(
    now: float | None = None, lease_seconds: int = 120, *, bot_id: int,
) -> dict | None:
    """Claim one due notification under an immediate transaction and a finite lease."""
    lease_seconds = max(30, int(lease_seconds))
    token = uuid.uuid4().hex
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        now = time.time() if now is None else float(now)
        receipt_columns = {row[1] for row in cur.execute("PRAGMA table_info(payment_receipts)")}
        # Order receipts already carry the submitting bot from migration 010.
        source = "COALESCE(r.bot_id,n.source_bot_id)" if "bot_id" in receipt_columns else "n.source_bot_id"
        # Do not send stale review notifications after a receipt was already settled.
        cur.execute("""
            UPDATE receipt_notification_outbox
            SET status = 'superseded', lease_token = NULL, lease_until = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE status = 'pending'
              AND EXISTS (
                  SELECT 1 FROM payment_receipts r
                  WHERE r.id = receipt_notification_outbox.receipt_id
                    AND r.status != 'pending'
              )
        """)
        row = cur.execute(f"""
            SELECT n.id
            FROM receipt_notification_outbox n JOIN payment_receipts r ON r.id = n.receipt_id
            WHERE n.status = 'pending' AND r.status = 'pending' AND {source} = ?
              AND n.next_attempt_at <= ?
              AND (n.lease_until IS NULL OR n.lease_until <= ?)
            ORDER BY n.next_attempt_at ASC, n.id ASC
            LIMIT 1
        """, (bot_id, now, now)).fetchone()
        if not row:
            return None
        notification_id = int(row["id"])
        cur.execute("""
            UPDATE receipt_notification_outbox
            SET attempts = attempts + 1, lease_token = ?, lease_until = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
              AND (lease_until IS NULL OR lease_until <= ?)
        """, (token, now + lease_seconds, notification_id, now))
        if cur.rowcount != 1:
            return None
        item = cur.execute(f"""
            SELECT
                n.id AS notification_id,
                n.receipt_id,
                n.recipient_chat_id,
                n.recipient_thread_id,
                n.finance_chat_id,
                n.finance_thread_id,
                n.sender_name,
                n.sender_username,
                n.attempts,
                n.lease_token,
                n.delivery_method,
                {source} AS source_bot_id,
                r.tracking_code,
                r.user_id,
                r.role,
                r.rep_id,
                r.amount_toman,
                r.receipt_photo_id,
                r.receipt_note,
                r.created_at
            FROM receipt_notification_outbox n
            JOIN payment_receipts r ON r.id = n.receipt_id
            WHERE n.id = ?
        """, (notification_id,)).fetchone()
        return dict(item) if item else None


def mark_receipt_notification_sent(
    notification_id: int, lease_token: str, delivery_method: str
) -> bool:
    if delivery_method not in ("photo", "text_fallback"):
        raise ValueError("Unsupported receipt notification delivery method")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE receipt_notification_outbox
            SET status = 'sent', delivery_method = ?, delivered_at = CURRENT_TIMESTAMP,
                last_error = NULL, lease_token = NULL, lease_until = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending' AND lease_token = ?
        """, (delivery_method, int(notification_id), str(lease_token)))
        return cur.rowcount == 1


def checkpoint_receipt_notification_dm(notification_id: int, lease_token: str, method: str) -> bool:
    """Persist the DM outcome while keeping the finance delivery pending."""
    with get_db() as conn:
        result = conn.execute("""
            UPDATE receipt_notification_outbox
            SET delivery_method = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending' AND lease_token = ?
        """, (method, notification_id, lease_token))
        return result.rowcount == 1


def bind_receipt_notification_finance_route(
    notification_id: int, lease_token: str, chat_id: int, thread_id: int,
) -> bool:
    """Pin the first finance destination under the active receipt claim."""
    with get_db() as conn:
        result = conn.execute("""
            UPDATE receipt_notification_outbox
            SET finance_chat_id = ?, finance_thread_id = ?
            WHERE id = ? AND status = 'pending' AND lease_token = ?
              AND finance_chat_id IS NULL AND finance_thread_id IS NULL
        """, (chat_id, thread_id, notification_id, lease_token))
        return result.rowcount == 1


def retry_receipt_notification(
    notification_id: int, lease_token: str, error: str, now: float | None = None,
    *, retry_after: float | None = None,
) -> bool:
    """Release a failed claim and persist capped exponential retry backoff."""
    now = time.time() if now is None else float(now)
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("""
            SELECT attempts FROM receipt_notification_outbox
            WHERE id = ? AND status = 'pending' AND lease_token = ?
        """, (int(notification_id), str(lease_token))).fetchone()
        if not row:
            return False
        attempts = max(1, int(row["attempts"] or 1))
        delay = min(60 * (2 ** min(attempts - 1, 6)), 3600)
        if retry_after is not None:
            if isinstance(retry_after, bool) or not math.isfinite(retry_after) or retry_after < 0:
                raise ValueError("retry_after must be finite and non-negative")
            delay = max(delay, math.ceil(retry_after))
        cur.execute("""
            UPDATE receipt_notification_outbox
            SET next_attempt_at = ?, last_error = ?,
                lease_token = NULL, lease_until = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending' AND lease_token = ?
        """, (
            now + delay, str(error or "unknown delivery failure")[:1000],
            int(notification_id), str(lease_token)
        ))
        return cur.rowcount == 1


def get_payment_receipt(receipt_id_or_code):
    with get_db() as conn:
        cur = conn.cursor()
        if isinstance(receipt_id_or_code, int) or str(receipt_id_or_code).isdigit():
            row = cur.execute("SELECT * FROM payment_receipts WHERE id = ?", (int(receipt_id_or_code),)).fetchone()
        else:
            row = cur.execute("SELECT * FROM payment_receipts WHERE tracking_code = ?", (str(receipt_id_or_code),)).fetchone()
        if row:
            return dict(row)
    return None

def get_pending_payment_receipts():
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("SELECT * FROM payment_receipts WHERE status = 'pending' ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

def _receipt_row(cur, receipt_id_or_code):
    if isinstance(receipt_id_or_code, int) or str(receipt_id_or_code).isdigit():
        return cur.execute(
            "SELECT * FROM payment_receipts WHERE id=?",
            (int(receipt_id_or_code),),
        ).fetchone()
    return cur.execute(
        "SELECT * FROM payment_receipts WHERE tracking_code=?",
        (str(receipt_id_or_code),),
    ).fetchone()


def _approve_order_linked_receipt(receipt, admin_tg_id, admin_name, *, nonce, now):
    """Hand an order-linked receipt to W08 at a clean transaction boundary."""
    if not isinstance(nonce, str) or not nonce:
        raise ValueError("order-linked receipts require a one-use payment-service confirmation nonce")
    bot_id = int(receipt.get("bot_id") or 0)
    if bot_id <= 0:
        raise ValueError("order-linked receipt has no canonical bot identity")
    import payment_service

    with get_db() as conn:
        # No caller-owned write transaction is open here. payment_service owns
        # the atomic boundary and rechecks pending state, actor and nonce itself.
        result = payment_service.approve_order_receipt(
            conn,
            receipt_id=int(receipt["id"]),
            reviewer_tg_id=int(admin_tg_id),
            bot_id=bot_id,
            nonce=nonce,
            now=int(now if now is not None else time.time()),
        )
        updated = conn.execute(
            "SELECT * FROM payment_receipts WHERE id=?",
            (int(receipt["id"]),),
        ).fetchone()
        if updated is None:
            raise RuntimeError("approved receipt disappeared after payment-service delegation")
        latest = conn.execute("SELECT * FROM payment_receipts WHERE id=?", (receipt["id"],)).fetchone()
        response = dict(latest)
        response.update({
            "status": str(result.get("status") or "unknown"),
            "payment_result": dict(result),
        })
        return response


def _review_legacy_receipt(conn, receipt, admin_tg_id, admin_name, *, action, reason=None):
    """Apply a legacy decision inside the caller's locked review transaction."""
    cur = conn.cursor()
    if receipt.get("order_id"):
        raise ValueError("An order receipt cannot use the legacy decision writer")
    if type(admin_tg_id) is not int or receipt["user_id"] == admin_tg_id:
        raise PermissionError("independent reviewer required")
    if receipt["status"] != "pending":
        return receipt
    if action == "reject":
        cur.execute(
            "UPDATE payment_receipts SET status='rejected',rejection_reason=?,reviewed_by=?,"
            "reviewed_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'",
            (reason, admin_tg_id, receipt["id"]),
        )
        _insert_audit(
            cur, receipt.get("rep_id"), receipt["tracking_code"], "", "payment_receipt_rejected",
            admin_tg_id, admin_name, {"receipt_id": receipt["id"], "reason": reason}, "rejected",
        )
        return dict(_receipt_row(cur, receipt["id"]))
    if action != "approve":
        raise ValueError("Unsupported legacy receipt decision")
    if receipt["role"] == "rep" and _financial_cutover_recorded(conn):
        raise ValueError("تسویهٔ نماینده پس از گذار مالی به مسیر تأیید مالی نیاز دارد.")
    amount = int(receipt["amount_toman"])
    if amount <= 0:
        raise ValueError("Receipt has an invalid amount")
    receipt_columns = {
        column[1] for column in cur.execute("PRAGMA table_info(payment_receipts)")
    }
    invoice_guard = " AND order_id IS NULL" if "order_id" in receipt_columns else ""
    changed = cur.execute(
        "UPDATE payment_receipts "
        "SET status='approved',reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='pending'" + invoice_guard,
        (int(admin_tg_id), int(receipt["id"])),
    )
    if changed.rowcount != 1:
        latest = _receipt_row(cur, receipt["id"])
        return dict(latest) if latest else receipt
    if receipt["role"] == "rep":
        if receipt.get("rep_id") is None:
            raise ValueError("Representative receipt has no representative account")
        _record_rep_ledger_entry(
            cur, receipt["rep_id"], "", "", "", "credit", amount,
            f"تسویه فیش کارت‌به‌کارت {receipt['tracking_code']}",
            int(admin_tg_id), admin_name,
        )
    elif receipt["role"] == "end_user":
        _credit_user_wallet(
            cur, receipt["user_id"], amount,
            f"شارژ کیف پول با فیش {receipt['tracking_code']}",
            int(admin_tg_id), admin_name, business_key=f"legacy-receipt:{receipt['id']}:wallet-credit",
        )
    else:
        raise ValueError("Receipt role is invalid")
    _insert_audit(
        cur, receipt.get("rep_id"), receipt.get("tracking_code"), "",
        "payment_receipt_approved", int(admin_tg_id), admin_name or "Admin",
        {
            "receipt_id": int(receipt["id"]),
            "tracking_code": str(receipt["tracking_code"]),
            "amount_toman": amount,
            "role": str(receipt["role"]),
        },
        "approved",
    )
    updated = _receipt_row(cur, receipt["id"])
    return dict(updated)


def approve_payment_receipt(
    receipt_id_or_code, admin_tg_id: int, admin_name: str = "Admin",
    *, nonce: str | None = None, now: int | None = None,
) -> dict:
    """Approve a legacy receipt locally or delegate an invoice receipt to W08."""
    with get_db() as conn:
        row = _receipt_row(conn.cursor(), receipt_id_or_code)
        if row is None:
            raise ValueError("Receipt not found")
        snapshot = dict(row)
    if snapshot.get("order_id"):
        return _approve_order_linked_receipt(
            snapshot, admin_tg_id, admin_name, nonce=nonce, now=now,
        )

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = _receipt_row(cur, receipt_id_or_code)
        if row is None:
            raise ValueError("Receipt not found")
        receipt = dict(row)
        # A concurrent linker may have converted the receipt after the
        # initial read. Roll back and re-enter through the invoice boundary.
        if receipt.get("order_id"):
            conn.rollback()
        else:
            return _review_legacy_receipt(conn, receipt, admin_tg_id, admin_name, action="approve")

    # The receipt was linked while this call waited for the SQLite write lock.
    with get_db() as conn:
        latest = _receipt_row(conn.cursor(), receipt_id_or_code)
        if latest is None:
            raise ValueError("Receipt not found")
        linked = dict(latest)
    if not linked.get("order_id"):
        raise RuntimeError("receipt changed during approval; refusing implicit retry")
    return _approve_order_linked_receipt(
        linked, admin_tg_id, admin_name, nonce=nonce, now=now,
    )
def cancel_payment_receipt(receipt_id_or_code, user_id: int) -> dict:
    """Cancel an unsubmitted pending receipt owned by this user, without ledger effects."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        if isinstance(receipt_id_or_code, int) or str(receipt_id_or_code).isdigit():
            row = cur.execute(
                "SELECT * FROM payment_receipts WHERE id = ?", (int(receipt_id_or_code),)
            ).fetchone()
        else:
            row = cur.execute(
                "SELECT * FROM payment_receipts WHERE tracking_code = ?", (str(receipt_id_or_code),)
            ).fetchone()
        if not row:
            raise ValueError("Receipt not found")
        receipt = dict(row)
        if int(receipt["user_id"]) != int(user_id):
            raise PermissionError("Receipt does not belong to this user")

        # Replays by the original owner are read-only and idempotent.
        if receipt["status"] == "cancelled" and int(receipt.get("cancelled_by") or -1) == int(user_id):
            return receipt

        # Only an unreviewed receipt without an uploaded photo can be cancelled.
        # Once a photo is attached, the receipt must remain available for admin review.
        if receipt["status"] != "pending" or receipt.get("receipt_photo_id"):
            return receipt

        cur.execute("""
            UPDATE payment_receipts
            SET status = 'cancelled', cancelled_by = ?, cancelled_at = CURRENT_TIMESTAMP
            WHERE id = ? AND user_id = ? AND status = 'pending' AND receipt_photo_id IS NULL
        """, (int(user_id), receipt["id"], int(user_id)))
        latest = cur.execute(
            "SELECT * FROM payment_receipts WHERE id = ?", (receipt["id"],)
        ).fetchone()
        return dict(latest) if latest else receipt


def reject_payment_receipt(receipt_id_or_code, admin_tg_id: int, reason: str = "عدم تطابق با گردش حساب", *, nonce=None, now=None) -> dict:
    """Reject a pending receipt once; repeated callbacks are read-only."""
    receipt = get_payment_receipt(receipt_id_or_code)
    if receipt is not None and receipt.get("order_id"):
        if not nonce:
            raise ValueError("Order receipt rejection requires a payment-service nonce")
        import payment_service
        with get_db() as conn:
            payment_service.reject_order_receipt(
                conn, receipt_id=receipt["id"], reviewer_tg_id=admin_tg_id,
                bot_id=receipt["bot_id"], nonce=nonce, now=int(time.time()) if now is None else now,
            )
            return dict(conn.execute("SELECT * FROM payment_receipts WHERE id=?", (receipt["id"],)).fetchone())
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _receipt_row(conn.cursor(), receipt_id_or_code)
        if row is None:
            raise ValueError("Receipt not found")
        return _review_legacy_receipt(conn, dict(row), admin_tg_id, "Receipt reviewer",
                                      action="reject", reason=reason)

def get_rep_credit_limit(rep_id: int) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT credit_limit_toman FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        return row["credit_limit_toman"] if row and row["credit_limit_toman"] is not None else 5000000

def update_rep_credit_limit(rep_id: int, credit_limit: int, *, operator=None):
    if type(credit_limit) is not int:
        raise ValueError("Credit limit must be an integer")
    credit_limit = int(credit_limit)
    if credit_limit < 0:
        raise ValueError("Credit limit cannot be negative; use 0 for unlimited")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if operator is not None:
            from authorization_policy import require_root
            require_root(conn, operator)
        if _table_present(conn,"rep_edges"):
            import rep_tree_service
            edges = conn.execute("SELECT id,billing_mode FROM rep_edges WHERE child_rep_id=? AND active=1",(rep_id,)).fetchall()
            if len(edges)!=1:
                raise ValueError("Representative requires one active financial edge")
            rep_tree_service._check_credit_limit(conn,int(edges[0][0]),str(edges[0][1]),credit_limit)
            conn.execute("UPDATE rep_edges SET credit_limit_toman=? WHERE id=?",(credit_limit,edges[0][0]))
        changed = conn.execute("UPDATE representatives SET credit_limit_toman=? WHERE id=?",(credit_limit,rep_id))
        if changed.rowcount != 1:
            raise ValueError("Representative not found")

def check_rep_credit_limit(rep_id: int, pending_charge: int) -> tuple[bool, int, int]:
    with get_db() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT balance_toman, credit_limit_toman FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        if not row:
            return False, 0, 0
        curr_debt = row["balance_toman"] or 0
        limit = row["credit_limit_toman"] if row["credit_limit_toman"] is not None else 5000000
        if limit == 0:  # 0 indicates unlimited credit
            return True, curr_debt, 0
        is_allowed = (curr_debt + pending_charge) <= limit
        return is_allowed, curr_debt, limit

# ==========================================
# Phase 4 v4.0.0-beta.2: Complete CRUD & Portal Queries
# ==========================================

def ensure_bot_user(user_id: int, username: str = "", full_name: str = "", role: str = "end_user", rep_id: int = None) -> dict:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO bot_users (telegram_id, role, rep_id, username, full_name, is_blocked)
        VALUES (?, ?, ?, ?, ?, 0)
        ON CONFLICT(telegram_id) DO UPDATE SET
            username = CASE WHEN excluded.username != '' THEN excluded.username ELSE bot_users.username END,
            full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE bot_users.full_name END
        """, (user_id, role, rep_id, username or "", full_name or ""))
        cur.execute("INSERT INTO user_wallets(user_id,balance_toman) VALUES(?,0) "
                    "ON CONFLICT(user_id) DO NOTHING", (int(user_id),))
        conn.commit()
        row = cur.execute("SELECT * FROM bot_users WHERE telegram_id = ?", (user_id,)).fetchone()
        return dict(row) if row else {}

def is_retired_user(user_id: int) -> bool:
    from telegram_identity import retired

    with get_db() as conn:
        return retired(conn, user_id)


def is_user_blocked(user_id: int, *, onboarding=False) -> bool:
    from telegram_identity import retired

    if type(user_id) is not int or user_id <= 0:
        return True

    with get_db() as conn:
        if retired(conn, user_id):
            return True
        from registration_service import admission_denied
        return admission_denied(conn, user_id, onboarding=onboarding)


def toggle_user_block(user_id: int) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        user = cur.execute("SELECT is_blocked FROM bot_users WHERE telegram_id = ?", (user_id,)).fetchone()
        new_val = 0 if (user and user["is_blocked"] == 1) else 1
        cur.execute("""
        INSERT INTO bot_users (telegram_id, is_blocked)
        VALUES (?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET is_blocked = excluded.is_blocked
        """, (user_id, new_val))
        conn.commit()
        return new_val

def set_user_block_status(
    user_id: int, is_blocked: bool, actor_id: int = 0, actor_name: str = "Admin"
) -> int:
    """Set an explicit user access state; replaying the same callback is harmless."""
    user_id = int(user_id)
    if user_id <= 0:
        raise ValueError("Telegram user ID must be positive")
    value = 1 if bool(is_blocked) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("""
            INSERT INTO bot_users (telegram_id, is_blocked)
            VALUES (?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET is_blocked = excluded.is_blocked
        """, (user_id, value))
        cur.execute("UPDATE removed_memberships SET is_blocked=? WHERE telegram_id=?", (value, user_id))
        _insert_audit(
            cur, None, "", "", "set_user_block_status", int(actor_id),
            str(actor_name or "Admin"),
            {"telegram_id": user_id, "is_blocked": bool(value)},
            "success",
        )
        return value



def get_bot_user_by_tg_id(user_id: int) -> dict | None:
    with get_db() as conn:
        cur = conn.cursor()
        u = cur.execute("""
        SELECT u.*, r.name as rep_name, COUNT(a.id) as linked_accounts_count, COALESCE(w.balance_toman, 0) as wallet_balance
        FROM bot_users u
        LEFT JOIN representatives r ON u.rep_id = r.id
        LEFT JOIN accounts a ON a.owner_tg_id = u.telegram_id
        LEFT JOIN user_wallets w ON w.user_id = u.telegram_id
        WHERE u.telegram_id = ?
        GROUP BY u.telegram_id
        """, (user_id,)).fetchone()
        if u:
            return dict(u)
        
        # Fallback if not yet in bot_users
        w = cur.execute("SELECT balance_toman FROM user_wallets WHERE user_id = ?", (user_id,)).fetchone()
        acc_cnt = cur.execute("SELECT COUNT(*) FROM accounts WHERE owner_tg_id = ?", (user_id,)).fetchone()[0]
        return {
            "telegram_id": user_id,
            "username": "",
            "full_name": "ثبت نشده",
            "role": "end_user",
            "rep_name": None,
            "is_blocked": 0,
            "linked_accounts_count": acc_cnt,
            "wallet_balance": w["balance_toman"] if w else 0
        }

def search_bot_users(query: str) -> list:
    q = f"%{query.strip().lower()}%"
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT u.*, r.name as rep_name, COUNT(a.id) as linked_accounts_count, COALESCE(w.balance_toman, 0) as wallet_balance
        FROM bot_users u
        LEFT JOIN representatives r ON u.rep_id = r.id
        LEFT JOIN accounts a ON a.owner_tg_id = u.telegram_id
        LEFT JOIN user_wallets w ON w.user_id = u.telegram_id
        WHERE CAST(u.telegram_id AS TEXT) LIKE ? OR LOWER(u.username) LIKE ? OR LOWER(u.full_name) LIKE ?
        GROUP BY u.telegram_id
        ORDER BY u.created_at DESC
        LIMIT 20
        """, (q, q, q)).fetchall()
        return [dict(r) for r in rows]

def update_user_wallet_manual(user_id: int, delta_amount: int, description: str, actor_id: int,
                              actor_name: str = "Admin", *, bot_id=None,
                              confirmation_version=None, expected_balance=None) -> int:
    """Apply a manual wallet adjustment without permitting an accidental negative balance."""
    delta_amount = int(delta_amount)
    if delta_amount == 0:
        raise ValueError("Adjustment amount must not be zero")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        from authorization_policy import current as authorize
        authorize(conn, actor_id, root=True, bot_id=bot_id)
        if _financial_cutover_recorded(conn):
            import re
            from telegram_identity import retired

            if type(bot_id) is not int or not conn.execute(
                "SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active' AND is_primary=1 AND rep_id IS NULL",
                (bot_id,),
            ).fetchone():
                raise PermissionError("تأیید کیف پول فقط از بات اصلی مجاز است.")
            if type(user_id) is not int or user_id <= 0 or retired(conn, user_id) or not conn.execute(
                "SELECT 1 FROM bot_users WHERE telegram_id=?", (user_id,),
            ).fetchone():
                raise ValueError("کاربر کیف پول معتبر نیست.")
            if not isinstance(confirmation_version, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16}", confirmation_version):
                raise ValueError("تأیید معتبر نیست. فرم کیف پول را دوباره از پنل باز کنید.")
            return _post_root_wallet_adjustment(
                conn, user_id, delta_amount, description, actor_id,
                f"admin-wallet:{bot_id}:{actor_id}:{confirmation_version}",
                expected_balance=expected_balance,
            )
        row = cur.execute("SELECT balance_toman FROM user_wallets WHERE user_id = ?", (user_id,)).fetchone()
        current = int(row["balance_toman"] or 0) if row else 0
        new_balance = current + delta_amount
        if new_balance < 0:
            raise ValueError("Insufficient wallet balance for this deduction")
        cur.execute("""
            INSERT INTO user_wallets (user_id, balance_toman, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                balance_toman = excluded.balance_toman, updated_at = CURRENT_TIMESTAMP
        """, (user_id, new_balance))
        tx_type = "credit" if delta_amount > 0 else "debit"
        cur.execute("""
            INSERT INTO financial_ledger
            (rep_id, user_id, transaction_type, amount, balance_after, description, actor_id, actor_name)
            VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, tx_type, abs(delta_amount), new_balance, description, actor_id, actor_name))
        return new_balance
def unlink_account_owner(account_code_or_email: str, user_tg_id: int | None = None) -> bool:
    """Unlink an exact account; when user_tg_id is supplied, only its owner may unlink it."""
    identifier = str(account_code_or_email or "").strip().lower()
    if not identifier:
        return False
    with get_db() as conn:
        cur = conn.cursor()
        sql = """
            UPDATE accounts SET owner_tg_id = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE (LOWER(account_code) = ? OR LOWER(email) = ?)
        """
        params = [identifier, identifier]
        if user_tg_id is not None:
            sql += " AND owner_tg_id = ?"
            params.append(int(user_tg_id))
        cur.execute(sql, tuple(params))
        return cur.rowcount > 0
def user_deletion_obligations(conn, tg_id: int) -> dict:
    """CP0166 SVC-59: open obligations shown before a deletion is confirmed.

    Counts only; financial/support records themselves are preserved.
    """
    def count(sql, params=(tg_id,)):
        try:
            return int(conn.execute(sql, params).fetchone()[0])
        except Exception:
            return 0
    return {
        "owned_accounts": count("SELECT COUNT(*) FROM accounts WHERE owner_tg_id=?"),
        "open_orders": count(
            "SELECT COUNT(*) FROM payment_orders WHERE actor_tg_id=? AND status IN "
            "('awaiting_payment','pending_review','accepted','exception')"),
        "open_support_tickets": count(
            "SELECT COUNT(*) FROM support_tickets WHERE sender_tg_id=? AND status NOT IN "
            "('closed','resolved')"),
        "active_grants": count(
            "SELECT COUNT(*) FROM account_access_grants WHERE grantee_tg_id=? AND revoked_at IS NULL"),
        "active_profiles": count(
            "SELECT COUNT(*) FROM subscription_profiles WHERE owner_tg_id=? AND enabled=1 "
            "AND deleted_at IS NULL"),
    }


def delete_bot_user_report(tg_id: int) -> dict:
    """Tombstone/quarantine deletion (SVC-59); see delete_bot_user."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        exists = cur.execute("SELECT 1 FROM bot_users WHERE telegram_id = ?", (tg_id,)).fetchone()
        if not exists:
            return {"deleted": False, "obligations": {}, "quarantined_accounts": 0}
        obligations = user_deletion_obligations(conn, tg_id)
        # Quarantine, do not orphan-claim: owned accounts lose their owner AND
        # are disabled/tombstoned so nobody can claim or use them until root
        # explicitly reassigns them. Financial/support/wallet rows are kept.
        account_cols = {row[1] for row in cur.execute("PRAGMA table_info(accounts)")}
        assignments = ["owner_tg_id = NULL", "updated_at = CURRENT_TIMESTAMP"]
        if "enable" in account_cols:
            assignments.append("enable = 0")
        if "deleted_at" in account_cols:
            assignments.append("deleted_at = COALESCE(deleted_at, strftime('%s','now'))")
        if "sub_id_cipher" in account_cols:
            assignments.append("sub_id_cipher = NULL")
        if "sub_id" in account_cols:
            assignments.append("sub_id = NULL")
        cur.execute(
            "UPDATE accounts SET " + ", ".join(assignments) + " WHERE owner_tg_id = ?",
            (tg_id,)
        )
        quarantined = cur.rowcount
        # Revoke grants and disable subscription profiles of the deleted user;
        # rows stay for audit, links stop resolving.
        try:
            cur.execute(
                "UPDATE account_access_grants SET revoked_at = strftime('%s','now') "
                "WHERE grantee_tg_id = ? AND revoked_at IS NULL", (tg_id,))
        except Exception:
            pass
        try:
            cur.execute(
                "UPDATE subscription_profiles SET enabled = 0, "
                "deleted_at = COALESCE(deleted_at, strftime('%s','now')) WHERE owner_tg_id = ?",
                (tg_id,))
        except Exception:
            pass
        cur.execute(
            "INSERT INTO removed_memberships(telegram_id,is_blocked,registration_status,origin_bot_id,"
            "assigned_rep_id,referred_by_user_id,referred_by_code) "
            "SELECT telegram_id,COALESCE(is_blocked,0),registration_status,"
            "origin_bot_id,assigned_rep_id,referred_by_user_id,referred_by_code "
            "FROM bot_users WHERE telegram_id=? "
            "ON CONFLICT(telegram_id) DO UPDATE SET is_blocked=MAX(is_blocked,excluded.is_blocked)",
            (tg_id,),
        )
        cur.execute("DELETE FROM bot_users WHERE telegram_id = ?", (tg_id,))
        return {"deleted": cur.rowcount == 1, "obligations": obligations,
                "quarantined_accounts": quarantined,
                "preserved": ["financial_ledger", "payment_orders", "user_wallets",
                              "support_tickets", "payment_receipts", "audit_logs"]}


def delete_bot_user(tg_id: int) -> bool:
    """Remove portal profile; quarantine accounts, preserve financial history."""
    return bool(delete_bot_user_report(tg_id)["deleted"])
def toggle_rep_active(rep_id: int) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        rep = cur.execute("SELECT is_active FROM representatives WHERE id = ?", (rep_id,)).fetchone()
        new_val = 0 if (rep and rep["is_active"] == 1) else 1
        cur.execute("UPDATE representatives SET is_active = ? WHERE id = ?", (new_val, rep_id))
        conn.commit()
        return new_val

def list_registered_bots() -> list:
    """Every registered bot with its owner and status, primary first.

    ``bot_registry`` is created by migration 006, so a minimal test database that
    never ran the migrations simply has no bots to list.
    """
    try:
        with get_db() as conn:
            cur = conn.cursor()
            return [dict(row) for row in cur.execute(
                "SELECT b.bot_id, b.rep_id, b.is_primary, b.username, b.status, "
                "       b.verified_at, b.revision, r.name AS rep_name, r.rep_code "
                "FROM bot_registry b LEFT JOIN representatives r ON r.id = b.rep_id "
                "ORDER BY b.is_primary DESC, b.bot_id"
            ).fetchall()]
    except sqlite3.OperationalError:
        return []


def _disable_rep_bots(cur, rep_id: int) -> int:
    """Stop every active dedicated bot of a representative that just lost access.

    A suspended or archived representative must not keep selling through a bot that
    is still ``active``: the bot would keep taking orders and issuing configs for a
    representative the owner has already cut off. The status flip happens in the
    same transaction as the suspension, so no window is left open.

    Returns the number of bots disabled. The table is absent in minimal test
    databases, so a missing ``bot_registry`` is not an error.
    """
    try:
        cur.execute(
            "UPDATE bot_registry SET status='disabled', revision=revision+1 "
            "WHERE rep_id=? AND status='active'",
            (int(rep_id),),
        )
        return cur.rowcount or 0
    except sqlite3.OperationalError:
        return 0


def set_rep_active_status(
    rep_id: int, is_active: bool, actor_id: int = 0, actor_name: str = "Admin"
) -> int:
    """Set a representative active state explicitly and audit the desired value."""
    value = 1 if bool(is_active) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE representatives SET is_active = ? WHERE id = ?",
            (value, int(rep_id))
        )
        if cur.rowcount != 1:
            raise ValueError("Representative not found")
        if not value:
            # Kill-switch: a suspended representative's bot stops accepting sales now.
            disabled_bots = _disable_rep_bots(cur, int(rep_id))
        else:
            disabled_bots = 0
        _insert_audit(
            cur, int(rep_id), "", "", "set_rep_active_status", int(actor_id),
            str(actor_name or "Admin"),
            {"is_active": bool(value), "bots_disabled": disabled_bots}, "success"
        )
        return value



def delete_rep(rep_id: int) -> bool:
    """Trusted legacy archive entry point; preserve all financial references."""
    import rep_tree_service
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        result = rep_tree_service.archive_record(conn,int(rep_id),int(ADMIN_TELEGRAM_ID or 0),int(time.time()))
        if result is not None:
            _disable_rep_bots(cur, int(rep_id))
        return result is not None

def update_rep_full(rep_id: int, name: str, rep_code: str, telegram_id: int, group_id: int, topic_id: int, scope_filter: str):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
        UPDATE representatives
        SET name = ?, rep_code = ?, telegram_id = ?, group_id = ?, topic_id = ?, scope_filter = ?
        WHERE id = ?
        """, (name, rep_code, telegram_id, group_id, topic_id, scope_filter, rep_id))
        conn.commit()

def toggle_plan_quick(plan_code: str) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        p = cur.execute("SELECT is_quick FROM pricing_plans WHERE plan_code = ?", (plan_code,)).fetchone()
        new_val = 0 if (p and p["is_quick"] == 1) else 1
        cur.execute("UPDATE pricing_plans SET is_quick = ? WHERE plan_code = ?", (new_val, plan_code))
        conn.commit()
        return new_val

def set_plan_quick_status(
    plan_code: str, is_quick: bool, actor_id: int = 0, actor_name: str = "Admin"
) -> int:
    """Set a plan's quick-display state to an explicit value; callback replay is idempotent."""
    value = 1 if bool(is_quick) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE pricing_plans SET is_quick = ? WHERE plan_code = ?",
            (value, str(plan_code))
        )
        if cur.rowcount != 1:
            raise ValueError("Plan not found")
        _insert_audit(
            cur, None, "", "", "set_plan_quick_status", int(actor_id),
            str(actor_name or "Admin"),
            {"plan_code": str(plan_code), "is_quick": bool(value)},
            "success",
        )
        return value


def set_plan_active_status(
    plan_code: str, is_active: bool, actor_id: int = 0, actor_name: str = "Admin"
) -> int:
    """Set the active state explicitly; repeated callbacks preserve the same desired state."""
    value = 1 if bool(is_active) else 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE pricing_plans SET is_active = ? WHERE plan_code = ?",
            (value, str(plan_code)),
        )
        if cur.rowcount != 1:
            raise ValueError("Plan not found")
        _insert_audit(
            cur, None, "", "", "set_plan_active_status", int(actor_id),
            str(actor_name or "Admin"),
            {"plan_code": str(plan_code), "is_active": bool(value)},
            "success",
        )
        return value


def update_plan_specs(plan_code: str, name: str, gb: float, days: int, rep_price: int = None, user_price: int = None, *, start_policy=None):
    name = str(name or "").strip()
    gb = float(gb)
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError("Plan duration must be an integer between 1 and 3650 days")
    if not name or gb <= 0:
        raise ValueError("Plan name, volume and duration must be positive")
    if rep_price is not None and int(rep_price) <= 0:
        raise ValueError("Representative price must be positive")
    if user_price is not None and int(user_price) <= 0:
        raise ValueError("User price must be positive")
    with get_db() as conn:
        cur = conn.cursor()
        if rep_price is not None and user_price is not None:
            cur.execute("""
            UPDATE pricing_plans
            SET name = ?, gb = ?, days = ?, rep_price = ?, user_price = ?
            WHERE plan_code = ?
            """, (name, gb, days, int(rep_price), int(user_price), plan_code))
        else:
            cur.execute("""
            UPDATE pricing_plans
            SET name = ?, gb = ?, days = ?
            WHERE plan_code = ?
            """, (name, gb, days, plan_code))
        if cur.rowcount != 1:
            raise ValueError("Plan not found")
        if start_policy is not None:
            conn.execute("UPDATE pricing_plans SET start_policy=? WHERE plan_code=?", (start_policy, plan_code))
def get_rep_accounts_paginated(rep_id: int, filter_type: str = 'all', page: int = 1, page_size: int = 10, *, exclude_owner=None) -> tuple[list, int, int]:
    import time
    page_size = max(1, min(int(page_size), 100))
    page = max(1, int(page))
    now_ms = int(time.time() * 1000)
    with get_db() as conn:
        cur = conn.cursor()
        base_where = "rep_id = ?"
        if any(r[1] == "deleted_at" for r in conn.execute("PRAGMA table_info(accounts)")):
            base_where += " AND deleted_at IS NULL"
        params = [rep_id]
        if exclude_owner is not None:
            base_where += " AND owner_tg_id IS NOT ?"
            params.append(exclude_owner)

        if filter_type == "active":
            base_where += " AND enable = 1 AND total_gb >= 0 AND (expiry_time = 0 OR expiry_time > ?)"
            params.append(now_ms)
        elif filter_type == "critical":
            base_where += " AND (enable = 0 OR (expiry_time > 0 AND expiry_time <= ?))"
            params.append(now_ms)
        elif filter_type == "reserved":
            base_where += " AND account_code IN (SELECT account_code FROM reserved_packages WHERE status = 'pending')"

        total = cur.execute(
            f"SELECT COUNT(*) FROM accounts WHERE {base_where}", tuple(params)
        ).fetchone()[0]
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        rows = cur.execute(
            f"SELECT * FROM accounts WHERE {base_where} ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, offset])
        ).fetchall()
        return [dict(r) for r in rows], total, total_pages
def get_rep_reservations(rep_id: int) -> list:
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT * FROM reserved_packages
        WHERE rep_id = ? AND status = 'pending'
        ORDER BY created_at DESC
        """, (rep_id,)).fetchall()
        return [dict(r) for r in rows]

def get_rep_receipts(rep_id: int, limit: int = 10) -> list:
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT * FROM payment_receipts
        WHERE rep_id = ?
        ORDER BY id DESC
        LIMIT ?
        """, (rep_id, limit)).fetchall()
        return [dict(r) for r in rows]

def get_user_receipts(user_id: int, limit: int = 10) -> list:
    with get_db() as conn:
        cur = conn.cursor()
        rows = cur.execute("""
        SELECT * FROM payment_receipts
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT ?
        """, (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

def get_all_receipts(status: str = None, limit: int = 30) -> list:
    with get_db() as conn:
        cur = conn.cursor()
        if status:
            rows = cur.execute("SELECT * FROM payment_receipts WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = cur.execute("SELECT * FROM payment_receipts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_receipts_paginated(status: str | None = None, page: int = 1, page_size: int = 10) -> tuple[list, int, int]:
    """Return a stable newest-first receipt page plus total count and page count."""
    page_size = max(1, min(int(page_size), 100))
    page = max(1, int(page))
    allowed_statuses = {None, "pending", "approved", "rejected", "cancelled"}
    if status not in allowed_statuses:
        raise ValueError("Unsupported receipt status")
    with get_db() as conn:
        cur = conn.cursor()
        if status is None:
            total = cur.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0]
            where = ""
            params = []
        else:
            total = cur.execute(
                "SELECT COUNT(*) FROM payment_receipts WHERE status = ?", (status,)
            ).fetchone()[0]
            where = "WHERE status = ?"
            params = [status]
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        rows = cur.execute(
            f"SELECT * FROM payment_receipts {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, (page - 1) * page_size]),
        ).fetchall()
        return [dict(row) for row in rows], int(total), int(total_pages)

if __name__ == "__main__":
    init_db()
    count = sync_all_active_reps()
    print(f"Database initialized and synced {count} accounts successfully.")
    plans = get_pricing_plans()
    print(f"Loaded {len(plans)} pricing plans.")
