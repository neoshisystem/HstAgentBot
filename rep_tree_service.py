"""Transactional representative-tree and root-administration services."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import json
import sqlite3
import time

import config
import database


MAX_REP_DEPTH = 3
_ALLOWED_BILLING_MODES = frozenset({"credit", "prepaid_wallet"})


@contextmanager
def _connection(conn=None):
    if conn is not None:
        yield conn
    else:
        with database.get_db() as managed:
            yield managed


class RepTreeError(ValueError):
    """Base class for invalid representative-tree operations."""


class TreeValidationError(RepTreeError):
    """A proposed tree change violates the approved hierarchy."""


class RepQuotaExceeded(RepTreeError):
    """A parent has reached its configured child quota."""


class ReparentBlocked(RepTreeError):
    """An unsettled financial or unknown operation blocks reparenting."""


class RootApprovalRequired(PermissionError):
    """The operation requires the configured root Telegram identity."""


def _positive_id(value, label: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{label} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{label} must be a positive integer") from exc
    if result <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return result


def _timestamp(now=None) -> int:
    value = int(time.time()) if now is None else now
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError("now must be a non-negative UTC epoch-seconds integer")
    return value


def _actor(ctx) -> dict:
    get = ctx.get if isinstance(ctx, Mapping) else lambda key, default=None: getattr(ctx, key, default)
    actor_id = _positive_id(get("actor_tg_id", get("telegram_id", None)), "actor Telegram ID")
    configured_root = getattr(config, "ADMIN_TELEGRAM_ID", 0)
    try:
        configured_root = int(configured_root)
    except (TypeError, ValueError):
        configured_root = 0
    return {
        "id": actor_id,
        "root": configured_root > 0 and actor_id == configured_root,
        "blocked": bool(get("is_blocked", False)),
        "rep_id": get("rep_id", None),
    }


def _require_root(actor: dict) -> None:
    if not actor["root"]:
        raise RootApprovalRequired("only config.ADMIN_TELEGRAM_ID may approve this operation")


def _require_parent(conn, actor, parent_id):
    if actor["root"]:
        return
    row = _rep_row(conn, parent_id) if parent_id is not None else None
    human = conn.execute("SELECT is_blocked FROM bot_users WHERE telegram_id=?",(actor["id"],)).fetchone()
    if (actor["blocked"] or row is None or actor["rep_id"] != parent_id
            or (human is not None and human[0])
            or int(row["telegram_id"] or 0) != actor["id"]
            or not row["is_active"] or row["deleted_at"] is not None):
        raise PermissionError("only root or the verified owning parent may manage this subtree")


@contextmanager
def _atomic(conn: sqlite3.Connection):
    """Use a savepoint when nested; otherwise serialize writers with IMMEDIATE."""
    if conn.in_transaction:
        conn.execute("SAVEPOINT v52_rep_tree")
        try:
            yield
            conn.execute("RELEASE SAVEPOINT v52_rep_tree")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT v52_rep_tree")
            conn.execute("RELEASE SAVEPOINT v52_rep_tree")
            raise
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _rep_row(conn: sqlite3.Connection, rep_id: int):
    return conn.execute(
        "SELECT id,rep_code,name,telegram_id,parent_rep_id,is_active,deleted_at,"
        "can_create_sub_reps,max_sub_reps,tier,billing_mode,credit_limit_toman "
        "FROM representatives WHERE id=?",
        (rep_id,),
    ).fetchone()


def _depth(conn: sqlite3.Connection, rep_id: int) -> int:
    row = _rep_row(conn, rep_id)
    if row is None:
        raise TreeValidationError("representative does not exist")
    if str(row["rep_code"]) == "root_admin_rep":
        return 0
    chain = conn.execute(
        """
        WITH RECURSIVE chain(id,parent_rep_id,depth) AS (
            SELECT id,parent_rep_id,1 FROM representatives WHERE id=?
            UNION ALL
            SELECT r.id,r.parent_rep_id,c.depth+1
            FROM representatives r JOIN chain c ON r.id=c.parent_rep_id
            WHERE c.depth<4 AND r.rep_code<>'root_admin_rep'
        )
        SELECT id,parent_rep_id,depth FROM chain
        """,
        (rep_id,),
    ).fetchall()
    if not chain:
        raise TreeValidationError("representative ancestry is unavailable")
    if len({int(item["id"]) for item in chain}) != len(chain):
        raise TreeValidationError("existing representative ancestry contains a cycle")
    if len(chain) == 4:
        raise TreeValidationError("existing representative depth exceeds the supported tree")
    return len(chain)


def _subtree_ids(conn: sqlite3.Connection, rep_id: int) -> list[int]:
    rows = conn.execute(
        """
        WITH RECURSIVE subtree(id) AS (
            SELECT id FROM representatives WHERE id=?
            UNION
            SELECT r.id FROM representatives r JOIN subtree s ON r.parent_rep_id=s.id
        )
        SELECT id FROM subtree ORDER BY id
        """,
        (rep_id,),
    ).fetchall()
    return [int(row["id"]) for row in rows]


def _subtree_height(conn: sqlite3.Connection, rep_id: int) -> int:
    rows = conn.execute(
        """
        WITH RECURSIVE descendants(id,depth,path) AS (
            SELECT id,1,printf('/%d/',id)
            FROM representatives WHERE parent_rep_id=?
            UNION ALL
            SELECT r.id,d.depth+1,d.path||r.id||'/'
            FROM representatives r JOIN descendants d ON r.parent_rep_id=d.id
            WHERE d.depth<4 AND instr(d.path,printf('/%d/',r.id))=0
        )
        SELECT COALESCE(MAX(depth),0) AS height FROM descendants
        """,
        (rep_id,),
    ).fetchone()
    return int(rows["height"])


def _financial_state(conn: sqlite3.Connection, rep_id: int) -> dict:
    from rep_obligations import financial_state
    return financial_state(conn, rep_id)


def active_children(conn, parent_id, child_id=None):
    """The exact quota counter shared by validation and presentation."""
    count_sql = (
        "SELECT COUNT(*) FROM representatives WHERE parent_rep_id=? "
        "AND is_active=1 AND deleted_at IS NULL AND rep_code<>'root_admin_rep'"
    )
    params: tuple[int, ...] = (parent_id,)
    if child_id is not None:
        count_sql += " AND id<>?"
        params += (child_id,)
    return int(conn.execute(count_sql, params).fetchone()[0])


def validate_parent_change(
    conn: sqlite3.Connection,
    parent_rep_id: int | None,
    child_rep_id: int | None = None,
) -> dict:
    """Validate a proposed parent (None is the virtual root) and its full subtree."""
    child_id = None if child_rep_id is None else _positive_id(child_rep_id, "child_rep_id")
    parent_id = None if parent_rep_id is None else _positive_id(parent_rep_id, "parent_rep_id")

    child = None
    if child_id is not None:
        child = _rep_row(conn, child_id)
        if child is None:
            raise TreeValidationError("child representative does not exist")

    parent = None
    if parent_id is not None:
        parent = _rep_row(conn, parent_id)
        if parent is None:
            raise TreeValidationError("parent representative does not exist")
        if str(parent["rep_code"]) == "root_admin_rep":
            parent_id = None
            parent = None
        elif not bool(parent["is_active"]) or parent["deleted_at"] is not None:
            raise TreeValidationError("inactive or deleted representatives cannot receive children")

    if child_id is not None and parent_id == child_id:
        raise TreeValidationError("a representative cannot be its own parent")

    if child_id is not None and parent_id is not None:
        descendants = set(_subtree_ids(conn, child_id))
        if parent_id in descendants:
            raise TreeValidationError("reparenting would create a cycle")

    parent_depth = 0 if parent_id is None else _depth(conn, parent_id)
    subtree_height = 0 if child_id is None else _subtree_height(conn, child_id)
    proposed_child_depth = parent_depth + 1
    if proposed_child_depth > MAX_REP_DEPTH or proposed_child_depth + subtree_height > MAX_REP_DEPTH:
        raise TreeValidationError("representative depth would exceed the approved three levels")

    if parent is not None and (child is None or child["parent_rep_id"] != parent_id):
        if not bool(parent["can_create_sub_reps"]):
            raise TreeValidationError("parent is not allowed to create sub-representatives")
        quota = int(parent["max_sub_reps"] or 0)
        if quota <= 0:
            raise RepQuotaExceeded("max_sub_reps=0 forbids creating children")
        current = active_children(conn, parent_id, child_id)
        if current >= quota:
            raise RepQuotaExceeded("parent has reached max_sub_reps")

    if child is not None and parent_id != (
        None if child["parent_rep_id"] is None else int(child["parent_rep_id"])
    ):
        financial = _financial_state(conn, child_id)
        if financial["requires_reconciliation"]:
            raise ReparentBlocked(
                "reparenting is blocked until edge debt, active holds and unknown operations are resolved"
            )

    return {
        "parent_rep_id": parent_id,
        "child_rep_id": child_id,
        "depth": proposed_child_depth,
        "subtree_height": subtree_height,
        "max_depth": MAX_REP_DEPTH,
    }


def create_sub_rep(
    ctx,
    parent_rep_id: int | None,
    *,
    rep_code: str,
    name: str,
    telegram_id: int,
    billing_mode: str = "credit",
    can_create_sub_reps: bool = False,
    max_sub_reps: int = 0,
    credit_limit_toman: int = 0,
    tier: str = "normal",
    now: int | None = None,
    conn=None,
) -> dict:
    """Create one child representative and its financial edge atomically."""
    actor = _actor(ctx)
    if actor["blocked"] and not actor["root"]:
        raise PermissionError("blocked actors cannot create representatives")
    parent_id = None if parent_rep_id is None else _positive_id(parent_rep_id, "parent_rep_id")
    if not actor["root"]:
        if parent_id is None or actor["rep_id"] is None or int(actor["rep_id"]) != parent_id:
            raise PermissionError("a representative may create children only under its own identity")
    code = str(rep_code).strip()
    title = str(name).strip()
    if not code or code == "root_admin_rep" or not title:
        raise ValueError("rep_code and name must be non-empty; root_admin_rep is reserved")
    telegram = _positive_id(telegram_id, "telegram_id")
    if telegram == int(getattr(config,"ADMIN_TELEGRAM_ID",0) or 0):
        raise TreeValidationError("root Telegram identity is reserved")
    mode = str(billing_mode).strip().lower()
    if mode == "parent_shared":
        raise TreeValidationError("parent_shared billing is not supported")
    if mode not in _ALLOWED_BILLING_MODES:
        raise ValueError("billing_mode must be credit or prepaid_wallet")
    if isinstance(max_sub_reps, bool) or not isinstance(max_sub_reps, int) or max_sub_reps < 0:
        raise ValueError("max_sub_reps must be a non-negative integer; zero means forbidden")
    if isinstance(credit_limit_toman, bool) or not isinstance(credit_limit_toman, int) or credit_limit_toman < 0:
        raise ValueError("credit_limit_toman must be a non-negative integer")
    if not isinstance(can_create_sub_reps, bool):
        raise TypeError("can_create_sub_reps must be boolean")
    if not actor["root"] and (can_create_sub_reps or max_sub_reps):
        raise RootApprovalRequired("فقط مدیر کل می‌تواند مجوز ساخت زیرنماینده بدهد.")
    if can_create_sub_reps and not max_sub_reps:
        raise RepQuotaExceeded("برای اعطای مجوز، سقف مثبت وارد کنید.")
    timestamp = _timestamp(now)

    with _connection(conn) as conn:
        with _atomic(conn):
            _require_parent(conn, actor, parent_id)
            checked = validate_parent_change(conn, parent_id)
            if parent_id and checked["parent_rep_id"] is None:
                raise TreeValidationError("برای زیرنماینده یک والد واقعی انتخاب کنید.")
            if not actor["root"] and not conn.execute(
                    "SELECT 1 FROM bot_users WHERE telegram_id=? AND assigned_rep_id=? AND is_blocked=0 "
                    "AND registration_status='approved'", (telegram, parent_id)).fetchone():
                raise PermissionError("فقط مشتری تأییدشده و مستقیم خودتان را انتخاب کنید.")
            if conn.execute("SELECT 1 FROM representatives WHERE telegram_id=?",(telegram,)).fetchone():
                raise TreeValidationError("Telegram identity already belongs to a representative")
            normalized_parent = checked["parent_rep_id"]
            cursor = conn.execute(
                """
                INSERT INTO representatives(
                    rep_code,name,telegram_id,scope_filter,balance_toman,credit_limit_toman,
                    is_active,parent_rep_id,tier,billing_mode,can_create_sub_reps,max_sub_reps
                ) VALUES(?,?,?,?,0,?,1,?,?,?,?,?)
                """,
                (
                    code, title, telegram, "", credit_limit_toman,
                    normalized_parent, str(tier).strip(), mode,
                    int(can_create_sub_reps), max_sub_reps,
                ),
            )
            child_id = int(cursor.lastrowid)
            from rep_obligations import financial_state
            if financial_state(conn, child_id, first_identity=True)["requires_reconciliation"]:
                raise ReparentBlocked("تعهد باز است. ابتدا مانده و صف تطبیق را بررسی کنید.")
            parent_key = "root" if normalized_parent is None else f"rep:{normalized_parent}"
            edge_cursor = conn.execute(
                """
                INSERT INTO rep_edges(
                    parent_key,child_rep_id,billing_mode,debt_toman,
                    credit_limit_toman,active,started_at,ended_at
                ) VALUES(?,?,?,0,?,1,?,NULL)
                """,
                (parent_key, child_id, mode, credit_limit_toman, timestamp),
            )
            conn.execute("UPDATE bot_users SET role='rep',registration_status='approved' WHERE telegram_id=?",(telegram,))
            _audit(conn,child_id,actor["id"],"representative_created",{"parent_rep_id":normalized_parent,"edge_id":edge_cursor.lastrowid,"max_sub_reps":max_sub_reps,"can_create_sub_reps":can_create_sub_reps})
            return {
                "rep_id": child_id,
                "rep_code": code,
                "parent_rep_id": normalized_parent,
                "parent_key": parent_key,
                "depth": checked["depth"],
                "edge_id": int(edge_cursor.lastrowid),
                "billing_mode": mode,
                "is_active": True,
            }


def link_rep_edge(conn, rep_id, parent_rep_id, *, billing_mode="credit", credit_limit_toman=0, now=None):
    with _atomic(conn):
        return _link_rep_edge(conn, rep_id, parent_rep_id, billing_mode=billing_mode,
                              credit_limit_toman=credit_limit_toman, now=now)


def _link_rep_edge(
    conn: sqlite3.Connection,
    rep_id: int,
    parent_rep_id: int | None,
    *,
    billing_mode: str = "credit",
    credit_limit_toman: int = 0,
    now: int | None = None,
    first_identity: bool = False,
) -> dict:
    """Point a representative's single active financial edge at its real parent.

    ``pricing_service._rep_cost`` resolves a representative's cost from its one
    active ``rep_edges`` row and refuses the entire price chain when that row is
    missing or names a different parent (``representative must have exactly one
    active parent edge``). A promotion that only wrote
    ``representatives.parent_rep_id`` therefore produced a representative whose
    every later purchase, renewal and quote failed — that is ``BUG-TIER-001``.

    The write is idempotent: replaying it with the same parent changes nothing and
    returns ``changed: False``. It must run inside the caller's transaction so the
    representative row, its edge and the base role commit or roll back together.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    exact_id = _positive_id(rep_id, "rep_id")
    parent_id = None if parent_rep_id is None else _positive_id(parent_rep_id, "parent_rep_id")
    mode = str(billing_mode).strip().lower()
    if mode not in _ALLOWED_BILLING_MODES:
        raise ValueError("billing_mode must be credit or prepaid_wallet")
    if isinstance(credit_limit_toman, bool) or not isinstance(credit_limit_toman, int) \
            or credit_limit_toman < 0:
        raise ValueError("credit_limit_toman must be a non-negative integer")
    timestamp = _timestamp(now)

    rep = _rep_row(conn, exact_id)
    if rep is None:
        raise TreeValidationError("representative does not exist")
    if str(rep["rep_code"]) == "root_admin_rep":
        raise TreeValidationError("root_admin_rep is the virtual root and owns no parent edge")

    if parent_id is not None:
        if parent_id == exact_id:
            raise TreeValidationError("a representative cannot be its own parent")
        parent = _rep_row(conn, parent_id)
        if parent is None:
            raise TreeValidationError("parent representative does not exist")
        if str(parent["rep_code"]) == "root_admin_rep":
            # The virtual root is represented by the literal key ``root``, exactly
            # as ``validate_parent_change`` normalises it.
            parent_id = None
        elif not bool(parent["is_active"]) or parent["deleted_at"] is not None:
            raise TreeValidationError("inactive or deleted representatives cannot receive children")
        elif parent_id in set(_subtree_ids(conn, exact_id)):
            raise TreeValidationError("linking this parent would create a cycle")
        elif _depth(conn, parent_id) + 1 > MAX_REP_DEPTH:
            raise TreeValidationError("representative depth would exceed the approved three levels")

    checked = validate_parent_change(conn, parent_id, exact_id)
    parent_id = checked["parent_rep_id"]
    parent_key = "root" if parent_id is None else f"rep:{parent_id}"
    existing = conn.execute(
        "SELECT id,parent_key FROM rep_edges WHERE child_rep_id=? AND active=1 ORDER BY id",
        (exact_id,),
    ).fetchall()
    if len(existing) > 1:
        raise TreeValidationError("representative has more than one active parent edge")

    if existing:
        edge_id = int(existing[0]["id"])
        changed = str(existing[0]["parent_key"]) != parent_key
        policy_changed = conn.execute(
            "SELECT billing_mode FROM rep_edges WHERE id=?", (edge_id,)).fetchone()[0] != mode
        if changed or policy_changed:
            if _financial_state(conn, exact_id)["requires_reconciliation"]:
                raise ReparentBlocked("edge change requires reconciliation of all subtree obligations")
        _check_credit_limit(conn, edge_id, mode, credit_limit_toman)
        conn.execute("UPDATE representatives SET parent_rep_id=?,billing_mode=?,credit_limit_toman=? WHERE id=?",
                     (parent_id,mode,credit_limit_toman,exact_id))
        conn.execute("UPDATE rep_edges SET parent_key=?,billing_mode=?,credit_limit_toman=? WHERE id=?",
                     (parent_key, mode, credit_limit_toman, edge_id))
        return {"edge_id": edge_id, "parent_key": parent_key,
                "created": False, "changed": changed}

    from rep_obligations import financial_state
    if financial_state(conn, exact_id, first_identity=first_identity)["requires_reconciliation"]:
        raise ReparentBlocked("a missing edge cannot be recreated over unresolved financial history")
    conn.execute("UPDATE representatives SET parent_rep_id=?,billing_mode=?,credit_limit_toman=? WHERE id=?",
                 (parent_id,mode,credit_limit_toman,exact_id))
    cursor = conn.execute(
        """
        INSERT INTO rep_edges(
            parent_key,child_rep_id,billing_mode,debt_toman,credit_limit_toman,
            active,started_at,ended_at
        ) VALUES(?,?,?,0,?,1,?,NULL)
        """,
        (parent_key, exact_id, mode, credit_limit_toman, timestamp),
    )
    return {"edge_id": int(cursor.lastrowid), "parent_key": parent_key,
            "created": True, "changed": True}


