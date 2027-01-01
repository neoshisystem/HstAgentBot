"""Durable, bounded error-radar episodes. Store only catalog metadata."""

from datetime import datetime, timezone
from uuid import uuid4

TITLES = {
    "polling_transport": "اختلال ارتباط در دریافت پیام‌های تلگرام",
    "telegram_request": "خطای درخواست تلگرام",
    "application": "خطای اجرای برنامه",
    "purchase_readback": "بازخوانی خرید سرویس هنوز تأیید نشده است",
    "name_error": "خطای نام تعریف‌نشده در برنامه",
}
OPERATIONS = {
    "poll": "دریافت پیام‌ها",
    "callback_query": "پردازش دکمه",
    "message": "پردازش پیام",
    "other_update": "پردازش رویداد",
    "purchase_verify": "تطبیق خرید سرویس",
    "background": "کار پس‌زمینه",
}


def ensure_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_episodes ("
        " tracking_id TEXT PRIMARY KEY, bot_id INTEGER NOT NULL,"
        " category TEXT NOT NULL, operation TEXT NOT NULL,"
        " first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,"
        " occurrences INTEGER NOT NULL, notice_claimed INTEGER NOT NULL DEFAULT 0,"
        " fingerprint TEXT NOT NULL DEFAULT 'legacy',"
        " notice_at INTEGER, notice_chat_id INTEGER, notice_thread_id INTEGER,"
        " status TEXT NOT NULL DEFAULT 'open')"
    )
    columns = {col[1] for col in conn.execute("PRAGMA table_info(radar_episodes)")}
    for name, declaration in (
        ("fingerprint", "TEXT NOT NULL DEFAULT 'legacy'"),
        ("notice_at", "INTEGER"),
        ("notice_chat_id", "INTEGER"),
        ("notice_thread_id", "INTEGER"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE radar_episodes ADD COLUMN {name} {declaration}")
    conn.execute("DROP INDEX IF EXISTS radar_open_scope")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS radar_open_fingerprint "
        "ON radar_episodes(bot_id,category,operation,fingerprint) WHERE status='open'"
    )

    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_customer_links ("
        " tracking_id TEXT NOT NULL REFERENCES radar_episodes(tracking_id),"
        " customer_id INTEGER NOT NULL, occurrences INTEGER NOT NULL,"
        " PRIMARY KEY(tracking_id,customer_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_acknowledgements ("
        " tracking_id TEXT PRIMARY KEY REFERENCES radar_episodes(tracking_id),"
        " root_id INTEGER NOT NULL, acknowledged_at INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_private_audit ("
        " id INTEGER PRIMARY KEY, tracking_id TEXT NOT NULL REFERENCES radar_episodes(tracking_id),"
        " bot_id INTEGER NOT NULL, root_id INTEGER NOT NULL, action TEXT NOT NULL,"
        " observed_at INTEGER NOT NULL)"
    )


def observe(conn, bot_id, category, operation, now, *, fingerprint="catalog", destination=None):
    if (type(bot_id) is not int or bot_id <= 0 or category not in TITLES
            or operation not in OPERATIONS or type(now) is not int or not 0 <= now <= 253402300799
            or not isinstance(fingerprint, str) or len(fingerprint) > 90 or not fingerprint.isascii()):
        raise ValueError("invalid radar observation")
    ensure_schema(conn)
    episode = conn.execute(
        "INSERT INTO radar_episodes(tracking_id,bot_id,category,operation,fingerprint,first_at,last_at,occurrences) "
        "VALUES(?,?,?,?,?,?,?,1) "
        "ON CONFLICT(bot_id,category,operation,fingerprint) WHERE status='open' DO UPDATE SET "
        "last_at=max(radar_episodes.last_at,excluded.last_at), occurrences=radar_episodes.occurrences+1 "
        "RETURNING tracking_id,category,operation,last_at,occurrences,status",
        (uuid4().hex, bot_id, category, operation, fingerprint, now, now),
    ).fetchone()
    # A later observation may claim a new summary, never a resend of the old one.
    notify = False
    if destination is not None:
        chat, thread = destination
        notify = conn.execute(
            "UPDATE radar_episodes SET notice_claimed=1,notice_at=?,notice_chat_id=?,notice_thread_id=? "
            "WHERE tracking_id=? AND (notice_at IS NULL OR notice_at<=? "
            "OR notice_chat_id IS NOT ? OR notice_thread_id IS NOT ?)",
            (now, chat, thread, episode[0], now-60, chat, thread),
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



def _eligible_customer(conn, bot_id, actor_id):
    from authorization_policy import current

    if type(actor_id) is not int or actor_id <= 0:
        return False
    row = conn.execute("SELECT role FROM bot_users WHERE telegram_id=?", (actor_id,)).fetchone()
    bot = conn.execute("SELECT status FROM bot_registry WHERE bot_id=?", (bot_id,)).fetchone()
    if row is None or row[0] != "end_user" or bot is None or bot[0] != "active":
        return False
    try:
        current(conn, actor_id, bot_id=bot_id)
    except PermissionError:
        return False
    return True


def link_customer(conn, bot_id, tracking_id, actor_id):
    """Record verified private update actors separately, never as episode ownership."""
    if not _eligible_customer(conn, bot_id, actor_id):
        return False
    return conn.execute(
        "INSERT INTO radar_customer_links(tracking_id,customer_id,occurrences) "
        "SELECT tracking_id,?,1 FROM radar_episodes WHERE tracking_id=? AND bot_id=? "
        "ON CONFLICT(tracking_id,customer_id) DO UPDATE SET occurrences=occurrences+1",
        (actor_id, tracking_id, bot_id),
    ).rowcount == 1


def review(conn, actor, tracking_id, *, now, acknowledge=False, offset=0):
    """Root review and acknowledgement, without changing recovery status."""
    from authorization_policy import require_root

    require_root(conn, actor)
    bot_id, root_id = actor["bot_id"], actor["actor_tg_id"]
    episode = lookup(conn, bot_id, tracking_id)
    if episode is None:
        return None
    ensure_schema(conn)
    action = "review"
    if acknowledge and conn.execute(
        "INSERT INTO radar_acknowledgements(tracking_id,root_id,acknowledged_at) VALUES(?,?,?) "
        "ON CONFLICT(tracking_id) DO NOTHING", (tracking_id, root_id, now),
    ).rowcount == 1:
        action = "acknowledge"
    conn.execute(
        "INSERT INTO radar_private_audit(tracking_id,bot_id,root_id,action,observed_at) VALUES(?,?,?,?,?)",
        (tracking_id, bot_id, root_id, action, now),
    )
    rows = conn.execute(
        "SELECT customer_id,occurrences FROM radar_customer_links WHERE tracking_id=? "
        "ORDER BY customer_id LIMIT 21 OFFSET ?", (tracking_id, offset),
    ).fetchall()
    customers = [(uid, count) for uid, count in rows[:20] if _eligible_customer(conn, bot_id, uid)]
    cursor = offset + 20 if len(rows) > 20 else None
    acknowledged = conn.execute(
        "SELECT 1 FROM radar_acknowledgements WHERE tracking_id=?", (tracking_id,),
    ).fetchone() is not None
    fingerprint = conn.execute(
        "SELECT fingerprint FROM radar_episodes WHERE tracking_id=? AND bot_id=?", (tracking_id, bot_id),
    ).fetchone()[0]
    return episode, acknowledged, customers, cursor, fingerprint



def linked_profile_access(conn, actor, tracking_id, customer_id, *, now):
    """Verify and audit a profile reached from a private Radar incident."""
    from authorization_policy import require_root

    require_root(conn, actor)
    bot_id = actor["bot_id"]
    if lookup(conn, bot_id, tracking_id) is None:
        return False
    ensure_schema(conn)
    if (not conn.execute("SELECT 1 FROM radar_customer_links WHERE tracking_id=? AND customer_id=?",
                         (tracking_id, customer_id)).fetchone()
            or not _eligible_customer(conn, bot_id, customer_id)):
        return False
    conn.execute(
        "INSERT INTO radar_private_audit(tracking_id,bot_id,root_id,action,observed_at) VALUES(?,?,?,?,?)",
        (tracking_id, bot_id, actor["actor_tg_id"], "profile", now),
    )
    return True


def record_purchase_readback(conn, operation, diagnostic, now):
    """Bind a probe to one operation generation, with no panel response values."""
    import hashlib
    import json
    from paid_purchase import _safe_create_evidence
    from purchase_references import find

    safe = _safe_create_evidence(diagnostic)
    if not safe:
        return None
    key = f"{operation['operation_id']}:{operation['generation']}"
    bot = operation["bot_id"]
    code = find(conn, "S", operation["order_id"])
    episode, _ = observe(conn, bot, "purchase_readback", "purchase_verify", now,
                         fingerprint=hashlib.sha256(key.encode()).hexdigest())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS radar_purchase_details("
        "tracking_id TEXT PRIMARY KEY REFERENCES radar_episodes(tracking_id), "
        "operation_id TEXT NOT NULL, generation INTEGER NOT NULL, "
        "code TEXT, diagnostic_json TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO radar_purchase_details VALUES(?,?,?,?,?) "
        "ON CONFLICT(tracking_id) DO UPDATE SET code=excluded.code, diagnostic_json=excluded.diagnostic_json",
        (episode[0], operation["operation_id"], operation["generation"], code, json.dumps(safe)),
    )
    return episode[0]


def purchase_readback_detail(conn, bot_id, *, tracking_id=None, operation_id=None):
    import json
    from paid_purchase import _safe_create_evidence

    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='radar_purchase_details'").fetchone() is None:
        return None
    row = conn.execute(
        "SELECT d.tracking_id,d.code,d.diagnostic_json FROM radar_purchase_details d "
        "JOIN radar_episodes e USING(tracking_id) WHERE e.bot_id=? AND "
        "((? IS NOT NULL AND d.tracking_id=?) OR (? IS NOT NULL AND d.operation_id=?)) "
        "ORDER BY d.generation DESC LIMIT 1",
        (bot_id, tracking_id, tracking_id, operation_id, operation_id),
    ).fetchone()
    if not row:
        return None
    from purchase_references import valid

    return row[0], row[1] if valid(row[1]) else None, _safe_create_evidence(json.loads(row[2]))
