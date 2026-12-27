"""One-time, idempotent bootstrap helpers for the v5.2 legacy cutover."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Mapping
import json
import re
import sqlite3
from typing import Any


_PANEL_COLUMNS = frozenset({
    "id", "panel_code", "name", "panel_type", "adapter_version", "raw_url",
    "protocol", "host", "port", "base_path", "auth_type", "auth_cipher",
    "sub_base_url", "lifecycle", "is_hidden", "max_clients", "for_end_users",
    "for_reps", "access_type", "min_rep_rank", "min_user_rank",
    "username_strategy", "custom_prefix", "renewal_method",
    "connect_first_guard", "allow_test_account", "test_duration_hours",
    "test_volume_mib", "allow_addons", "extra_gib_rep_price",
    "extra_gib_user_price", "extra_day_rep_price", "extra_day_user_price",
    "default_inbound_ids_json", "extra_config_json", "revision",
})
_CUTOFF_SETTING = "v52.bootstrap.financial_cutoff"
_CUTOFF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REP_MERCHANT_RE = re.compile(r"^rep:([1-9][0-9]*)$")


class BootstrapError(RuntimeError):
    """Raised when legacy data cannot be mapped without ambiguity or loss."""


@contextmanager
def _atomic(conn: sqlite3.Connection):
    """Use a short immediate transaction, or an isolated savepoint if nested."""
    if conn.in_transaction:
        savepoint = "v52_bootstrap"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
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


def _spec_value(panel_spec: Any, key: str, default=None):
    if isinstance(panel_spec, Mapping):
        return panel_spec.get(key, default)
    return getattr(panel_spec, key, default)


def _normalise_panel_spec(panel_spec: Any, now: int) -> dict[str, Any]:
    if panel_spec is None:
        raise ValueError("panel_spec is required")
    values = dict(panel_spec) if isinstance(panel_spec, Mapping) else {
        key: getattr(panel_spec, key)
        for key in _PANEL_COLUMNS | {"panel_id"}
        if hasattr(panel_spec, key)
    }
    if "panel_id" in values and "id" not in values:
        values["id"] = values.pop("panel_id")
    unknown = set(values) - _PANEL_COLUMNS - {"is_default", "created_at"}
    if unknown:
        raise ValueError(f"unsupported panel_spec fields: {sorted(unknown)}")
    for required in ("panel_code", "name", "panel_type"):
        if not str(values.get(required, "")).strip():
            raise ValueError(f"panel_spec.{required} must be non-empty")
        values[required] = str(values[required]).strip()
    if "id" in values:
        panel_id = values["id"]
        if isinstance(panel_id, bool) or not isinstance(panel_id, int) or panel_id <= 0:
            raise ValueError("panel_spec.id must be a positive integer")
    values.pop("is_default", None)
    values.pop("created_at", None)
    values["lifecycle"] = values.get("lifecycle", "active")
    if values["lifecycle"] not in {"active", "capacity", "drain", "maintenance"}:
        raise ValueError("unsupported panel lifecycle")
    values["is_default"] = 1
    values["created_at"] = int(now)
    return values


def _ensure_default_panel(conn: sqlite3.Connection, panel_spec: Any, now: int) -> int:
    spec = _normalise_panel_spec(panel_spec, now)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(panels)")}
    missing = {"id", "panel_code", "name", "panel_type", "is_default", "lifecycle", "created_at"} - columns
    if missing:
        raise BootstrapError(f"panels schema is incomplete: {sorted(missing)}")

    default = conn.execute(
        "SELECT * FROM panels WHERE is_default=1"
    ).fetchall()
    if len(default) > 1:
        raise BootstrapError("multiple default panels exist")
    if default:
        current = default[0]
        for key in ("id", "panel_code", "name", "panel_type"):
            if key in spec and spec[key] != current[key]:
                raise BootstrapError(f"default panel conflicts with panel_spec.{key}")
        panel_id = int(current["id"])
    else:
        keys = [key for key in spec if key in columns]
        names = ", ".join(f'"{key}"' for key in keys)
        placeholders = ", ".join("?" for _ in keys)
        conn.execute(
            f"INSERT INTO panels ({names}) VALUES ({placeholders})",
            tuple(spec[key] for key in keys),
        )
        panel_id = int(spec["id"]) if "id" in spec else int(
            conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        )

    conn.execute(
        "INSERT INTO panel_counters(panel_id,next_value) VALUES (?,1) "
        "ON CONFLICT(panel_id) DO NOTHING",
        (panel_id,),
    )
    return panel_id


def _map_reserved_packages(conn: sqlite3.Connection, default_panel_id: int | None) -> int:
    mismatched = conn.execute(
        "SELECT r.id FROM reserved_packages r LEFT JOIN accounts a ON a.id=r.account_id "
        "WHERE r.account_id IS NOT NULL AND r.panel_id IS NOT NULL "
        "AND a.panel_id IS NOT r.panel_id LIMIT 1"
    ).fetchone()
    if mismatched:
        raise BootstrapError(f"reserved_packages row {mismatched[0]} points at an account on another panel")
    rows = conn.execute(
        "SELECT id,account_code,email,panel_id,account_id "
        "FROM reserved_packages WHERE account_id IS NULL OR panel_id IS NULL ORDER BY id"
    ).fetchall()
    mapped = 0
    for reservation in rows:
        target_panel_id = (
            int(reservation["panel_id"])
            if reservation["panel_id"] is not None
            else default_panel_id
        )
        if reservation["account_id"] is not None and reservation["panel_id"] is None:
            bound = conn.execute(
                "SELECT panel_id FROM accounts WHERE id=?", (reservation["account_id"],)
            ).fetchone()
            if bound is None or bound[0] is None:
                raise BootstrapError(f"reserved_packages row {reservation['id']} has no bound account panel")
            target_panel_id = int(bound[0])
        candidates = conn.execute(
            "SELECT id,account_code,email FROM accounts "
            "WHERE panel_id=? AND (account_code=? OR email=? COLLATE NOCASE) "
            "ORDER BY id",
            (
                target_panel_id,
                str(reservation["account_code"]),
                str(reservation["email"]),
            ),
        ).fetchall()
        if len(candidates) != 1:
            reason = "ambiguous" if len(candidates) > 1 else "unmapped"
            raise BootstrapError(
                f"reserved_packages row {reservation['id']} is {reason}; "
                "account_code/email do not identify exactly one account on its panel"
            )
        account = candidates[0]
        if (
            str(account["account_code"]) != str(reservation["account_code"])
            or str(account["email"]).casefold() != str(reservation["email"]).casefold()
        ):
            raise BootstrapError(
                f"reserved_packages row {reservation['id']} has mismatched account_code/email"
            )
        account_id = int(account["id"])
        if reservation["account_id"] is not None and int(reservation["account_id"]) != account_id:
            raise BootstrapError(
                f"reserved_packages row {reservation['id']} points at a different account"
            )
        conn.execute(
            "UPDATE reserved_packages SET panel_id=?,account_id=? "
            "WHERE id=? AND (panel_id IS NULL OR panel_id=?) "
            "AND (account_id IS NULL OR account_id=?)",
            (target_panel_id, account_id, int(reservation["id"]), target_panel_id, account_id),
        )
        mapped += 1
    return mapped


def seed_default_panel_offers(conn, panel_id):
    """Supply initial offers once, preserving explicit policies and removals on retry."""
    marker = conn.execute(
        "INSERT INTO system_settings(key,value) VALUES('v52.seed.initial_panel_offers','1') "
        "ON CONFLICT(key) DO NOTHING"
    )
    if not marker.rowcount or conn.execute(
        "SELECT 1 FROM system_settings WHERE key='v52.bootstrap.financial_admission'"
    ).fetchone():
        return 0
    return conn.execute(
        "INSERT INTO plan_panels(plan_code,panel_id,allowed) "
        "SELECT p.plan_code,?,1 FROM pricing_plans p "
        "WHERE NOT EXISTS (SELECT 1 FROM plan_panels b WHERE b.plan_code=p.plan_code) "
        "ON CONFLICT DO NOTHING", (panel_id,)
    ).rowcount


def bootstrap_legacy_panel(conn, panel_spec, now):
    """Map only legacy, unscoped data to one validated default panel.

    Price, owner and balance columns are deliberately never assigned here.
    A reservation with a conflicting code/email pair aborts the whole unit.
    """
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise TypeError("now must be a non-negative integer epoch-seconds value")
    with _atomic(conn):
        panel_id = _ensure_default_panel(conn, panel_spec, now)
        conn.execute(
            "UPDATE accounts SET panel_id=?,"
            "seller_key=CASE WHEN rep_id IS NULL THEN 'root' ELSE 'rep:'||rep_id END "
            "WHERE panel_id IS NULL",
            (panel_id,),
        )
        seed_default_panel_offers(conn, panel_id)
        mapped_reservations = _map_reserved_packages(conn, panel_id)
        return {
            "panel_id": panel_id,
            "mapped_reservations": mapped_reservations,
        }


def bootstrap_installation_panel(conn, now):
    """Use a default only for legacy scope; a panel-free installation is valid."""
    with _atomic(conn):
        panel = conn.execute(
            "SELECT id,panel_code,name,panel_type,lifecycle FROM panels WHERE is_default=1"
        ).fetchone()
        if panel is None:
            needs_default = conn.execute(
                "SELECT 1 FROM accounts WHERE panel_id IS NULL UNION ALL "
                "SELECT 1 FROM reserved_packages WHERE panel_id IS NULL AND account_id IS NULL LIMIT 1"
            ).fetchone()
            if not needs_default:
                return {"panel_id": None, "mapped_reservations": _map_reserved_packages(conn, None)}
            if conn.execute("SELECT 1 FROM panels LIMIT 1").fetchone():
                raise BootstrapError("select a default panel before mapping legacy accounts")
            panel = {
                "panel_code": "default-panel", "name": "پنل اصلی (نیازمند تنظیم اتصال)",
                "panel_type": "3x-ui", "lifecycle": "maintenance",
            }
        return bootstrap_legacy_panel(conn, dict(panel), now)


def _insert_opening_anchor(
    conn: sqlite3.Connection,
    *,
    rep_id: int | None,
    user_id: int | None,
    balance: int,
    description: str,
    actor_id: int,
    business_key: str,
    merchant_key: str,
    ledger_scope: str,
    edge_id: int | None,
) -> None:
    conn.execute(
        "INSERT INTO financial_ledger("
        "rep_id,user_id,transaction_type,amount,balance_after,description,actor_id,"
        "business_key,merchant_key,ledger_scope,edge_id,policy_version"
        ") VALUES(?,?,'opening_anchor',ABS(?),?,?,?, ?,?, ?,?,'v1.0') "
        "ON CONFLICT DO NOTHING",
        (
            rep_id,
            user_id,
            balance,
            balance,
            description,
            actor_id,
            business_key,
            merchant_key,
            ledger_scope,
            edge_id,
        ),
    )
    row = conn.execute(
        "SELECT rep_id,user_id,transaction_type,amount,balance_after,description,"
        "actor_id,business_key,merchant_key,ledger_scope,edge_id,policy_version "
        "FROM financial_ledger WHERE business_key=?",
        (business_key,),
    ).fetchone()
    expected = (
        rep_id, user_id, "opening_anchor", abs(balance), balance, description,
        actor_id, business_key, merchant_key, ledger_scope, edge_id, "v1.0",
    )
    if row is None or tuple(row) != expected:
        raise BootstrapError(f"opening anchor key conflicts with existing ledger data: {business_key}")


def bootstrap_financial_edges(conn, cutoff_id, now):
    """Record a single immutable financial cutoff and opening anchors.

    This function is intended for the controlled offline cutover after new
    financial intake is paused and legacy in-flight intents have been resolved
    or explicitly mapped. It does not pause intake or mutate any balance cache.
    """
    cutoff_id = str(cutoff_id or "").strip()
    if not _CUTOFF_RE.fullmatch(cutoff_id):
        raise ValueError("cutoff_id must be a stable 1..128 character identifier")
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise TypeError("now must be a non-negative integer epoch-seconds value")

    with _atomic(conn):
        previous = conn.execute(
            "SELECT value FROM system_settings WHERE key=?",
            (_CUTOFF_SETTING,),
        ).fetchone()
        if previous is not None:
            try:
                registered = json.loads(previous["value"])
            except (TypeError, ValueError) as exc:
                raise BootstrapError("financial cutoff marker is malformed") from exc
            if registered.get("cutoff_id") != cutoff_id:
                raise BootstrapError("a different financial cutoff has already been registered")
            return {
                "cutoff_id": cutoff_id,
                "already_applied": True,
                "edge_count": int(registered.get("edge_count", 0)),
                "anchor_count": int(registered.get("anchor_count", 0)),
            }

        root = conn.execute(
            "SELECT id,telegram_id FROM representatives WHERE rep_code='root_admin_rep'"
        ).fetchall()
        if len(root) != 1 or root[0]["telegram_id"] is None or int(root[0]["telegram_id"]) <= 0:
            raise BootstrapError("a unique root_admin_rep with a valid Telegram ID is required")
        root_actor_id = int(root[0]["telegram_id"])

        representatives = conn.execute(
            "SELECT id,rep_code,balance_toman,credit_limit_toman,billing_mode,"
            "is_active,deleted_at FROM representatives "
            "WHERE COALESCE(rep_code,'')<>'root_admin_rep' ORDER BY id"
        ).fetchall()
        edge_count = 0
        anchor_count = 0
        for rep in representatives:
            rep_id = int(rep["id"])
            balance = int(rep["balance_toman"] or 0)
            billing_mode = str(rep["billing_mode"] or "credit")
            if billing_mode not in {"credit", "prepaid_wallet"}:
                raise BootstrapError(f"representative {rep_id} has an unsupported billing mode")
            active = int(bool(rep["is_active"]) and rep["deleted_at"] is None)
            ended_at = None if active else int(now)
            existing = conn.execute(
                "SELECT id,parent_key,billing_mode,debt_toman,credit_limit_toman,active "
                "FROM rep_edges WHERE child_rep_id=? ORDER BY id",
                (rep_id,),
            ).fetchall()
            if len(existing) > 1:
                raise BootstrapError(f"representative {rep_id} has multiple existing financial edges")
            parent_key = "root"
            if existing:
                edge = existing[0]
                if (edge["parent_key"] != "root"
                        or int(edge["credit_limit_toman"]) != int(rep["credit_limit_toman"] or 0)):
                    # Native child edges own their credit limits. Accept an empty child only
                    # when its existing parent agrees with the tree (including the virtual root).
                    parent = conn.execute(
                        "SELECT p.id,p.rep_code FROM representatives c JOIN representatives p "
                        "ON p.id=c.parent_rep_id WHERE c.id=?", (rep_id,),
                    ).fetchone()
                    if balance or parent is None:
                        raise BootstrapError(f"representative {rep_id} has an incompatible pre-existing edge")
                    parent_key = "root" if parent[1] == "root_admin_rep" else f"rep:{parent[0]}"
                if (edge["parent_key"] != parent_key or edge["billing_mode"] != billing_mode
                        or int(edge["debt_toman"]) != balance or int(edge["active"]) != active):
                    raise BootstrapError(f"representative {rep_id} has an incompatible pre-existing edge")
                edge_id = int(edge["id"])
            else:
                cursor = conn.execute(
                    "INSERT INTO rep_edges("
                    "parent_key,child_rep_id,billing_mode,debt_toman,credit_limit_toman,"
                    "active,started_at,ended_at"
                    ") VALUES('root',?,?,?,?,?,?,?)",
                    (
                        rep_id,
                        billing_mode,
                        balance,
                        int(rep["credit_limit_toman"] or 0),
                        active,
                        int(now),
                        ended_at,
                    ),
                )
                edge_id = int(cursor.lastrowid)
            edge_count += 1
            _insert_opening_anchor(
                conn,
                rep_id=rep_id,
                user_id=None,
                balance=balance,
                description=f"opening_anchor cutoff={cutoff_id} edge={edge_id}",
                actor_id=root_actor_id,
                business_key=f"v52:opening:{cutoff_id}:edge:{edge_id}",
                merchant_key=parent_key,
                ledger_scope="edge",
                edge_id=edge_id,
            )
            anchor_count += 1

        root_wallets = conn.execute(
            "SELECT user_id,balance_toman FROM user_wallets ORDER BY user_id"
        ).fetchall()
        for wallet in root_wallets:
            user_id = int(wallet["user_id"])
            balance = int(wallet["balance_toman"] or 0)
            _insert_opening_anchor(
                conn,
                rep_id=None,
                user_id=user_id,
                balance=balance,
                description=f"opening_anchor cutoff={cutoff_id} root_wallet={user_id}",
                actor_id=root_actor_id,
                business_key=f"v52:opening:{cutoff_id}:wallet:root:{user_id}",
                merchant_key="root",
                ledger_scope="wallet",
                edge_id=None,
            )
            anchor_count += 1

        merchant_wallets = conn.execute(
            "SELECT merchant_key,user_tg_id,balance_toman "
            "FROM merchant_wallets ORDER BY merchant_key,user_tg_id"
        ).fetchall()
        for wallet in merchant_wallets:
            merchant_key = str(wallet["merchant_key"])
            match = _REP_MERCHANT_RE.fullmatch(merchant_key)
            if match is None:
                raise BootstrapError(f"unsupported merchant wallet namespace: {merchant_key}")
            rep_id = int(match.group(1))
            if conn.execute(
                "SELECT 1 FROM representatives WHERE id=?", (rep_id,)
            ).fetchone() is None:
                raise BootstrapError(f"merchant wallet references unknown representative {rep_id}")
            user_id = int(wallet["user_tg_id"])
            balance = int(wallet["balance_toman"] or 0)
            _insert_opening_anchor(
                conn,
                rep_id=rep_id,
                user_id=user_id,
                balance=balance,
                description=f"opening_anchor cutoff={cutoff_id} merchant_wallet={merchant_key}:{user_id}",
                actor_id=root_actor_id,
                business_key=f"v52:opening:{cutoff_id}:wallet:{merchant_key}:{user_id}",
                merchant_key=merchant_key,
                ledger_scope="wallet",
                edge_id=None,
            )
            anchor_count += 1

        marker = {
            "cutoff_id": cutoff_id,
            "registered_at": int(now),
            "actor_id": root_actor_id,
            "edge_count": edge_count,
            "anchor_count": anchor_count,
            "policy_version": "v1.0",
        }
        conn.execute(
            "INSERT INTO system_settings(key,value,label,description) "
            "VALUES(?,?,?,?)",
            (
                _CUTOFF_SETTING,
                json.dumps(marker, sort_keys=True, separators=(",", ":")),
                "v5.2 financial opening cutoff",
                "Immutable opening-anchor cutover marker; does not change balance caches.",
            ),
        )
        return {
            "cutoff_id": cutoff_id,
            "already_applied": False,
            "edge_count": edge_count,
            "anchor_count": anchor_count,
        }


def _require_drained_finances(conn, now):
    open_intents = "status IN ('pending','processing','needs_reconciliation','unknown')"
    checks = {
        "user_action_intents": open_intents,
        "rep_action_intents": open_intents,
        "rep_renewal_intents": open_intents,
        "account_renewal_confirmations": open_intents,
        "payment_receipts": "order_id IS NULL AND status='pending'",
        "operation_locks": "expires_at > ? OR lock_key LIKE 'reservation-activation:%'",
    }
    for table, condition in checks.items():
        params = (now,) if table == "operation_locks" else ()
        if conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1", params).fetchone():
            raise BootstrapError(f"financial cutover blocked by unresolved {table}")


def _verified_cutoff(conn):
    row = conn.execute("SELECT value FROM system_settings WHERE key=?", (_CUTOFF_SETTING,)).fetchone()
    if row is None:
        raise BootstrapError("missing financial cutoff; complete the offline installation")
    try:
        marker = json.loads(row[0])
        cutoff = marker["cutoff_id"]
        if not _CUTOFF_RE.fullmatch(cutoff):
            raise ValueError
        counts = (marker["anchor_count"], marker["edge_count"])
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError
    except (KeyError, ValueError, TypeError) as exc:
        raise BootstrapError("invalid financial cutoff marker") from exc
    count = edges = 0
    for key, scope, edge, user, merchant, amount, after in conn.execute(
        "SELECT business_key,ledger_scope,edge_id,user_id,merchant_key,amount,balance_after "
        "FROM financial_ledger WHERE transaction_type='opening_anchor'"
    ):
        if scope == "edge" and edge is not None and user is None:
            source = f"edge:{edge}"
            edges += 1
        elif scope == "wallet" and user is not None and edge is None:
            source = f"wallet:{merchant}:{user}"
        else:
            raise BootstrapError("invalid opening anchor source")
        if key != f"v52:opening:{cutoff}:{source}" or amount != abs(after):
            raise BootstrapError("financial cutoff opening anchor does not match its source")
        count += 1
    if counts != (count, edges):
        raise BootstrapError("financial cutoff opening anchor counts do not match")
    from report_service import reconcile_balances
    report = reconcile_balances(conn=conn)
    if report["alerts"]:
        first = report["alerts"][0]
        raise BootstrapError(f"financial reconciliation failed for {first['source_key']}: {first['state']}")
    return cutoff


_ADMISSION = "v52.bootstrap.financial_admission"


def require_financial_activation(conn):
    """Check the same ledger snapshot used to admit the installation before starting a runtime."""
    with _atomic(conn):
        cutoff = _verified_cutoff(conn)
        admission = conn.execute("SELECT value FROM system_settings WHERE key=?", (_ADMISSION,)).fetchone()
        if admission is None or admission[0] != cutoff:
            raise BootstrapError("financial cutoff requires verified installation before activation")


def prepare_financial_activation(conn, *, offline_cutover, now):
    """Called inside installation's transaction, before enabling the UI."""
    if not conn.in_transaction:
        raise BootstrapError("financial activation requires the installation transaction")
    recorded = conn.execute("SELECT 1 FROM system_settings WHERE key=?", (_CUTOFF_SETTING,)).fetchone()
    admitted = conn.execute("SELECT value FROM system_settings WHERE key=?", (_ADMISSION,)).fetchone()
    if recorded is None:
        if admitted is not None:
            raise BootstrapError("financial admission exists without its cutoff marker")
        if not offline_cutover and conn.execute(
            "SELECT 1 FROM financial_ledger UNION ALL SELECT 1 FROM user_wallets WHERE balance_toman<>0 "
            "UNION ALL SELECT 1 FROM merchant_wallets WHERE balance_toman<>0 "
            "UNION ALL SELECT 1 FROM representatives WHERE balance_toman<>0 LIMIT 1"
        ).fetchone():
            raise BootstrapError("existing finances require the offline installation cutover")
        if conn.execute(
            "SELECT 1 FROM financial_ledger WHERE ledger_scope<>'legacy' UNION ALL "
            "SELECT 1 FROM payment_orders WHERE status NOT IN ('completed','cancelled','expired','closed_refunded') "
            "UNION ALL SELECT 1 FROM financial_holds WHERE state='active' LIMIT 1"
        ).fetchone():
            raise BootstrapError("unmarked v5.2 financial activity requires reconciliation before cutover")
        _require_drained_finances(conn, now)
        bootstrap_financial_edges(conn, "installation-v52", now)
    cutoff = _verified_cutoff(conn)
    if admitted is None:
        if recorded is not None:
            _require_drained_finances(conn, now)
        conn.execute("INSERT INTO system_settings(key,value) VALUES(?,?)", (_ADMISSION, cutoff))
    elif admitted[0] != cutoff:
        raise BootstrapError("financial admission conflicts with the registered cutoff")
