#!/usr/bin/env bash
# HstAgentBot Plug-and-Play installer v1.2.0
set -Eeuo pipefail
umask 027

readonly INSTALLER_VERSION="1.2.0"
readonly REPO_URL="https://github.com/neoshisystem/HstAgentBot.git"
REPO_REF="${HSTAGENTBOT_GIT_REF:-}"
readonly LOCK_FILE="/run/lock/hstagentbot-installer.lock"
readonly LOG_FILE="/var/log/hstagentbot-installer.log"
SERVICE_NAME="${HSTAGENTBOT_SERVICE_NAME:-hstagentbot}"
SERVICE_USER="${HSTAGENTBOT_SERVICE_USER:-hstagentbot}"
SERVICE_GROUP="${HSTAGENTBOT_SERVICE_GROUP:-hstagentbot}"
readonly DEFAULT_INSTALL_DIR="/opt/hstagentbot"
INSTALL_DIR="${HSTAGENTBOT_INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
VENV_DIR=""
SYSTEM_PYTHON=""
FRESH_INSTALL=0
ADVANCED=0
SKIP_TESTS=0
GATEWAY_EXTERNAL="${HSTAGENTBOT_GATEWAY_EXTERNAL:-0}"
CHECK_ONLY=0
UPDATE_APPROVED=0
RECOVER=0
REPO_HEAD=""
REPO_TREE=""
BOT_TOKEN=""
CANDIDATE_DIR=""
RECOVERY_DIR=""
PHASE="preflight"
DB_SNAPSHOT_PATH=""
OLD_HEAD=""
GATEWAY_CHECK="not verified"
FEATURE_CHECKS="not evaluated"
UNIT_DIR="/etc/systemd/system"
RUN_UNITS="/run/systemd/system"
BOOT_ID_FILE="/proc/sys/kernel/random/boot_id"

red() { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
yellow() { printf '\033[33m%s\033[0m\n' "$*"; }
die() { red "ERROR: $*"; exit 1; }
log() { printf '[%s] %s\n' "$(date -Is)" "$*"; }
step() { printf '\n\033[1;36m[Step %s/10]\033[0m \033[1m%s\033[0m\n' "$1" "$2"; }

print_banner() {
    printf '\n'
    printf '╔══════════════════════════════════════════════════════════════╗\n'
    printf '║                                                              ║\n'
    printf '║            H S T A G E N T B O T   I N S T A L L E R         ║\n'
    printf '║                                                              ║\n'
    printf '║                 Pre-production release  v%s                ║\n' "$INSTALLER_VERSION"
    printf '║                                                              ║\n'
    printf '╚══════════════════════════════════════════════════════════════╝\n\n'
}

usage() {
    cat <<'USAGE'
HstAgentBot installer v1.2.0

Usage:
  sudo bash hstagentbot-installer.sh [options]

Options:
  --help                 Show help and exit.
  --check-only           Verify host prerequisites and an existing checkout without installing.
  --skip-tests           Skip compileall, base pytest, and migration smoke test.
  --recover              Resume a stopped pre-start rollback for the specified install dir.
  --update               Approve a safe update of an existing clean checkout without prompting.
  --ref REF              Install an explicit, full 40-character commit SHA.
  --service-name NAME    Install the systemd service under NAME.
  --service-user NAME    Run the service as NAME (default: hstagentbot).
  --advanced             Ask for optional legacy topic and subscription settings.
  --gateway-external     Do not install the same-host subscription gateway unit;
                         requires an explicit external HTTPS SUB_GATEWAY_BASE_URL
                         whose /healthz the operator verifies separately.

Environment:
  HSTAGENTBOT_INSTALL_DIR  Installation directory (default: /opt/hstagentbot)
  HSTAGENTBOT_GIT_REF      Default Git ref; overridden by --ref.
  HSTAGENTBOT_SERVICE_NAME Default service name; overridden by --service-name.
  HSTAGENTBOT_SERVICE_USER Default service user; overridden by --service-user.
  HSTAGENTBOT_SERVICE_GROUP Service group; defaults to the service user name.

Fresh installs ask only for install path, bot token, numeric admin ID and report group
ID (default 0). Fresh installs start with the v5.2 UI disabled.

Pre-release. Verify the downloaded script against a trusted SHA-256 first.
  sudo bash scripts/hstagentbot-installer.sh --ref FULL_COMMIT_SHA
  sudo bash scripts/hstagentbot-installer.sh --check-only

Interactive input uses /dev/tty when available.
USAGE
}



parse_args() {
    while (($#)); do
        case "$1" in
            --help|-h) usage; exit 0 ;;
            --check-only) CHECK_ONLY=1; shift ;;
            --skip-tests) SKIP_TESTS=1; shift ;;
            --recover) RECOVER=1; shift ;;
            --update) UPDATE_APPROVED=1; shift ;;
            --advanced) ADVANCED=1; shift ;;
            --gateway-external) GATEWAY_EXTERNAL=1; shift ;;
            --service-name)
                (($# >= 2)) || die "--service-name requires a name"
                [[ "$2" =~ ^[A-Za-z0-9][A-Za-z0-9_.@-]{0,62}$ ]] ||
                    die "Invalid service name: $2"
                SERVICE_NAME="${2%.service}"
                shift 2
                ;;
            --service-user)
                (($# >= 2)) || die "--service-user requires a name"
                [[ "$2" =~ ^[A-Za-z_][A-Za-z0-9_-]{0,31}$ ]] ||
                    die "Invalid service user: $2"
                SERVICE_USER="$2"
                # Keep the group aligned unless it was pinned explicitly.
                [[ -n "${HSTAGENTBOT_SERVICE_GROUP:-}" ]] || SERVICE_GROUP="$2"
                shift 2
                ;;
            --ref)
                (($# >= 2)) || die "--ref requires a Git reference"
                [[ -n "$2" ]] || die "--ref cannot be empty"
                REPO_REF="$2"
                shift 2
                ;;
            *) die "Unknown option: $1 (use --help)" ;;
        esac
    done
    [[ "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.@-]{0,62}$ ]] ||
        die "Invalid service name: $SERVICE_NAME"
    [[ "$SERVICE_USER" =~ ^[A-Za-z_][A-Za-z0-9_-]{0,31}$ ]] ||
        die "Invalid service user: $SERVICE_USER"
    [[ "$SERVICE_GROUP" =~ ^[A-Za-z_][A-Za-z0-9_-]{0,31}$ ]] ||
        die "Invalid service group: $SERVICE_GROUP"
}



read_input() {
    local target="$1" prompt="$2" value=""
    printf '%s' "$prompt"
    if [[ -r /dev/tty ]]; then IFS= read -r value </dev/tty || true
    else IFS= read -r value || true
    fi
    printf -v "$target" '%s' "$value"
}
read_secret() {
    local target="$1" prompt="$2" value=""
    printf '%s' "$prompt"
    if [[ -r /dev/tty ]]; then IFS= read -r -s value </dev/tty || true
    else IFS= read -r -s value || true
    fi
    printf '\n'
    printf -v "$target" '%s' "$value"
}
confirm() {
    local answer=""
    read_input answer "$1 [y/N]: "
    [[ "$answer" =~ ^([Yy]|[Yy][Ee][Ss])$ ]]
}
require_root() {
    [[ "${EUID:-$(id -u)}" -eq 0 ]] || die "Run the installer as root (sudo bash ...)"
}
setup_logging_and_lock() {
    [[ -d /run/lock ]] || install -d -m 0755 /run/lock
    exec 9>"$LOCK_FILE"
    flock -n 9 || die "Another installer is already running (lock: $LOCK_FILE)"
    touch "$LOG_FILE"
    chmod 0600 "$LOG_FILE"
    exec > >(tee -a "$LOG_FILE") 2>&1
    log "Starting HstAgentBot installer v$INSTALLER_VERSION; ref=$REPO_REF"
}
check_supported_os() {
    [[ -r /etc/os-release ]] || die "/etc/os-release is missing"
    # shellcheck disable=SC1091
    . /etc/os-release
    local version_id="${VERSION_ID:-0}"
    case "${ID:-}" in
        ubuntu) dpkg --compare-versions "$version_id" ge "24.04" || die "Ubuntu 24.04+ required" ;;
        debian) dpkg --compare-versions "$version_id" ge "12" || die "Debian 12+ required" ;;
        *) die "Unsupported OS: ${PRETTY_NAME:-unknown}; use Ubuntu 24.04+ or Debian 12+" ;;
    esac
    log "Supported OS: ${PRETTY_NAME:-$ID $version_id}"
}
check_required_commands() {
    local missing=() name
    for name in git curl flock openssl python3 systemctl useradd realpath sync; do
        command -v "$name" >/dev/null 2>&1 || missing+=("$name")
    done
    if ((${#missing[@]} > 0)); then
        yellow "Missing host commands: ${missing[*]}"
        return 1
    fi
}
install_system_dependencies() {
    step 1 "Host prerequisites and operating-system packages"
    check_supported_os
    if ! check_required_commands || ! python_prerequisites; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y --no-install-recommends \
            ca-certificates curl git openssl util-linux python3 python3-venv python3-pip sqlite3
    fi
    check_required_commands && python_prerequisites || die "Python 3.11+, venv and ensurepip are required"
    command -v apt-get >/dev/null 2>&1 || die "apt-get is required"
}
check_install_path() {
    [[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ && ! -L "$INSTALL_DIR" ]] || die "Use an absolute, non-symlink installation path without spaces"
    [[ "$(realpath -m -- "$INSTALL_DIR")" == "$INSTALL_DIR" ]] ||
        die "Use the canonical install path (no parent aliases, dot segments or trailing slash)"
    [[ "$INSTALL_DIR" != "/" && "$INSTALL_DIR" != "/root" && "$INSTALL_DIR" != "/home" ]] ||
        die "Refusing unsafe installation directory: $INSTALL_DIR"
}
prompt_install_paths() {
    local selected=""
    read_input selected "Installation directory [$INSTALL_DIR]: "
    [[ -n "$selected" ]] && INSTALL_DIR="$selected"
    check_install_path
    VENV_DIR="$INSTALL_DIR/.venv"
    log "Installation directory: $INSTALL_DIR"
}
verify_existing_checkout_is_safe() {
    [[ -d "$INSTALL_DIR/.git" ]] || die "Target exists but is not a Git checkout: $INSTALL_DIR"
    local origin dirty
    origin="$(git -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" remote get-url origin 2>/dev/null || true)"
    case "$origin" in
        "$REPO_URL"|"git@github.com:neoshisystem/HstAgentBot.git") ;;
        *) die "Unexpected Git origin: $origin" ;;
    esac
    dirty="$(git --no-optional-locks -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" status --porcelain --untracked-files=no)"
    [[ -z "$dirty" ]] || die "Tracked files are modified; commit or restore them before updating"
}
stop_installed_service() {
    # The old workers must release the DB before the financial snapshot begins.
    # That includes the independent gateway unit (it reads the same DB) and
    # the backup timer/service (a backup must not fire mid-cutover).
    local unit unit_load
    for unit in "$SERVICE_NAME-backup.timer" "$SERVICE_NAME-backup.service" \
            "$SERVICE_NAME-gateway.service" "$SERVICE_NAME.service"; do
        unit_load="$(systemctl show "$unit" --property=LoadState --value)" ||
            [[ "$unit_load" == "not-found" ]] || die "Cannot check service state before cutover"
        case "$unit_load" in
            not-found) ;;
            loaded|masked)
                systemctl stop "$unit" || die "Cannot stop service before cutover"
                local state
                state="$(systemctl show "$unit" --property=ActiveState --value)" ||
                    die "Cannot confirm stop for $unit"
                [[ "$state" == inactive || "$state" == failed ]] || die "Unit still running: $unit"
                ;;
            *) die "Unknown service state before cutover: $unit_load" ;;
        esac
    done
}
python_prerequisites() {
    local candidate=/usr/bin/python3
    [[ -x "$candidate" ]] || candidate="$(command -v python3)" || return 1
    "$candidate" -B -c 'import sys, venv, ensurepip; assert sys.version_info >= (3, 11); ensurepip.version()'
}

