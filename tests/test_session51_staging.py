"""R167 acceptance using real callbacks, SQLite and disposable backup archives."""
from pathlib import Path
import sqlite3

import pytest

import backup
import database
import inventory_admin_ui as ui
import inventory_import_service as staging
from test_callback_confirmations import BOT, ROOT, _press, _select, db
from test_v52_bugfix_s56 import _seed_product


NOW = 1_800_000_000
KEY = "inventory_staging_retention_seconds"
ENV = KEY.upper()
CONTEXT = {"actor_tg_id": ROOT, "bot_id": BOT, "chat_type": "private", "chat_id": ROOT}


@pytest.fixture
def inventory(db):
    with database.get_db() as conn:
        _seed_product(conn)
        conn.execute("INSERT INTO panels(id,panel_code,name,panel_type,raw_url) "
                     "VALUES(9,'manual','Fixture','manual-pool','https://panel.invalid')")
    return db


def stage_import(kind, now=None):
    if kind == "manual":
        page = ui.begin_manual_import(CONTEXT, 9, "fixture", ["vless://synthetic@node.invalid:8443"], now=now)
        prefix, table = "v52:poolok:", "manual_pool_clients"
    else:
        page = ui.begin_digital_import(CONTEXT, 9, "synthetic-one\nsynthetic-two", now=now)
        prefix, table = "v52:invok:", "digital_inventory"
    assert page.kind == "preview", page.text
    callback = next(btn.callback_data for row in page.reply_markup.inline_keyboard for btn in row
                    if btn.callback_data.startswith(prefix))
    return callback, callback.rsplit(":", 1)[-1], table


def press(callback):
    return _press(callback, actor=ROOT, role="super_admin")


@pytest.mark.parametrize("kind", ["manual", "digital"])
def test_terminal_success_real_callback(inventory, kind):
    callback, token, table = stage_import(kind)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 0
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == (1 if kind == "manual" else 2)
    assert _select("SELECT terminal_state FROM inventory_import_staging WHERE token=?", (token,))[0] == "consumed"
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == (1 if kind == "manual" else 2)


def test_rejecting_digital_insert_preserves_retry(inventory):
    callback, token, table = stage_import("digital")
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET is_active=0 WHERE id=9")
    press(callback)
    assert _select("SELECT consumed_at FROM inventory_import_staging WHERE token=?", (token,))[0] is None
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 0
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET is_active=1 WHERE id=9")
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 2


@pytest.mark.parametrize("kind", ["manual", "digital"])
def test_terminal_record_failure_rolls_back_insert_and_claim(inventory, kind):
    callback, token, table = stage_import(kind)
    with database.get_db() as conn:
        conn.execute("""CREATE TRIGGER fail_completion BEFORE UPDATE OF terminal_state ON inventory_import_staging
                        WHEN new.terminal_state='consumed'
                        BEGIN SELECT RAISE(ABORT,'synthetic completion failure'); END""")
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 0
    assert _select("SELECT consumed_at,terminal_state,finalized_at FROM inventory_import_staging WHERE token=?",
                   (token,))[:] == (None, None, None)
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_completion")
    press(callback)
    assert _select("SELECT terminal_state FROM inventory_import_staging WHERE token=?", (token,))[0] == "consumed"
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == (1 if kind == "manual" else 2)


@pytest.mark.parametrize("kind,ok,no", [("manual", "poolok", "poolno"), ("digital", "invok", "invno")])
def test_cancel_callback_records_terminal_once(inventory, kind, ok, no):
    callback, token, table = stage_import(kind)
    cancel = callback.replace(f":{ok}:", f":{no}:")
    press(cancel)
    row = _select("SELECT terminal_state,finalized_at FROM inventory_import_staging WHERE token=?", (token,))
    assert row[0] == "cancelled" and isinstance(row[1], int)
    press(cancel)
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 0
    assert _select("SELECT terminal_state,finalized_at FROM inventory_import_staging WHERE token=?", (token,))[:] == row[:]


