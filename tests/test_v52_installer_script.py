"""Isolated shell and contract tests for the HstAgentBot v1.2.0 installer."""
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


def _cutover(tmp_path, fault="none", *, fresh=False, recover=False):
    """Run the installer entry point against local files and a fake service manager."""
    import os
    import sys

    source = _installer_text().rsplit('parse_args "$@"', 1)[0]
    fixture = r"""
INSTALL_DIR="$PWD/install"
UNIT_DIR="$PWD/units"
RUN_UNITS="$PWD/run"
BOOT_ID_FILE="$PWD/boot"
SERVICE_NAME=fixture
SYSTEM_PYTHON="$PYTHON_BIN"
mkdir -p "$UNIT_DIR" "$RUN_UNITS"
if [[ ! -f "$BOOT_ID_FILE" ]]; then
    echo boot1 > "$BOOT_ID_FILE"
    if [[ "$FRESH" == 0 ]]; then
        mkdir -p "$INSTALL_DIR"/{backups,data}
        echo original > "$INSTALL_DIR/.env"
        "$SYSTEM_PYTHON" -c 'import sqlite3; sqlite3.connect("install/data/agent_bot.db").execute("CREATE TABLE original (n)")'
        while read -r unit; do
            echo old > "$UNIT_DIR/$unit"
            echo disabled > "$UNIT_DIR/$unit.enabled"
        done < <(service_units)
        echo enabled > "$UNIT_DIR/fixture.service.enabled"
        touch "$UNIT_DIR/fixture.service.active" "$UNIT_DIR/fixture-backup.timer.active"
    fi
fi
for action in print_banner require_root setup_logging_and_lock check_supported_os install_system_dependencies \
    prompt_install_paths verify_existing_checkout_is_safe ensure_service_account apply_permissions \
    write_install_report print_summary evaluate_readiness sleep sync select_python; do
    eval "$action() { :; }"
done
stat() {
    case "$2" in
        %u) echo 0 ;;
        %u:%a) echo 0:700 ;;
        *) command stat "$@" ;;
    esac
}
git() { echo "GIT $*" >> "$PWD/events"; echo original; }
prepare_candidate() {
    echo PREFLIGHT >> events
    CANDIDATE_DIR="$PWD/.hstagentbot-stage.fixture"
    mkdir -p "$CANDIDATE_DIR/source"
    VENV_DIR="$CANDIDATE_DIR/venv"
    [[ "$FAULT" != preflight ]]
}
check_peak_space() { echo SPACE >> events; [[ "$FAULT" != space ]]; }
checkout_source() {
    echo CHECKOUT >> events
    mkdir -p "$INSTALL_DIR"/{data,backups}
    [[ "$FAULT" != checkout ]]
}
resolve_database_path() { echo "$INSTALL_DIR/data/agent_bot.db"; }
resolve_archive_path() { echo "$INSTALL_DIR/backups"; }
configure_environment() { echo new > "$INSTALL_DIR/.env"; }
prepare_runtime_paths() { :; }
backup_existing_database() {
    echo MIGRATE >> events
    "$SYSTEM_PYTHON" -c 'import sqlite3; sqlite3.connect("install/data/agent_bot.db").execute("CREATE TABLE migrated (n)")'
    if [[ "$FAULT" == crash ]]; then kill -KILL "$$"; fi
    [[ "$FAULT" != migrate && "$FAULT" != retry ]]
}
gateway_health_check() { [[ "$FAULT" != health ]]; }
systemctl() {
    local cmd="$1" unit="${2:-}" guard name state
    echo "SYSTEM $*" >> events
    case "$cmd" in
        daemon-reload)
            if [[ "$FAULT" == interrupt-arming && "$PHASE" == arming ]]; then kill -KILL "$$"; fi
            return 0
            ;;
        show)
            state=not-found
            if [[ -f "$UNIT_DIR/$unit" ]]; then state=loaded; fi
            if [[ "$3" == --property=LoadState ]]; then echo "$state"; return 0; fi
            if [[ "$3" == --property=ActiveState ]]; then
                if [[ -e "$UNIT_DIR/$unit.active" ]]; then echo active; else echo inactive; fi
                return 0
            fi
            echo "LoadState=$state"
            guard="$(guard_path "$unit")"
            if [[ -f "$guard" ]]; then
                echo "DropInPaths=$guard"
                if [[ "$FAULT" == override ]]; then echo "DropInPaths=/other.conf"; fi
                cat "$guard"
            fi
            ;;
        is-enabled) cat "$UNIT_DIR/$unit.enabled" ;;
        is-active) [[ -e "$UNIT_DIR/$3.active" ]] || return 3 ;;
        stop)
            if [[ ! -s "$INSTALL_DIR.installer-state" ]]; then exit 21; fi
            while read -r name; do
                grep -Fxq 'RefuseManualStart=yes' "$(guard_path "$name")" || exit 22
                grep -Fxq "AssertPathExists=$PERMIT_DIR/$name" "$(guard_path "$name")" || exit 23
            done < <(service_units)
            if [[ "$FAULT" == interrupt-stop ]]; then kill -KILL "$$"; fi
            rm -f "$UNIT_DIR/$unit.active"
            ;;
        start)
            if [[ "$unit" == *.target ]]; then
                name="$(sed -n 's/^Requires=//p' "$RUN_UNITS/$unit")"
                [[ -f "$PERMIT_DIR/$name" && -f "$(guard_path "$name")" ]] || exit 24
                echo "START $PHASE $name" >> events
                if [[ "$FAULT" == interrupt-start ]]; then kill -KILL "$$"; fi
                if [[ "$FAULT" == start ]]; then return 1; fi
                if [[ "$FAULT" == retry && "$PHASE" == old_start_attempted ]]; then return 1; fi
                touch "$UNIT_DIR/$name.active"
            else
                [[ "$unit" == fixture-backup.timer && ! -e "$(guard_path "$unit")" ]] || exit 25
                if [[ "$FAULT" == timer ]]; then return 1; fi
                touch "$UNIT_DIR/$unit.active"
            fi
            ;;
        enable) [[ "$PHASE" == committed && "$FRESH" == 1 ]] || exit 26 ;;
        *) exit 27 ;;
    esac
}
"""
    args = ["--recover"] if recover else ["--ref", "a" * 40, "--update"]
    return subprocess.run(
        ["bash", "-c", source + fixture + '\nparse_args "$@"\nmain\n', "fixture", *args],
        cwd=tmp_path, text=True, capture_output=True, timeout=30,
        env={"PATH": os.environ["PATH"], "PYTHON_BIN": sys.executable,
             "FAULT": fault, "FRESH": str(int(fresh))},
    )


