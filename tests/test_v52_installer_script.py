"""Static contract tests for the HstAgentBot v1.2.0 installer."""
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "hstagentbot-installer.sh"
GUIDE = ROOT / "docs" / "INSTALLER_FA.md"
README = ROOT / "README.md"


def _installer_text() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def test_installer_exists_and_passes_bash_syntax():
    assert INSTALLER.is_file()
    bash = shutil.which("bash")
    assert bash, "bash is required"
    result = subprocess.run(
        [bash, "-n", str(INSTALLER)], cwd=ROOT,
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_installer_help_exits_successfully():
    result = subprocess.run(
        ["bash", str(INSTALLER), "--help"], cwd=ROOT,
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    for option in ("--check-only", "--skip-tests", "--update", "--ref REF",
                   "--service-name NAME", "--service-user NAME", "--advanced"):
        assert option in result.stdout


def test_base_tests_and_migration_smoke_use_opposite_flags():
    source = _installer_text()
    assert re.search(
        r'env\s+.*?V52_MIGRATIONS_ENABLED=0\s+V52_UI_ENABLED=""\s+BACKUP_ENCRYPTION_KEY=""'
        r'\s+HSTAGENTBOT_INTEGRATIONS_PATH=""\s+DB_PATH=', source
    )
    smoke = re.search(
        r"run_migration_smoke_test\(\)(.*?)(?=^run_project_tests\(\))",
        source, flags=re.MULTILINE | re.DOTALL,
    )
    assert smoke, "run_migration_smoke_test is missing"
    for required in (
        "V52_MIGRATIONS_ENABLED=1", "database.init_db()",
        "database.upsert_account_record(", "PRAGMA integrity_check",
        "PRAGMA foreign_key_check",
    ):
        assert required in smoke.group(1)


def test_interactive_reads_use_dev_tty_when_available():
    source = _installer_text()
    assert "[[ -r /dev/tty ]]" in source
    assert re.search(r"read_input\(\).*?</dev/tty", source, re.DOTALL)
    assert re.search(r"read_secret\(\).*?</dev/tty", source, re.DOTALL)


def test_installer_docs_and_readme_contain_no_real_tokens_or_keys():
    token_pattern = re.compile(r"\b[0-9]{6,}:[A-Za-z0-9_-]{30,}\b")
    key_assignment = re.compile(
        r"(?im)^\s*BACKUP_ENCRYPTION_KEY\s*=\s*[A-Za-z0-9_+/=-]{40,}\s*$"
    )
    for path in (INSTALLER, GUIDE, README):
        assert path.is_file(), f"missing scan target: {path}"
        content = path.read_text(encoding="utf-8")
        assert not token_pattern.search(content), f"possible Telegram token in {path}"
        assert not key_assignment.search(content), f"possible live encryption key in {path}"



def test_v12_selects_system_python_and_readable_virtualenv():
    source = _installer_text()
    assert 'if [[ -x /usr/bin/python3 ]]; then' in source
    assert '/root/*|/home/*)' in source
    assert 'chmod -R a+rX "$VENV_DIR"' in source
    assert 'SYSTEM_PYTHON="$resolved"' in source


def test_v12_build_metadata_and_service_name_contract():
    source = _installer_text()
    assert 'git config --system' not in source
    assert 'BUILD_COMMIT "$REPO_HEAD" "$env_file"' in source
    assert '>"$INSTALL_DIR/.build_info"' in source or '> "$INSTALL_DIR/.build_info"' in source
    assert 'SERVICE_NAME="' + chr(36) + '{HSTAGENTBOT_SERVICE_NAME:-hstagentbot}"' in source


def test_v12_minimal_inputs_and_v52_bootstrap_contract():
    source = _installer_text()
    assert 'Report supergroup ID [$main_group_id; 0 to disable]' in source
    assert 'V52_MIGRATIONS_ENABLED "1"' in source
    assert 'V52_UI_ENABLED "0"' in source
    assert 'V52_UI_ENABLED "1"' not in source
    assert 'database.bootstrap_v52_installation(' in source
    assert 'await bot.get_me()' in source
    assert '--service-name NAME' in source and '--advanced' in source


def test_cutover_orders_preflight_before_stop_and_rollback_before_launch(tmp_path):
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    stubs = """
INSTALL_DIR="$PWD/install"
mkdir "$INSTALL_DIR"
: > "$PWD/fixture.db"
REF=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REPO_REF="$REF"
UPDATE_APPROVED=1
for action in print_banner require_root setup_logging_and_lock check_supported_os install_system_dependencies \
    prompt_install_paths verify_existing_checkout_is_safe ensure_service_account configure_environment \
    prepare_runtime_paths apply_permissions write_systemd_unit write_gateway_and_backup_units \
    gateway_health_check write_install_report print_summary evaluate_readiness sleep; do
    eval "$action() { :; }"
done
prepare_candidate() { echo PREFLIGHT; [[ "$FAULT" != preflight ]]; CANDIDATE_DIR="$PWD/stage"; mkdir "$CANDIDATE_DIR"; }
snapshot_configuration() { RECOVERY_DIR="$CANDIDATE_DIR/recovery"; mkdir "$RECOVERY_DIR"; phase stopping; }
stop_installed_service() { echo STOP; }
checkout_source() { echo CHECKOUT; }
resolve_database_path() { echo "$PWD/fixture.db"; }
snapshot_database() { echo SNAPSHOT; }
sqlite_snapshot() { :; }
backup_existing_database() { echo MIGRATE; [[ "$FAULT" != migrate ]]; }
rollback_prestart() { echo RESTORE; echo OLD_START; }
git() { echo "$REF"; }
systemctl() {
    echo "systemctl $*"
    if [[ "$1" == restart && "$FAULT" == start ]]; then return 1; fi
}
main
"""
    for fault in ("preflight", "migrate", "start", "none"):
        work = tmp_path / fault
        work.mkdir()
        run = subprocess.run(["bash", "-c", f"FAULT={fault}\n" + source + stubs],
                             cwd=work, text=True, capture_output=True)
        assert (run.returncode == 0) == (fault == "none"), run.stderr
        if fault == "preflight":
            assert "STOP" not in run.stdout and "RESTORE" not in run.stdout
            continue
        assert run.stdout.index("PREFLIGHT") < run.stdout.index("STOP") < run.stdout.index("SNAPSHOT")
        assert run.stdout.index("SNAPSHOT") < run.stdout.index("CHECKOUT") < run.stdout.index("MIGRATE")
        if fault == "migrate":
            assert "RESTORE" in run.stdout and "OLD_START" in run.stdout
            assert "systemctl restart" not in run.stdout
        else:
            assert "systemctl restart" in run.stdout and "RESTORE" not in run.stdout


def test_check_only_does_not_enter_persistent_installer_steps(tmp_path):
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    script = """
require_root() { :; }
check_supported_os() { :; }
check_required_commands() { :; }
python_prerequisites() { :; }
setup_logging_and_lock() { touch forbidden-log; }
check_install_path() { :; }
INSTALL_DIR="$PWD/uninstalled"
CHECK_ONLY=1
main
"""
    run = subprocess.run(["bash", "-c", source + script], cwd=tmp_path,
                         text=True, capture_output=True)
    assert run.returncode == 0 and not list(tmp_path.iterdir())


def test_pre_migration_backup_uses_verified_encrypted_offline_archive(tmp_path, monkeypatch):
    import base64
    import os
    import sqlite3
    import sys

    db = tmp_path / "source.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE fixture (value TEXT)")
        conn.execute("INSERT INTO fixture VALUES ('secret rehearsal row')")
    archives = tmp_path / "archives"
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("BACKUP_DIR", str(archives))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(bytes(range(32))).decode())
    code = re.search(r"<<'PYBACKUP'\n(.*?)\nPYBACKUP", _installer_text(), re.DOTALL).group(1)
    run = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=os.environ.copy(),
                         text=True, capture_output=True)
    assert run.returncode == 0, run.stderr
    files = list((archives / "pre-migration").iterdir())
    assert len(files) == 2 and any(path.name.endswith(".sha256") for path in files)
    assert all(b"secret rehearsal row" not in path.read_bytes() for path in files)
    assert not list(archives.rglob("*.sqlite3"))


