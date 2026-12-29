#!/bin/bash
# Only in the isolated net namespace of a disposable Actions VM.
set -Eeuo pipefail
trap 'echo "failed at harness line $LINENO" >&2' ERR
[[ $EUID == 0 && $1 =~ ^[0-9]+$ && $2 =~ ^[0-9a-f]{40}$ ]]
[[ $(cat /proc/1/comm) == systemd && /proc/self/ns/net -ef /proc/$$/ns/net ]]
[[ ! /proc/1/ns/net -ef /proc/$$/ns/net && $(ls /sys/class/net | wc -l) -ge 1 ]]
[[ $(ip -o link show | wc -l) == 1 ]]
ip link set lo up
name=hstci$1
root=/opt/$name
app=$root/app
export HSTAGENTBOT_INSTALL_DIR=$app FIXTURE=$root/source
[[ ! -e $root && ! -e /run/lock/hstagentbot-installer.lock && ! -e /var/log/hstagentbot-installer.log ]]
if getent passwd "$name" || getent group "$name"; then exit 1; fi
units=("$name.service" "$name-gateway.service" "$name-backup.timer" "$name-backup.service")
for u in "${units[@]}"; do
    [[ $(systemctl show "$u" -p LoadState --value) == not-found && ! -e /etc/systemd/system/$u.d ]]
done
mkdir -m 755 "$root"
mkdir -m 700 "$FIXTURE" "$root/bin"
trap 'systemctl stop "${units[@]}" 2>/dev/null || true; systemctl disable "${units[@]:0:3}" 2>/dev/null || true' EXIT
for u in "${units[@]}"; do
    [[ $u == *.service ]] || continue
    dir=/etc/systemd/system/$u.d
    mkdir "$dir"
    printf '[Service]\nNetworkNamespacePath=/proc/%s/ns/net\n' "$$" > "$dir/10-fixture.conf"
done
git -c safe.directory="$PWD" archive "$2" | tar -xC "$FIXTURE"
cmp scripts/hstagentbot-installer.sh "$FIXTURE/scripts/hstagentbot-installer.sh"
cat > "$root/bin/git" <<'SH'
#!/bin/bash
if [[ $1 == -C && $3 == fetch && $4 == --depth && $6 == https://github.com/neoshisystem/HstAgentBot.git ]]; then
    exec /usr/bin/git -C "$2" fetch --depth 1 "file://$FIXTURE" "$7"
fi
exec /usr/bin/git "$@"
SH
cat > "$root/bin/curl" <<'SH'
#!/bin/bash
if [[ $1 == --config && $2 == - ]]; then
    cat >/dev/null
    echo '{"ok":true}' > "${!#}"
    exit 0
fi
exec /usr/bin/curl "$@"
SH
chmod 700 "$root/bin/"*
export PATH="$root/bin:$PATH"
(
    cd "$FIXTURE"
    git init -q
    printf 'ADMIN_TELEGRAM_ID=99112233\nBOT_TOKEN=99112244:%036d\n' 0 > .env.example
    cat >> config.py <<'PY'

from telegram import Bot
from types import SimpleNamespace
async def offline(self):
    return SimpleNamespace(id=99112244, username="synthetic_bot")
Bot.initialize = Bot.shutdown = Bot.get_me = offline
PY
    sed -i 's/^    result = run_backup()$/    result = run_backup(upload=False)/' backup.py
    cat > rep_bot.py <<'PY'
import os, time, sqlite3
from pathlib import Path
with sqlite3.connect("data/agent_bot.db") as db:
    db.execute("BEGIN IMMEDIATE")
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
while True:
    Path("data/heartbeat").write_text(str(os.getpid()))
    time.sleep(1)
PY
    git add -f .env.example
    git add .
)
installer=(bash scripts/hstagentbot-installer.sh --service-name "$name" --service-user "$name")
"${installer[@]}" --check-only >/dev/null
[[ ! -e /run/lock/hstagentbot-installer.lock && ! -e /var/log/hstagentbot-installer.log ]]
db=$app/data/agent_bot.db
for phase in install upgrade rollback; do
    echo "$phase" > "$FIXTURE/fixture-version"
    if [[ $phase == rollback ]]; then
        cat >> "$FIXTURE/database.py" <<'PY'

def bootstrap_v52_installation(**kwargs):
    import sqlite3
    with sqlite3.connect(DB_PATH) as db:
        db.execute("CREATE TABLE injected_fault(x)")
    raise RuntimeError("CP0211_fault")
PY
    fi
    git -C "$FIXTURE" add -f fixture-version database.py
    git -C "$FIXTURE" -c user.name=Fixture -c user.email=test@example.invalid commit -qm "$phase"
    ref=$(git -C "$FIXTURE" rev-parse HEAD)
    echo "$phase fixture=$ref available_before=$(df -B1 --output=avail "$root" | tail -1)"
    log=$root/$phase.log
    touch "$log"; chmod 600 "$log"
    rc=0
    timeout 200 "${installer[@]}" --update --skip-tests --ref "$ref" </dev/null >"$log" 2>&1 || rc=$?
    echo "exit=$rc available_after=$(df -B1 --output=avail "$root" | tail -1)"
    grep -Eo 'Staged bytes=[0-9]+|peak additional bytes=[0-9]+, available=[0-9]+' "$log" || true
    if [[ $phase == rollback ]]; then
        [[ $rc == 1 ]]
        grep -q CP0211_fault "$log"
        grep -q 'Pre-start rollback completed' "$log"
        sha256sum -c --status "$root/env.sha"
    else
        if ((rc)); then
            grep -Eo 'Step [0-9]+/10|^[A-Za-z]+Error:|^fatal:|^Failed to [a-z]+|^ERROR: [a-zA-Z ]+' "$log" | tail >&2 || true
            exit "$rc"
        fi
        expected=$ref
        sha256sum "$app/.env" > "$root/env.sha"
    fi
    [[ ! -e $app.installer-state && $(cat "$app/.build_info") == "$expected" && $(git -C "$app" rev-parse HEAD) == "$expected" ]]
    for u in "${units[@]:0:3}"; do
        systemctl is-enabled --quiet "$u"
        systemctl is-active --quiet "$u"
    done
    for attempt in {1..15}; do
        if curl -fsS http://127.0.0.1:8088/healthz >/dev/null 2>&1 && [[ -s $app/data/heartbeat ]]; then break; fi
        sleep 1
    done
    curl -fsS http://127.0.0.1:8088/healthz >/dev/null
    [[ $(cat "$app/data/heartbeat") == "$(systemctl show "$name.service" -p MainPID --value)" ]]
    python3 - "$db" "$phase" <<'PY'
import sys, sqlite3
with sqlite3.connect(sys.argv[1]) as db:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='injected_fault'").fetchone()
    if sys.argv[2] == "install":
        db.execute("CREATE TABLE fixture_marker(x)")
        db.execute("INSERT INTO fixture_marker VALUES(42)")
    assert db.execute("SELECT x FROM fixture_marker").fetchall() == [(42,)]
PY
    if [[ $phase != install ]]; then grep -q 'Verified encrypted pre-migration backup created' "$log"; fi
    echo "$phase verified: systemd fixture heartbeat, gateway listener, timer, SQLite sentinel/FK"
done
systemctl start "$name-backup.service"
test "$(systemctl show "$name-backup.service" -p Result --value)" = success
echo "offline backup service passed; no reboot, polling or public HTTPS tested"
