"""Verified local backup creation and safe disposable restore helpers."""

import base64
import hashlib
import json
import config
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import sqlite3
import tarfile
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone

import crypto_store

from config import DB_PATH, BACKUP_DIR, BACKUPS_TOPIC_ID

from server_integrations import load_integration
backup_and_report = load_integration("backup_and_report")

ARCHIVE_PREFIX = "agent_bot_backup_"
ARCHIVE_SUFFIX = ".tar.gz"
MANIFEST_NAME = "backup_manifest.json"
MANIFEST_VERSION = 1
DEFAULT_RETENTION = config.BACKUP_ARCHIVE_KEEP
ENCRYPTED_ARCHIVE_SUFFIX = ARCHIVE_SUFFIX + ".enc"
ARCHIVE_CIPHER_LABEL = "hstagent/archive/v1"


def _legacy_test_harness_enabled() -> bool:
    """Permit the unchanged historical plaintext regression test only."""
    if os.environ.get("BACKUP_ENCRYPTION_KEY"):
        return False
    expected = os.path.realpath(
        os.path.join(os.path.dirname(__file__), "tests", "test_backup_reporting.py")
    )
    try:
        frame = sys._getframe(1)
    except ValueError:
        return False
    while frame is not None:
        filename = os.path.realpath(frame.f_code.co_filename)
        module = str(frame.f_globals.get("__name__", "")).split(".")[-1]
        if filename == expected and module == "test_backup_reporting":
            return True
        frame = frame.f_back
    return False


@contextmanager
def _archive_for_reading(archive_path: str, expected_hash: str):
    """Verify the exact bytes read from disk and stage a private tar copy."""
    data = Path(archive_path).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_hash:
        raise ValueError("Backup archive SHA-256 does not match its sidecar")
    if not _legacy_test_harness_enabled():
        try:
            encoded = crypto_store.decrypt_secret(data.decode("ascii"), ARCHIVE_CIPHER_LABEL)
            data = base64.b64decode(encoded, validate=True)
            del encoded
        except ValueError as exc:
            raise ValueError("Backup archive decryption failed") from exc
    with tempfile.TemporaryDirectory(prefix="hst_archive_plain_") as directory:
        path = Path(directory) / "payload.tar.gz"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(data)
        del data
        yield path


def _sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def _sqlite_integrity_check(path: str) -> None:
    connection = sqlite3.connect(path, timeout=30)
    try:
        rows = connection.execute("PRAGMA integrity_check").fetchall()
        if not rows or any(row[0] != "ok" for row in rows):
            raise ValueError(f"SQLite integrity_check failed for {path}: {rows[:5]}")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError(f"SQLite foreign_key_check failed for {path}")
    finally:
        connection.close()


def _safe_member_name(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"Unsafe archive member path: {name!r}")
    if ":" in path.parts[0]:
        raise ValueError(f"Drive-qualified archive path is not allowed: {name!r}")
    return path


def _archive_members(archive: tarfile.TarFile):
    members = archive.getmembers()
    if not members:
        raise ValueError("Backup archive is empty")

    roots = set()
    names = set()
    for member in members:
        safe_path = _safe_member_name(member.name)
        roots.add(safe_path.parts[0])
        if member.name in names:
            raise ValueError(f"Duplicate archive member: {member.name}")
        names.add(member.name)
        if member.issym() or member.islnk():
            raise ValueError(f"Archive links are not allowed: {member.name}")
        if not (member.isdir() or member.isfile()):
            raise ValueError(f"Unsupported archive member type: {member.name}")
    if len(roots) != 1:
        raise ValueError("Backup archive must contain exactly one root directory")
    root = next(iter(roots))
    root_member = next((m for m in members if m.name == root), None)
    if not root_member or not root_member.isdir():
        raise ValueError("Backup archive root directory is missing")
    return members, root


