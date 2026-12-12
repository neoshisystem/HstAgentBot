"""Restartable, fail-closed migration of legacy plaintext secrets."""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import sqlite3
from typing import Any

import audit_service
import crypto_store


COLUMNS_DOMAIN = "hstagent/columns/v1"
KNOWN_SENSITIVE_SETTINGS = frozenset(
    {
        "bot_token",
        "telegram_bot_token",
        "api_token",
        "api_key",
        "xui_api_key",
        "xui_token",
        "xui_password",
        "panel_password",
        "secret_key",
        "private_key",
        "client_secret",
        "webhook_secret",
        "backup_encryption_key",
    }
)
_ENVELOPE = re.compile(r"^v1\.[0-9a-f]{16}\.")


class SecretMigrationError(RuntimeError):
    """Safe migration failure that never includes the affected secret."""


def _db_path(db_path: str | None) -> str:
    if db_path is not None:
        return os.fspath(db_path)
    import database

    return os.fspath(database.DB_PATH)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _sensitive_setting(key: str) -> bool:
    return str(key).strip().casefold() in KNOWN_SENSITIVE_SETTINGS


def _is_sensitive_payload(value: Any) -> bool:
    return audit_service.redact_sensitive(value) != value


def _audit_metadata(row: sqlite3.Row, parsed: Any) -> str:
    metadata = {
        "action": str(row["action"] or ""),
        "result": str(row["result_status"] or ""),
    }
    if isinstance(parsed, dict):
        for key in ("resource", "actor_persona"):
            if key in parsed:
                metadata[key] = audit_service.redact_sensitive(parsed[key])
    return json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "accounts") and "sub_id_cipher" not in _columns(conn, "accounts"):
        conn.execute("ALTER TABLE accounts ADD COLUMN sub_id_cipher TEXT")
    if _table_exists(conn, "audit_logs") and "details_cipher" not in _columns(conn, "audit_logs"):
        conn.execute("ALTER TABLE audit_logs ADD COLUMN details_cipher TEXT")

def _batches(conn, table, key, fields, batch_size):
    """Walk stable primary keys without revisiting rows that are already encrypted."""
    last = None
    while True:
        where, args = ("", ()) if last is None else (f" WHERE {key}>?", (last,))
        rows = conn.execute(
            f"SELECT {fields} FROM {table}{where} ORDER BY {key} LIMIT ?", (*args, batch_size)
        ).fetchall()
        if not rows:
            return
        yield from rows
        last = rows[-1][key]


def _verified_cipher(raw, existing):
    cipher = existing or crypto_store.encrypt_secret(raw, COLUMNS_DOMAIN)
    if crypto_store.decrypt_secret(cipher, COLUMNS_DOMAIN) != raw:
        raise SecretMigrationError("encrypted replacement does not match legacy data")
    return cipher


def _legacy_cards_table(conn):
    if _table_exists(conn, "bank_cards") and "merchant_key" not in _columns(conn, "bank_cards"):
        return "bank_cards"
    conn.execute(
        "CREATE TABLE IF NOT EXISTS legacy_encrypted_cards (id INTEGER PRIMARY KEY,"
        "card_number_cipher TEXT NOT NULL,card_holder TEXT,bank_name TEXT,legacy_source TEXT UNIQUE)"
    )
    return "legacy_encrypted_cards"


