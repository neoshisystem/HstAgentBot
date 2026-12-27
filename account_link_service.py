"""Read-only recognition of existing customer access in the issuing bot."""

import sqlite3
from collections.abc import Mapping

import database
from authorization_policy import current
from quote_service import _bot_context

SUPPORT_NOTICE = "برای اتصال حساب و تأیید مالکیت با پشتیبانی تماس بگیرید."
EXISTING_NOTICE = "دسترسی ثبت‌شدهٔ شما تأیید شد. سرویس را در «سرویس‌های من» ببینید."


def _scope(conn, ctx):
    get = ctx.get if isinstance(ctx, Mapping) else lambda key, default=None: getattr(ctx, key, default)
    actor, bot = get("actor_tg_id"), get("bot_id")
    if (type(actor) is not int or actor <= 0 or type(bot) is not int or bot <= 0
            or get("chat_type") != "private" or get("chat_id") != actor
            or get("is_blocked", False)):
        raise PermissionError(SUPPORT_NOTICE)
    current(conn, actor, bot_id=bot)
    if not conn.execute("SELECT 1 FROM bot_users WHERE telegram_id=?", (actor,)).fetchone():
        raise PermissionError(SUPPORT_NOTICE)
    return actor, _bot_context(conn, bot)["merchant_key"]


_AUTHORIZED_ACCOUNTS = (
    " FROM accounts a LEFT JOIN account_access_grants g ON g.account_id=a.id "
    "AND g.grantee_tg_id=? AND g.revoked_at IS NULL AND g.access_level IN ('viewer','manager') "
    "WHERE a.deleted_at IS NULL AND a.seller_key=? AND a.owner_tg_id IS NOT NULL "
    "AND (a.owner_tg_id=? OR g.account_id IS NOT NULL)"
)


def resolve_link_candidates(ctx, identifier: str) -> dict:
    """Match identifiers against existing access only. Return no account metadata."""
    missing = {"status": "proof_required", "account_ids": [], "candidates": []}
    if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 254:
        return missing
    needle = identifier.strip().casefold()
    try:
        with database.get_db() as conn:
            conn.execute("BEGIN")
            actor, merchant = _scope(conn, ctx)
            rows = conn.execute(
                "SELECT a.id,a.account_code,a.email" + _AUTHORIZED_ACCOUNTS + " ORDER BY a.id",
                (actor, merchant, actor),
            )
            keys = list(dict.fromkeys(row["id"] for row in rows if needle in {
                str(row["account_code"] or "").strip().casefold(),
                str(row["email"] or "").strip().casefold(),
            }))
    except (PermissionError, ValueError, sqlite3.OperationalError):
        return missing
    if not keys:
        return missing
    return {"status": "resolved" if len(keys) == 1 else "ambiguous",
            "account_ids": keys, "candidates": []}


def claim_or_access(ctx, account_id: int) -> dict:
    """Check a legacy selection without making any ownership or grant changes."""
    missing = {"status": "proof_required"}
    if type(account_id) is not int or not 0 < account_id < 2**63:
        return missing
    try:
        with database.get_db() as conn:
            conn.execute("BEGIN")
            actor, merchant = _scope(conn, ctx)
            row = conn.execute(
                "SELECT a.id,a.owner_tg_id,g.access_level" + _AUTHORIZED_ACCOUNTS + " AND a.id=?",
                (actor, merchant, actor, account_id),
            ).fetchone()
    except (PermissionError, ValueError, sqlite3.OperationalError):
        return missing
    if row is None:
        return missing
    return {"status": "owner" if row["owner_tg_id"] == actor else "grant_access",
            "account_id": account_id, "access_level": row["access_level"]}