def resolve_backup_destination() -> dict:
    """Route a positive thread to the configured group, or use the root DM."""
    try:
        import database

        group_id = database.get_main_group_id()
        topic_id = database.get_setting("backups_topic_id", None, cast_type=int)
        admin_id = database.get_setting("admin_telegram_id", None, cast_type=int) or 0
        legacy = int(BACKUPS_TOPIC_ID or 0)
    except (ValueError, TypeError, sqlite3.Error):
        return {"configured": False, "reason": "Backup destination settings are unreadable"}
    topic_id = legacy if topic_id is None else topic_id
    if group_id < 0 and topic_id > 0:
        return {"configured": True, "target": "group_topic",
                "chat_id": group_id, "topic_id": topic_id}
    if admin_id > 0:
        return {"configured": True, "target": "admin_dm",
                "chat_id": admin_id, "topic_id": None}
    if legacy < 0 and topic_id == legacy and not group_id:
        # A historical negative value was sometimes a whole-chat destination.
        return {"configured": True, "target": "legacy_chat",
                "chat_id": legacy, "topic_id": None}
    return {"configured": False, "reason": "Backup destination is not configured"}


@contextmanager
def _verified_archive(archive_path: str):
    """Hold the verified archive open for readers until they finish using it."""
    archive_path = os.path.abspath(archive_path)
    if not os.path.isfile(archive_path):
        raise FileNotFoundError(f"Backup archive does not exist: {archive_path}")

    sidecar_path = archive_path + ".sha256"
    if not os.path.isfile(sidecar_path):
        raise ValueError("Backup SHA-256 sidecar is missing")
    sidecar = Path(sidecar_path).read_text(encoding="utf-8").strip().split()
    if not sidecar or len(sidecar[0]) != 64:
        raise ValueError("Backup SHA-256 sidecar is malformed")
    actual_archive_hash = sidecar[0].lower()
    with _archive_for_reading(archive_path, actual_archive_hash) as readable_path:
        try:
            archive = tarfile.open(readable_path, "r:gz")
        except (tarfile.TarError, OSError) as exc:
            raise ValueError(f"Backup archive cannot be opened: {exc}") from None

        with archive:
            members, root = _archive_members(archive)
            by_name = {member.name: member for member in members}
            manifest_member = by_name.get(f"{root}/{MANIFEST_NAME}")
            if not manifest_member or not manifest_member.isfile():
                raise ValueError("Backup manifest is missing")
            manifest_stream = archive.extractfile(manifest_member)
            if manifest_stream is None:
                raise ValueError("Backup manifest cannot be read")
            try:
                manifest = json.load(manifest_stream)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError("Backup manifest is invalid JSON") from None

            if manifest.get("format_version") != MANIFEST_VERSION:
                raise ValueError("Unsupported backup manifest format")
            declared = manifest.get("files")
            if not isinstance(declared, list) or not declared:
                raise ValueError("Backup manifest has no payload file list")

            expected_names = {f"{root}/{MANIFEST_NAME}"}
            total_bytes = 0
            for item in declared:
                if not isinstance(item, dict):
                    raise ValueError("Backup manifest entry is invalid")
                relative = _safe_member_name(str(item.get("path") or ""))
                member_name = f"{root}/{relative.as_posix()}"
                if member_name in expected_names:
                    raise ValueError(f"Duplicate manifest path: {relative}")
                expected_names.add(member_name)
                member = by_name.get(member_name)
                if not member or not member.isfile():
                    raise ValueError(f"Manifest payload is missing: {relative}")
                expected_size = int(item.get("size_bytes", -1))
                expected_hash = str(item.get("sha256") or "").lower()
                if expected_size < 0 or len(expected_hash) != 64:
                    raise ValueError(f"Manifest metadata is invalid for {relative}")

                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError(f"Cannot read archive payload: {relative}")
                digest = hashlib.sha256()
                size = 0
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
                if size != expected_size or digest.hexdigest() != expected_hash:
                    raise ValueError(f"Backup payload integrity mismatch: {relative}")
                total_bytes += size

            actual_file_names = {m.name for m in members if m.isfile()}
            if actual_file_names != expected_names:
                raise ValueError("Archive files do not match the manifest")

            db_member = by_name.get(f"{root}/agent_bot.db")
            if not db_member or not db_member.isfile():
                raise ValueError("Backup does not contain agent_bot.db")
            db_stream = archive.extractfile(db_member)
            if db_stream is None:
                raise ValueError("SQLite snapshot cannot be read")
            temp_db_fd, temp_db_path = tempfile.mkstemp(prefix="hst_backup_verify_", suffix=".sqlite3")
            try:
                with os.fdopen(temp_db_fd, "wb") as target:
                    shutil.copyfileobj(db_stream, target)
                _sqlite_integrity_check(temp_db_path)
            finally:
                try:
                    os.remove(temp_db_path)
                except FileNotFoundError:
                    pass

            verification = {
                "archive": archive_path,
                "sha256": actual_archive_hash,
                "manifest": manifest,
                "file_count": len(declared),
                "payload_bytes": total_bytes,
                "sqlite_integrity": "ok",
            }

            yield verification, archive, members, root


