"""Atomic capacity reservations for v5.2 panel sales."""

from __future__ import annotations

from contextlib import contextmanager
import sqlite3
from typing import Collection, Iterator

#: Default reservation lifetime.  Long enough for a card-to-card review,
#: finite so an orphaned reservation can never lock the last slot forever
#: (SVC-42).  Expiry only releases reservations with no in-flight panel
#: operation and no live order; UNKNOWN work keeps its slot.
DEFAULT_RESERVATION_TTL_SECONDS = 6 * 3600
#: Near the cap a stale external snapshot can oversell the last slot when a
#: client was created directly on the panel, so require a fresh observation.
NEAR_CAPACITY_MARGIN = 2
NEAR_CAPACITY_MAX_SNAPSHOT_AGE = 30
_TERMINAL_ORDER_STATES = ("expired", "cancelled", "closed_refunded")
_INFLIGHT_OPERATION_STATES = ("prepared", "dispatching", "needs_reconciliation")


class CapacityUnavailable(RuntimeError):
    """Raised when capacity cannot be established safely."""


class CapacityFull(RuntimeError):
    """Raised when no sellable capacity remains."""


class CapacityConflict(RuntimeError):
    """Raised when an idempotency key is already bound to another reservation."""


def _positive_id(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _non_negative_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """Use BEGIN IMMEDIATE or a savepoint without committing a caller transaction."""
    if conn.in_transaction:
        conn.execute("SAVEPOINT w06_capacity")
        try:
            yield
            conn.execute("RELEASE SAVEPOINT w06_capacity")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT w06_capacity")
            conn.execute("RELEASE SAVEPOINT w06_capacity")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def _table_columns(conn, table: str) -> set:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _expire_stale_locked(conn, *, now: int, panel_id: int | None = None) -> int:
    """Release expired reservations that provably hold no live work.

    Caller must hold the write transaction.  A reservation is releasable only
    when its TTL passed, no panel operation for its order is prepared /
    dispatching / needs_reconciliation, and its order (when the orders table
    exists) is absent or in a terminal state.  Anything else keeps the slot.
    """
    if not _table_columns(conn, "capacity_reservations"):
        return 0
    sql = ("SELECT reservation_id,order_id FROM capacity_reservations "
           "WHERE state='active' AND expires_at IS NOT NULL AND expires_at<=?")
    params: list = [now]
    if panel_id is not None:
        sql += " AND panel_id=?"
        params.append(panel_id)
    released = 0
    has_operations = bool(_table_columns(conn, "panel_operations"))
    has_orders = bool(_table_columns(conn, "payment_orders"))
    for row in conn.execute(sql, params).fetchall():
        if has_operations and conn.execute(
            "SELECT 1 FROM panel_operations WHERE order_id=? AND state IN (?,?,?) LIMIT 1",
            (row["order_id"], *_INFLIGHT_OPERATION_STATES),
        ).fetchone() is not None:
            continue
        if has_orders:
            order = conn.execute(
                "SELECT status FROM payment_orders WHERE order_id=?", (row["order_id"],)
            ).fetchone()
            if order is not None and str(order["status"]) not in _TERMINAL_ORDER_STATES:
                continue
        cursor = conn.execute(
            "UPDATE capacity_reservations SET state='released' "
            "WHERE reservation_id=? AND state='active'",
            (row["reservation_id"],),
        )
        released += cursor.rowcount
    return released


def expire_stale_reservations(conn, *, now: int, panel_id: int | None = None) -> int:
    """Reconciler entry point: release provably-dead expired reservations."""
    now = _non_negative_int(now, "now")
    if panel_id is not None:
        panel_id = _positive_id(panel_id, "panel_id")
    with _atomic(conn):
        return _expire_stale_locked(conn, now=now, panel_id=panel_id)


def reserve_capacity(
    conn: sqlite3.Connection,
    *,
    reservation_id: str,
    order_id: str,
    panel_id: int,
    snapshot_count: int | None,
    snapshot_at: int | None,
    now: int,
    max_snapshot_age: int = 300,
    account_id: int | None = None,
    ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS,
    visible_client_emails: Collection[str] | None = None,
) -> dict:
    """Reserve one sell slot atomically using a valid, fresh external count.

    snapshot_count is the distinct active/on-hold client count already visible
    on the panel, including any manual-pool client already counted there.
    Active reservations with account_id=NULL are added as not-yet-visible work;
    reservations tied to an account are not counted twice.  In-flight
    create_client operations are counted once, excluding operations already
    represented by an active reservation and operations whose client is
    already visible in the snapshot (pass ``visible_client_emails``).
    """
    key = str(reservation_id or "").strip()
    order = str(order_id or "").strip()
    if not key or not order:
        raise ValueError("reservation_id and order_id must be non-empty")
    panel_id = _positive_id(panel_id, "panel_id")
    now = _non_negative_int(now, "now")
    max_snapshot_age = _positive_id(max_snapshot_age, "max_snapshot_age")
    if account_id is not None:
        account_id = _positive_id(account_id, "account_id")
    ttl_seconds = _positive_id(ttl_seconds, "ttl_seconds")
    visible = None
    if visible_client_emails is not None:
        visible = {str(item).strip().casefold() for item in visible_client_emails if str(item).strip()}

    with _atomic(conn):
        panel = conn.execute(
            "SELECT max_clients,lifecycle FROM panels WHERE id=?", (panel_id,)
        ).fetchone()
        if panel is None:
            raise CapacityUnavailable("panel does not exist")
        _expire_stale_locked(conn, now=now, panel_id=panel_id)
        from eligibility_service import lifecycle_policy
        hidden = 0
        if "is_hidden" in _table_columns(conn, "panels"):
            hidden = conn.execute(
                "SELECT is_hidden FROM panels WHERE id=?", (panel_id,)).fetchone()[0]
        if not lifecycle_policy(panel["lifecycle"], is_hidden=bool(hidden))["new_sales"]:
            raise CapacityUnavailable("panel lifecycle does not accept new sales")
        limit = _non_negative_int(int(panel["max_clients"]), "max_clients")
        if limit or snapshot_count is not None or snapshot_at is not None:
            if snapshot_count is None or snapshot_at is None:
                raise CapacityUnavailable("capacity snapshot is unknown")
            snapshot_count = _non_negative_int(snapshot_count, "snapshot_count")
            snapshot_at = _non_negative_int(snapshot_at, "snapshot_at")
            if snapshot_at > now or now - snapshot_at > max_snapshot_age:
                raise CapacityUnavailable("capacity snapshot is stale or from the future")
        if (limit > 0 and snapshot_count >= limit - NEAR_CAPACITY_MARGIN
                and now - snapshot_at > NEAR_CAPACITY_MAX_SNAPSHOT_AGE):
            raise CapacityUnavailable(
                "capacity snapshot is too old near the panel limit; re-observe the panel")

        existing = conn.execute(
            "SELECT reservation_id,panel_id,state FROM capacity_reservations "
            "WHERE reservation_id=? OR order_id=?",
            (key, order),
        ).fetchone()
        if existing is not None:
            if (
                str(existing["reservation_id"]) == key
                and int(existing["panel_id"]) == panel_id
                and str(existing["state"]) == "active"
            ):
                return {
                    "reservation_id": key,
                    "state": "active",
                    "capacity_limit": limit,
                    "snapshot_count": snapshot_count,
                    "inflight_count": None,
                    "idempotent_replay": True,
                }
            raise CapacityConflict("reservation or order key is already bound")

        # Pool clients represented in snapshot_count are not counted again.
        inflight = int(conn.execute(
            "SELECT COUNT(*) FROM capacity_reservations "
            "WHERE panel_id=? AND state='active' AND account_id IS NULL",
            (panel_id,),
        ).fetchone()[0])
        op_columns = _table_columns(conn, "panel_operations")
        if "panel_id" in op_columns and "kind" in op_columns:
            # One prospective client = one slot, however it is represented:
            # skip operations already covered by an active reservation for
            # the same order, dedupe repeated operations per account, and
            # skip clients the snapshot already shows (SVC-47).
            join_accounts = "account_id" in op_columns and bool(_table_columns(conn, "accounts"))
            rows = conn.execute(
                "SELECT p.order_id, p.account_id"
                + (", a.email AS email" if join_accounts else ", NULL AS email")
                + " FROM panel_operations p"
                + (" LEFT JOIN accounts a ON a.id=p.account_id" if join_accounts else "")
                + " WHERE p.panel_id=? AND p.kind='create_client' "
                  "AND p.state IN ('prepared','dispatching','needs_reconciliation')",
                (panel_id,),
            ).fetchall()
            reserved_orders = {
                str(r[0]) for r in conn.execute(
                    "SELECT order_id FROM capacity_reservations "
                    "WHERE panel_id=? AND state='active'", (panel_id,))
            }
            seen_accounts: set = set()
            for row in rows:
                if row["order_id"] is not None and str(row["order_id"]) in reserved_orders:
                    continue
                email = str(row["email"] or "").strip().casefold()
                if visible is not None and email and email in visible:
                    continue
                identity = email or row["account_id"] or row["order_id"]
                if identity in seen_accounts:
                    continue
                seen_accounts.add(identity)
                inflight += 1
        if limit > 0 and snapshot_count + inflight >= limit:
            raise CapacityFull("panel capacity is full")

        conn.execute(
            "INSERT INTO capacity_reservations"
            "(reservation_id,order_id,panel_id,account_id,state,expires_at) "
            "VALUES(?,?,?,?, 'active', ?)",
            (key, order, panel_id, account_id, now + ttl_seconds),
        )
        return {
            "reservation_id": key,
            "state": "active",
            "capacity_limit": limit,
            "snapshot_count": snapshot_count,
            "inflight_count": inflight + (1 if account_id is None else 0),
            "expires_at": now + ttl_seconds,
            "idempotent_replay": False,
        }


def release_capacity(
    conn: sqlite3.Connection,
    reservation_id: str,
    *,
    outcome: str,
    account_id: int | None = None,
) -> bool:
    """Release only after a definite terminal outcome; UNKNOWN locks retain stock."""
    key = str(reservation_id or "").strip()
    normalized = str(outcome or "").strip().lower()
    if not key:
        raise ValueError("reservation_id must be non-empty")
    if normalized in {"unknown", "needs_reconciliation", "timeout_unknown"}:
        return False
    if normalized not in {"definite_failure", "cancelled", "success", "allocated"}:
        raise ValueError("unsupported capacity reservation outcome")
    if account_id is not None:
        account_id = _positive_id(account_id, "account_id")
    with _atomic(conn):
        reservation = conn.execute(
            "SELECT order_id,state FROM capacity_reservations WHERE reservation_id=?",
            (key,),
        ).fetchone()
        if reservation is None or str(reservation["state"]) != "active":
            return False
        locked = conn.execute(
            "SELECT 1 FROM panel_operations WHERE order_id=? "
            "AND state IN ('prepared','dispatching','needs_reconciliation') LIMIT 1",
            (reservation["order_id"],),
        ).fetchone()
        if locked is not None:
            return False
        if normalized in {"success", "allocated"}:
            cursor = conn.execute(
                "UPDATE capacity_reservations SET state='allocated',account_id=COALESCE(?,account_id) "
                "WHERE reservation_id=? AND state='active'",
                (account_id, key),
            )
        else:
            cursor = conn.execute(
                "UPDATE capacity_reservations SET state='released' "
                "WHERE reservation_id=? AND state='active'",
                (key,),
            )
        return cursor.rowcount == 1


__all__ = [
    "CapacityUnavailable", "CapacityFull", "CapacityConflict",
    "reserve_capacity", "release_capacity", "expire_stale_reservations",
    "DEFAULT_RESERVATION_TTL_SECONDS",
]