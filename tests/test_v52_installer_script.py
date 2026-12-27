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
        r'env\s+V52_MIGRATIONS_ENABLED=0\s+V52_UI_ENABLED=""\s+BACKUP_ENCRYPTION_KEY=""'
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
    assert 'git config --system --add safe.directory "$INSTALL_DIR" || true' in source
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


def test_cutover_failure_keeps_rollout_off_and_prevents_restart(tmp_path):
    # Run the real orchestration with all host operations replaced by recording stubs.
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    stubs = """
for action in print_banner require_root setup_logging_and_lock check_supported_os install_system_dependencies \
    prompt_install_paths verify_source_contract ensure_service_account configure_environment \
    prepare_runtime_paths run_project_tests apply_permissions write_systemd_unit \
    write_gateway_and_backup_units gateway_health_check write_install_report print_summary sleep; do
    eval "$action() { :; }"
done
checkout_source() { stop_installed_service; echo CHECKOUT; }
backup_existing_database() { echo CUTOVER; return "$CUTOVER_RC"; }
set_env_value() { echo "env $1 $2"; }
systemctl() { if [[ $1 == show ]]; then echo loaded; else echo "systemctl $*"; fi; }
main
"""
    for code in (1, 0):
        run = subprocess.run(["bash", "-c", f"CUTOVER_RC={code}\n" + source + stubs],
                             cwd=tmp_path, text=True, capture_output=True)
        assert run.returncode == code
        assert run.stdout.index("systemctl stop") < run.stdout.index("CHECKOUT") < run.stdout.index("CUTOVER")
        # CP0166 gateway/backup units release the DB before cutover too.
        for unit in ("hstagentbot-backup.timer", "hstagentbot-gateway.service"):
            assert run.stdout.index(f"systemctl stop {unit}") < run.stdout.index("CHECKOUT")
        if code:
            assert "systemctl restart" not in run.stdout and "env V52_UI_ENABLED 1" not in run.stdout
            assert "systemctl start hstagentbot-backup.timer" not in run.stdout
        else:
            assert run.stdout.index("CUTOVER") < run.stdout.index("systemctl restart")
            assert run.stdout.index("CUTOVER") < run.stdout.index(
                "systemctl restart hstagentbot-gateway.service")
            assert "systemctl start hstagentbot-backup.timer" in run.stdout
            assert "env V52_UI_ENABLED 1" not in run.stdout


def test_existing_checkout_stops_service_before_writing_source(tmp_path):
    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    stubs = """
check_install_path() { :; }
verify_existing_checkout_is_safe() { :; }
git() {
    case "$3" in
        rev-parse) echo "fixture-commit" ;;
        checkout) echo CHECKOUT ;;
        reset) echo RESET ;;
    esac
}
systemctl() {
    if [[ $1 == show ]]; then echo loaded; else echo STOP; return "$STOP_RC"; fi
}
checkout_source
"""
    for code in (1, 0):
        run = subprocess.run(
            ["bash", "-c", source + f'\nINSTALL_DIR="$PWD"\nUPDATE_APPROVED=1\nSTOP_RC={code}\n' + stubs],
            cwd=tmp_path, text=True, capture_output=True,
        )
        assert run.returncode == code
        if code:
            assert "CHECKOUT" not in run.stdout and "RESET" not in run.stdout
        else:
            assert run.stdout.index("STOP") < run.stdout.index("CHECKOUT") < run.stdout.index("RESET")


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
