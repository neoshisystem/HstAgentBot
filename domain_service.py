"""Verified representative domain lifecycle for subscription links.

DNS/TLS work is deliberately completed before the short SQLite state transition.
All external resolvers and probes are injectable so tests remain offline.
"""
from __future__ import annotations

import ipaddress
import os
import secrets
import socket
import sqlite3
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from confirmation_service import consume_confirmation


class DomainError(RuntimeError):
    """A domain cannot be registered, verified, or routed safely."""


class DomainPermissionError(DomainError):
    """The actor does not own the representative domain."""


class DomainProofError(DomainError):
    """Ownership, destination, or TLS proof is incomplete."""


@dataclass(frozen=True)
class DomainResult:
    domain_id: int
    rep_id: int
    hostname: str
    challenge: str
    status: str
    verified_at: int | None = None
    tls_checked_at: int | None = None


def normalize_hostname(value: str) -> str:
    if not isinstance(value, str):
        raise DomainError("hostname must be text")
    raw = value.strip().rstrip(".")
    if not raw or raw != value.strip() or any(ch in raw for ch in "/:@?#[]\\"):
        raise DomainError("hostname must not contain a URL, path, port, or credentials")
    try:
        host = raw.encode("idna").decode("ascii").lower()
        ipaddress.ip_address(host)
    except ValueError:
        pass
    except UnicodeError:
        raise DomainError("hostname is not valid IDNA") from None
    else:
        raise DomainError("IP addresses are not valid hostnames")
    if len(host) > 253 or not all(
        label and len(label) <= 63 and label[0].isalnum() and label[-1].isalnum()
        and all(ch.isalnum() or ch == "-" for ch in label)
        for label in host.split(".")
    ):
        raise DomainError("hostname is not a valid DNS name")
    if "." not in host or host in {"localhost", "local"} or host.endswith(".localhost"):
        raise DomainError("local hostnames are not allowed")
    return host


def _actor(conn: sqlite3.Connection, actor_tg_id: int, rep_id: int):
    row = conn.execute(
        "SELECT id,telegram_id,is_active,deleted_at FROM representatives WHERE id=?",
        (int(rep_id),),
    ).fetchone()
    if row is None or row["deleted_at"] is not None or not bool(row["is_active"]):
        raise DomainPermissionError("representative is unavailable")
    root_id = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
    if root_id and int(actor_tg_id) == root_id:
        return row
    if int(row["telegram_id"] or 0) != int(actor_tg_id):
        raise DomainPermissionError("actor does not own this representative domain")
    return row


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


_DOMAIN_COLUMNS = {
    "role": "TEXT NOT NULL DEFAULT 'subscription' CHECK(role IN('subscription','node'))",
    "panel_id": "INTEGER REFERENCES panels(id)",
    "is_primary": "INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN(0,1))",
    "proof_revision": "INTEGER NOT NULL DEFAULT 0",
    "proof_json": "TEXT",
}
_DOMAIN_INDEXES = {
    "ux_active_rep_domain": "ON sub_domains(rep_id,role) WHERE status='active'",
    "ux_primary_rep_domain": "ON sub_domains(rep_id,role) WHERE is_primary=1",
}


def _domain_schema_upgrade(conn):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='sub_domains'"
    ).fetchone()
    if row is None:
        return None
    columns = {column[1] for column in conn.execute("PRAGMA table_info(sub_domains)")}
    indexes = {index[1] for index in conn.execute("PRAGMA index_list(sub_domains)")}
    rebuild = "'drain'" not in (row[0] or "").lower()
    scoped = all([r[2] for r in conn.execute(f"PRAGMA index_info({name})")] == ["rep_id", "role"] for name in _DOMAIN_INDEXES)
    if rebuild or _DOMAIN_COLUMNS.keys() - columns or _DOMAIN_INDEXES.keys() - indexes or not scoped:
        return rebuild, columns
    return None


@contextmanager
def _domain_schema_transaction(conn):
    if not conn.in_transaction:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield
        return
    conn.execute("SAVEPOINT domain_schema_upgrade")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT domain_schema_upgrade")
        raise
    finally:
        conn.execute("RELEASE SAVEPOINT domain_schema_upgrade")


