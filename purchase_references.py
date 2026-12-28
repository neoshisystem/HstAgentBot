"""Stable public purchase references shared by a quote and its descendants."""
from contextlib import contextmanager
import os
import re
import secrets

_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_CODE = re.compile(r"SV-[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{3,4}\Z")


class ReferenceUnavailable(ValueError):
    """A purchase could not acquire a unique tracking code."""


@contextmanager
def atomic(conn):
    conn.execute("SAVEPOINT purchase_reference")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO purchase_reference")
        raise
    finally:
        conn.execute("RELEASE purchase_reference")


def exists(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='purchase_references'"
    ).fetchone() is not None


def ensure_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS purchase_references("
        "quote_id TEXT PRIMARY KEY REFERENCES quotes(quote_id), "
        "code TEXT NOT NULL UNIQUE CHECK (length(code) BETWEEN 6 AND 7))"
    )


def allocate(conn, quote_id):
    prior = conn.execute("SELECT code FROM purchase_references WHERE quote_id=?", (quote_id,)).fetchone()
    if prior:
        return prior[0]
    length = os.getenv("HST_PURCHASE_REFERENCE_LENGTH", "7")
    if length not in {"6", "7"}:
        raise ReferenceUnavailable("طول شناسهٔ خرید باید ۶ یا ۷ باشد.")
    for _ in range(32):
        code = "SV-" + "".join(secrets.choice(_ALPHABET) for _ in range(int(length) - 3))
        if conn.execute(
            "INSERT INTO purchase_references(quote_id,code) VALUES(?,?) ON CONFLICT(code) DO NOTHING",
            (quote_id, code),
        ).rowcount == 1:
            return code
    raise ReferenceUnavailable("شناسهٔ جدید خرید در دسترس نیست. دوباره تلاش کنید.")


def provision(conn):
    """Backfill old quotes in the same database upgrade transaction."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quotes'").fetchone() is None:
        return
    with atomic(conn):
        ensure_schema(conn)
        rows = conn.execute(
            "SELECT q.quote_id FROM quotes q LEFT JOIN purchase_references r USING(quote_id) "
            "WHERE r.quote_id IS NULL ORDER BY q.created_at,q.quote_id"
        ).fetchall()
        for row in rows:
            allocate(conn, row[0])


def find(conn, kind, identity):
    if not identity or not exists(conn):
        return None
    if kind == "Q":
        sql = "SELECT code FROM purchase_references WHERE quote_id=?"
    else:
        sql = ("SELECT r.code FROM purchase_references r JOIN payment_orders o USING(quote_id) "
               "WHERE o.order_id=?")
    row = conn.execute(sql, (identity,)).fetchone()
    return row[0] if row else None


def resolve_order(conn, value, *, bot, merchant):
    """Resolve exact public codes; caller still enforces order-level authority."""
    if not isinstance(value, str) or _CODE.fullmatch(value) is None or not exists(conn):
        return value
    row = conn.execute(
        "SELECT o.order_id FROM payment_orders o JOIN purchase_references r USING(quote_id) "
        "WHERE r.code=? AND o.bot_id=? AND o.merchant_key=?", (value, bot, merchant),
    ).fetchone()
    return row[0] if row else value


def display(reference):
    return "\u2066" + reference + "\u2069" if reference else ""


def valid(code):
    return isinstance(code, str) and _CODE.fullmatch(code) is not None