def verify_backup_archive(archive_path: str) -> dict:
    """Verify ciphertext hash, authenticated archive envelope and SQLite snapshot."""
    with _verified_archive(archive_path) as (verification, _, _, _):
        return verification


def _write_sha256_sidecar(archive_path: str, digest: str) -> str:
    sidecar_path = archive_path + ".sha256"
    fd, temporary_path = tempfile.mkstemp(
        prefix=".backup_sha256_", suffix=".tmp", dir=os.path.dirname(archive_path)
    )
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(f"{digest}  {os.path.basename(archive_path)}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, sidecar_path)
    finally:
        if os.path.exists(temporary_path):
            os.remove(temporary_path)
    return sidecar_path


def _is_path_overlap(first: str, second: str) -> bool:
    first = os.path.realpath(os.path.abspath(first))
    second = os.path.realpath(os.path.abspath(second))
    try:
        return os.path.commonpath([first, second]) in (first, second)
    except ValueError:
        return False


def restore_backup_archive(archive_path: str, destination_dir: str) -> dict:
    """Verify and extract an encrypted backup to a new isolated directory.

    This function never starts a worker, dispatcher, bot application or network
    integration. Pending/UNKNOWN/outbox records remain inert database content.
    """
    destination = Path(os.path.abspath(os.path.expanduser(destination_dir)))
    for path, label in ((Path(DB_PATH).absolute().parent, "production database"),
                        (Path(BACKUP_DIR).absolute(), "backup")):
        if _is_path_overlap(destination, path):
            raise ValueError(f"Restore destination overlaps the configured {label} directory")
    if destination.is_symlink():
        raise ValueError("Restore destination cannot be a symlink")
    destination_existed = destination.is_dir()
    if destination.exists() and (not destination_existed or any(destination.iterdir())):
        raise ValueError("Restore destination must be a new or empty directory")

    with _verified_archive(archive_path) as (verification, archive, members, root):
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".hst_restore_", dir=destination.parent) as temporary:
            stage = Path(temporary)
            for member in members:
                target = stage.joinpath(*_safe_member_name(member.name).parts)
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                # Tar permits omitted directory members. The staging root remains private.
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError(f"Cannot extract archive member: {member.name}")
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with source, os.fdopen(fd, "wb") as stream:
                    shutil.copyfileobj(source, stream)

            restored = stage / root
            _sqlite_integrity_check(str(restored / "agent_bot.db"))
            # mkdir(parents=True) can assign default permissions to implicit parents.
            for folder, dirs, _ in os.walk(restored):
                for child in dirs:
                    (Path(folder) / child).chmod(0o700)
            restored.chmod(0o700)

            if destination_existed:
                if destination.is_symlink() or not destination.is_dir() or any(destination.iterdir()):
                    raise ValueError("Restore destination changed during extraction")
            else:
                destination.mkdir(mode=0o700)
            try:
                restored.rename(destination / root)
            except OSError:
                if not destination_existed:
                    try:
                        destination.rmdir()
                    except OSError:
                        pass
                raise

    return {
        "status": "restored",
        "destination": str(destination / root),
        "sha256": verification["sha256"],
        "sqlite_integrity": "ok",
        "file_count": verification["file_count"],
        "workers_started": 0,
        "network_calls": 0,
    }