checkout_source() {
    if ((FRESH_INSTALL)); then
        git clone --no-hardlinks --no-checkout "$CANDIDATE_DIR/source" "$INSTALL_DIR"
        git -C "$INSTALL_DIR" remote set-url origin "$REPO_URL"
    else
        git -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" fetch --no-tags "$CANDIDATE_DIR/source" HEAD
    fi
    git -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" checkout --detach "$REPO_HEAD"
    printf '%s\n' "$REPO_HEAD" > "$INSTALL_DIR/.build_info"
    chmod 0644 "$INSTALL_DIR/.build_info"
}

prepare_candidate() {
    local target="$INSTALL_DIR" available
    select_python
    [[ -d "$(dirname "$target")" ]] || install -d -m 0755 "$(dirname "$target")"
    df -h -- "$(dirname "$target")"
    available="$(df -B1 --output=avail -- "$(dirname "$target")" | awk 'END {print $1}')"
    [[ "$available" =~ ^[0-9]+$ && "$available" -ge 1073741824 ]] ||
        die "At least 1 GiB of free space is required for staging"
    CANDIDATE_DIR="$(mktemp -d "$(dirname "$target")/.hstagentbot-stage.XXXXXXXX")"
    git init -q "$CANDIDATE_DIR/source"
    git -C "$CANDIDATE_DIR/source" fetch --depth 1 "$REPO_URL" "$REPO_REF"
    git -C "$CANDIDATE_DIR/source" checkout --detach FETCH_HEAD
    REPO_HEAD="$(git -C "$CANDIDATE_DIR/source" rev-parse HEAD)"
    [[ "$REPO_HEAD" == "$REPO_REF" ]] || die "Candidate does not match the pinned commit"
    REPO_TREE="$(git -C "$CANDIDATE_DIR/source" rev-parse 'HEAD^{tree}')"
    VENV_DIR="$CANDIDATE_DIR/venv"
    INSTALL_DIR="$CANDIDATE_DIR/source"
    [[ ! -e "$INSTALL_DIR/.env" ]] || die "Candidate contains a runtime environment file"
    verify_source_contract
    "$SYSTEM_PYTHON" -m venv "$VENV_DIR"
    "$VENV_DIR/bin/python" -m pip install --require-hashes --no-deps -r "$INSTALL_DIR/requirements.lock" -r "$INSTALL_DIR/requirements-test.lock"
    "$VENV_DIR/bin/python" -m pip check
    run_project_tests
    INSTALL_DIR="$target"
}