def make_stage(conn, *, start=NOW, ttl=100, state=None, offset=3):
    result = staging.stage(conn, actor_tg_id=ROOT, bot_id=BOT, kind="digital_inventory", target_id=9,
                           items=["synthetic-staged-secret"], now=start, ttl_seconds=ttl)
    token = result["token"]
    if state in {"claimed", "consumed"}:
        staging.consume(conn, token=token, actor_tg_id=ROOT, bot_id=BOT, kind="digital_inventory",
                        target_id=9, now=start + offset)
    if state == "consumed":
        staging.finish_consumed(conn, token=token, now=start + offset)
    if state == "cancelled":
        staging.cancel(conn, token=token, actor_tg_id=ROOT, bot_id=BOT, now=start + offset)
    cipher = conn.execute("SELECT payload_cipher FROM inventory_import_staging WHERE token=?", (token,)).fetchone()[0]
    return token, cipher


def put_policy(conn, value):
    conn.execute("INSERT INTO system_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (KEY, value))


@pytest.mark.parametrize("delay,expiry,removed", [
    (20, 100, 100),  # Expiry is later than finalized_at + retention.
    (150, 30, 153),  # Retention is later than expiry.
    (0, 100, 100),  # Explicit zero cannot bypass expiry.
    (97, 100, 100),  # Both boundaries reached together.
])
def test_cleanup_time_boundaries_and_repeat(db, delay, expiry, removed):
    with database.get_db() as conn:
        put_policy(conn, str(delay))
        eligible, _ = make_stage(conn, ttl=expiry, state="consumed")
        cancelled, _ = make_stage(conn, ttl=expiry, state="cancelled")
        ambiguous, _ = make_stage(conn, ttl=expiry, state="claimed")
        expired_draft, _ = make_stage(conn, ttl=expiry)
        active, _ = make_stage(conn, ttl=removed + 10)
        assert staging.purge_expired(conn, now=NOW + removed - 1) == 0
        assert staging.purge_expired(conn, now=NOW + removed) == 2
        assert staging.purge_expired(conn, now=NOW + removed + 1) == 0
        kept = {row[0] for row in conn.execute("SELECT token FROM inventory_import_staging")}
    assert kept == {ambiguous, expired_draft, active}
    assert eligible not in kept and cancelled not in kept


@pytest.mark.parametrize("env,stored,expected", [
    (None, None, 0), ("", None, 0), ("NaN", None, 0), ("-1", None, 0),
    ("9223372036854775808", None, 0), ("0", "invalid", 0), ("0", "", 0),
    ("1000", "0", 1), ("0", "1000", 0), ("0", "inherit", 1), ("0", None, 1),
])
def test_effective_policy_sources(db, monkeypatch, env, stored, expected):
    monkeypatch.delenv(ENV, raising=False)
    if env is not None:
        monkeypatch.setenv(ENV, env)
    with database.get_db() as conn:
        if stored is None:
            conn.execute("DELETE FROM system_settings WHERE key=?", (KEY,))
        else:
            put_policy(conn, stored)
        make_stage(conn, state="cancelled")
        assert staging.purge_expired(conn, now=NOW + 101) == expected


def test_runtime_reads_current_internal_setting(db, monkeypatch):
    monkeypatch.setenv(ENV, "86400")
    with database.get_db() as conn:
        make_stage(conn, start=100, state="consumed")
    monkeypatch.setattr(staging.time, "time", lambda: 201)
    assert staging.cleanup() == 0
    with pytest.raises(ValueError):
        database.set_setting(KEY, "-1")
    database.set_setting(KEY, "0")
    assert database.get_setting(KEY) == "0"
    assert staging.cleanup() == 1
    database.set_setting(KEY, "inherit")
    assert staging.cleanup() == 0


def test_repeatable_upgrade_preserves_ambiguous_rows(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE inventory_import_staging(
            token TEXT PRIMARY KEY, actor_tg_id INTEGER, bot_id INTEGER, kind TEXT, target_id INTEGER,
            payload_cipher TEXT, item_count INTEGER, meta_json TEXT, created_at INTEGER, expires_at INTEGER,
            consumed_at INTEGER)""")
        conn.executemany("INSERT INTO inventory_import_staging VALUES(?,1,2,'manual_pool',9,'legacy-cipher',1,'{}',100,200,?)",
                         [("ambiguous", 150), ("draft", None)])
    def upgrade(_):
        with sqlite3.connect(path) as conn:
            staging.ensure_staging_table(conn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(upgrade, range(4)))
    monkeypatch.setenv(ENV, "0")
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT payload_cipher,consumed_at,terminal_state,finalized_at "
                            "FROM inventory_import_staging ORDER BY token").fetchall()
        assert rows == [("legacy-cipher", 150, None, None), ("legacy-cipher", None, None, None)]
        assert staging.purge_expired(conn, now=1000) == 0


def test_prune_batch_is_atomic(db):
    with database.get_db() as conn:
        put_policy(conn, "0")
        eligible = {make_stage(conn, state="cancelled")[0] for _ in range(2)}
        conn.execute("CREATE TABLE delete_attempts(token TEXT)")
        conn.execute("""CREATE TRIGGER fail_second BEFORE DELETE ON inventory_import_staging
                        BEGIN
                            SELECT CASE WHEN EXISTS(SELECT 1 FROM delete_attempts)
                                        THEN RAISE(ABORT,'second item') END;
                            INSERT INTO delete_attempts VALUES(old.token);
                        END""")
    with database.get_db() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="second item"):
            staging.purge_expired(conn, now=NOW + 100)
        assert not conn.in_transaction
        assert {r[0] for r in conn.execute("SELECT token FROM inventory_import_staging")} == eligible
        assert not conn.execute("SELECT 1 FROM delete_attempts").fetchone()
        conn.execute("DROP TRIGGER fail_second")
        assert staging.purge_expired(conn, now=NOW + 100) == 2


@pytest.mark.parametrize("kind", ["manual", "digital"])
def test_cleanup_serializes_with_real_confirm(inventory, monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    callback, token, table = stage_import(kind)
    with database.get_db() as conn:
        put_policy(conn, "0")
        expiry = conn.execute("SELECT expires_at FROM inventory_import_staging WHERE token=?", (token,)).fetchone()[0]
    inserted = Event()
    sweeper_entered = Event()
    resume = Event()
    original_finish = staging.finish_consumed

    def pause_after_insert(conn, **kwargs):
        assert conn.in_transaction and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0
        inserted.set()
        assert resume.wait(5)
        return original_finish(conn, **kwargs)

    def sweep():
        with database.get_db() as conn:
            sweeper_entered.set()
            return staging.purge_expired(conn, now=expiry)

    monkeypatch.setattr(staging, "finish_consumed", pause_after_insert)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(press, callback)
        assert inserted.wait(5)
        cleaner = pool.submit(sweep)
        try:
            assert sweeper_entered.wait(5)
            assert _select(f"SELECT COUNT(*) FROM {table}")[0] == 0
            assert not cleaner.done()
        finally:
            resume.set()
        writer.result(timeout=6)
        assert cleaner.result(timeout=6) == 1
    press(callback)
    assert _select(f"SELECT COUNT(*) FROM {table}")[0] == (1 if kind == "manual" else 2)
    assert _select("SELECT 1 FROM inventory_import_staging WHERE token=?", (token,)) is None


def test_backup_snapshot_prunes_ciphertext_and_restores(inventory, tmp_path, monkeypatch):
    archives = tmp_path / "archives"
    monkeypatch.setattr(backup, "BACKUP_DIR", str(archives))
    monkeypatch.delenv(ENV, raising=False)
    source = Path(database.DB_PATH)
    with database.get_db() as conn:
        eligible, removed_cipher = make_stage(conn, start=100, state="consumed")
        cancelled, cancelled_cipher = make_stage(conn, start=100, state="cancelled")
        ambiguous, ambiguous_cipher = make_stage(conn, start=100, state="claimed")
        active, active_cipher = make_stage(conn, start=int(staging.time.time()))
    old = backup.run_backup(source_db=source, backup_dir=archives, upload=False)
    old_bytes = Path(old["archive"]).read_bytes()
    assert old["pruned_staging_rows"] == 0

    with database.get_db() as live:
        put_policy(live, "0")
        live.commit()
        # Keep the WAL open while backing up. Both source files must stay intact.
        wal = Path(str(source) + "-wal")
        before = source.read_bytes(), wal.read_bytes()
        new = backup.run_backup(source_db=source, backup_dir=archives, upload=False)
        assert (source.read_bytes(), wal.read_bytes()) == before
        assert live.execute("SELECT COUNT(*) FROM inventory_import_staging").fetchone()[0] == 4
    assert new["encrypted"] and new["verified"] and new["pruned_staging_rows"] == 2
    assert Path(old["archive"]).read_bytes() == old_bytes
    restored = backup.restore_backup_archive(new["archive"], tmp_path / "restore")
    restored_db = Path(restored["destination"]) / "agent_bot.db"
    with sqlite3.connect(restored_db) as conn:
        assert dict(conn.execute("SELECT token,payload_cipher FROM inventory_import_staging")) == {
            ambiguous: ambiguous_cipher, active: active_cipher,
        }
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    contents = restored_db.read_bytes()
    assert removed_cipher.encode() not in contents and cancelled_cipher.encode() not in contents
    assert active_cipher.encode() in contents and ambiguous_cipher.encode() in contents


@pytest.mark.parametrize("failure", ["filter", "integrity", "artifact"])
def test_failed_backup_publishes_no_partial_files(inventory, tmp_path, monkeypatch, failure):
    archives = tmp_path / "archives"
    with database.get_db() as conn:
        put_policy(conn, "0")
        make_stage(conn, start=100, state="cancelled")
        if failure == "filter":
            conn.execute("""CREATE TRIGGER reject_purge BEFORE DELETE ON inventory_import_staging
                            BEGIN SELECT RAISE(ABORT,'synthetic filtering failure'); END""")

    def reject(*args):
        raise ValueError("synthetic verification failure")

    if failure == "integrity":
        monkeypatch.setattr(backup, "_sqlite_integrity_check", reject)
    if failure == "artifact":
        monkeypatch.setattr(backup, "verify_backup_archive", reject)
    with pytest.raises((ValueError, sqlite3.IntegrityError), match="synthetic"):
        backup.run_backup(source_db=database.DB_PATH, backup_dir=archives, upload=False)
    assert not list(archives.iterdir())
    assert _select("SELECT COUNT(*) FROM inventory_import_staging")[0] == 1


def test_fresh_backup_compacts_payload_removed_by_runtime(inventory, tmp_path, monkeypatch):
    import time

    archives = tmp_path / "archives"
    monkeypatch.setattr(backup, "BACKUP_DIR", str(archives))
    source = Path(database.DB_PATH)
    with database.get_db() as live:
        live.execute("PRAGMA secure_delete=OFF")
        put_policy(live, "0")
        _, cipher = make_stage(live, start=100, state="cancelled")
        # Keep another long row so the removed ciphertext sits in a freed cell.
        make_stage(live, start=int(time.time()))
        live.commit()
        assert staging.purge_expired(live, now=int(time.time())) == 1
        wal = Path(str(source) + "-wal")
        assert cipher.encode() in (source.read_bytes() + wal.read_bytes())
        copied = tmp_path / "unfiltered.sqlite"
        with sqlite3.connect(copied) as snapshot:
            live.backup(snapshot)
        assert cipher.encode() in copied.read_bytes()
        result = backup.run_backup(source_db=source, backup_dir=archives, upload=False)
    assert result["pruned_staging_rows"] == 0
    restored = backup.restore_backup_archive(result["archive"], tmp_path / "restore")
    assert cipher.encode() not in (Path(restored["destination"]) / "agent_bot.db").read_bytes()