def _tables(work):
    import sqlite3

    with sqlite3.connect(work / "install/data/agent_bot.db") as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_upgrade_rolls_back_only_before_launch_and_preserves_unit_state(tmp_path):
    for fault in ("preflight", "space", "checkout", "migrate", "start", "health", "none"):
        work = tmp_path / fault
        work.mkdir()
        result = _cutover(work, fault)
        events = (work / "events").read_text()
        assert (result.returncode == 0) == (fault == "none"), (fault, result.stdout, result.stderr, events)
        units = work / "units"
        marker = work / "install.installer-state"
        if fault in ("preflight", "space"):
            assert "SYSTEM stop" not in events and not marker.exists()
            assert not (work / ".hstagentbot-stage.fixture").exists()
            continue
        assert events.index("SPACE") < events.index("SYSTEM daemon-reload") < events.index("SYSTEM stop")
        assert events.index("SYSTEM stop") < events.index("CHECKOUT")
        assert "SYSTEM enable" not in events
        if fault in ("checkout", "migrate"):
            assert (work / "install/.env").read_text().strip() == "original"
            assert (units / "fixture.service").read_text().strip() == "old"
            assert _tables(work) == {"original"}
            assert "START old_start_attempted fixture.service" in events
            assert "START old_start_attempted fixture-gateway.service" not in events
            assert (units / "fixture-backup.timer.active").exists()
            assert not marker.exists()
        else:
            assert "START start_attempted fixture.service" in events
            assert _tables(work) == {"original", "migrated"}
            assert marker.exists() == (fault != "none")
            if marker.exists():
                assert len(list(units.glob("*.d/zzzz-hst-cutover.conf"))) == 4
                assert not list((work / "run").glob("*.permits/*"))
                assert _cutover(work, recover=True).returncode != 0
                assert "migrated" in _tables(work)
            else:
                assert not list(units.glob("*.d/*.conf"))


def test_initial_install_success_and_failure_retain_generated_state(tmp_path):
    for fault in ("none", "migrate", "health"):
        work = tmp_path / fault
        work.mkdir()
        run = _cutover(work, fault, fresh=True)
        events = (work / "events").read_text()
        assert (run.returncode == 0) == (fault == "none"), (run.stdout, run.stderr, events)
        assert (work / "install/.env").read_text().strip() == "new"
        assert _tables(work) == {"migrated"}
        assert ("SYSTEM enable" in events) == (fault == "none")
        assert (work / "install.installer-state").exists() == (fault != "none")


def test_crash_recovery_blocks_reboot_but_restores_same_boot(tmp_path):
    for reboot in (False, True):
        work = tmp_path / str(reboot)
        work.mkdir()
        assert _cutover(work, "crash").returncode == -9
        assert len(list((work / "units").glob("*.d/zzzz-hst-cutover.conf"))) == 4
        assert not list((work / "run").iterdir())
        if reboot:
            (work / "boot").write_text("boot2\n")
        run = _cutover(work, recover=True)
        assert (run.returncode == 0) == (not reboot), (run.stdout, run.stderr)
        assert ("migrated" in _tables(work)) == reboot
        assert (work / "install.installer-state").exists() == reboot
        assert ("START old_start_attempted" in (work / "events").read_text()) == (not reboot)