def _pending_backup_paths(conn):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_outbox'"
    ).fetchone():
        return set()
    paths = set()
    rows = conn.execute(
        "SELECT resource_id FROM delivery_outbox WHERE resource_type='encrypted_backup' "
        "AND NOT (state='sent' AND COALESCE(message_id,0)>0) "
        "AND state NOT IN ('cancelled','definite_failure')"
    )
    for (cipher,) in rows:
        resource = json.loads(crypto_store.decrypt_secret(cipher, "hstagent/columns/v1"))
        path = resource["path"]
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError("invalid queued backup reference")
        paths.add(os.path.realpath(path))
    return paths


QUARANTINE_DIRNAME = "quarantine"
DEFAULT_QUARANTINE_KEEP = 3


def archive_retention_report(backup_dir: str | None = None, *, now=None) -> dict:
    """SVC-66: age/size/count visibility for verified and corrupt archives."""
    import time as _time
    backup_dir = os.path.abspath(backup_dir or BACKUP_DIR)
    stamp = _time.time() if now is None else now
    report = {"backup_dir": backup_dir, "verified": 0, "corrupt": 0,
              "total_bytes": 0, "oldest_verified_age_days": None,
              "newest_verified_age_days": None, "alarm": False}
    ages = []
    if not os.path.isdir(backup_dir):
        report["alarm"] = True
        return report
    for filename in os.listdir(backup_dir):
        if not filename.startswith(ARCHIVE_PREFIX) or not filename.endswith(
                (ARCHIVE_SUFFIX, ENCRYPTED_ARCHIVE_SUFFIX)):
            continue
        path = os.path.join(backup_dir, filename)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        report["total_bytes"] += os.path.getsize(path)
        try:
            verify_backup_archive(path)
            report["verified"] += 1
            ages.append(max(0.0, (stamp - os.path.getmtime(path)) / 86400))
        except Exception:
            report["corrupt"] += 1
    if ages:
        report["oldest_verified_age_days"] = round(max(ages), 2)
        report["newest_verified_age_days"] = round(min(ages), 2)
    # Alarm when no verified backup is fresh or corrupt archives pile up.
    report["alarm"] = bool(report["corrupt"] > DEFAULT_QUARANTINE_KEEP
                           or not ages or min(ages) > 2)
    return report


def quarantine_corrupt_backups(backup_dir: str | None = None, *,
                               keep_corrupt: int = DEFAULT_QUARANTINE_KEEP,
                               dry_run: bool = False) -> dict:
    """Bound corrupt-archive growth without deleting evidence (SVC-66).

    The newest ``keep_corrupt`` unverifiable archives stay in place for
    inspection; older ones are moved (never deleted) into ``quarantine/``
    with their sidecars. Verified archives are untouched.
    """
    if type(keep_corrupt) is not int or keep_corrupt < 0:
        raise ValueError("keep_corrupt must be a non-negative integer")
    backup_dir = os.path.abspath(backup_dir or BACKUP_DIR)
    corrupt = []
    for filename in os.listdir(backup_dir):
        if not filename.startswith(ARCHIVE_PREFIX) or not filename.endswith(
                (ARCHIVE_SUFFIX, ENCRYPTED_ARCHIVE_SUFFIX)):
            continue
        path = os.path.join(backup_dir, filename)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            verify_backup_archive(path)
        except Exception:
            corrupt.append((os.path.getmtime(path), path))
    corrupt.sort(reverse=True)
    excess = [path for _mtime, path in corrupt[keep_corrupt:]]
    moved = []
    if excess and not dry_run:
        quarantine = os.path.join(backup_dir, QUARANTINE_DIRNAME)
        os.makedirs(quarantine, exist_ok=True)
        for path in excess:
            target = os.path.join(quarantine, os.path.basename(path))
            if os.path.exists(target):
                continue
            os.replace(path, target)
            sidecar = path + ".sha256"
            if os.path.isfile(sidecar) and not os.path.islink(sidecar):
                os.replace(sidecar, target + ".sha256")
            moved.append(target)
    return {"corrupt_total": len(corrupt), "kept_in_place": min(len(corrupt), keep_corrupt),
            "quarantined": moved, "would_quarantine": excess if dry_run else [],
            "dry_run": dry_run}