verify_source_contract() {
    step 3 "Verify required repository paths and exact migration set"
    local path file count=0
    for path in requirements.txt requirements.lock requirements-test.lock database.py rep_bot.py scripts/hstagentbot-installer.sh migrations; do
        [[ -e "$INSTALL_DIR/$path" ]] || die "Required path missing: $path"
    done
    for file in "$INSTALL_DIR"/migrations/*.sql; do
        [[ -f "$file" ]] || continue
        ((count += 1))
    done
    [[ "$count" -eq 18 ]] || die "Expected exactly 18 SQL migrations, found $count"
    log "Required paths PASS; migrations=$count/18"
}
select_python() {
    local candidate resolved
    if [[ -x /usr/bin/python3 ]]; then
        candidate="/usr/bin/python3"
    else
        candidate="$(command -v python3 2>/dev/null || true)"
    fi
    [[ -n "$candidate" && -x "$candidate" ]] || die "No usable Python 3 interpreter found"
    resolved="$(readlink -f "$candidate" 2>/dev/null || printf '%s' "$candidate")"
    case "$resolved" in
        /root/*|/home/*) die "Refusing Python interpreter inside a protected home directory: $resolved" ;;
    esac
    [[ "$resolved" = /* && -x "$resolved" ]] || die "Selected Python interpreter is not executable"
    SYSTEM_PYTHON="$resolved"
    log "Selected system Python: $SYSTEM_PYTHON"
}
ensure_service_account() {
    step 4 "Create restricted service account and Python environment"
    if ! id "$SERVICE_USER" >/dev/null 2>&1; then
        useradd --system --home-dir "$INSTALL_DIR" --no-create-home \
            --shell /usr/sbin/nologin --user-group "$SERVICE_USER"
    fi
    local service_shell
    service_shell="$(getent passwd "$SERVICE_USER" | cut -d: -f7)"
    [[ "$service_shell" == "/usr/sbin/nologin" ]] || die "$SERVICE_USER must use /usr/sbin/nologin"
    # A pre-existing service user may carry a different primary group name.
    if ! getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
        if id -gn "$SERVICE_USER" >/dev/null 2>&1; then
            SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
            log "Service group resolved to the existing primary group: $SERVICE_GROUP"
        else
            groupadd --system "$SERVICE_GROUP"
        fi
    fi

}



get_env_value() {
    local key="$1" file="$2"
    [[ -f "$file" ]] || return 0
    awk -v prefix="$key=" 'index($0,prefix)==1 { value=substr($0,length(prefix)+1) } END { if(value!="") print value }' "$file"
}
set_env_value() {
    local key="$1" value="$2" file="$3" tmp
    tmp="$(mktemp)"
    if [[ -f "$file" ]] && grep -q "^${key}=" "$file"; then
        awk -v prefix="$key=" -v replacement="$key=$value" '
            BEGIN { written=0 }
            index($0,prefix)==1 { if(!written) print replacement; written=1; next }
            { print }
            END { if(!written) print replacement }
        ' "$file" > "$tmp"
    else
        [[ -f "$file" ]] && cat "$file" > "$tmp"
        printf '%s=%s\n' "$key" "$value" >> "$tmp"
    fi
    install -m 0640 "$tmp" "$file"
    rm -f "$tmp"
}
validate_token_format() {
    [[ "$1" =~ ^[0-9]{6,}:[A-Za-z0-9_-]{30,}$ ]]
}
validate_telegram_token() {
    local token="$1" response config
    response="$(mktemp)"
    config="$(printf 'url = "https://api.telegram.org/bot%s/getMe"\n' "$token")"
    # Token-bearing URL goes to curl stdin, never curl argv.
    if printf '%s' "$config" | curl --config - --silent --show-error --fail --connect-timeout 10 --max-time 30 --output "$response"; then
        if grep -q '"ok"[[:space:]]*:[[:space:]]*true' "$response"; then
            rm -f "$response"
            return 0
        fi
    fi
    rm -f "$response"
    return 1
}
inspect_existing_encryption() {
    (cd "$INSTALL_DIR" && "$VENV_DIR/bin/python" -c '
from secret_migration import has_encrypted_database_rows
import sys
print(int(has_encrypted_database_rows(sys.argv[1])))' "$1")
}
configure_backup_key() {
    local env_file="$1" saved_key configured_key backup_path configured_db encrypted=0
    saved_key="$(get_env_value BACKUP_ENCRYPTION_KEY "$env_file")"
    configured_key="${BACKUP_ENCRYPTION_KEY:-$saved_key}"
    if [[ -n "$saved_key" && "${saved_key%=}" != "${configured_key%=}" ]]; then
        die "Existing .env and environment encryption keys differ"
    fi
    if [[ -z "$configured_key" ]]; then
        backup_path="${BACKUP_DIR:-$(get_env_value BACKUP_DIR "$env_file")}"
        backup_path="${backup_path:-$INSTALL_DIR/backups}"
        configured_db="$(resolve_database_path)" || die "Cannot detect the existing database before generating a key"
        [[ "$backup_path" = /* ]] || backup_path="$INSTALL_DIR/$backup_path"
        if [[ -f "$configured_db" ]]; then
            encrypted="$(inspect_existing_encryption "$configured_db")" ||
                die "Cannot verify whether the existing database needs its original key"
        fi
        if [[ "$encrypted" != 0 ]] || [[ -d "$backup_path" && -n "$(find "$backup_path" -name '*.tar.gz.enc' -print -quit)" ]]; then
            die "Existing encrypted data requires its original BACKUP_ENCRYPTION_KEY"
        fi
        configured_key="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')"
        log "Generated 256-bit BACKUP_ENCRYPTION_KEY"
    fi
    if [[ -z "$saved_key" ]]; then
        set_env_value BACKUP_ENCRYPTION_KEY "$configured_key" "$env_file"
    fi
}

configure_environment() {
    step 5 "Configure Telegram credentials and v5.2 Plug-and-Play defaults"
    local env_file="$INSTALL_DIR/.env" admin_id main_group_id selected key current
    if [[ ! -f "$env_file" ]]; then
        if [[ -f "$INSTALL_DIR/.env.example" ]]; then install -m 0640 "$INSTALL_DIR/.env.example" "$env_file"
        else install -m 0640 /dev/null "$env_file"
        fi
    fi
    configure_backup_key "$env_file"

    BOT_TOKEN="$(get_env_value BOT_TOKEN "$env_file")"
    if [[ -n "$BOT_TOKEN" ]] && validate_token_format "$BOT_TOKEN"; then
        validate_telegram_token "$BOT_TOKEN" || BOT_TOKEN=""
    else
        BOT_TOKEN=""
    fi
    while [[ -z "$BOT_TOKEN" ]]; do
        read_secret BOT_TOKEN "Telegram Bot Token (hidden input): "
        if ! validate_token_format "$BOT_TOKEN"; then
            yellow "Invalid token format; expected numeric-id:secret"
            BOT_TOKEN=""
            continue
        fi
        if ! validate_telegram_token "$BOT_TOKEN"; then
            yellow "Telegram rejected the token or the API is unreachable"
            BOT_TOKEN=""
        fi
    done
    set_env_value BOT_TOKEN "$BOT_TOKEN" "$env_file"

    admin_id="$(get_env_value ADMIN_TELEGRAM_ID "$env_file")"
    if [[ ! "$admin_id" =~ ^[1-9][0-9]{0,17}$ || "$admin_id" == "123456789" ]]; then
        read_input admin_id "Super Admin Telegram numeric ID: "
        [[ "$admin_id" =~ ^[1-9][0-9]{0,17}$ ]] || die "ADMIN_TELEGRAM_ID must be a positive numeric Telegram ID"
    fi
    set_env_value ADMIN_TELEGRAM_ID "$admin_id" "$env_file"

    main_group_id="$(get_env_value MAIN_GROUP_ID "$env_file")"
    [[ "$main_group_id" =~ ^-?[0-9]+$ ]] || main_group_id="0"
    selected=""
    read_input selected "Report supergroup ID [$main_group_id; 0 to disable]: "
    [[ -n "$selected" ]] && main_group_id="$selected"
    [[ "$main_group_id" =~ ^-?[0-9]+$ ]] || die "MAIN_GROUP_ID must be numeric"
    set_env_value MAIN_GROUP_ID "$main_group_id" "$env_file"

    if ((ADVANCED == 1)); then
        for key in OPERATIONAL_LOGS_TOPIC_ID BACKUPS_TOPIC_ID ADMIN_DM_LOGS_TOPIC_ID REP_LOGS_TOPIC_ID SANDBOX_GROUP_ID; do
            current="$(get_env_value "$key" "$env_file")"
            [[ "$current" =~ ^-?[0-9]+$ ]] || current="0"
            selected=""
            read_input selected "$key [$current]: "
            [[ -n "$selected" ]] && current="$selected"
            [[ "$current" =~ ^-?[0-9]+$ ]] || die "$key must be numeric"
            set_env_value "$key" "$current" "$env_file"
        done
        local sub_domain sub_port sub_path
        sub_domain="$(get_env_value SUB_DOMAIN "$env_file")"
        sub_port="$(get_env_value SUB_PORT "$env_file")"
        sub_path="$(get_env_value SUB_PATH "$env_file")"
        [[ -n "$sub_port" ]] || sub_port="443"
        [[ -n "$sub_path" ]] || sub_path="sub"
        selected=""
        read_input selected "SUB_DOMAIN [$sub_domain]: "
        [[ -n "$selected" ]] && sub_domain="$selected"
        set_env_value SUB_DOMAIN "$sub_domain" "$env_file"
        selected=""
        read_input selected "SUB_PORT [$sub_port]: "
        [[ -n "$selected" ]] && sub_port="$selected"
        [[ "$sub_port" =~ ^[0-9]+$ ]] || die "SUB_PORT must be numeric"
        set_env_value SUB_PORT "$sub_port" "$env_file"
        selected=""
        read_input selected "SUB_PATH [$sub_path]: "
        [[ -n "$selected" ]] && sub_path="$selected"
        set_env_value SUB_PATH "$sub_path" "$env_file"
    elif ((FRESH_INSTALL == 1)); then
        # Do not carry project-specific v4 IDs or subscription settings into a clean install.
        set_env_value OPERATIONAL_LOGS_TOPIC_ID "0" "$env_file"
        set_env_value BACKUPS_TOPIC_ID "0" "$env_file"
        set_env_value ADMIN_DM_LOGS_TOPIC_ID "0" "$env_file"
        set_env_value REP_LOGS_TOPIC_ID "0" "$env_file"
        set_env_value SANDBOX_GROUP_ID "0" "$env_file"
        set_env_value SUB_DOMAIN "" "$env_file"
        set_env_value SUB_PORT "443" "$env_file"
        set_env_value SUB_PATH "sub" "$env_file"
    fi

    # CP0166 SVC-52: same-host gateway listener defaults to loopback; a
    # reverse proxy/TLS terminator publishes it. Preserve operator values.
    local gateway_bind gateway_base
    gateway_bind="$(get_env_value SUB_GATEWAY_BIND "$env_file")"
    [[ -n "$gateway_bind" ]] || gateway_bind="127.0.0.1:8088"
    set_env_value SUB_GATEWAY_BIND "$gateway_bind" "$env_file"
    if ((GATEWAY_EXTERNAL == 1)); then
        gateway_base="$(get_env_value SUB_GATEWAY_BASE_URL "$env_file")"
        [[ "$gateway_base" == https://* ]] ||
            die "--gateway-external requires an explicit external HTTPS SUB_GATEWAY_BASE_URL in $env_file"
    fi
    set_env_value V52_MIGRATIONS_ENABLED "1" "$env_file"
    if [[ -z "$(get_env_value V52_UI_ENABLED "$env_file")" ]]; then
        set_env_value V52_UI_ENABLED "0" "$env_file"
    fi
    set_env_value BUILD_COMMIT "$REPO_HEAD" "$env_file"
    chmod 0640 "$env_file"
    chown root:"$SERVICE_GROUP" "$env_file"
    log ".env mode=0640 owner=root:$SERVICE_GROUP; v5.2 migrations enabled; existing UI cutover setting preserved"
}



run_migration_smoke_test() {
    local smoke_dir smoke_db smoke_backups
    smoke_dir="$(mktemp -d "$CANDIDATE_DIR/smoke.XXXXXX")"
    smoke_db="$smoke_dir/smoke.db"
    smoke_backups="$smoke_dir/backups"
    install -d -m 0700 "$smoke_backups"
    (
        cd "$INSTALL_DIR"
        env -i PATH=/usr/bin:/bin HOME="$smoke_dir" PYTHON_DOTENV_DISABLED=1 V52_MIGRATIONS_ENABLED=1 DB_PATH="$smoke_db" BACKUP_DIR="$smoke_backups" \
            "$VENV_DIR/bin/python" - <<'PY'
import database

database.init_db()
with database.get_db() as conn:
    applied = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    if len(applied) != 18:
        raise SystemExit(f"Expected 18 registered migrations, found {len(applied)}")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)")}
    if "panel_id" not in columns:
        raise SystemExit("Migration 003 contract failed: accounts.panel_id is missing")

database.upsert_account_record(
    rep_id=None, email="installer-smoke@invalid.example",
    account_code="installer-smoke", customer_name="Installer Smoke",
    sub_id="smoke-subscription", enable=1, total_gb=1.5,
    expiry_time=0, owner_tg_id=None, panel_id=None,
)
created = database.get_account_by_code_or_email("installer-smoke@invalid.example")
if not created or "panel_id" not in created:
    raise SystemExit("Upsert insert failed on migrated schema")

database.upsert_account_record(
    rep_id=None, email="installer-smoke@invalid.example",
    account_code="installer-smoke", customer_name="Installer Smoke Updated",
    sub_id="smoke-subscription-updated", enable=1, total_gb=2.5,
    expiry_time=0, owner_tg_id=None, panel_id=created.get("panel_id"),
)
updated = database.get_account_by_code_or_email("installer-smoke@invalid.example")
if not updated or updated.get("customer_name") != "Installer Smoke Updated":
    raise SystemExit("Upsert update failed on migrated schema")
if float(updated.get("total_gb") or 0) != 2.5:
    raise SystemExit("Upsert did not persist total_gb")

with database.get_db() as conn:
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SystemExit("SQLite integrity_check failed")
    errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    if errors:
        raise SystemExit(f"SQLite foreign_key_check returned {len(errors)} row(s)")
print("MIGRATION_SMOKE_PASS: migrations=18 panel_id upsert=insert/update integrity=ok foreign_keys=ok")
PY
    )
    rm -rf "$smoke_dir"
    green "Migration smoke test PASS"
}
prepare_runtime_paths() {
    step 6 "Prepare isolated runtime directories and verify deploy layout"
    local dir
    for dir in data backups logs; do
        [[ ! -L "$INSTALL_DIR/$dir" ]] || die "Runtime directory must not be a symlink: $dir"
        if ((FRESH_INSTALL)) || [[ ! -d "$INSTALL_DIR/$dir" ]]; then
            install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0750 "$INSTALL_DIR/$dir"
        fi
    done
    [[ -x "$VENV_DIR/bin/python" ]] || die "Python virtual environment is unavailable"
    [[ -s "$INSTALL_DIR/.env" ]] || die "Protected .env file is missing or empty"
    log "Runtime directories and protected environment are ready"
}

run_project_tests() {
    step 7 "Compile Python sources and run the base pytest suite"
    if ((SKIP_TESTS == 1)); then
        yellow "--skip-tests: compileall, base pytest, and migration smoke are skipped"
        return 0
    fi
    local test_dir
    test_dir="$(mktemp -d "$CANDIDATE_DIR/tests.XXXXXX")"
    install -d -m 0700 "$test_dir/backups"
    (
        cd "$INSTALL_DIR"
        "$VENV_DIR/bin/python" -m compileall -q .
        env -i PATH=/usr/bin:/bin HOME="$test_dir" PYTHON_DOTENV_DISABLED=1 V52_MIGRATIONS_ENABLED=0 V52_UI_ENABLED="" BACKUP_ENCRYPTION_KEY="" HSTAGENTBOT_INTEGRATIONS_PATH="" DB_PATH="$test_dir/test.db" BACKUP_DIR="$test_dir/backups" \
            "$VENV_DIR/bin/python" -m pytest -p no:cacheprovider -q .
    )
    rm -rf "$test_dir"
    green "compileall and base pytest PASS"
    step 8 "Run isolated v5.2 migration smoke test"
    run_migration_smoke_test
}
resolve_database_path() {
    (cd "$INSTALL_DIR" && "$VENV_DIR/bin/python" -B -c "import database, os; print(os.path.abspath(database.DB_PATH))")
}
backup_existing_database() {
    step 9 "Back up existing SQLite database, apply migrations and seed v5.2"
    local db_path
    db_path="$(resolve_database_path)"
    if [[ -f "$db_path" ]]; then
        (
            cd "$INSTALL_DIR"
            mkdir -p -m 0700 "$RECOVERY_DIR/backup-tmp"
            TMPDIR="$RECOVERY_DIR/backup-tmp" DB_PATH="$db_path" "$VENV_DIR/bin/python" - <<'PYBACKUP'
from pathlib import Path
import backup
from secret_migration import verify_key_for_database

verify_key_for_database(backup.DB_PATH)
result = backup.run_backup(
    source_db=backup.DB_PATH, backup_dir=Path(backup.BACKUP_DIR) / "pre-migration", upload=False,
)
if not result["encrypted"] or not result["verified"]:
    raise SystemExit("Pre-migration backup must be encrypted and verified")
print("Verified encrypted pre-migration backup created:", result["archive"])
PYBACKUP
        )
    else
        log "No existing DB; first-time initialization"
    fi
    install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0750 "$INSTALL_DIR/backups"
    (
        cd "$INSTALL_DIR"
        env V52_MIGRATIONS_ENABLED=1 V52_UI_ENABLED=0 "$VENV_DIR/bin/python" - <<'PY'
import asyncio
import config
import database
from telegram import Bot

async def bootstrap():
    bot = Bot(token=config.BOT_TOKEN)
    await bot.initialize()
    try:
        me = await bot.get_me()
        result = database.bootstrap_v52_installation(
            bot_id=int(me.id), username=str(getattr(me, "username", "") or ""),
            token=config.BOT_TOKEN, offline_cutover=True,
        )
        print("v5.2 installation bootstrap PASS", result)
    finally:
        await bot.shutdown()

database.init_db()
from secret_migration import migrate_legacy_secrets
print("Verified legacy secret migration:", migrate_legacy_secrets(database.DB_PATH))
asyncio.run(bootstrap())
PY
    )
}



write_systemd_unit() {
    local unit="$UNIT_DIR/$SERVICE_NAME.service"
    cat > "$unit" <<UNIT
[Unit]
Description=HstAgentBot Telegram Management Service
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/python -u rep_bot.py
Restart=on-failure
RestartSec=5
TimeoutStartSec=90
TimeoutStopSec=30
KillSignal=SIGINT
UMask=0027
ProtectSystem=strict
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/backups $INSTALL_DIR/logs

[Install]
WantedBy=multi-user.target
UNIT
    chmod 0644 "$unit"
    systemctl daemon-reload
}
write_gateway_and_backup_units() {
    # CP0166 SVC-52/57: the subscription gateway is an independent service
    # (own unit, own restart/health), and backups run on a daily timer.
    # Same-host is the default; --gateway-external is the explicit contract
    # for an externally hosted gateway and skips only the gateway unit.
    local common_hardening="ProtectSystem=strict
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/backups $INSTALL_DIR/logs"
    if ((GATEWAY_EXTERNAL == 0)); then
        cat > "$UNIT_DIR/$SERVICE_NAME-gateway.service" <<UNIT
[Unit]
Description=HstAgentBot Subscription Gateway (independent of bot polling)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/python -u sub_gateway.py
Restart=on-failure
RestartSec=5
TimeoutStartSec=60
TimeoutStopSec=30
UMask=0027
$common_hardening

[Install]
WantedBy=multi-user.target
UNIT
        chmod 0644 "$UNIT_DIR/$SERVICE_NAME-gateway.service"
    else
        log "Gateway hosted externally by explicit contract; no gateway unit installed. Verify external /healthz and SUB_GATEWAY_BASE_URL separately."
    fi
    cat > "$UNIT_DIR/$SERVICE_NAME-backup.service" <<UNIT
[Unit]
Description=HstAgentBot scheduled encrypted backup
After=network-online.target

[Service]
Type=oneshot
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/python -u -m backup
UMask=0027
$common_hardening
UNIT
    cat > "$UNIT_DIR/$SERVICE_NAME-backup.timer" <<UNIT
[Unit]
Description=Daily HstAgentBot backup

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=30m
Unit=$SERVICE_NAME-backup.service

[Install]
WantedBy=timers.target
UNIT
    chmod 0644 "$UNIT_DIR/$SERVICE_NAME-backup.service" \
        "$UNIT_DIR/$SERVICE_NAME-backup.timer"
    systemctl daemon-reload
}

gateway_health_check() {
    # Real listener health, not just unit state (SVC-52). Loopback bind is
    # probed directly; an external gateway is the operator's contract.
    if ((GATEWAY_EXTERNAL == 1)); then
        GATEWAY_CHECK="external HTTPS not verified"
        yellow "External HTTPS subscription gateway has not been verified by this installer."
        return 0
    fi
    local bind host port attempt canonical_host
    canonical_host="$(get_env_value SUB_DOMAIN "$INSTALL_DIR/.env")"
    bind="$(get_env_value SUB_GATEWAY_BIND "$INSTALL_DIR/.env")"
    bind="${bind:-127.0.0.1:8088}"
    host="${bind%:*}"; port="${bind##*:}"
    host="${host#[}"; host="${host%]}"
    [[ "$host" == "0.0.0.0" || "$host" == "::" ]] && host="127.0.0.1"
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        if curl --silent --fail --max-time 5 "http://$host:$port/healthz" >/dev/null 2>&1; then
            green "Subscription gateway health OK (http://$host:$port/healthz)"
            if [[ -z "$canonical_host" ]]; then
                GATEWAY_CHECK="listener verified; SUB_DOMAIN missing"
                yellow "Subscription gateway readiness pending: configure SUB_DOMAIN."
                return 0
            fi
            if curl --silent --fail --max-time 5 "http://$host:$port/readyz" >/dev/null 2>&1; then
                GATEWAY_CHECK="local ready; public HTTPS not verified"
                green "Subscription gateway local readiness OK; public HTTPS reachability not verified."
                return 0
            fi
        fi
        sleep 2
    done
    die "Subscription gateway did not become healthy and ready; inspect journalctl -u $SERVICE_NAME-gateway.service"
}

apply_permissions() {
    # Adjust tracked source only. Configuration, runtime files and snapshots
    # keep their private modes throughout the installer.
    (
        cd "$INSTALL_DIR"
        git ls-tree -rdz --name-only HEAD |
            xargs -0 -r chmod 0755 --
        git ls-files -z |
            while IFS= read -r -d '' tracked; do
                if [[ -f "$tracked" && ! -L "$tracked" ]]; then
                    printf '%s\0' "$tracked"
                fi
            done |
            xargs -0 -r bash -ec 'chown --no-dereference root:root -- "$@"; chmod u=rwX,go=rX -- "$@"' _
    )
    chmod 0755 "$INSTALL_DIR/scripts/hstagentbot-installer.sh"
    chown -hR root:root "$VENV_DIR"
    find "$VENV_DIR" -type d -exec chmod 0755 {} +
    find "$VENV_DIR" -type f -exec chmod go-w {} +
    chmod -R a+rX "$VENV_DIR"

    if ((FRESH_INSTALL)); then
        # Migration can create the fresh database as root. Grant the service
        # ownership without rewriting permissions on an existing installation.
        local db_path suffix
        db_path="$(resolve_database_path)"
        [[ -f "$db_path" && ! -L "$db_path" ]] || die "Fresh database is missing"
        chown "$SERVICE_USER:$SERVICE_GROUP" "$db_path"
        chmod 0640 "$db_path"
        for suffix in -wal -shm; do
            if [[ -f "$db_path$suffix" && ! -L "$db_path$suffix" ]]; then
                chown "$SERVICE_USER:$SERVICE_GROUP" "$db_path$suffix"
                chmod 0640 "$db_path$suffix"
            fi
        done
    fi
    if [[ -f "$INSTALL_DIR/.env" ]]; then
        chown root:"$SERVICE_GROUP" "$INSTALL_DIR/.env"
        chmod 0640 "$INSTALL_DIR/.env"
    fi
    chmod 0755 "$INSTALL_DIR"
}
evaluate_readiness() {
    if ! FEATURE_CHECKS="$(
        cd "$INSTALL_DIR"
        "$VENV_DIR/bin/python" - <<'PY'
import os
import sqlite3
from pathlib import Path

import database

uri = Path(database.DB_PATH).resolve().as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True) as conn:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    ui = conn.execute("SELECT value FROM system_settings WHERE key='v52_ui_enabled'").fetchone()
    requested = str(ui[0] if ui else os.getenv("V52_UI_ENABLED", "0")).strip().lower() in {
        "1", "true", "yes", "on", "enabled"
    }
    report = database._runtime_readiness(conn)
    for name, feature in sorted(report["features"].items()):
        print(f"V52 {name}: {'ready' if requested and feature['enabled_effective'] else 'disabled'}")
PY
    )"; then
        FEATURE_CHECKS="Readiness evaluation unavailable; inspect the matching evidence manifest."
    fi
}

write_install_report() {
    cat > "$INSTALL_DIR/INSTALL_REPORT.txt" <<REPORT
HstAgentBot installer v$INSTALLER_VERSION
Installed: $(date -Is)
Requested ref: $REPO_REF
Resolved HEAD: $REPO_HEAD
Resolved tree: $REPO_TREE
Install dir: $INSTALL_DIR
Service: $SERVICE_NAME.service
Gateway: $([[ "$GATEWAY_EXTERNAL" -eq 1 ]] && printf 'external (operator contract)' || printf '%s-gateway.service (same-host, independent unit)' "$SERVICE_NAME")
Backup timer: $SERVICE_NAME-backup.timer (daily, Persistent)
Service user: $SERVICE_USER (/usr/sbin/nologin)
Base tests: $([[ "$SKIP_TESTS" -eq 1 ]] && printf 'SKIPPED' || printf 'PASS')
Main DB migrations: V52_MIGRATIONS_ENABLED=1
UI requested: $(get_env_value V52_UI_ENABLED "$INSTALL_DIR/.env")
Worker health: unverified by installer (systemd active only)
$FEATURE_CHECKS
Gateway verification: $GATEWAY_CHECK
Cutover journal: $RECOVERY_DIR
REPORT
    chmod 0644 "$INSTALL_DIR/INSTALL_REPORT.txt"
    chown root:root "$INSTALL_DIR/INSTALL_REPORT.txt"
}
print_summary() {
    local state
    state="$(systemctl is-active "$SERVICE_NAME.service" 2>/dev/null || true)"
    printf '\n╔════════════════════════════════════════════════════════════════════╗\n'
    printf '║                    HSTAGENTBOT INSTALL SUMMARY                    ║\n'
    printf '╠════════════════════════════════════════════════════════════════════╣\n'
    printf '║ Version       : %-49s ║\n' "$INSTALLER_VERSION"
    printf '║ Git ref       : %-49.49s ║\n' "$REPO_REF"
    printf '║ Commit        : %-49.49s ║\n' "$REPO_HEAD"
    printf '║ Tree          : %-49.49s ║\n' "$REPO_TREE"
    printf '║ Install path  : %-49.49s ║\n' "$INSTALL_DIR"
    printf '║ Service       : %-49s ║\n' "$state"
    printf '║ Service user  : %-49s ║\n' "$SERVICE_USER"
    printf '║ SQL migrations: %-49s ║\n' "18 / 18"
    printf '║ Log           : %-49.49s ║\n' "$LOG_FILE"
    printf '╚════════════════════════════════════════════════════════════════════╝\n'
}
service_units() {
    printf '%s\n' "$SERVICE_NAME-backup.timer" "$SERVICE_NAME-backup.service" \
        "$SERVICE_NAME-gateway.service" "$SERVICE_NAME.service"
}

phase() {
    printf '%s\n' "$1" > "$RECOVERY_DIR/phase.tmp" || return 1
    mv -f "$RECOVERY_DIR/phase.tmp" "$RECOVERY_DIR/phase" || return 1
    sync -f "$RECOVERY_DIR" || return 1
    PHASE="$1"
    log "Cutover phase: $PHASE"
}

sqlite_snapshot() {
    "$SYSTEM_PYTHON" -B - "$1" "$2" <<'PYSQLITE'
import sqlite3
import sys
from pathlib import Path

source, target = map(Path, sys.argv[1:])
with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as src:
    if src.execute("PRAGMA integrity_check").fetchone() != ("ok",) or src.execute("PRAGMA foreign_key_check").fetchone():
        raise SystemExit("Source database failed integrity or foreign-key verification")
    with sqlite3.connect(target, timeout=5) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise SystemExit("Database integrity check failed")
        if dst.execute("PRAGMA foreign_key_check").fetchone():
            raise SystemExit("Database foreign-key check failed")
PYSQLITE
}

# Plan additional peak bytes against the actual free space *after* staging.
# Charge shared devices only once, but sum all simultaneous allocations.
resolve_archive_path_for_plan() {
    if [[ -n "$1" ]]; then resolve_archive_path; else printf '%s/backups\n' "$INSTALL_DIR"; fi
}

check_peak_space() {
    local db="${1:-$INSTALL_DIR/data/agent_bot.db}" archives="$2"
    "$SYSTEM_PYTHON" -B - "$CANDIDATE_DIR" "$INSTALL_DIR" "$db" "$archives" "$UNIT_DIR" <<'PYSPACE'
import os
from pathlib import Path
import subprocess
import sys

MiB = 1024 * 1024

def existing(path):
    while not path.exists():
        if path.parent == path:
            raise SystemExit("Cannot identify the filesystem for installation")
        path = path.parent
    return path

def size(path):
    return path.stat().st_size if path.is_file() else 0

def allocated(path):
    return int(subprocess.check_output(["du", "-s", "-B1", "--", str(path)], text=True).split()[0])

def plan(stage, install, db, archives, units):
    needs = {}
    def charge(path, purpose, amount):
        parent = existing(path.resolve())
        device = parent.stat().st_dev
        row = needs.setdefault(device, [parent, [], 0])
        row[1].append(purpose)
        row[2] += amount

    source = stage / "source"
    staged = allocated(stage)
    checkout = allocated(source)
    # WAL frames can extend the logical database beyond the main file.
    data = max(16 * MiB, size(db) + size(Path(str(db) + "-wal")))
    payload = data + sum(size(p) for p in source.glob("*.py")) + size(install / "data/docs_registry.json")
    print(f"Staged bytes={staged}, checkout={checkout}, DB+WAL budget={data}", flush=True)
    charge(stage, "recovery, migration verification, private backup scratch", 3 * data + 3 * payload)
    charge(install, "checkout and Git objects", 2 * checkout)
    charge(db.parent, "SQLite migration, WAL and rollback", 3 * data)
    # Compressed plaintext and base64 encrypted envelope coexist until verification.
    charge(archives / "pre-migration", "encrypted archive and staging", 4 * payload)
    charge(units, "systemd and cutover guards", 2 * MiB)
    return needs

def verify(needs):
    failed = False
    for path, purposes, estimate in needs.values():
        required = estimate + max(64 * MiB, (estimate + 4) // 5)
        available = int(subprocess.check_output(
            ["df", "-B1", "--output=avail", "--", str(path)], text=True).splitlines()[-1])
        print(f"{', '.join(purposes)}: peak additional bytes={required}, available={available}", flush=True)
        subprocess.run(["df", "-h", "--", str(path)], check=True)
        if available < required:
            print(f"Free at least {required - available} more bytes on the filesystem above, then retry.", flush=True)
            failed = True
    if failed:
        raise SystemExit("Insufficient space. Services were not stopped.")

if __name__ == "__main__":
    verify(plan(*map(Path, sys.argv[1:])))
PYSPACE
}

resolve_archive_path() {
    (cd "$INSTALL_DIR" && "$VENV_DIR/bin/python" -B -c 'import config, os; print(os.path.abspath(config.BACKUP_DIR))')
}

set_cutover_paths() {
    local stage
    stage="$(dirname "$RECOVERY_DIR")"
    CUTOVER_ID="hst-${stage##*.}"
    PERMIT_DIR="$RUN_UNITS/$CUTOVER_ID.permits"
}

# The drop-ins survive a reboot, but their per-unit permits live only in /run.
# RefuseManualStart also blocks a direct restart during an authorized start.
guard_path() {
    printf '%s/%s.d/zzzz-hst-cutover.conf\n' "$UNIT_DIR" "$1"
}

check_guard() {
    local unit="$1" properties
    properties="$(systemctl show "$unit" -p LoadState -p RefuseManualStart -p DropInPaths -p Restart)" ||
        grep -Fxq 'LoadState=not-found' <<<"$properties" || return 1
    if grep -Fxq 'LoadState=not-found' <<<"$properties"; then
        [[ ! -e "$UNIT_DIR/$unit" ]]
        return
    fi
    grep -Fxq 'LoadState=loaded' <<<"$properties" &&
        grep -Fxq 'RefuseManualStart=yes' <<<"$properties" &&
        [[ "$(sed -n 's/^DropInPaths=//p' <<<"$properties" | awk '{print $NF}')" == "$(guard_path "$unit")" ]] &&
        grep -Fxq "AssertPathExists=$PERMIT_DIR/$unit" "$(guard_path "$unit")" &&
        { [[ "$unit" == *.timer ]] || grep -Fxq 'Restart=no' <<<"$properties"; }
}

verify_guards() {
    local unit
    while IFS= read -r unit; do
        check_guard "$unit" || { red "Cannot verify the cutover guard for $unit"; return 1; }
    done < <(service_units)
}

arm_guards() {
    local unit file
    while IFS= read -r unit; do
        file="$(guard_path "$unit")"
        mkdir -p -- "$(dirname "$file")"
        {
            printf '[Unit]\nRefuseManualStart=yes\nAssertPathExists=%s/%s\n' "$PERMIT_DIR" "$unit"
            if [[ "$unit" == *.service ]]; then printf '[Service]\nRestart=no\n'; fi
        } > "$file.tmp"
        mv -T "$file.tmp" "$file"
    done < <(service_units)
    sync -f "$UNIT_DIR"
    systemctl daemon-reload
    verify_guards
    phase stopping
}

revoke_permits() {
    local unit
    while IFS= read -r unit; do
        rm -f -- "$PERMIT_DIR/$unit" "$RUN_UNITS/${unit}-$CUTOVER_ID.target" || return 1
    done < <(service_units)
}

guarded_start() {
    local unit="$1" target="$1-$CUTOVER_ID.target" rc=0
    case "$PHASE" in start_attempted|old_start_attempted) ;; *) return 1 ;; esac
    [[ "$(cat "$RECOVERY_DIR/boot_id")" == "$(cat "$BOOT_ID_FILE")" ]] || return 1
    check_guard "$unit" || return 1
    if systemctl is-active --quiet "$unit"; then
        [[ "$PHASE" == old_start_attempted ]]
        return
    fi
    # Only this dependency transaction can start a manually locked unit.
    mkdir -p -m 0755 "$RUN_UNITS" || return 1
    mkdir -p -m 0700 "$PERMIT_DIR" || return 1
    # Bind the temporary target to the installer's still-open lock descriptor.
    printf '[Unit]\nDescription=HST guarded start\nAssertPathExists=/proc/%s/fd/9\nRequires=%s\nAfter=%s\nStopWhenUnneeded=yes\n' \
        "$$" "$unit" "$unit" > "$RUN_UNITS/$target" || return 1
    systemctl daemon-reload || return 1
    : > "$PERMIT_DIR/$unit" || return 1
    systemctl start "$target" || rc=$?
    revoke_permits || return 1
    systemctl daemon-reload || return 1
    ((rc == 0)) && systemctl is-active --quiet "$unit"
}

finish_cutover() {
    local unit file
    # This durable decision is final. Cleanup can resume after interruption
    # without restoring data or replaying a one-shot backup.
    case "$PHASE" in committed|restored|arming) ;; *) return 1 ;; esac
    [[ -f "$RECOVERY_DIR/old_head" && -s "$RECOVERY_DIR/external" && -f "$RECOVERY_DIR/active" ]] || return 1
    revoke_permits || return 1
    while IFS= read -r unit; do
        file="$(guard_path "$unit")"
        rm -f -- "$file" "$file.tmp" || return 1
    done < <(service_units)
    sync -f "$UNIT_DIR" || return 1
    systemctl daemon-reload || return 1
    if [[ "$PHASE" != arming ]]; then
        if [[ "$PHASE" == committed && -z "$(cat "$RECOVERY_DIR/old_head")" ]]; then
            systemctl enable "$SERVICE_NAME.service" "$SERVICE_NAME-backup.timer" || return 1
            if [[ "$(cat "$RECOVERY_DIR/external")" == 0 ]]; then
                systemctl enable "$SERVICE_NAME-gateway.service" || return 1
            fi
            systemctl start "$SERVICE_NAME-backup.timer" || return 1
            systemctl is-active --quiet "$SERVICE_NAME-backup.timer" || return 1
        elif grep -Fxq "$SERVICE_NAME-backup.timer" "$RECOVERY_DIR/active"; then
            systemctl start "$SERVICE_NAME-backup.timer" || return 1
            systemctl is-active --quiet "$SERVICE_NAME-backup.timer" || return 1
        fi
    fi
    sync -f "$UNIT_DIR" || return 1
    rm -f -- "$INSTALL_DIR.installer-state" || return 1
    sync -f "$(dirname "$INSTALL_DIR")" || return 1
    if [[ "$PHASE" == committed ]]; then
        rm -f -- "$RECOVERY_DIR/database.sqlite3"
        phase complete
    else
        phase rolled_back
    fi
}

unit_enablement() {
    local result load
    load="$(systemctl show "$1" --property=LoadState --value)" || [[ "$load" == not-found ]] || return 1
    if [[ "$load" == not-found && ! -e "$UNIT_DIR/$1" ]]; then
        printf 'not-found\n'
        return 0
    fi
    [[ "$load" == loaded ]] || return 1
    result="$(systemctl is-enabled "$1" 2>/dev/null)" || [[ -n "$result" ]] || return 1
    case "$result" in
        enabled|disabled|static|indirect|not-found|enabled-runtime) printf '%s\n' "$result" ;;
        *) return 1 ;;
    esac
}

snapshot_configuration() {
    local unit name guard
    RECOVERY_DIR="$CANDIDATE_DIR/recovery"
    install -d -m 0700 "$RECOVERY_DIR" "$RECOVERY_DIR/files" "$RECOVERY_DIR/units"
    set_cutover_paths
    cat "$BOOT_ID_FILE" > "$RECOVERY_DIR/boot_id"
    printf '%s\n' "$GATEWAY_EXTERNAL" > "$RECOVERY_DIR/external"
    printf '%s\n' "$INSTALL_DIR" > "$RECOVERY_DIR/install_path"
    printf '%s\n' "$SERVICE_NAME" > "$RECOVERY_DIR/service_name"
    printf '%s\n' "$OLD_HEAD" > "$RECOVERY_DIR/old_head"
    printf '%s\n' "$REPO_HEAD" "$REPO_TREE" > "$RECOVERY_DIR/candidate"
    : > "$RECOVERY_DIR/active"
    for name in .env .build_info INSTALL_REPORT.txt; do
        [[ ! -L "$INSTALL_DIR/$name" ]] || die "Symlinked configuration needs manual review"
        [[ ! -e "$INSTALL_DIR/$name" ]] || cp -a "$INSTALL_DIR/$name" "$RECOVERY_DIR/files/"
    done
    while IFS= read -r unit; do
        guard="$(guard_path "$unit")"
        [[ ! -L "$UNIT_DIR/$unit.d" && ! -e "$guard" && ! -L "$guard" &&
            ! -e "$guard.tmp" && ! -L "$guard.tmp" ]] || die "Existing cutover guard needs operator review: $unit"
        unit_enablement "$unit" > "$RECOVERY_DIR/$unit.enabled" || die "Cannot verify enablement of $unit"
        if ((FRESH_INSTALL)) || [[ "$GATEWAY_EXTERNAL" == 1 && "$unit" == "$SERVICE_NAME-gateway.service" ]]; then
            grep -Fxq not-found "$RECOVERY_DIR/$unit.enabled" || die "Existing unit conflicts with the selected install mode: $unit"
        fi
        [[ ! -L "$UNIT_DIR/$unit" ]] || die "Symlinked systemd unit needs manual review"
        [[ ! -e "$UNIT_DIR/$unit" ]] || cp -a "$UNIT_DIR/$unit" "$RECOVERY_DIR/units/"
        if systemctl is-active --quiet "$unit"; then
            printf '%s\n' "$unit" >> "$RECOVERY_DIR/active"
        else
            case "$?" in
                3|4) ;;
                *) die "Cannot determine current state of $unit" ;;
            esac
        fi
    done < <(service_units)
    local marker_tmp
    marker_tmp="$(mktemp "$INSTALL_DIR.installer-state.XXXXXX")"
    printf '%s\n' "$RECOVERY_DIR" > "$marker_tmp"
    phase arming
    mv -T "$marker_tmp" "$INSTALL_DIR.installer-state"
    sync -f "$(dirname "$INSTALL_DIR")"
    arm_guards
}

snapshot_database() {
    local location="$1"
    [[ -f "$location" && ! -L "$location" ]] || die "Database disappeared before snapshot"
    sqlite_snapshot "$location" "$RECOVERY_DIR/database.sqlite3"
    printf '%s\n' "$location" > "$RECOVERY_DIR/db_path"
}

restore_file() {
    local saved="$1" dest="$2"
    rm -f -- "$dest" || return
    [[ ! -e "$saved" ]] || cp -a -- "$saved" "$dest"
}

rollback_prestart() {
    local unit name old
    old="$(cat "$RECOVERY_DIR/old_head")" || return 1
    [[ "$(cat "$RECOVERY_DIR/boot_id")" == "$(cat "$BOOT_ID_FILE")" ]] || return 1
    revoke_permits || return 1
    # Never recover across the worker start boundary; an attempted start can
    # already have produced effects even when systemctl returns an error.
    case "$PHASE" in
        stopping|cutover|migrating)
            verify_guards || return 1
            (stop_installed_service) || return 1
            ;;
        old_start_attempted) ;;
        *) return 1 ;;
    esac
    if [[ -z "$old" && "$PHASE" != stopping ]]; then
        red "First install has no prior version; keep the generated environment and database stopped."
        return 1
    fi
    if [[ "$PHASE" == cutover || "$PHASE" == migrating ]]; then
        if [[ -n "$old" ]]; then
            git -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" checkout --detach "$old" || return 1
        fi
        for name in .env .build_info INSTALL_REPORT.txt; do
            restore_file "$RECOVERY_DIR/files/$name" "$INSTALL_DIR/$name" || return 1
        done
        while IFS= read -r unit; do
            restore_file "$RECOVERY_DIR/units/$unit" "$UNIT_DIR/$unit" || return 1
        done < <(service_units)
        if [[ "$PHASE" == migrating ]]; then
            [[ -s "$RECOVERY_DIR/db_path" && -s "$RECOVERY_DIR/database.sqlite3" ]] || return 1
            sqlite_snapshot "$RECOVERY_DIR/database.sqlite3" "$(cat "$RECOVERY_DIR/db_path")" || return 1
            sync -f "$(cat "$RECOVERY_DIR/db_path")" || return 1
        fi
        sync -f "$INSTALL_DIR" || return 1
        sync -f "$UNIT_DIR" || return 1
        systemctl daemon-reload || return 1
    fi
    # The installer never enables or disables units before commit.
    while IFS= read -r unit; do
        [[ "$(unit_enablement "$unit")" == "$(cat "$RECOVERY_DIR/$unit.enabled")" ]] || return 1
    done < <(service_units)
    verify_guards || return 1
    # An old unit might write immediately after restart. A later recovery may
    # retry starting those units, but must never restore the DB again.
    if [[ "$PHASE" != old_start_attempted ]]; then
        phase old_start_attempted || return 1
    fi
    for unit in "$SERVICE_NAME.service" "$SERVICE_NAME-gateway.service"; do
        if grep -Fxq "$unit" "$RECOVERY_DIR/active"; then
            guarded_start "$unit" || return 1
        fi
    done
    phase restored || return 1
    finish_cutover || return 1
    log "Pre-start rollback completed. Journal: $RECOVERY_DIR"
}

install_exit() {
    local rc="$1"
    trap - EXIT
    if ((rc)); then
        if [[ "$PHASE" != preflight ]]; then
            red "Installation interrupted at $PHASE. Keep the journal: $RECOVERY_DIR"
            yellow "Do not restart services manually. Use --recover with the same install directory and service name."
        fi
        case "$PHASE" in
            arming)
                finish_cutover || red "Guard cleanup interrupted. Use --recover."
                ;;
            stopping|cutover|migrating)
                rollback_prestart || red "Rollback incomplete. Services require review. Journal: $RECOVERY_DIR"
                ;;
            start_attempted)
                revoke_permits || red "Could not revoke startup permits"
                (stop_installed_service) || yellow "Confirm candidate services have stopped."
                red "Start was attempted. Database retained. Inspect the journal before restarting: $RECOVERY_DIR"
                ;;
            preflight)
                if [[ -n "$CANDIDATE_DIR" ]]; then rm -rf -- "$CANDIDATE_DIR"; fi
                ;;
        esac
    fi
    exit "$rc"
}

recover_installation() {
    local marker="${INSTALL_DIR}.installer-state"
    [[ -f "$marker" && ! -L "$marker" && "$(stat -c %u "$marker")" == 0 ]] ||
        die "No trusted recovery marker found for this directory"
    RECOVERY_DIR="$(cat "$marker")"
    [[ "$RECOVERY_DIR" == "$(dirname "$INSTALL_DIR")"/.hstagentbot-stage.*/recovery &&
        -d "$RECOVERY_DIR" && ! -L "$RECOVERY_DIR" && "$(stat -c '%u:%a' "$RECOVERY_DIR")" == 0:700 &&
        "$(cat "$RECOVERY_DIR/install_path")" == "$INSTALL_DIR" &&
        "$(cat "$RECOVERY_DIR/service_name")" == "$SERVICE_NAME" ]] || die "Recovery journal identity mismatch"
    PHASE="$(cat "$RECOVERY_DIR/phase")"
    set_cutover_paths
    case "$PHASE" in
        committed|restored|arming) finish_cutover; return ;;
        start_attempted)
            revoke_permits
            die "A service may have written data. Keep services guarded and request review of $RECOVERY_DIR"
            ;;
    esac
    [[ -s "$RECOVERY_DIR/boot_id" && "$(cat "$RECOVERY_DIR/boot_id")" == "$(cat "$BOOT_ID_FILE")" ]] ||
        die "Host rebooted after cutover began; review the recorded services and DB before recovery"
    select_python
    rollback_prestart || die "Automatic recovery unavailable; inspect $RECOVERY_DIR"
}