def test_install_permissions_keep_private_data_and_archives_private(tmp_path):
    from stat import S_IMODE

    repo = tmp_path / "checkout"
    repo.mkdir()
    for directory in ("data", "backups", "logs", ".venv", "scripts"):
        (repo / directory).mkdir(mode=0o750)
    script = repo / "scripts" / "hstagentbot-installer.sh"
    script.write_text("# tracked source")
    for name in (".env", "data/agent_bot.db", "backups/fixture.enc", "custom.sqlite3"):
        path = repo / name
        path.touch(mode=0o600)
    for args in (["init", "-q"], ["add", "scripts"],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # The CI account has no reason to change ownership, but chmod is exercised for real.
    for name in ("chown", "install"):
        stub = fake_bin / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    env = {**__import__("os").environ, "PATH": f"{fake_bin}:{__import__('os').environ['PATH']}"}
    run = subprocess.run(
        ["bash", "-c", source + '\nINSTALL_DIR="$PWD"\nVENV_DIR="$PWD/.venv"\napply_permissions'],
        cwd=repo, env=env, text=True, capture_output=True,
    )
    assert run.returncode == 0, run.stderr
    assert S_IMODE(script.stat().st_mode) == 0o755
    assert S_IMODE((repo / ".env").stat().st_mode) == 0o640
    for name in ("data/agent_bot.db", "backups/fixture.enc", "custom.sqlite3"):
        assert S_IMODE((repo / name).stat().st_mode) == 0o600


def test_missing_key_stops_existing_install_without_replacing_configuration(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("BACKUP_ENCRYPTION_KEY=\n")
    (tmp_path / "existing.db").touch()
    monkeypatch.delenv("BACKUP_ENCRYPTION_KEY", raising=False)
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    stubs = """
resolve_database_path() { printf '%s\n' "$PWD/existing.db"; }
inspect_existing_encryption() { echo 1; }
openssl() { echo "unexpected key generation" >&2; exit 5; }
configure_backup_key "$PWD/.env"
"""
    run = subprocess.run(["bash", "-c", source + stubs], cwd=tmp_path, text=True, capture_output=True)
    assert run.returncode != 0 and "requires its original" in run.stdout
    assert "unexpected key generation" not in run.stderr
    assert env_file.read_text() == "BACKUP_ENCRYPTION_KEY=\n"


def test_wal_snapshot_and_restore_use_sqlite_not_file_copy(tmp_path):
    import sqlite3
    import sys
    import os

    db, saved = tmp_path / "working.db", tmp_path / "saved.db"
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    command = '\nSYSTEM_PYTHON="$PYTHON_BIN"\nsqlite_snapshot "$SOURCE_DB" "$TARGET_DB"'

    with sqlite3.connect(db) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE fixture (value TEXT)")
        live.execute("INSERT INTO fixture VALUES ('before')")
        live.commit()
        assert (tmp_path / "working.db-wal").exists()
        result = subprocess.run(["bash", "-c", source + command], cwd=tmp_path,
                                env={**os.environ, "SOURCE_DB": str(db), "TARGET_DB": str(saved),
                                     "PYTHON_BIN": sys.executable}, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        live.execute("UPDATE fixture SET value='after'")
        live.commit()
    restore = subprocess.run(["bash", "-c", source + command], cwd=tmp_path,
                             env={**os.environ, "SOURCE_DB": str(saved), "TARGET_DB": str(db),
                                  "PYTHON_BIN": sys.executable}, text=True, capture_output=True)
    assert restore.returncode == 0, restore.stderr
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT value FROM fixture").fetchall() == [("before",)]



def test_rollback_retry_does_not_restore_over_old_worker_writes(tmp_path):
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    script = """
INSTALL_DIR="$PWD/install"
UNIT_DIR="$PWD/units"
RECOVERY_DIR="$PWD/recovery"
SERVICE_NAME=fixture
mkdir -p "$INSTALL_DIR" "$UNIT_DIR" "$RECOVERY_DIR"/{files,units}
printf '%s\\n' old >"$RECOVERY_DIR/old_head"
printf '%s\\n' "$PWD/working.db" >"$RECOVERY_DIR/db_path"
printf '%s\\n' fixture.service fixture-backup.timer >"$RECOVERY_DIR/active"
stop_installed_service() { echo STOP; }
git() { echo CHECKOUT; }
sqlite_snapshot() { echo RESTORE; }
systemctl() {
    if [[ "$*" == 'start fixture-backup.timer' && ! -e "$PWD/failed-once" ]]; then
        touch "$PWD/failed-once"
        return 1
    fi
    echo "systemctl $*"
}
phase migrating
if rollback_prestart; then exit 1; fi
[[ "$(cat "$RECOVERY_DIR/phase")" == old_start_attempted ]]
rollback_prestart
[[ "$(cat "$RECOVERY_DIR/phase")" == rolled_back ]]
"""
    run = subprocess.run(["bash", "-c", source + script], cwd=tmp_path,
                         text=True, capture_output=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines().count("RESTORE") == 1
    assert run.stdout.splitlines().count("systemctl start fixture.service") == 2
    assert "start fixture-gateway.service" not in run.stdout