def ensure_domain_columns(conn: sqlite3.Connection) -> None:
    """Upgrade migration 014 atomically, preserving an enclosing transaction."""
    if _domain_schema_upgrade(conn) is None:
        return
    with _domain_schema_transaction(conn):
        # A different connection may have upgraded the schema while we waited.
        upgrade = _domain_schema_upgrade(conn)
        if upgrade is None:
            return
        rebuild, columns = upgrade
        if rebuild:
            _rebuild_domains(conn, columns)
        else:
            for name, definition in _DOMAIN_COLUMNS.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE sub_domains ADD COLUMN {name} {definition}")
        for name, definition in _DOMAIN_INDEXES.items():
            conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.execute(f"CREATE UNIQUE INDEX {name} {definition}")


def _rebuild_domains(conn, columns):
    """Replace the old status CHECK while retaining data from partial upgrades."""
    conn.execute(
        "CREATE TABLE sub_domains_rebuild ("
        " domain_id INTEGER PRIMARY KEY,"
        " rep_id INTEGER NOT NULL REFERENCES representatives(id),"
        " hostname TEXT NOT NULL UNIQUE COLLATE NOCASE,"
        " challenge TEXT NOT NULL,"
        " status TEXT NOT NULL CHECK(status IN('pending','verified','active','drain','disabled')),"
        " role TEXT NOT NULL DEFAULT 'subscription' CHECK(role IN('subscription','node')),"
        " panel_id INTEGER REFERENCES panels(id),"
        " is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN(0,1)),"
        " proof_revision INTEGER NOT NULL DEFAULT 0, proof_json TEXT,"
        " verified_at INTEGER, tls_checked_at INTEGER, created_at INTEGER NOT NULL)"
    )
    copied = ["domain_id", "rep_id", "hostname", "challenge", "status",
              "verified_at", "tls_checked_at", "created_at"]
    copied.extend(name for name in _DOMAIN_COLUMNS if name in columns)
    column_list = ",".join(copied)
    conn.execute(
        f"INSERT INTO sub_domains_rebuild({column_list}) SELECT {column_list} FROM sub_domains"
    )
    conn.execute("DROP TABLE sub_domains")
    conn.execute("ALTER TABLE sub_domains_rebuild RENAME TO sub_domains")


def register_domain(
    conn: sqlite3.Connection, actor_tg_id: int, rep_id: int, hostname: str,
    *, now: int | None = None, challenge: str | None = None,
    role: str = "subscription", panel_id: int | None = None, is_primary: bool = False,
) -> DomainResult:
    """Create a pending domain and return its random TXT ownership challenge.

    ``role`` is ``subscription`` (a subscription-gateway host) or ``node`` (a
    node/panel-connect host). ``is_primary`` promotes the new domain to the
    representative's primary host, demoting any previous primary in the same
    transaction so the partial unique index never conflicts.
    """
    selected = normalize_hostname(hostname)
    selected_role = str(role or "subscription").strip().lower()
    if selected_role not in {"subscription", "node"}:
        raise DomainError("domain role must be subscription or node")
    if panel_id is not None:
        panel_id = int(panel_id)
        if panel_id <= 0:
            raise DomainError("panel_id must be a positive integer")
    timestamp = int(time.time()) if now is None else int(now)
    ensure_domain_columns(conn)
    with conn:
        rep = _actor(conn, actor_tg_id, rep_id)
        require_panel_permission(conn, int(rep["id"]), panel_id)
        if selected_role == "node" and panel_id is None:
            raise DomainPermissionError("node domain requires an explicitly authorized panel")
        nonce = challenge or secrets.token_urlsafe(32)
        if not isinstance(nonce, str) or not 32 <= len(nonce) <= 128:
            raise DomainError("domain challenge must contain 32..128 characters")
        if is_primary:
            conn.execute(
                "UPDATE sub_domains SET is_primary=0 WHERE rep_id=? AND role=? AND is_primary=1",
                (int(rep["id"]),selected_role),
            )
        try:
            cur = conn.execute(
                "INSERT INTO sub_domains(rep_id,hostname,challenge,status,role,panel_id,is_primary,created_at) "
                "VALUES(?,?,?,'pending',?,?,?,?)",
                (int(rep["id"]), selected, nonce, selected_role, panel_id,
                 1 if is_primary else 0, timestamp),
            )
        except sqlite3.IntegrityError:
            raise DomainError("hostname is already registered") from None
        return DomainResult(int(cur.lastrowid), int(rep["id"]), selected, nonce, "pending")