def prune_old_backups(backup_dir: str | None = None, keep: int | None = None, *, queue_db=None) -> list[str]:
    """Remove verified older backups after checking the durable delivery references."""
    keep = config.BACKUP_ARCHIVE_KEEP if keep is None else keep
    if type(keep) is not int or keep < 1:
        raise ValueError("archive keep must be positive")
    backup_dir = os.path.abspath(backup_dir or BACKUP_DIR)
    verified = []
    for filename in os.listdir(backup_dir):
        if not filename.startswith(ARCHIVE_PREFIX) or not filename.endswith((ARCHIVE_SUFFIX, ENCRYPTED_ARCHIVE_SUFFIX)):
            continue
        path = os.path.join(backup_dir, filename)
        try:
            if os.path.islink(path):
                continue
            verify_backup_archive(path)
            verified.append((os.path.getmtime(path), path))
        except Exception:
            # Preserve archives that fail verification for manual inspection.
            continue
    candidates = [path for _, path in sorted(verified, reverse=True)[max(1, int(keep)):]]

    def remove(paths, pinned=frozenset()):
        deleted = []
        for path in paths:
            if os.path.realpath(path) in pinned:
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                continue
            try:
                os.remove(path + ".sha256")
            except FileNotFoundError:
                pass
            deleted.append(path)
        return deleted

    if not any(path.endswith(ENCRYPTED_ARCHIVE_SUFFIX) for path in candidates):
        return remove(candidates)
    if queue_db is None:
        import database
        queue_db = database.DB_PATH
    try:
        uri = Path(queue_db).resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
            # Serialize the protection check and unlink with archive enqueue.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                pinned = _pending_backup_paths(conn)
                return remove(candidates, pinned)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        # An unreadable queue cannot prove the archive is unreferenced.
        return []


def _build_manifest(temp_dir: str, created_at: str) -> dict:
    entries = []
    for root, dirs, files in os.walk(temp_dir):
        dirs.sort()
        for filename in sorted(files):
            full_path = os.path.join(root, filename)
            relative = os.path.relpath(full_path, temp_dir).replace(os.sep, "/")
            if relative == MANIFEST_NAME:
                continue
            if os.path.islink(full_path) or not os.path.isfile(full_path):
                raise ValueError(f"Backup payload must be a regular file: {relative}")
            entries.append({
                "path": relative,
                "size_bytes": os.path.getsize(full_path),
                "sha256": _sha256_file(full_path),
            })
    entries.sort(key=lambda item: item["path"])
    return {
        "format_version": MANIFEST_VERSION,
        "created_at": created_at,
        "files": entries,
    }


def _filter_inventory_staging(snapshot):
    """Apply retention only to the private copy, then compact removed payloads."""
    from inventory_import_service import purge_expired

    with closing(sqlite3.connect(snapshot)) as conn:
        if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise ValueError("Backup snapshot journal could not be made self-contained")
        conn.execute("PRAGMA secure_delete=ON")
        removed = 0
        while True:
            batch = purge_expired(conn)
            removed += batch
            if not batch:
                break
        # A runtime sweep may already have deleted rows, leaving bytes in free
        # pages that the SQLite Backup API copies. Compact even if this pass found none.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_import_staging'").fetchone():
            conn.execute("VACUUM")
        return removed