def _migrate_cards(conn, batch_size):
    staged = _legacy_cards_table(conn)
    canonical = _table_exists(conn, "bank_cards") and staged != "bank_cards"
    count = 0
    if _table_exists(conn, "card_settings") and {"id", "card_number"} <= _columns(conn, "card_settings"):
        for row in _batches(conn, "card_settings", "id", "*", batch_size):
            number = str(row["card_number"] or "")
            # The installer placeholder is a display default, not a payment destination.
            if number in {"", "[REDACTED]", "6037-9918-0000-0000"}:
                continue
            source = f"card_settings:{row['id']}"
            previous = conn.execute(
                f"SELECT card_number_cipher FROM {staged} WHERE legacy_source=?", (source,)
            ).fetchone()
            cipher = _verified_cipher(number, previous[0] if previous else None)
            conn.execute(
                f"INSERT INTO {staged}(card_number_cipher,card_holder,bank_name,legacy_source) "
                "VALUES(?,?,?,?) ON CONFLICT(legacy_source) DO NOTHING",
                (cipher, row["card_holder"] if "card_holder" in row.keys() else None,
                 row["bank_name"] if "bank_name" in row.keys() else None, source),
            )
            conn.execute("UPDATE card_settings SET card_number='[REDACTED]' WHERE id=?", (row["id"],))
            count += 1
    if canonical:
        root_numbers = {
            crypto_store.decrypt_secret(row[0], COLUMNS_DOMAIN)
            for row in conn.execute("SELECT card_number_cipher FROM bank_cards WHERE merchant_key='root'")
        }
        for row in _batches(conn, staged, "id", "*", batch_size):
            number = crypto_store.decrypt_secret(row["card_number_cipher"], COLUMNS_DOMAIN)
            if number not in root_numbers:
                conn.execute(
                    "INSERT INTO bank_cards(merchant_key,card_number_cipher,card_holder,bank_name) "
                    "VALUES('root',?,?,?)",
                    (row["card_number_cipher"], row["card_holder"] or "", row["bank_name"] or ""),
                )
                root_numbers.add(number)
            conn.execute(f"DELETE FROM {staged} WHERE id=?", (row["id"],))
    return count


def _checkpoint(conn):
    status = tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
    if status != (0, 0, 0):
        raise SecretMigrationError("WAL cleanup is incomplete; stop database readers and retry")


def _ciphertext_prefixes(conn):
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        escaped_table = table.replace('"', '""')
        columns = _columns(conn, escaped_table)
        for column in columns:
            field = '"' + column.replace('"', '""') + '"'
            params = ()
            if column.endswith("_cipher"):
                condition = f"{field} IS NOT NULL AND {field}<>''"
            elif (table, column) == ("system_settings", "value") and "key" in columns:
                params = tuple(sorted(KNOWN_SENSITIVE_SETTINGS))
                placeholders = ",".join("?" for _ in params)
                condition = f"{field} LIKE 'v1.%' AND lower(trim(key)) IN ({placeholders})"
            else:
                continue
            yield from conn.execute(
                f'SELECT DISTINCT substr({field},1,20) FROM "{escaped_table}" WHERE {condition}', params
            )


def _read_only_db(db_path):
    from pathlib import Path

    return closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30))


def has_encrypted_database_rows(db_path):
    """Verify whether an existing database contains values that need its old key."""
    with _read_only_db(db_path) as conn:
        return next(_ciphertext_prefixes(conn), None) is not None


def verify_key_for_database(db_path):
    """Check the configured key fingerprint against existing envelopes before upgrade."""
    import hashlib

    fingerprint = hashlib.sha256(crypto_store.load_master_key()).hexdigest()[:16]
    prefix = "v1." + fingerprint + "."
    with _read_only_db(db_path) as conn:
        if any(current != prefix for (current,) in _ciphertext_prefixes(conn)):
            raise SecretMigrationError("configured encryption key does not match the existing database")