def _records(resolver, name: str, kind: str) -> list[str]:
    try:
        if callable(resolver):
            answer = resolver(name, kind)
        else:
            answer = resolver.resolve(name, kind, lifetime=4)
    except Exception:
        return []
    values = []
    for item in answer or ():
        if kind == "TXT" and hasattr(item, "strings"):
            value = b"".join(item.strings).decode("utf-8", "replace")
        elif kind == "TXT" and hasattr(item, "to_text"):
            value = str(item.to_text()).strip('"')
        elif kind == "CNAME" and hasattr(item, "target"):
            value = str(item.target)
        else:
            value = str(item)
        values.append(value.strip().strip('"') if kind == "TXT" else value.strip().rstrip(".").lower())
    return values


def _public_ips(values: Iterable[str]) -> set[str]:
    output = set()
    for value in values:
        try:
            ip = ipaddress.ip_address(value)
        except ValueError:
            raise DomainProofError("DNS destination contains an invalid address") from None
        if not ip.is_global:
            raise DomainProofError("DNS destination contains a non-public address")
        output.add(str(ip))
    return output


def _default_resolver(name: str, kind: str):
    import dns.resolver
    return dns.resolver.resolve(name, kind, lifetime=4)


def _tls_probe(hostname: str, addresses: set[str]) -> bool:
    context = ssl.create_default_context()
    last_error = None
    for address in sorted(addresses):
        try:
            with socket.create_connection((address, 443), timeout=4) as raw:
                with context.wrap_socket(raw, server_hostname=hostname) as tls:
                    cert = tls.getpeercert()
                    if cert and tls.version():
                        return True
        except (OSError, ssl.SSLError) as exc:
            last_error = exc
    if last_error:
        return False
    return False


def verify_domain(conn, domain_id, *, resolver=None, tls_probe=None, gateway_hosts=None, now=None, actor_tg_id=None):
    from domain_proofs import verify
    return verify(conn, domain_id, resolver=resolver, tls_probe=tls_probe, gateway_hosts=gateway_hosts, now=now, actor_tg_id=actor_tg_id)


def require_panel_permission(conn, rep_id, panel_id):
    _check_panel_permission(conn, rep_id, panel_id, account_scope=False)


def _check_panel_permission(conn, rep_id, panel_id, *, account_scope):
    """Return True only for an account restricted to the public panel's own base."""

    from eligibility_service import _rep_assignment
    owner=conn.execute("SELECT 1 FROM representatives WHERE id=? AND is_active=1 AND deleted_at IS NULL",(rep_id,)).fetchone()
    if owner is None:raise DomainPermissionError("representative is unavailable")
    if panel_id is None:return
    panel=conn.execute("SELECT access_type FROM panels WHERE id=? AND lifecycle='active'",(panel_id,)).fetchone()
    grant=conn.execute("SELECT effect FROM panel_rep_assignments WHERE panel_id=? AND rep_id=?",(panel_id,rep_id)).fetchone()
    denied,_=_rep_assignment(conn,panel_id,rep_id)
    if account_scope and panel is not None and panel[0] == "public" and grant is None and not denied:
        return True
    if panel is None or grant is None or grant[0]!='allow' or denied:
        raise DomainPermissionError("direct permission for this representative and panel is required")


def _require_owner(conn, actor_tg_id: int, rep_id: int):
    _actor(conn, actor_tg_id, rep_id)