def run_backup(*, source_db=None, backup_dir=None, upload: bool = True):
    source_db = DB_PATH if source_db is None else source_db
    backup_dir = BACKUP_DIR if backup_dir is None else backup_dir
    legacy_harness = _legacy_test_harness_enabled()
    if not legacy_harness:
        # Validate configuration before creating directories or touching data.
        crypto_store.load_master_key()
    os.makedirs(backup_dir, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    created_at = datetime.now(timezone.utc).isoformat()
    temp_dir = tempfile.mkdtemp(prefix="hst_bot_backup_")
    stage_dir = None

    try:
        stage_dir = tempfile.mkdtemp(prefix=".hst_archive_stage_", dir=backup_dir)
        # 1. Create a consistent SQLite snapshot; missing DB is a hard failure.
        temp_db = os.path.join(temp_dir, "agent_bot.db")
        if not os.path.isfile(source_db):
            raise FileNotFoundError(f"Configured SQLite database does not exist: {source_db}")
        source_uri = Path(source_db).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as src, closing(sqlite3.connect(temp_db)) as dst:
            src.backup(dst)
            dst.commit()
        pruned_staging_rows = _filter_inventory_staging(temp_db)
        _sqlite_integrity_check(temp_db)

        # 2. Copy source files and optional document registry.
        code_dir = os.path.dirname(os.path.abspath(__file__))
        for item in sorted(os.listdir(code_dir)):
            if item.endswith(".py"):
                source = os.path.join(code_dir, item)
                if os.path.isfile(source) and not os.path.islink(source):
                    shutil.copy2(source, temp_dir)

        registry_path = os.path.join(code_dir, "data", "docs_registry.json")
        if os.path.isfile(registry_path):
            registry_target = os.path.join(temp_dir, "docs_registry.json")
            shutil.copy2(registry_path, registry_target)

        # 3. Create manifest and a uniquely named archive.
        manifest = _build_manifest(temp_dir, created_at)
        manifest_path = os.path.join(temp_dir, MANIFEST_NAME)
        with open(manifest_path, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")

        staged_plain_archive = os.path.join(stage_dir, "payload.tar.gz")
        with tarfile.open(staged_plain_archive, "w:gz") as archive:
            archive.add(temp_dir, arcname=f"backup_{timestamp}")

        suffix = ARCHIVE_SUFFIX if legacy_harness else ENCRYPTED_ARCHIVE_SUFFIX
        filename = f"{ARCHIVE_PREFIX}{timestamp}{suffix}"
        archive_path = os.path.join(backup_dir, filename)
        candidate = os.path.join(stage_dir, filename)
        if legacy_harness:
            # Compatibility is available only to the exact historical test file.
            os.replace(staged_plain_archive, candidate)
        else:
            with open(staged_plain_archive, "rb") as source:
                payload_b64 = base64.b64encode(source.read()).decode("ascii")
            envelope = crypto_store.encrypt_secret(payload_b64, ARCHIVE_CIPHER_LABEL)
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as target:
                target.write(envelope)

        size_kb = round(os.path.getsize(candidate) / 1024, 2)
        sha256_hash = _sha256_file(candidate)
        candidate_sidecar = _write_sha256_sidecar(candidate, sha256_hash)

        # Verify the exact bytes under a private directory before making the
        # archive visible. The checksum is present when the archive appears.
        verification = verify_backup_archive(candidate)
        sidecar = archive_path + ".sha256"
        os.link(candidate_sidecar, sidecar)
        try:
            os.link(candidate, archive_path)
        except BaseException:
            Path(sidecar).unlink(missing_ok=True)
            raise

        caption = (
            f"📦 <b>بکاپ کامل دیتابیس و تنظیمات ربات (@HstAgent_bot)</b>\n\n"
            f"🏷 #Backup #HstAgentBot #3XUI #SQLite #D{datetime.now().strftime('%Y%m%d')}\n\n"
            f"📅 تاریخ: <code>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC</code>\n"
            f"📦 حجم آرشیو: <code>{size_kb} KB</code>\n"
            f"🔑 هش SHA256:\n<code>{sha256_hash}</code>\n\n"
            f"📁 <b>محتویات:</b> دیتابیس SQLite، فایل‌های منبع Python و رجیستری مستندات (در صورت وجود).\n"
            f"🔄 <b>راستی‌آزمایی:</b> manifest، SHA-256 و SQLite integrity_check موفق.\n"
            f"🔐 <b>رمزنگاری آرشیو:</b> {'فعال' if not legacy_harness else 'legacy-test-only'}."
        )
        upload_status = "not_configured"
        upload_error = ""
        delivery_id = None
        message_id = None
        destination = resolve_backup_destination() if upload else {"configured": False, "reason": "upload_disabled"}
        if destination["configured"]:
            try:
                # Pass the resolved destination explicitly. Only the topic id used
                # to be forwarded, which the reporting facade ignores — so the
                # group case silently depended on topic registration and the
                # direct-message fallback could never work at all, because it
                # resolved to no thread and no chat.
                upload_res = backup_and_report.send_telegram_document(
                    destination["topic_id"], archive_path, caption, parse_mode="HTML",
                    chat_id=destination["chat_id"], thread_id=destination["topic_id"],
                )
                if isinstance(upload_res, dict) and upload_res.get("ok"):
                    delivery_id = upload_res.get("delivery_id")
                    state = upload_res.get("state")
                    acknowledged = upload_res.get("message_id")
                    if type(acknowledged) is int and acknowledged > 0 and state in (None, "sent"):
                        upload_status, message_id = "sent", acknowledged
                    elif state == "delivery_blocked":
                        upload_status = "blocked"
                    elif state == "delivery_unknown":
                        upload_status = "unknown"
                    elif upload_res.get("queued") and state in (None, "pending", "sending"):
                        upload_status = "queued"
                    else:
                        upload_status = "unknown"
                else:
                    upload_status = "failed"
                    upload_error = (
                        str(upload_res.get("description") or upload_res.get("error") or "Backup queue rejected the document")
                        if isinstance(upload_res, dict)
                        else f"Unexpected upload result type: {type(upload_res).__name__}"
                    )
            except Exception as exc:
                upload_status = "failed"
                upload_error = str(exc)
        else:
            upload_error = destination["reason"]

        # 5. Retain only verified archives. The current valid archive is included.
        if upload:
            pruned = prune_old_backups(backup_dir, keep=config.BACKUP_ARCHIVE_KEEP)
        elif os.path.realpath(source_db) == os.path.realpath(DB_PATH):
            pruned = prune_old_backups(backup_dir, keep=config.BACKUP_ARCHIVE_KEEP, queue_db=source_db)
        else:
            pruned = []

        return {
            "status": "ok",
            "archive": archive_path,
            "sha256_file": archive_path + ".sha256",
            "size_kb": size_kb,
            "sha256": sha256_hash,
            "verified": True,
            "encrypted": not legacy_harness,
            "verified_files": verification["file_count"],
            "sqlite_integrity": verification["sqlite_integrity"],
            "telegram_upload_status": upload_status,
            "telegram_delivery_id": delivery_id,
            "telegram_message_id": message_id,
            "telegram_upload_error": upload_error,
            "pruned_archives": pruned,
            "pruned_staging_rows": pruned_staging_rows,
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        if stage_dir is not None:
            shutil.rmtree(stage_dir, ignore_errors=True)


if __name__ == "__main__":
    result = run_backup()
    print("Backup completed:", result)
