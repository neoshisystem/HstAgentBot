"""Telegram identity lineage. Resolve aliases for history, never for login."""
from __future__ import annotations



def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def has_lineage(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_identity_transfers'"
    ).fetchone() is not None


def retired(conn, user_id):
    return has_lineage(conn) and conn.execute(
        "SELECT 1 FROM telegram_identity_transfers WHERE old_tg_id=?", (user_id,)
    ).fetchone() is not None


def current(conn, user_id):
    if user_id is None or not has_lineage(conn):
        return user_id
    return conn.execute(
        """WITH RECURSIVE chain(id) AS (
               VALUES(?) UNION
               SELECT t.new_tg_id FROM telegram_identity_transfers t JOIN chain ON t.old_tg_id=chain.id
           )
           SELECT id FROM chain WHERE id NOT IN (SELECT old_tg_id FROM telegram_identity_transfers)""",
        (int(user_id),),
    ).fetchone()[0]


def family(conn, user_id):
    if not has_lineage(conn):
        return (int(user_id),)
    return tuple(row[0] for row in conn.execute(
        """WITH RECURSIVE family(id) AS (
               VALUES(?) UNION
               SELECT t.new_tg_id FROM telegram_identity_transfers t JOIN family f ON t.old_tg_id=f.id
               UNION
               SELECT t.old_tg_id FROM telegram_identity_transfers t JOIN family f ON t.new_tg_id=f.id
           )
           SELECT id FROM family ORDER BY id""",
        (int(user_id),),
    ))


def placeholders(values):
    return ",".join("?" for _ in values)


def ensure_schema(conn):
    """Upgrade a restored DB under the transfer transaction without backfilling."""
    conn.execute("""CREATE TABLE IF NOT EXISTS telegram_identity_transfers (
        old_tg_id INTEGER PRIMARY KEY CHECK(old_tg_id>0),
        new_tg_id INTEGER NOT NULL UNIQUE CHECK(new_tg_id>0 AND new_tg_id<>old_tg_id),
        actor_tg_id INTEGER NOT NULL CHECK(actor_tg_id>0),
        changed_at INTEGER NOT NULL CHECK(changed_at>=0),
        confirmation_nonce TEXT NOT NULL UNIQUE
    )""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS telegram_identity_no_replacement
        BEFORE INSERT ON telegram_identity_transfers WHEN EXISTS(
            SELECT 1 FROM telegram_identity_transfers
            WHERE old_tg_id IN (NEW.old_tg_id,NEW.new_tg_id) OR new_tg_id=NEW.new_tg_id
        )
        BEGIN SELECT RAISE(ABORT,'telegram_identity_append_only'); END""")
    for action in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS telegram_identity_no_{action.lower()}
            BEFORE {action} ON telegram_identity_transfers
            BEGIN SELECT RAISE(ABORT,'telegram_identity_append_only'); END""")
    for event, suffix in (("INSERT", "insert"), ("UPDATE OF telegram_id", "update")):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS telegram_identity_retired_{suffix}
            BEFORE {event} ON bot_users
            WHEN EXISTS(SELECT 1 FROM telegram_identity_transfers WHERE old_tg_id=NEW.telegram_id)
            BEGIN SELECT RAISE(ABORT,'telegram_identity_retired'); END""")
    if "profile_id" in columns(conn, "subscription_profiles"):
        # Default profiles stay undeletable. Owner changes are legal only for a
        # committed lineage edge in the same write transaction as the move.
        guard = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='protect_default_profile_update'"
        ).fetchone()
        if guard is None or "telegram_identity_transfers" not in guard[0]:
            conn.execute("DROP TRIGGER IF EXISTS protect_default_profile_update")
            conn.execute("""CREATE TRIGGER protect_default_profile_update BEFORE UPDATE ON subscription_profiles
                WHEN OLD.is_default=1 AND (
                    NEW.is_default<>1 OR NEW.deleted_at IS NOT NULL
                    OR (NEW.owner_tg_id<>OLD.owner_tg_id AND NOT EXISTS (
                        SELECT 1 FROM telegram_identity_transfers
                        WHERE old_tg_id=OLD.owner_tg_id AND new_tg_id=NEW.owner_tg_id
                        AND NOT EXISTS(SELECT 1 FROM bot_users WHERE telegram_id=OLD.owner_tg_id)
                        AND EXISTS(SELECT 1 FROM bot_users WHERE telegram_id=NEW.owner_tg_id)
                    ))
                )
                BEGIN SELECT RAISE(ABORT,'default_profile_not_deletable'); END""")
            conn.execute("""CREATE TRIGGER IF NOT EXISTS protect_default_profile_delete
                BEFORE DELETE ON subscription_profiles WHEN OLD.is_default=1
                BEGIN SELECT RAISE(ABORT,'default_profile_not_deletable'); END""")