def activate_domain(
    conn: sqlite3.Connection, actor_tg_id: int, domain_id: int, *,
    nonce: str, bot_id: int, now: int, tls_max_age: int = 86400,
) -> DomainResult:
    """Activate a freshly verified domain using an actor/bot-bound one-use nonce."""
    ensure_domain_columns(conn)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM sub_domains WHERE domain_id=?", (int(domain_id),)
        ).fetchone()
        timestamp = int(now)
        if row is None or row["status"] != "verified":
            raise DomainProofError("domain must have ownership and TLS proof before activation")
        if row["tls_checked_at"] is None or timestamp - int(row["tls_checked_at"]) > int(tls_max_age):
            raise DomainProofError("TLS proof is stale")
        _require_owner(conn, actor_tg_id, int(row["rep_id"]))
        from domain_proofs import validate
        validate(conn, row, timestamp, tls_max_age)
        consume_confirmation(
            conn, nonce=nonce, actor_tg_id=int(actor_tg_id), bot_id=int(bot_id),
            action="domain.activate", target_type="sub_domain", target_id=int(domain_id),
            expected_revision=int(row["proof_revision"]), now=timestamp,
        )
        changed = conn.execute(
            "UPDATE sub_domains SET status='active' "
            "WHERE domain_id=? AND status='verified'",
            (int(domain_id),),
        ).rowcount
        if changed != 1:
            raise DomainError("domain state changed during activation")
        # The panel this domain was registered for now serves its subscription
        # links from this host; writing it here is what makes the domain live.
        linked_panel = _row_value(row, "panel_id")
        if linked_panel is not None:
            sync_panel_sub_base_url(conn, int(linked_panel))
        return DomainResult(int(row["domain_id"]), int(row["rep_id"]), str(row["hostname"]),
                            str(row["challenge"]), "active", row["verified_at"], row["tls_checked_at"])


def disable_domain(
    conn: sqlite3.Connection, actor_tg_id: int, domain_id: int, *,
    nonce: str, bot_id: int, now: int,
) -> DomainResult:
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sub_domains WHERE domain_id=?", (int(domain_id),)).fetchone()
        if row is None or row["status"] != "active":
            raise DomainError("only an active domain can be disabled")
        _require_owner(conn, actor_tg_id, int(row["rep_id"]))
        consume_confirmation(
            conn, nonce=nonce, actor_tg_id=int(actor_tg_id), bot_id=int(bot_id),
            action="domain.disable", target_type="sub_domain", target_id=int(domain_id),
            expected_revision=int(row["tls_checked_at"]), now=int(now),
        )
        conn.execute("UPDATE sub_domains SET status='disabled' WHERE domain_id=? AND status='active'",
                     (int(domain_id),))
        linked_panel = _row_value(row, "panel_id")
        if linked_panel is not None:
            _release_panel_host(conn, int(linked_panel), str(row["hostname"]))
            sync_panel_sub_base_url(conn, int(linked_panel))
        return DomainResult(int(row["domain_id"]), int(row["rep_id"]), str(row["hostname"]),
                            str(row["challenge"]), "disabled", row["verified_at"], row["tls_checked_at"])


_LIVE_STATUSES = ("active", "drain", "disabled")


def set_domain_status(
    conn: sqlite3.Connection, actor_tg_id: int, domain_id: int, *, status: str,
) -> DomainResult:
    """Move a live domain between active, drain and disabled.

    Mirrors ``disable_domain``: the ownership check runs inside a short
    ``BEGIN IMMEDIATE`` transaction and a compare-and-swap on the prior status
    raises ``DomainError`` when a concurrent writer already changed the row.
    """
    target = str(status or "").strip().lower()
    if target not in _LIVE_STATUSES:
        raise DomainError("domain status must be active, drain or disabled")
    if target == "active":
        raise DomainProofError("fresh proof and one-use activation confirmation required")
    ensure_domain_columns(conn)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sub_domains WHERE domain_id=?", (int(domain_id),)).fetchone()
        if row is None:
            raise DomainError("domain does not exist")
        current = str(row["status"])
        if current not in _LIVE_STATUSES:
            raise DomainError("only a live (active/drain/disabled) domain can change state")
        _require_owner(conn, actor_tg_id, int(row["rep_id"]))
        if current == target:
            raise DomainError("domain already has this status")
        changed = conn.execute(
            "UPDATE sub_domains SET status=? WHERE domain_id=? AND status=?",
            (target, int(domain_id), current),
        ).rowcount
        if changed != 1:
            raise DomainError("domain state changed during update")
        linked_panel = _row_value(row, "panel_id")
        if linked_panel is not None:
            if target != "active":
                _release_panel_host(conn, int(linked_panel), str(row["hostname"]))
            sync_panel_sub_base_url(conn, int(linked_panel))
        return DomainResult(int(row["domain_id"]), int(row["rep_id"]), str(row["hostname"]),
                            str(row["challenge"]), target, row["verified_at"], row["tls_checked_at"])


