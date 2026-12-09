"""Financial and nightly reporting projections without ledger double counting."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import sqlite3
from typing import Any


class ReportServiceError(ValueError):
    """A report request or the persisted accounting projection is invalid."""


def _epoch(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReportServiceError(f"{name} must be a non-negative UTC epoch integer")
    return value


def _mapping_rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


@contextmanager
def read_snapshot(conn):
    """Pin all report components to one snapshot without owning a caller's transaction."""
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN")
    try:
        yield conn
        if owns:
            conn.commit()
    except Exception:
        if owns and conn.in_transaction:
            conn.rollback()
        raise


def _run_with_connection(conn, callback):
    if conn is not None:
        with read_snapshot(conn):
            return callback(conn)
    import database
    with database.get_db() as managed:
        with read_snapshot(managed):
            return callback(managed)


def _nightly_metrics(conn: sqlite3.Connection, start_utc: int, end_utc: int) -> dict[str, Any]:
    if end_utc <= start_utc:
        raise ReportServiceError("report period must be a non-empty [start,end) interval")

    # Sales gross is counted from completed customer orders exactly once.
    # Representative price edges and settlement/anchor ledger rows are not sales.
    gross_rows = _mapping_rows(
        conn,
        "SELECT merchant_key,COUNT(*) AS order_count,SUM(amount_toman) AS gross_toman "
        "FROM payment_orders WHERE status='completed' "
        "AND purpose IN ('vpn_buy','vpn_renew','vpn_addon','digital_product_buy') "
        "AND created_at>=? AND created_at<? GROUP BY merchant_key ORDER BY merchant_key",
        (start_utc, end_utc),
    )
    gross_by_merchant = {
        str(row["merchant_key"]): {
            "order_count": int(row["order_count"]),
            "gross_toman": int(row["gross_toman"] or 0),
        }
        for row in gross_rows
    }
    gross_total = sum(item["gross_toman"] for item in gross_by_merchant.values())

    refund_rows = _mapping_rows(
        conn,
        "SELECT merchant_key,COUNT(*) AS refund_count,SUM(amount_toman) AS refund_toman "
        "FROM refund_requests WHERE state='settled' AND settled_at>=? AND settled_at<? "
        "GROUP BY merchant_key ORDER BY merchant_key",
        (start_utc, end_utc),
    )
    refunds_by_merchant = {
        str(row["merchant_key"]): {
            "refund_count": int(row["refund_count"]),
            "refund_toman": int(row["refund_toman"] or 0),
        }
        for row in refund_rows
    }
    refunds_total = sum(item["refund_toman"] for item in refunds_by_merchant.values())

    # Cost edges are disclosed in their own projection; they never inflate sales.
    cost_predicate = (
        "fl.edge_id IS NOT NULL AND ((fl.ledger_scope='edge' AND fl.transaction_type='debit' "
        "AND fl.business_key='order:'||po.order_id||':capture:edge:'||fl.edge_id) "
        "OR (fl.ledger_scope='rep_edge' AND fl.transaction_type='edge_cost'))"
    )
    edge_rows = _mapping_rows(
        conn,
        "SELECT fl.merchant_key,fl.edge_id,COUNT(*) AS posting_count,"
        "SUM(fl.amount) AS edge_cost_toman "
        "FROM financial_ledger fl JOIN payment_orders po ON po.order_id=fl.order_id "
        f"WHERE {cost_predicate} AND po.status='completed' "
        "AND po.purpose IN ('vpn_buy','vpn_renew','vpn_addon','digital_product_buy') "
        "AND po.created_at>=? AND po.created_at<? "
        "GROUP BY fl.merchant_key,fl.edge_id ORDER BY fl.merchant_key,fl.edge_id",
        (start_utc, end_utc),
    )
    edge_total = sum(int(row["edge_cost_toman"] or 0) for row in edge_rows)

    panel_rows = _mapping_rows(
        conn,
        "SELECT COALESCE(q.panel_id,a.panel_id) AS panel_id,COUNT(*) AS order_count,"
        "SUM(po.amount_toman) AS gross_toman "
        "FROM payment_orders po LEFT JOIN quotes q ON q.quote_id=po.quote_id "
        "LEFT JOIN accounts a ON a.id=q.account_id "
        "WHERE po.status='completed' "
        "AND po.purpose IN ('vpn_buy','vpn_renew','vpn_addon','digital_product_buy') "
        "AND po.created_at>=? AND po.created_at<? "
        "GROUP BY COALESCE(q.panel_id,a.panel_id) ORDER BY panel_id",
        (start_utc, end_utc),
    )

    rep_rows = _mapping_rows(
        conn,
        "SELECT fl.merchant_key AS representative_key,COUNT(*) AS edge_postings,"
        "SUM(fl.amount) AS edge_cost_toman "
        "FROM financial_ledger fl JOIN payment_orders po ON po.order_id=fl.order_id "
        f"WHERE {cost_predicate} AND po.status='completed' "
        "AND po.purpose IN ('vpn_buy','vpn_renew','vpn_addon','digital_product_buy') "
        "AND po.created_at>=? AND po.created_at<? "
        "GROUP BY fl.merchant_key ORDER BY SUM(fl.amount) DESC,fl.merchant_key LIMIT 3",
        (start_utc, end_utc),
    )

    return {
        "period_utc": {"start": start_utc, "end": end_utc},
        "gross_sales_by_merchant": gross_by_merchant,
        "gross_sales_toman": gross_total,
        "refunds_by_merchant": refunds_by_merchant,
        "refunds_toman": refunds_total,
        "net_sales_toman": gross_total - refunds_total,
        "panel_metrics": panel_rows,
        "top_3_representatives": rep_rows,
        "wholesale_costs_by_edge": edge_rows,
        "wholesale_cost_toman": edge_total,
    }