def _check_credit_limit(conn, edge_id, mode, limit):
    from financial_service import _edge_debt, _active_holds
    debt = _edge_debt(conn, edge_id)
    cached = int(conn.execute("SELECT debt_toman FROM rep_edges WHERE id=?", (edge_id,)).fetchone()[0])
    if cached != debt:
        raise ReparentBlocked("edge projection differs from ledger; reconcile before changing credit")
    if mode == "credit" and limit > 0 and limit < max(debt,0) + _active_holds(conn,f"edge:{edge_id}"):
        raise ReparentBlocked("credit limit cannot invalidate existing debt and reservations")


def update_credit_limit(ctx, rep_id, limit, *, conn=None):
    actor = _actor(ctx)
    if type(limit) is not int or limit < 0:
        raise ValueError("credit limit must be a non-negative integer")
    with _connection(conn) as conn, _atomic(conn):
        rep = _rep_row(conn, _positive_id(rep_id,"rep_id"))
        if rep is None or rep["deleted_at"] is not None:
            raise TreeValidationError("representative is unavailable")
        _require_parent(conn,actor,rep["parent_rep_id"])
        edges = conn.execute("SELECT id,parent_key,billing_mode FROM rep_edges WHERE child_rep_id=? AND active=1",(rep_id,)).fetchall()
        expected = "root" if rep["parent_rep_id"] is None else f"rep:{rep['parent_rep_id']}"
        if len(edges)!=1 or edges[0][1]!=expected:
            raise TreeValidationError("representative does not have one matching active parent edge")
        edge_id = int(edges[0][0])
        _check_credit_limit(conn,edge_id,edges[0][2],limit)
        conn.execute("UPDATE rep_edges SET credit_limit_toman=? WHERE id=?",(limit,edge_id))
        conn.execute("UPDATE representatives SET credit_limit_toman=? WHERE id=?",(limit,rep_id))
        _audit(conn,rep_id,actor["id"],"representative_credit_limit_changed",{"edge_id":edge_id,"credit_limit_toman":limit})
        return {"rep_id":rep_id,"edge_id":edge_id,"credit_limit_toman":limit}