def migrate_legacy_secrets(db_path: str | None = None, batch_size: int = 100) -> dict:
    """Verify replacements in bounded reads, then commit and compact offline."""
    try:
        crypto_store.load_master_key()
    except crypto_store.CryptoStoreError:
        raise SecretMigrationError("encryption key is missing or invalid; no data changed") from None

    path = _db_path(db_path)
    batch_size = max(1, int(batch_size))
    counts = {"accounts": 0, "bank_cards": 0, "audit_logs": 0, "settings": 0}
    conn = None
    try:
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("BEGIN IMMEDIATE")
        _ensure_schema(conn)

        if {"id", "sub_id", "sub_id_cipher"} <= _columns(conn, "accounts"):
            for row in _batches(conn, "accounts", "id", "id,sub_id,sub_id_cipher", batch_size):
                raw, existing = row["sub_id"], row["sub_id_cipher"]
                if raw:
                    cipher = _verified_cipher(str(raw), existing)
                    conn.execute("UPDATE accounts SET sub_id_cipher=?,sub_id=NULL WHERE id=?", (cipher, row["id"]))
                    counts["accounts"] += 1
                elif existing:
                    crypto_store.decrypt_secret(existing, COLUMNS_DOMAIN)

        counts["bank_cards"] = _migrate_cards(conn, batch_size)

        if {"id", "details_json", "details_cipher", "action", "result_status"} <= _columns(conn, "audit_logs"):
            for row in _batches(conn, "audit_logs", "id", "id,action,result_status,details_json,details_cipher", batch_size):
                raw, existing = row["details_json"], row["details_cipher"]
                if existing:
                    crypto_store.decrypt_secret(existing, COLUMNS_DOMAIN)
                if raw is None:
                    continue
                try:
                    parsed = json.loads(raw)
                except (ValueError, TypeError):
                    parsed = str(raw)
                if not _is_sensitive_payload(parsed):
                    continue
                cipher = _verified_cipher(str(raw), existing)
                conn.execute("UPDATE audit_logs SET details_cipher=?,details_json=? WHERE id=?",
                             (cipher, _audit_metadata(row, parsed), row["id"]))
                counts["audit_logs"] += 1

        if {"key", "value"} <= _columns(conn, "system_settings"):
            for row in _batches(conn, "system_settings", "key", "key,value", batch_size):
                value = str(row["value"] or "")
                if not value or not _sensitive_setting(row["key"]):
                    continue
                if _ENVELOPE.match(value):
                    crypto_store.decrypt_secret(value, COLUMNS_DOMAIN)
                    continue
                cipher = _verified_cipher(value, None)
                conn.execute("UPDATE system_settings SET value=? WHERE key=?", (cipher, row["key"]))
                counts["settings"] += 1

        conn.commit()
        _checkpoint(conn)
        conn.execute("VACUUM")
        _checkpoint(conn)
        return counts
    except SecretMigrationError:
        if conn is not None:
            conn.rollback()
        raise
    except Exception:
        if conn is not None:
            conn.rollback()
        raise SecretMigrationError("legacy secret migration failed; rerun after inspection") from None
    finally:
        if conn is not None:
            conn.close()


def read_account_sub_id(account_id: int, db_path: str | None = None) -> str | None:
    path = _db_path(db_path)
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute(
            "SELECT sub_id,sub_id_cipher FROM accounts WHERE id=?", (int(account_id),)
        ).fetchone()
    if not row:
        return None
    if row[1]:
        return crypto_store.decrypt_secret(row[1], COLUMNS_DOMAIN)
    return row[0]


def read_bank_card(card_id: int, db_path: str | None = None) -> dict | None:
    path = _db_path(db_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        table = "bank_cards" if _table_exists(conn, "bank_cards") else "legacy_encrypted_cards"
        if not _table_exists(conn, table):
            return None
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (int(card_id),)).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "card_number": crypto_store.decrypt_secret(row["card_number_cipher"], COLUMNS_DOMAIN),
        "card_holder": row["card_holder"],
        "bank_name": row["bank_name"],
    }


def read_system_setting(key: str, db_path: str | None = None) -> str | None:
    path = _db_path(db_path)
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute(
            "SELECT value FROM system_settings WHERE key=?", (str(key),)
        ).fetchone()
    if not row:
        return None
    value = row[0]
    if _sensitive_setting(key) and isinstance(value, str) and _ENVELOPE.match(value):
        return crypto_store.decrypt_secret(value, COLUMNS_DOMAIN)
    return value
