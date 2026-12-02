"""Real pilot migration and existing-timer acceptance on a disposable guest."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "awtserver"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(CODE))
from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_incidents as incidents
import awtserver_agent_scheduled as scheduled
import awtserver_agent_notifications as queue
import awtserver_agent_recovery_vm as recovery
import recovery_vm_acceptance as fixture

LEGACY = "36cb05845212ce337ed3bf4618fb5ae828bd841a"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
POLICY = scheduled.SELECTION
SCHEDULE = queue.readonly.backup_status.SELECTION
SELECTION = queue.readonly.systemd_status.SELECTION
DB = pilot.STATE / incidents.DB_NAME


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, timeout=50, check=True, **kwargs):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                            cwd="/", env=ENV, timeout=timeout, check=False, **kwargs)
    if check and result.returncode:
        print("FAILED command: " + str(args[0]), flush=True)
        print(result.stdout[:8192].decode(errors="replace"), flush=True)
        print(result.stderr[:8192].decode(errors="replace"), flush=True)
        raise subprocess.CalledProcessError(result.returncode, args)
    return result


def lifecycle(source, action):
    script = source / "awtserver" / "awtserver_agent_pilot.py"
    wrapper = ("import sys,runpy;sys.path.insert(0,sys.argv[1]);"
               "sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')")
    result = run("/usr/bin/python3", "-I", "-B", "-c", wrapper, str(script.parent),
                 str(script), action, "--apply", "--confirm-vm")
    print(result.stdout.decode(errors="replace"), end="", flush=True)


def systemctl(*args):
    return run("/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password", *args)


def ledger_hash(name=incidents.DB_NAME):
    require(name in (incidents.DB_NAME, queue.DB_NAME), "Unexpected ledger")
    user, group = pilot.account_info()
    return run("/usr/bin/sha256sum", str(pilot.STATE / name), user=user.pw_uid,
               group=group.gr_gid, extra_groups=[]).stdout


def events():
    user, group = pilot.account_info()
    wrapper = ("import sys,json;sys.path.insert(0,sys.argv[1]);"
               "from pathlib import Path;import awtserver_agent_notifications as q;"
               "print(json.dumps(q.list_pending(Path(sys.argv[2]))))")
    value = json.loads(run("/usr/bin/python3", "-I", "-B", "-c", wrapper, str(pilot.CODE),
                           str(pilot.STATE), user=user.pw_uid, group=group.gr_gid,
                           extra_groups=[]).stdout)
    require(value["execution_authorized"] is False, "Unexpected returned authority")
    return value["events"]


def write_json(path, value):
    pilot.create_file(path, (json.dumps(value) + "\n").encode("ascii"))


def journal():
    return run("/usr/bin/journalctl", "-b", "--no-pager", "-o", "cat",
               "-n", "80", "-u", pilot.SERVICE, check=False).stdout.decode(errors="replace")


def monotonic_stamp(unit, field):
    # systemctl show is intended for human-readable output, including
    # formatted timestamps. Use the documented D-Bus uint64 properties.
    fields = {(pilot.TIMER, "LastTriggerUSecMonotonic"): "Timer",
              (pilot.SERVICE, "ExecMainExitTimestampMonotonic"): "Service"}
    require((unit, field) in fields, "Unexpected timestamp selection")
    pilot.require_unit(unit)
    obj = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    raw = run("/usr/bin/busctl", "--system", "--no-pager", "--timeout=5s",
              "get-property", "org.freedesktop.systemd1", obj,
              "org.freedesktop.systemd1." + fields[(unit, field)], field,
              timeout=10).stdout
    match = re.fullmatch(rb"t (0|[1-9][0-9]{0,19})\n", raw)
    require(match is not None, "Unexpected typed timestamp: " + repr(raw[:256]))
    stamp = int(match[1])
    require(stamp < 2**64 and stamp <= time.monotonic_ns() // 1000,
            "Invalid monotonic timestamp")
    return stamp


def timer_stamp():
    return monotonic_stamp(pilot.TIMER, "LastTriggerUSecMonotonic")


def wait_idle():
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        info = pilot.require_unit(pilot.SERVICE)
        if info.get("ActiveState") == "inactive":
            require(info.get("Result") == "success" and info.get("ExecMainStatus") == "0",
                    "Monitor invocation did not succeed")
            return
        if info.get("ActiveState") == "failed":
            raise ValueError("Pilot service failed")
        time.sleep(0.5)
    raise ValueError("Pilot did not become idle")


def wait_for_tick(previous):
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        trigger = timer_stamp()
        if trigger > previous:
            # A timer can update its stamp before the queued service job
            # begins. Require that its main process has actually exited
            # after this trigger, not merely that the unit was inactive.
            completed = monotonic_stamp(pilot.SERVICE, "ExecMainExitTimestampMonotonic")
            if completed >= trigger:
                wait_idle()
                rows = events()
                kinds = sorted(event["kind"] for event in rows)
                require(kinds in (["failure_or_warning"], ["failure_or_warning", "unit_failed"]),
                        "Unexpected scheduled event kinds: " + repr(kinds))
                if kinds == ["failure_or_warning", "unit_failed"]:
                    require(next(event for event in rows if event["kind"] == "unit_failed")["target"]
                            == recovery.UNIT, "Incorrect selected unit failure target")
                    print(f"PASS: typed timer trigger {trigger}, monitor completion {completed}", flush=True)
                    return
        time.sleep(3)
    raise ValueError("No expected timer-triggered notification within observation window")


def offline_guest():
    # The reviewed QEMU launcher has -nic none. Docker can still create
    # internal software bridges; they do not imply an external NIC.
    # Independently refuse physical devices, bridge ports and routed egress.
    devices = Path("/sys/class/net")
    names = sorted(path.name for path in devices.iterdir())
    print("Guest interfaces: " + json.dumps(names), flush=True)
    require("lo" in names, "Missing guest loopback")
    for name in names:
        path = devices / name
        require(path.resolve(strict=True) == Path("/sys/devices/virtual/net") / name,
                "Unexpected nonvirtual guest interface: " + name)
        if name != "lo":
            require((path / "bridge").is_dir() and (path / "brif").is_dir()
                    and not any((path / "brif").iterdir()),
                    "Unexpected guest interface or occupied bridge: " + name)
    for family in ("-4", "-6"):
        raw = run("/usr/sbin/ip", "-j", family, "route", "show", "table", "all",
                  timeout=10).stdout
        require(len(raw) <= 65536, "Oversized guest route evidence")
        routes = json.loads(raw)
        require(type(routes) is list, "Unexpected guest route data")
        for route in routes:
            require(type(route) is dict and route.get("dev") in names
                    and route.get("dst") not in (None, "default", "0.0.0.0/0", "::/0")
                    and not any(key in route for key in ("gateway", "via", "multipath", "nexthops", "nhid")),
                    "Unexpected guest route: " + repr(route)[:512])
    print("PASS: only loopback and empty internal bridges; no default or gateway route", flush=True)


def accept(legacy):
    pilot.trusted_directory(legacy)
    for source in (legacy, HERE.parent):
        for name in ("awtserver.py", "awtserver_agent_pilot.py", pilot.MODULE):
            pilot.trusted_bytes(source / "awtserver" / name)
        for unit in pilot.UNIT_NAMES:
            pilot.trusted_bytes(source / "docs/agent/systemd" / unit)
    require(pilot.trusted_bytes(legacy / "REVISION").decode("ascii").strip() == LEGACY,
            "Unexpected legacy source revision")
    for path in (incidents.AIO_LOG, POLICY, SCHEDULE, SELECTION):
        require(not os.path.lexists(path), "Existing input: " + str(path))
    pilot.require_fresh()
    fixture.fresh()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    pilot.create_file(incidents.AIO_LOG, (
        f"[{stamp}] snapraid-aio-script.sh: WARN: 'The array is NOT fully synced. Stopping the script.'\n"
    ).encode("ascii"))
    lifecycle(legacy, "install")
    require(pilot.require_installed()["format"] == 1, "Legacy install not format 1")
    lifecycle(legacy, "start")
    lifecycle(legacy, "stop")
    history = ledger_hash()
    units = {unit: pilot.trusted_bytes(pilot.UNITS / unit) for unit in pilot.UNIT_NAMES}
    st = pilot.STATE.stat()
    identity = (st.st_dev, st.st_ino, st.st_uid, st.st_gid)
    lifecycle(HERE.parent, "update")
    require(pilot.require_installed()["format"] == 2, "Migration not format 2")
    require(ledger_hash() == history, "Migration changed ledger bytes")
    st = pilot.STATE.stat()
    require((st.st_dev, st.st_ino, st.st_uid, st.st_gid) == identity,
            "Migration changed state identity")
    require(all(pilot.trusted_bytes(pilot.UNITS / unit) == raw for unit, raw in units.items()),
            "Migration changed unit files")
    lifecycle(HERE.parent, "update")
    require(ledger_hash() == history, "No-op update changed history")
    print("PASS: real legacy install, stopped migration, identical units and ledger, idempotence", flush=True)
    lifecycle(HERE.parent, "start")
    lifecycle(HERE.parent, "stop")
    require(not os.path.lexists(pilot.STATE / queue.DB_NAME), "Unenrolled producer wrote outbox")
    print("PASS: migrated service runs in Python isolated mode with optional polling disabled", flush=True)
    if not POLICY.parent.exists():
        POLICY.parent.mkdir(mode=0o755)
        POLICY.parent.chmod(0o755)
    pilot.trusted_directory(POLICY.parent)
    due = datetime.now(timezone.utc) - timedelta(minutes=10)
    write_json(SCHEDULE, {"schema_version": 1, "timezone": "UTC",
                         "daily_time": due.strftime("%H:%M"), "grace_seconds": 60})
    write_json(SELECTION, {"schema_version": 1, "units": [recovery.UNIT]})
    write_json(POLICY, {"schema_version": 1, "checks": ["aio", "systemd"]})
    pilot.create_file(recovery.FRAGMENT, recovery.FIXTURE)
    systemctl("daemon-reload")
    systemctl("start", "--", recovery.UNIT)
    require(recovery.snapshot()["unit"]["ActiveState"] == "active", "Synthetic unit not running")
    lifecycle(HERE.parent, "start")
    wait_idle()
    require(sorted(event["kind"] for event in events()) == ["failure_or_warning"],
            "Initial smoke poll did not report exactly the backup failure")
    previous = timer_stamp()
    systemctl("kill", "--kill-whom=main", "--signal=SIGKILL", "--", recovery.UNIT)
    fixture.wait_failed()
    print("Waiting for existing five-minute timer to detect synthetic failure", flush=True)
    wait_for_tick(previous)
    # Freeze the existing timer before the explicit dedup check so that
    # no periodic write can race the final database hash or uninstall.
    lifecycle(HERE.parent, "stop")
    before = events()
    systemctl("start", "--", pilot.SERVICE)
    require(events() == before, "Duplicate or changed notification")
    print("PASS: actual existing timer discovered selected unit failure; alerts deduplicated", flush=True)
    lifecycle(HERE.parent, "stop")
    history = ledger_hash()
    outbox_hash = ledger_hash(queue.DB_NAME)
    require(recovery.failed(recovery.snapshot()), "Synthetic unit failure state changed")
    lifecycle(HERE.parent, "uninstall")
    require(ledger_hash() == history and ledger_hash(queue.DB_NAME) == outbox_hash,
            "Uninstall changed retained databases")
    require(not os.path.lexists(pilot.CODE), "Program directory remains after uninstall")
    require(all(path.is_file() for path in (POLICY, SCHEDULE, SELECTION)), "Policy lost")
    print("PASS: real uninstall preserves history, outbox and operator selections", flush=True)
    print("AWTSERVER_PILOT_MIGRATION_VM=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", required=True, action="store_true")
    parser.add_argument("--legacy-source", required=True, type=Path)
    args = parser.parse_args()
    apply_guard(args.confirm_vm)
    require(platform.node() == "awtserver-agent-test" and platform.machine() == "x86_64",
            "Expected designated isolated guest")
    offline_guest()
    pilot.trusted_bytes(Path(__file__).resolve())
    try:
        accept(args.legacy_source)
    except Exception:
        print(journal(), flush=True)
        raise


if __name__ == "__main__":
    main()