def delete_domain(
    conn: sqlite3.Connection, actor_tg_id: int, domain_id: int,
) -> DomainResult:
    """Hard-delete a domain after an ownership check.

    ``sub_domains`` has no ``deleted_at`` column and its ``status`` CHECK does
    not admit a tombstone value, so a soft delete is not representable; the row
    is removed. The delete follows ``disable_domain``: ownership via
    ``_require_owner``, a short ``BEGIN IMMEDIATE`` transaction, and a
    compare-and-swap on the prior status that raises ``DomainError`` on a lost
    concurrent update.
    """
    ensure_domain_columns(conn)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sub_domains WHERE domain_id=?", (int(domain_id),)).fetchone()
        if row is None:
            raise DomainError("domain does not exist")
        _require_owner(conn, actor_tg_id, int(row["rep_id"]))
        changed = conn.execute(
            "DELETE FROM sub_domains WHERE domain_id=? AND status=?",
            (int(domain_id), str(row["status"])),
        ).rowcount
        if changed != 1:
            raise DomainError("domain state changed during deletion")
        linked_panel = _row_value(row, "panel_id")
        if linked_panel is not None:
            _release_panel_host(conn, int(linked_panel), str(row["hostname"]))
            sync_panel_sub_base_url(conn, int(linked_panel))
        return DomainResult(int(row["domain_id"]), int(row["rep_id"]), str(row["hostname"]),
                            str(row["challenge"]), "deleted", row["verified_at"], row["tls_checked_at"])


# --------------------------------------------------------------------------- #
# Domain -> panel subscription link
#
# ``sub_manager`` builds a subscription URL from ``panels.sub_base_url``, but
# nothing connected a verified subscription domain to that column: an operator who
# registered and activated a domain for a panel still had to type the same host
# into the panel's own field, and the two could drift apart. The resolver below is
# the single place that decides which host a panel's subscription links use, and
# the sync writes that decision back into the column ``sub_manager`` already reads.
# --------------------------------------------------------------------------- #

def panel_subscription_base(
    conn: sqlite3.Connection, panel_id: Any, *, panel_row: Any = None, rep_id: int | None = None, account_scope: bool = False,
) -> str:
    """The subscription base URL for one panel.

    Resolution order, highest priority first:

    1. the panel's active primary ``subscription`` domain;
    2. any other active ``subscription`` domain bound to the same panel;
    3. ``panels.sub_base_url`` as the operator typed it;
    4. ``config.SUB_DOMAIN`` as the installation-wide fallback.

    An empty string means no host is configured anywhere, which the callers render
    as «دامنهٔ اشتراک تنظیم نشده» rather than as a broken link.
    """
    if isinstance(panel_id, bool):
        raise DomainError("panel_id must be a positive integer")
    try:
        selected = int(panel_id)
    except (TypeError, ValueError) as exc:
        raise DomainError("panel_id must be a positive integer") from exc
    if selected <= 0:
        raise DomainError("panel_id must be a positive integer")
    public_only = rep_id is not None and _check_panel_permission(
        conn, rep_id, selected, account_scope=account_scope)
    if public_only:
        # A public sale grants neither a branded domain nor an installation-wide fallback.
        panel_row = None
        if not _table_exists(conn, "sub_domains"):
            return ""
    if _table_exists(conn, "sub_domains"):
        ensure_domain_columns(conn)
        row = conn.execute(
            "SELECT hostname FROM sub_domains "
            "WHERE panel_id=? AND status='active' AND role='subscription' AND (?=0 OR rep_id=?) "
            "ORDER BY is_primary DESC, domain_id LIMIT 1",
            (selected,int(account_scope or rep_id is not None),rep_id),
        ).fetchone()
        if row is not None:
            host = str(row[0] or "").strip()
            if host:
                return "" if public_only else f"https://{host}"
    panel = panel_row
    if panel is None:
        panel = conn.execute(
            "SELECT sub_base_url FROM panels WHERE id=?", (selected,)).fetchone()
    if panel is not None:
        stored = str(
            panel["sub_base_url"] if hasattr(panel, "keys") else panel[0] or ""
        ).strip()
        if stored:
            from urllib.parse import urlsplit
            if _table_exists(conn,"sub_domains"):
                hostname = urlsplit(stored).hostname
                if public_only:
                    hostname = normalize_hostname(hostname)
                owned=conn.execute("SELECT rep_id,panel_id,status,role FROM sub_domains WHERE hostname=?",(hostname,)).fetchone()
                if public_only and owned is not None:
                    return ""
                if owned is not None and (owned['role']!='subscription' or owned['status']!='active' or owned['panel_id']!=selected or ((account_scope or rep_id is not None) and owned['rep_id']!=rep_id)):
                    return ""
            return stored
    if public_only:
        return ""
    import config
    fallback = str(getattr(config, "SUB_DOMAIN", "") or "").strip()
    if not fallback:
        return ""
    port = int(getattr(config, "SUB_PORT", 443) or 443)
    port_part = "" if port == 443 else f":{port}"
    return f"https://{fallback}{port_part}"


