#!/usr/bin/env bash
# Destructive to the disposable test guest only; never run in the CI runner.
(
    set -euo pipefail
    umask 077
    trap 'printf "Lifecycle test stopped at line %s; preserve the guest for diagnosis.\n" "$LINENO" >&2' ERR

    [[ "${1:-}" == "--confirm-disposable-agent-test-vm" ]]
    [[ "$(hostname)" == "awtserver-agent-test" && "$(id -u)" == 0 ]]
    [[ ! -e /etc/openmediavault ]]
    systemd-detect-virt --vm --quiet

    cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
    export PYTHONDONTWRITEBYTECODE=1
    pilot=(/usr/bin/python3 -B awtserver/awtserver_agent_pilot.py)
    service="awtserver-agent-monitor.service"
    timer="awtserver-agent-monitor.timer"
    state="/var/lib/awtserver-agent"
    log="/var/log/snapraid.log"

    # Reuse the existing guard before any fixture or service write.
    /usr/bin/python3 -B -c 'import sys; sys.path.insert(0, "awtserver"); from awtserver import apply_guard; apply_guard(True)'
    for path in /opt/awtserver-agent "$state" "$log" \
        "/etc/systemd/system/$service" "/etc/systemd/system/$timer"; do
        [[ ! -e "$path" && ! -L "$path" ]]
    done

    "${pilot[@]}" install --apply --confirm-vm
    [[ "$(systemctl show "$timer" -p UnitFileState --value)" == disabled ]]
    [[ "$(systemctl show "$timer" -p ActiveState --value)" == inactive ]]

    printf '\n=== EXPECTED FAILED START: NO LOG SOURCE ===\n'
    if "${pilot[@]}" start --apply --confirm-vm; then
        printf 'ERROR: Missing log incorrectly allowed activation\n' >&2
        false
    fi
    [[ "$(systemctl show "$service" -p Result --value)" == exit-code ]]
    [[ "$(systemctl show "$timer" -p UnitFileState --value)" == disabled ]]
    [[ "$(systemctl show "$timer" -p ActiveState --value)" == inactive ]]

    # Synthetic fixture, created exclusively on the disposable guest.
    (
        set -o noclobber
        printf "%s\n" \
            "[2026-01-01 03:54:15] snapraid-aio-script.sh: INFO: '[COMPLETED] DIFF + SYNC + SCRUB Jobs (SnapRAID on example)'" \
            "[2026-01-02 03:45:06] snapraid-aio-script.sh: WARN: 'The array is NOT fully synced. Stopping the script.'" \
            > "$log"
    )
    chmod 644 "$log"
    printf '\n=== ACTIVATE AND REPEAT OBSERVATION ===\n'
    "${pilot[@]}" start --apply --confirm-vm
    systemctl start "$service"
    [[ "$(systemctl show "$timer" -p UnitFileState --value)" == enabled ]]
    [[ "$(systemctl show "$timer" -p ActiveState --value)" == active ]]
    "${pilot[@]}" stop --apply --confirm-vm

    printf '\n=== VERIFY PRIVATE HISTORY ===\n'
    runuser -u awtserver-agent -- /usr/bin/python3 -I -B - <<'PY'
import json
import sqlite3
from pathlib import Path

p = Path("/var/lib/awtserver-agent/agent-observations.sqlite3")
assert p.stat().st_mode & 0o777 == 0o600
with sqlite3.connect(p.as_uri() + "?mode=ro", uri=True) as db:
    assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    rows = [json.loads(row[0]) for row in db.execute(
        "SELECT capture FROM observations WHERE target = ?", ("@aio-log",))]
assert len(rows) == 2, rows
assert {row["observation_state"] for row in rows} == {"source_unavailable", "review_required"}
assert all(row["execution_authorized"] is False for row in rows)
assert all(row["live_state_verified"] is False for row in rows)
assert any(row.get("last_reported_failure") for row in rows)
print("PASS: exactly two distinct observations; failure retained, no repair authority")
PY
    before="$(sha256sum "$state/agent-observations.sqlite3")"
    "${pilot[@]}" uninstall --apply --confirm-vm
    [[ "$(sha256sum "$state/agent-observations.sqlite3")" == "$before" ]]
    getent passwd awtserver-agent >/dev/null
    [[ ! -e /opt/awtserver-agent && ! -L /opt/awtserver-agent ]]
    for unit in "$service" "$timer"; do
        [[ "$(systemctl show "$unit" -p LoadState --value)" == not-found ]]
    done
    printf '\nPASS: lifecycle complete; incident database unchanged after uninstall\n'
    printf 'Retain or discard the entire disposable guest; do not rerun on this state.\n'
)