main() {
    print_banner
    require_root
    check_supported_os
    if ((CHECK_ONLY == 1)); then
        check_required_commands && python_prerequisites || die "Host prerequisites are incomplete"
        check_install_path
        if [[ -e "$INSTALL_DIR" ]]; then
            verify_existing_checkout_is_safe
            verify_source_contract
        fi
        green "Check-only completed without installation changes"
        return 0
    fi
    setup_logging_and_lock
    if ((RECOVER)); then
        check_install_path
        recover_installation
        return
    fi
    [[ "$REPO_REF" =~ ^[0-9a-f]{40}$ ]] || die "Use --ref with a verified, full commit SHA"
    install_system_dependencies
    prompt_install_paths
    [[ ! -e "${INSTALL_DIR}.installer-state" ]] ||
        die "An earlier cutover needs review; use --recover with the same install path and service name"
    if [[ -e "$INSTALL_DIR" ]]; then
        verify_existing_checkout_is_safe
        OLD_HEAD="$(git -c "safe.directory=$INSTALL_DIR" -C "$INSTALL_DIR" rev-parse HEAD)"
        ((UPDATE_APPROVED)) || confirm "Update clean checkout to $REPO_REF?" || die "Update was not approved"
    else
        FRESH_INSTALL=1
    fi
    trap 'install_exit "$?"' EXIT
    prepare_candidate
    ensure_service_account
    local old_db="" planned_archive=""
    if (( ! FRESH_INSTALL )); then
        old_db="$(resolve_database_path)"
        [[ -f "$old_db" && ! -L "$old_db" ]] || die "Existing checkout has no regular configured database"
    fi
    planned_archive="$(resolve_archive_path_for_plan "$old_db")"
    check_peak_space "$old_db" "$planned_archive"
    snapshot_configuration
    stop_installed_service
    if [[ -n "$old_db" ]]; then snapshot_database "$old_db"; fi
    phase cutover
    checkout_source
    configure_environment
    if [[ -n "$old_db" && "$(resolve_database_path)" != "$old_db" ]]; then
        die "Candidate resolves to a different DB path; original data retained"
    fi
    prepare_runtime_paths
    [[ "$(resolve_archive_path)" == "$planned_archive" ]] || die "Backup location changed since preflight"
    if ((FRESH_INSTALL)); then
        [[ "$(resolve_database_path)" == "$INSTALL_DIR/data/agent_bot.db" && ! -e "$INSTALL_DIR/data/agent_bot.db" ]] ||
            die "Unexpected existing or custom database on fresh installation; review before proceeding"
    fi
    phase migrating
    backup_existing_database
    sqlite_snapshot "$(resolve_database_path)" "$RECOVERY_DIR/verified-migration.sqlite3"
    rm -f "$RECOVERY_DIR/verified-migration.sqlite3"
    apply_permissions
    # Only the venv needs to be traversable by the service account.
    chmod 0700 "$CANDIDATE_DIR/source"
    chmod 0711 "$CANDIDATE_DIR"
    evaluate_readiness
    write_systemd_unit
    write_gateway_and_backup_units
    verify_guards
    sync -f "$INSTALL_DIR"
    sync -f "$UNIT_DIR"
    sync -f "$(resolve_database_path)"
    phase start_attempted
    guarded_start "$SERVICE_NAME.service"
    if ((GATEWAY_EXTERNAL == 0)); then
        guarded_start "$SERVICE_NAME-gateway.service"
    fi
    sleep 2
    systemctl is-active --quiet "$SERVICE_NAME.service" ||
        die "Service did not become active; inspect journalctl -u $SERVICE_NAME.service"
    gateway_health_check
    systemctl is-active --quiet "$SERVICE_NAME.service" || die "Bot stopped during gateway validation"
    write_install_report
    phase committed
    finish_cutover
    local volumes=("$CANDIDATE_DIR" "$INSTALL_DIR" "$(resolve_database_path)" "$(resolve_archive_path)" "$UNIT_DIR")
    df -B1 -- "${volumes[@]}" || yellow "Final byte report unavailable"
    df -h -- "${volumes[@]}" || yellow "Final space report unavailable"
    print_summary
    green "Installation completed; verify actual worker readiness before relying on new capabilities."
}
parse_args "$@"
main