def sync_panel_sub_base_url(conn: sqlite3.Connection, panel_id: Any) -> str:
    """Write the resolved subscription base back into ``panels.sub_base_url``.

    Returns the value now stored. A panel whose resolved base already matches is
    left untouched, so an unrelated domain edit never bumps the panel revision.
    """
    if isinstance(panel_id, bool):
        raise DomainError("panel_id must be a positive integer")
    try:
        selected = int(panel_id)
    except (TypeError, ValueError) as exc:
        raise DomainError("panel_id must be a positive integer") from exc
    if selected <= 0:
        raise DomainError("panel_id must be a positive integer")
    row = conn.execute(
        "SELECT sub_base_url FROM panels WHERE id=?", (selected,)).fetchone()
    if row is None:
        return ""
    resolved = panel_subscription_base(conn, selected, panel_row=row)
    if str(row[0] or "").strip() == resolved:
        return resolved
    conn.execute(
        "UPDATE panels SET sub_base_url=?, revision=revision+1 WHERE id=?",
        (resolved, selected),
    )
    return resolved


def _row_value(row: Any, key: str, default=None):
    """Read one column from a ``sqlite3.Row`` even when the column is absent."""
    try:
        keys = row.keys()
    except AttributeError:
        return default
    return row[key] if key in keys else default


def _release_panel_host(conn: sqlite3.Connection, panel_id: Any, hostname: str) -> None:
    """Clear a panel column that still points at a domain which is no longer active.

    Without this, disabling or deleting the only active subscription domain would
    leave the panel's own column holding that same host, and the resolver's
    «operator typed it» fallback would keep handing out a link to a host the
    operator just retired.
    """
    if panel_id is None:
        return
    try:
        selected = int(panel_id)
    except (TypeError, ValueError):
        return
    row = conn.execute(
        "SELECT sub_base_url FROM panels WHERE id=?", (selected,)).fetchone()
    if row is None:
        return
    current = str(row[0] or "").strip().rstrip("/").lower()
    if current and current == f"https://{str(hostname).strip()}".rstrip("/").lower():
        conn.execute(
            "UPDATE panels SET sub_base_url='', revision=revision+1 WHERE id=?",
            (selected,),
        )