def nightly_metrics(start_utc: int, end_utc: int, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Build a Tehran-bounded report from a caller-supplied UTC half-open range."""
    start = _epoch(start_utc, "start_utc")
    end = _epoch(end_utc, "end_utc")
    if end <= start:
        raise ReportServiceError("report period must be a non-empty [start,end) interval")
    return _run_with_connection(conn, lambda db: _nightly_metrics(db, start, end))


@dataclass
class _LedgerTotal:
    balance: int = 0
    anchor_id: int | None = None
    unknown: set[str] = field(default_factory=set)


def _ledger_totals(conn):
    from telegram_identity import current, has_lineage

    lineage_exists = has_lineage(conn)
    wallet_ids = {}
    totals = defaultdict(_LedgerTotal)
    rows = conn.execute(
        "SELECT id,rep_id,user_id,edge_id,merchant_key,ledger_scope,transaction_type,amount,"
        "balance_after FROM financial_ledger ORDER BY id"
    )
    for entry_id, rep, user, edge, merchant, scope, kind, amount, after in rows:
        if edge is not None and scope in ("edge", "legacy"):
            key = f"edge:{edge}"
            increase = "debit"
        elif edge is None and user is not None and scope in ("wallet", "legacy"):
            if lineage_exists and user not in wallet_ids:
                wallet_ids[user] = current(conn, user)
            key = f"wallet:{merchant}:{wallet_ids.get(user, user)}"
            increase = "credit"
        elif edge is None and user is None and rep is not None and scope in (
            "opening_anchor", "legacy_anchor", "rep_edge", "legacy"
        ):
            key = f"representative:{rep}"
            increase = "debit"
        else:
            continue
        total = totals[key]
        legacy_rep = key.startswith("representative:")
        if legacy_rep:
            kind = str(kind or "").lower()
        if scope == "legacy" and total.anchor_id is not None and not legacy_rep:
            continue
        if ((kind == "opening_anchor" and (scope != "legacy" or legacy_rep))
                or scope in ("opening_anchor", "legacy_anchor")):
            total.anchor_id = entry_id
            total.balance = int(after)
            total.unknown.clear()
        elif kind in ("debit", "credit"):
            total.balance += amount if kind == increase else -amount
        elif legacy_rep and kind == "adjust":
            total.balance += amount
        else:
            total.unknown.add(kind or "unknown")
    return totals


def _compare_cache(key, total, cache, balance, **identity):
    result = dict(identity, source_key=key, cache=cache, anchor_id=total.anchor_id,
                  projected_balance_toman=total.balance, cached_balance_toman=balance)
    if key.startswith("representative:") and total.anchor_id is None:
        result.update(state="anchor_missing", projected_balance_toman=None)
    elif total.unknown:
        result.update(state="unknown_ledger_operation", unknown_types=sorted(total.unknown),
                      projected_balance_toman=None)
    elif balance is None:
        result.update(state="cache_missing")
    elif balance != total.balance:
        result.update(state="discrepancy", difference_toman=balance - total.balance)
    else:
        result.update(state="matched")
    return result


def _reconcile_balances(conn: sqlite3.Connection) -> dict[str, Any]:
    totals = _ledger_totals(conn)
    sources = {}
    latest_edge = {}
    for edge, rep, parent, cached in conn.execute(
        "SELECT id,child_rep_id,parent_key,debt_toman FROM rep_edges ORDER BY active,id"
    ):
        key = f"edge:{edge}"
        sources[key] = _compare_cache(key, totals[key], "rep_edges", cached, rep_id=rep)
        latest_edge[rep] = (key, parent)
    for merchant, user, cached in conn.execute(
        "SELECT 'root',user_id,balance_toman FROM user_wallets UNION ALL "
        "SELECT merchant_key,user_tg_id,balance_toman FROM merchant_wallets"
    ):
        key = f"wallet:{merchant}:{user}"
        cache = "user_wallets" if merchant == "root" else "merchant_wallets"
        sources[key] = _compare_cache(key, totals[key], cache, cached)
    for key, total in totals.items():
        if key not in sources and not key.startswith("representative:"):
            if key.startswith("edge:"):
                cache = "rep_edges"
            else:
                cache = "user_wallets" if key.startswith("wallet:root:") else "merchant_wallets"
            sources[key] = _compare_cache(key, total, cache, None)

    alerts = [row for row in sources.values() if row["state"] != "matched"]
    projections = []
    for rep in _mapping_rows(conn, "SELECT * FROM representatives ORDER BY id"):
        if rep.get("rep_code") == "root_admin_rep":
            continue
        rep_id = rep["id"]
        legacy_key = f"representative:{rep_id}"
        key, parent = latest_edge.get(rep_id, (legacy_key, None))
        if parent != "root" and legacy_key in totals and totals[legacy_key].anchor_id is not None:
            key = legacy_key
        if key in sources and parent != "root":
            # Nested edges have no mirror in representatives.balance_toman.
            projections.append(sources[key])
            continue
        row = _compare_cache(key, totals[key], "representatives", rep["balance_toman"], rep_id=rep_id)
        projections.append(row)
        if row["state"] != "matched":
            alerts.append(row)
    return {
        "state": "alert" if alerts else "matched",
        "checked_representatives": len(projections),
        "alerts": alerts, "projections": projections, "source_projections": list(sources.values()),
        "mutated": False,
    }


def reconcile_balances(*, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Compare cache to append-only ledger suffix after opening anchor; never auto-fix."""
    def snapshot(db):
        # Keep cache and ledger on the same SQLite snapshot, including inside a caller transaction.
        db.execute("SAVEPOINT reconcile_read")
        try:
            return _reconcile_balances(db)
        finally:
            db.execute("RELEASE reconcile_read")

    return _run_with_connection(conn, snapshot)


__all__ = ["ReportServiceError", "nightly_metrics", "reconcile_balances"]
