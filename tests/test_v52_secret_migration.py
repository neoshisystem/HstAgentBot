import json
import os
import sqlite3
from pathlib import Path

import pytest

import backup
import crypto_store
import secret_migration


class _Uploader:
    def send_telegram_document(self, *args, **kwargs):
        raise AssertionError("network upload must not occur in offline tests")


def _key():
    return crypto_store.base64.urlsafe_b64encode(b"b" * 32).decode("ascii").rstrip("=")


def _make_legacy_db(path):
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY, sub_id TEXT, sub_id_cipher TEXT
            );
            CREATE TABLE card_settings (
                id INTEGER PRIMARY KEY, card_number TEXT NOT NULL,
                card_holder TEXT, bank_name TEXT
            );
            CREATE TABLE audit_logs (
                id INTEGER PRIMARY KEY, action TEXT, actor_id INTEGER,
                actor_name TEXT, details_json TEXT, result_status TEXT,
                details_cipher TEXT
            );
            CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE financial_ledger (id INTEGER PRIMARY KEY, marker TEXT);
            CREATE TABLE operation_locks (id INTEGER PRIMARY KEY, marker TEXT);
            CREATE TABLE outbox (id INTEGER PRIMARY KEY, marker TEXT);
            INSERT INTO accounts(id,sub_id) VALUES(1,'sub-secret-marker');
            INSERT INTO card_settings(id,card_number,card_holder,bank_name)
                VALUES(1,'6037991888887777','Account Holder','Test Bank');
            INSERT INTO audit_logs(id,action,actor_id,actor_name,details_json,result_status)
                VALUES(1,'update_account',9,'Operator',
                    '{"before":{"token":"audit-secret-marker"},"resource":"account:1"}','success');
            INSERT INTO system_settings(key,value) VALUES
                ('bot_token','bot-secret-marker'),('public_label','safe-value');
            INSERT INTO financial_ledger(id,marker) VALUES(1,'ledger-stable');
            INSERT INTO operation_locks(id,marker) VALUES(1,'lock-stable');
            INSERT INTO outbox(id,marker) VALUES(1,'outbox-stable');
            """
        )


def test_no_plaintext_and_preserved_access(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    production_dir = tmp_path / "production"
    production_dir.mkdir()
    db_path = production_dir / "legacy.sqlite3"
    _make_legacy_db(db_path)

    backup_dir = tmp_path / "archives"
    monkeypatch.setattr(backup, "DB_PATH", str(db_path))
    monkeypatch.setattr(backup, "BACKUP_DIR", str(backup_dir))
    monkeypatch.setattr(backup, "BACKUPS_TOPIC_ID", None)
    monkeypatch.setattr(backup, "backup_and_report", _Uploader())
    archived = backup.run_backup()
    old_archive = archived["archive"]

    counts = secret_migration.migrate_legacy_secrets(str(db_path))
    assert counts == {"accounts": 1, "bank_cards": 1, "audit_logs": 1, "settings": 1}
    assert secret_migration.read_account_sub_id(1, str(db_path)) == "sub-secret-marker"
    assert secret_migration.read_bank_card(1, str(db_path))["card_number"] == "6037991888887777"
    assert secret_migration.read_system_setting("bot_token", str(db_path)) == "bot-secret-marker"
    assert secret_migration.read_system_setting("public_label", str(db_path)) == "safe-value"

    with sqlite3.connect(db_path) as conn:
        account = conn.execute("SELECT sub_id,sub_id_cipher FROM accounts WHERE id=1").fetchone()
        card = conn.execute("SELECT card_number FROM card_settings WHERE id=1").fetchone()
        audit = conn.execute("SELECT details_json,details_cipher FROM audit_logs WHERE id=1").fetchone()
        setting = conn.execute("SELECT value FROM system_settings WHERE key='bot_token'").fetchone()
        stable = conn.execute(
            "SELECT (SELECT COUNT(*) FROM financial_ledger),"
            "(SELECT COUNT(*) FROM operation_locks),(SELECT COUNT(*) FROM outbox)"
        ).fetchone()
    assert account[0] is None and account[1]
    assert card[0] == "[REDACTED]"
    assert "audit-secret-marker" not in audit[0] and audit[1]
    assert "bot-secret-marker" not in setting[0]
    assert stable == (1, 1, 1)

    with sqlite3.connect(db_path) as conn:
        before_cipher = conn.execute("SELECT sub_id_cipher FROM accounts WHERE id=1").fetchone()[0]
    rerun = secret_migration.migrate_legacy_secrets(str(db_path))
    with sqlite3.connect(db_path) as conn:
        after_cipher = conn.execute("SELECT sub_id_cipher FROM accounts WHERE id=1").fetchone()[0]
    assert rerun == {"accounts": 0, "bank_cards": 0, "audit_logs": 0, "settings": 0}
    assert before_cipher == after_cipher

    # A pre-migration encrypted snapshot remains independently restorable.
    restored = tmp_path / "old-backup-restore"
    result = backup.restore_backup_archive(old_archive, str(restored))
    with sqlite3.connect(os.path.join(result["destination"], "agent_bot.db")) as conn:
        assert conn.execute("SELECT sub_id FROM accounts WHERE id=1").fetchone()[0] == "sub-secret-marker"

    missing_key_db = tmp_path / "missing-key.sqlite3"
    _make_legacy_db(missing_key_db)
    before = missing_key_db.read_bytes()
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY")
    try:
        secret_migration.migrate_legacy_secrets(str(missing_key_db))
    except secret_migration.SecretMigrationError:
        pass
    else:
        raise AssertionError("missing key must fail closed")
    assert missing_key_db.read_bytes() == before


def test_small_batches_scan_past_already_clean_and_nonsensitive_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    path = tmp_path / "fixture.db"
    _make_legacy_db(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO accounts(id,sub_id) VALUES(2,'second-sub')")
        conn.executemany(
            "INSERT INTO audit_logs(id,action,details_json) VALUES(?,'fixture',?)",
            [(0, '{"public":"visible"}'), (2, '{"token":"later-audit-marker"}')],
        )
        conn.executemany("INSERT INTO system_settings VALUES(?,?)",
                         [("aaa_public", "public"), ("webhook_secret", "later-settings-marker")])
    counts = secret_migration.migrate_legacy_secrets(path, batch_size=1)
    assert counts == {"accounts": 2, "bank_cards": 1, "audit_logs": 2, "settings": 2}
    assert secret_migration.read_account_sub_id(2, path) == "second-sub"
    assert secret_migration.read_system_setting("webhook_secret", path) == "later-settings-marker"
    assert not any(secret_migration.migrate_legacy_secrets(path, batch_size=1).values())


@pytest.mark.parametrize("malformed", [False, True])
def test_bad_encrypted_replacement_preserves_all_plaintext_until_success(tmp_path, monkeypatch, malformed):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    path = tmp_path / "fixture.db"
    _make_legacy_db(path)
    existing = "invalid-cipher" if malformed else crypto_store.encrypt_secret("other-value", secret_migration.COLUMNS_DOMAIN)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO accounts VALUES(2,'recoverable',?)", (existing,))
    with pytest.raises(secret_migration.SecretMigrationError):
        secret_migration.migrate_legacy_secrets(path, batch_size=1)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT sub_id FROM accounts ORDER BY id").fetchall() == [
            ("sub-secret-marker",), ("recoverable",),
        ]
        conn.execute("UPDATE accounts SET sub_id_cipher=NULL WHERE id=2")
    assert secret_migration.migrate_legacy_secrets(path, batch_size=1)["accounts"] == 2


def test_busy_checkpoint_is_reported_and_replay_finishes_cleanup(tmp_path, monkeypatch):
    from contextlib import closing

    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    path = tmp_path / "fixture.db"
    _make_legacy_db(path)
    connect = sqlite3.connect
    with closing(connect(path)) as reader:
        reader.execute("PRAGMA journal_mode=WAL")
        reader.execute("BEGIN")
        assert reader.execute("SELECT sub_id FROM accounts").fetchone()[0] == "sub-secret-marker"

        def immediate_timeout(*args, **kwargs):
            kwargs["timeout"] = 0
            return connect(*args, **kwargs)

        monkeypatch.setattr(secret_migration.sqlite3, "connect", immediate_timeout)
        with pytest.raises(secret_migration.SecretMigrationError, match="WAL cleanup is incomplete"):
            secret_migration.migrate_legacy_secrets(path)
        assert reader.execute("SELECT sub_id FROM accounts").fetchone()[0] == "sub-secret-marker"
    assert not any(secret_migration.migrate_legacy_secrets(path).values())
    assert secret_migration.read_account_sub_id(1, path) == "sub-secret-marker"


def test_wrong_key_rejected_before_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    path = tmp_path / "fixture.db"
    _make_legacy_db(path)
    secret_migration.migrate_legacy_secrets(path)
    before = path.read_bytes()
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", crypto_store.base64.urlsafe_b64encode(b"z" * 32).decode())
    with pytest.raises(secret_migration.SecretMigrationError, match="does not match"):
        secret_migration.verify_key_for_database(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("order", ["schema_first", "encrypted_first", "historical_staging"])
def test_legacy_card_is_readable_in_final_payment_schema(tmp_path, monkeypatch, order):
    import runpy
    from migrations_runner import apply_migrations

    root = Path(__file__).resolve().parents[1]
    helpers = runpy.run_path(str(Path(__file__).with_name("v52_helpers.py")))
    db, _ = helpers["load_database_module"](root, monkeypatch, tmp_path)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    with helpers["make_db"](db, monkeypatch, tmp_path) as path:
        helpers["seed_actor"](db)
        helpers["seed_account"](db, account_id=51, sub_id="fixture-subscription")
        with db.get_db() as conn:
            conn.execute("UPDATE card_settings SET card_number='1111-2222-3333-4444',"
                         "card_holder='Fixture',bank_name='Test' WHERE id=1")
            conn.execute(
                "INSERT INTO audit_logs(action,details_json,result_status,actor_id) VALUES('fixture',?, 'ok',101)",
                ('{"token":"fixture-audit"}',),
            )
        if order != "schema_first":
            assert secret_migration.migrate_legacy_secrets(path)["bank_cards"] == 1
            if order == "historical_staging":
                with db.get_db() as conn:
                    conn.execute("ALTER TABLE legacy_encrypted_cards RENAME TO bank_cards")
        with db.get_db() as conn:
            assert len(apply_migrations(conn, root / "migrations", now=1_794_500_000)) == 18
        secret_migration.migrate_legacy_secrets(path)
        with db.get_db() as conn:
            card = db.primary_root_card(conn)
            assert card["card_number"] == "1111-2222-3333-4444"
            assert conn.execute("SELECT COUNT(*) FROM bank_cards WHERE merchant_key='root'").fetchone()[0] == 1
            assert conn.execute("SELECT card_number FROM card_settings").fetchone()[0] == "[REDACTED]"
            assert conn.execute("SELECT COUNT(*) FROM legacy_encrypted_cards").fetchone()[0] == 0
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.read_account_sub_id(51) == "fixture-subscription"
        assert not any(secret_migration.migrate_legacy_secrets(path).values())


def test_backup_closes_source_if_opening_destination_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", _key())
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE fixture (id INTEGER)")
    connect = sqlite3.connect
    opened = []

    def broken_destination(path, *args, **kwargs):
        if path == source.as_uri() + "?mode=ro":
            assert kwargs.get("uri") is True
            connection = connect(path, *args, **kwargs)
            opened.append(connection)
            return connection
        raise sqlite3.OperationalError("fixture destination unavailable")

    monkeypatch.setattr(backup.sqlite3, "connect", broken_destination)
    with pytest.raises(sqlite3.OperationalError, match="destination unavailable"):
        backup.run_backup(source_db=source, backup_dir=tmp_path / "backups", upload=False)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