def promote_actor(
    ctx, telegram_id: int, *, rep_code: str, name: str,
    parent_rep_id: int | None = None, scope_filter: str = "",
    tier: str | None = None, billing_mode: str | None = None,
    credit_limit_toman: int | None = None, now: int | None = None,
    group_id: int | None = None, topic_id: int | None = None, create_only=False,
    conn=None,
) -> dict:
    """Create or change a representative with its edge and audit in one write lock."""
    actor = _actor(ctx)
    telegram = _positive_id(telegram_id, "telegram_id")
    parent_id = None if parent_rep_id is None else _positive_id(parent_rep_id, "parent_rep_id")
    if telegram == int(getattr(config,"ADMIN_TELEGRAM_ID",0) or 0):
        raise TreeValidationError("root Telegram identity is reserved")
    code, title = str(rep_code).strip(), str(name).strip()
    if not code or code == "root_admin_rep" or not title:
        raise ValueError("rep_code and name must be non-empty; root_admin_rep is reserved")
    timestamp = _timestamp(now)
    with _connection(conn) as conn, _atomic(conn):
        _require_parent(conn, actor, parent_id)
        matches = conn.execute("SELECT * FROM representatives WHERE telegram_id=? ORDER BY id", (telegram,)).fetchall()
        if len(matches) > 1:
            raise TreeValidationError("representative Telegram identity is ambiguous")
        existing = matches[0] if matches else None
        if create_only and existing:
            raise TreeValidationError("این کاربر قبلاً نماینده شده است.")
        if create_only and not conn.execute(
                "SELECT 1 FROM bot_users WHERE telegram_id=? AND is_blocked=0 AND registration_status='approved'",
                (telegram,)).fetchone():
            raise TreeValidationError("مشتری فعال و تأییدشده لازم است.")
        if create_only and not actor["root"] and not conn.execute(
                "SELECT 1 FROM bot_users WHERE telegram_id=? AND assigned_rep_id=? AND is_blocked=0",
                (telegram, parent_id)).fetchone():
            raise PermissionError("انتساب مشتری تغییر کرده است.")
        if existing and (existing["deleted_at"] is not None or not existing["is_active"]
                         or existing["rep_code"] == "root_admin_rep"):
            raise TreeValidationError("representative is archived or reserved")
        if existing and not actor["root"] and existing["parent_rep_id"] != parent_id:
            raise RootApprovalRequired("only root may move an existing representative")
        selected_tier = str(tier if tier is not None else existing["tier"] if existing else "normal").strip().lower()
        mode = str(billing_mode if billing_mode is not None else existing["billing_mode"] if existing else "credit").lower()
        limit = credit_limit_toman if credit_limit_toman is not None else int(existing["credit_limit_toman"] or 0) if existing else 0
        if mode not in _ALLOWED_BILLING_MODES or type(limit) is not int or limit < 0:
            raise TreeValidationError("invalid billing mode or credit limit")
        rep_id = int(existing["id"]) if existing else None
        checked = validate_parent_change(conn, parent_id, rep_id)
        if parent_id and checked["parent_rep_id"] is None:
            raise TreeValidationError("والد مجاز را انتخاب کنید.")
        parent_id = checked["parent_rep_id"]
        if existing:
            conn.execute("UPDATE representatives SET name=?,scope_filter=?,tier=? WHERE id=?",
                         (title,str(scope_filter or ""),selected_tier,rep_id))
        else:
            cursor = conn.execute(
                "INSERT INTO representatives(rep_code,name,telegram_id,scope_filter,balance_toman,credit_limit_toman,"
                "is_active,parent_rep_id,tier,billing_mode,can_create_sub_reps,max_sub_reps) VALUES(?,?,?,?,0,?,1,?,?,?,0,0)",
                (code,title,telegram,str(scope_filter or ""),limit,parent_id,selected_tier,mode))
            rep_id = int(cursor.lastrowid)
        edge = _link_rep_edge(conn,rep_id,parent_id,billing_mode=mode,credit_limit_toman=limit,
                              now=timestamp,first_identity=existing is None)
        conn.execute("UPDATE representatives SET billing_mode=?,credit_limit_toman=? WHERE id=?",(mode,limit,rep_id))
        for field,value in (("group_id",group_id),("topic_id",topic_id)):
            if value is not None:
                conn.execute(f"UPDATE representatives SET {field}=? WHERE id=?", (int(value),rep_id))
        conn.execute("UPDATE bot_users SET role='rep',registration_status='approved' WHERE telegram_id=?",(telegram,))
        _audit(conn,rep_id,actor["id"],"representative_promoted",{"parent_rep_id":parent_id,"edge_id":edge["edge_id"],"created":existing is None})
        return {"rep_id":rep_id,"created":existing is None,"parent_rep_id":parent_id,
                "parent_key":edge["parent_key"],"edge_id":edge["edge_id"],"edge_created":edge["created"],
                "edge_changed":edge["changed"],"tier":selected_tier,"billing_mode":mode}