def test_retry_after_old_start_cannot_rewind_writes(tmp_path):
    import sqlite3

    assert _cutover(tmp_path, "retry").returncode != 0
    assert _tables(tmp_path) == {"original"}
    with sqlite3.connect(tmp_path / "install/data/agent_bot.db") as db:
        db.execute("INSERT INTO original VALUES (17)")
    run = _cutover(tmp_path, recover=True)
    assert run.returncode == 0, (run.stdout, run.stderr)
    with sqlite3.connect(tmp_path / "install/data/agent_bot.db") as db:
        assert db.execute("SELECT n FROM original").fetchall() == [(17,)]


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


def test_peak_space_groups_devices_and_rejects_each_shortfall(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    code = re.search(r"<<'PYSPACE'\n(.*?)\nPYSPACE", _installer_text(), re.DOTALL).group(1)
    helper = {"__name__": "space_fixture"}
    exec(code, helper)
    stage, install, data, archives, units = (tmp_path / name for name in ("stage", "install", "db", "backups", "units"))
    for path in (stage, stage / "source", install, data, archives, units):
        path.mkdir()
    db = data / "fixture.db"
    db.touch()
    with (data / "fixture.db-wal").open("wb") as wal:
        wal.truncate(80 * 1024**2)
    paths = [stage, install, data, archives, units]
    combined = helper["plan"](stage, install, db, archives, units)
    assert len(combined) == 1
    assert next(iter(combined.values()))[2] >= 80 * 1024**2 * 13
    with patch.dict(helper, existing=lambda p: SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=str(p)))):
        split = helper["plan"](stage, install, db, archives, units)
    assert len(split) == len(paths)
    assert sum(row[2] for row in split.values()) == next(iter(combined.values()))[2]
    for short in split:
        def df(command, **kwargs):
            assert command[:3] == ["df", "-B1", "--output=avail"]
            return "Available\n" + ("1" if command[-1] == str(split[short][0]) else str(10**12))

        with patch.object(subprocess, "check_output", side_effect=df), patch.object(subprocess, "run") as human:
            try:
                helper["verify"](split)
            except SystemExit as error:
                assert "Insufficient space" in str(error)
            else:
                raise AssertionError("An undersized filesystem was accepted")
            assert human.call_count == len(paths)
            assert all(call.args[0][:2] == ["df", "-h"] for call in human.call_args_list)


def test_interrupted_guard_install_or_stop_recovers_before_checkout(tmp_path):
    for fault in ("interrupt-arming", "interrupt-stop"):
        work = tmp_path / fault
        work.mkdir()
        assert _cutover(work, fault).returncode == -9
        assert (work / "install.installer-state").is_file()
        assert "CHECKOUT" not in (work / "events").read_text()
        assert _tables(work) == {"original"}
        run = _cutover(work, recover=True)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert not (work / "install.installer-state").exists()
        assert (work / "units/fixture.service.active").exists()


def test_interrupted_controlled_start_never_allows_rewind(tmp_path):
    assert _cutover(tmp_path, "interrupt-start").returncode == -9
    run_dir = tmp_path / "run"
    permits = list(run_dir.glob("*.permits/*"))
    assert [p.name for p in permits] == ["fixture.service"]
    targets = list(run_dir.glob("*.target"))
    assert len(targets) == 1
    assert re.search(r"AssertPathExists=/proc/\d+/fd/9", targets[0].read_text())
    assert (tmp_path / "units/fixture.service.d/zzzz-hst-cutover.conf").read_text().splitlines() == [
        "[Unit]", "RefuseManualStart=yes", f"AssertPathExists={permits[0]}", "[Service]", "Restart=no",
    ]
    # An interrupted activation can have produced side effects before systemctl returned.
    result = _cutover(tmp_path, recover=True)
    assert result.returncode != 0 and "may have written" in result.stdout
    assert not list(run_dir.glob("*.permits/*"))
    assert not list(run_dir.glob("*.target"))
    assert (tmp_path / "install.installer-state").exists()
    assert _tables(tmp_path) == {"original", "migrated"}


def test_unconfirmed_guard_aborts_before_stopping(tmp_path):
    run = _cutover(tmp_path, "override")
    assert run.returncode != 0 and "Cannot verify" in run.stdout
    assert "SYSTEM stop" not in (tmp_path / "events").read_text()
    assert not (tmp_path / "install.installer-state").exists()
    assert _tables(tmp_path) == {"original"}


def test_timer_failure_resumes_only_committed_cleanup(tmp_path):
    run = _cutover(tmp_path, "timer")
    assert run.returncode != 0 and (tmp_path / "install.installer-state").exists()
    assert (tmp_path / ".hstagentbot-stage.fixture/recovery/phase").read_text().strip() == "committed"
    result = _cutover(tmp_path, recover=True)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert (tmp_path / "events").read_text().count("START start_attempted fixture.service") == 1
    assert (tmp_path / "units/fixture-backup.timer.active").exists()
    assert _tables(tmp_path) == {"original", "migrated"}
