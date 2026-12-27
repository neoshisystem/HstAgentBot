"""Durable, bounded error-radar episodes. Store only catalog metadata."""

from datetime import datetime, timezone
from uuid import uuid4

TITLES = {
    "polling_transport": "اختلال ارتباط در دریافت پیام‌های تلگرام",
    "telegram_request": "خطای درخواست تلگرام",
    "application": "خطای اجرای برنامه",
}
OPERATIONS = {
    "poll": "دریافت پیام‌ها",
    "callback_query": "پردازش دکمه",
    "message": "پردازش پیام",
    "other_update": "پردازش رویداد",
    "background": "کار پس‌زمینه",
}


def ensure_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_episodes ("
        " tracking_id TEXT PRIMARY KEY, bot_id INTEGER NOT NULL,"
        " category TEXT NOT NULL, operation TEXT NOT NULL,"
        " first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,"
        " occurrences INTEGER NOT NULL, notice_claimed INTEGER NOT NULL DEFAULT 0,"
        " status TEXT NOT NULL DEFAULT 'open')"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS radar_open_scope "
        "ON radar_episodes(bot_id,category,operation) WHERE status='open'"
    )


def observe(conn, bot_id, category, operation, now, *, destination_ready):
    if (type(bot_id) is not int or bot_id <= 0 or category not in TITLES
            or operation not in OPERATIONS or type(now) is not int or not 0 <= now <= 253402300799):
        raise ValueError("invalid radar observation")
    ensure_schema(conn)
    episode = conn.execute(
        "INSERT INTO radar_episodes(tracking_id,bot_id,category,operation,first_at,last_at,occurrences) "
        "VALUES(?,?,?,?,?,?,1) "
        "ON CONFLICT(bot_id,category,operation) WHERE status='open' DO UPDATE SET "
        "last_at=max(radar_episodes.last_at,excluded.last_at), occurrences=radar_episodes.occurrences+1 "
        "RETURNING tracking_id,category,operation,last_at,occurrences,status",
        (uuid4().hex, bot_id, category, operation, now, now),
    ).fetchone()
    # Reserve before sending. A crash or unknown response must not cause a repeat.
    notify = destination_ready and conn.execute(
        "UPDATE radar_episodes SET notice_claimed=1 WHERE tracking_id=? AND notice_claimed=0",
        (episode[0],),
    ).rowcount == 1
    return tuple(episode), notify


def lookup(conn, bot_id, tracking_id):
    # Reading old databases does not provision schema or reveal other bots.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_episodes'").fetchone() is None:
        return None
    return conn.execute(
        "SELECT tracking_id,category,operation,last_at,occurrences,status "
        "FROM radar_episodes WHERE bot_id=? AND tracking_id=?", (bot_id, tracking_id),
    ).fetchone()


def render(episode):
    tracking_id, category, operation, last_at, count, status = episode
    stamp = datetime.fromtimestamp(last_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    label = {"open": "باز · بازیابی تأیید نشده", "recovered": "بازیابی تأیید شد", "closed": "بسته"}[status]
    return (
        f"{TITLES[category]}\nشناسهٔ پیگیری: {tracking_id}\n"
        f"بخش: رادار سیستم · عملیات: {OPERATIONS[operation]}\n"
        f"زمان آخرین رخداد: {stamp}\nتعداد رخدادها: {count}\nوضعیت: {label}"
    )