def _audit(conn, rep_id: int, actor_id: int, action: str, details: dict) -> None:
    conn.execute(
        "INSERT INTO audit_logs(rep_id,action,actor_id,actor_name,details_json,result_status) "
        "VALUES(?,?,?,?,?,'success')",
        (
            rep_id, action, actor_id, "hisystem",
            json.dumps(details, ensure_ascii=False, sort_keys=True),
        ),
    )


def archive_record(conn, rep_id, actor_id, timestamp):
    """Internal trusted writer shared with the legacy archive API; caller owns the lock."""
    if not conn.in_transaction:
        raise TreeValidationError("archive requires a write transaction")
    row = conn.execute("SELECT * FROM representatives WHERE id=?",(rep_id,)).fetchone()
    if row is None:
        return None
    if row["rep_code"] == "root_admin_rep":
        raise TreeValidationError("root identity cannot be soft-deleted")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(representatives)")}
    financial = _financial_state(conn,rep_id) if "parent_rep_id" in columns else {
        "legacy_debt_toman":int(row["balance_toman"] or 0),
        "requires_reconciliation":bool(row["balance_toman"])}
    children = int(conn.execute("SELECT COUNT(*) FROM representatives WHERE parent_rep_id=?",(rep_id,)).fetchone()[0]) if "parent_rep_id" in columns else 0
    has_edges = conn.execute("SELECT 1 FROM sqlite_master WHERE name='rep_edges' AND type='table'").fetchone()
    edges = int(conn.execute("SELECT COUNT(*) FROM rep_edges WHERE child_rep_id=? AND active=1",(rep_id,)).fetchone()[0]) if has_edges else 0
    deleted = row["deleted_at"] if "deleted_at" in columns else None
    if "deleted_at" not in columns:
        database._ensure_column(conn,"representatives","deleted_at","INTEGER")
    timestamp = int(deleted) if deleted is not None else timestamp
    conn.execute("UPDATE representatives SET is_active=0,deleted_at=? WHERE id=?",(timestamp,rep_id))
    details = {"deleted_at":timestamp,"preserved_children":children,"preserved_active_edges":edges,"unresolved_financial":financial}
    if deleted is None:
        database._insert_audit(conn.cursor(),rep_id,"","","representative_soft_deleted",actor_id,"Admin",details,"success")
    return {"rep_id":rep_id,"is_active":False,"deleted_at":timestamp,"blocked_new_operations":True,
            "preserved_children":children,"preserved_active_edges":edges,"unresolved_financial":financial}


def soft_delete_rep(ctx, rep_id: int, *, now: int | None = None, conn=None) -> dict:
    actor = _actor(ctx)
    _require_root(actor)
    exact_id = _positive_id(rep_id,"rep_id")
    with _connection(conn) as conn, _atomic(conn):
        result = archive_record(conn,exact_id,actor["id"],_timestamp(now))
        if result is None:
            raise TreeValidationError("representative does not exist")
        database._disable_rep_bots(conn.cursor(),exact_id)
        return result


def set_actor_tier(ctx, rep_id: int, tier_code: str, *, now: int | None = None):
    """Legacy entry now previews only; assignment requires the bound confirmation."""
    _require_root(_actor(ctx))
    from tier_assignment import preview
    return preview(ctx, _positive_id(rep_id, "rep_id"), str(tier_code).strip().lower(), now=now)