def resolve_profile_host(
    conn: sqlite3.Connection, profile: Any, host: str, canonical_host: str,
) -> bool:
    """A default profile is canonical-only; branded profiles use only their own active rep host."""
    try:
        selected = normalize_hostname(host)
        canonical = normalize_hostname(canonical_host)
    except DomainError:
        return False
    brand = profile["brand_rep_id"] if hasattr(profile, "__getitem__") else getattr(profile, "brand_rep_id", None)
    is_default = bool(profile["is_default"] if hasattr(profile, "__getitem__") else getattr(profile, "is_default", False))
    if selected == canonical:
        known=conn.execute("SELECT * FROM sub_domains WHERE hostname=?",(selected,)).fetchone()
        if known is None:return True
        if (_row_value(known,'role','subscription')!='subscription' or known['status']!='active'
                or brand is None or int(known['rep_id'])!=int(brand)):return False
        try:require_panel_permission(conn,int(brand),_row_value(known,'panel_id'))
        except DomainPermissionError:return False
        return True
    if brand is None or is_default:
        return False
    row = conn.execute(
        "SELECT * FROM sub_domains WHERE hostname=? AND rep_id=? AND status='active'" + subscription_role_clause(conn),
        (selected, int(brand)),
    ).fetchone()
    if row is None:return False
    try:require_panel_permission(conn, int(brand), _row_value(row,'panel_id'))
    except DomainPermissionError:return False
    return True


def subscription_role_clause(conn, alias=""):
    columns={r[1] for r in conn.execute("PRAGMA table_info(sub_domains)")}
    return f" AND {alias}role='subscription'" if 'role' in columns else ""


def active_domain_rep(conn: sqlite3.Connection, host: str) -> int | None:
    try:
        selected = normalize_hostname(host)
    except DomainError:
        return None
    row = conn.execute(
        "SELECT d.* FROM sub_domains d JOIN representatives r ON r.id=d.rep_id "
        "WHERE d.hostname=? AND d.status='active' AND r.is_active=1 AND r.deleted_at IS NULL" + subscription_role_clause(conn,"d."),
        (selected,),
    ).fetchone()
    if row is None:return None
    try:require_panel_permission(conn,int(row['rep_id']),_row_value(row,'panel_id'))
    except DomainPermissionError:return None
    return int(row['rep_id'])


def set_primary_domain(
    conn: sqlite3.Connection, actor_tg_id: int, domain_id: int,
) -> DomainResult:
    """Promote one live domain to its representative's primary host.

    ``register_domain`` could set ``is_primary`` only at creation time, so an
    operator who later wanted a different host to front the panel had to delete and
    re-register it. The promotion demotes the previous primary in the same
    transaction — the partial unique index ``ux_primary_rep_domain`` would otherwise
    reject the write — and then re-syncs the linked panel's subscription base.
    """
    ensure_domain_columns(conn)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM sub_domains WHERE domain_id=?", (int(domain_id),)
        ).fetchone()
        if row is None:
            raise DomainError("domain does not exist")
        if str(row["status"]) != "active":
            raise DomainError("only an active domain can become the primary host")
        _require_owner(conn, actor_tg_id, int(row["rep_id"]))
        if int(_row_value(row, "is_primary", 0) or 0) == 1:
            return DomainResult(int(row["domain_id"]), int(row["rep_id"]),
                                str(row["hostname"]), str(row["challenge"]), "active",
                                row["verified_at"], row["tls_checked_at"])
        conn.execute(
            "UPDATE sub_domains SET is_primary=0 WHERE rep_id=? AND role=? AND is_primary=1",
            (int(row["rep_id"]),row["role"]),
        )
        conn.execute(
            "UPDATE sub_domains SET is_primary=1 WHERE domain_id=?", (int(domain_id),))
        linked_panel = _row_value(row, "panel_id")
        if linked_panel is not None:
            sync_panel_sub_base_url(conn, int(linked_panel))
        return DomainResult(int(row["domain_id"]), int(row["rep_id"]),
                            str(row["hostname"]), str(row["challenge"]), "active",
                            row["verified_at"], row["tls_checked_at"])


__all__ = ["DomainError", "DomainPermissionError", "DomainProofError", "DomainResult",
           "normalize_hostname", "ensure_domain_columns", "register_domain", "verify_domain",
           "activate_domain", "disable_domain", "set_domain_status", "delete_domain",
           "set_primary_domain", "panel_subscription_base", "sync_panel_sub_base_url",
           "resolve_profile_host", "active_domain_rep"]
