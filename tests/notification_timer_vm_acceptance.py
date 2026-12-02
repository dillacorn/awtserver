"""Actual timer and sandbox acceptance; disposable offline Debian 13 VM only.

The production OMV guard is not changed. A test-only worker runs the real
cycle with fixed-path inputs and an exclusive local synthetic receipt.
No network submission, real Docker operations, or production installation.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import re
import stat
import subprocess
import sys
import time

BASE = Path("/run/awtserver-notify-acceptance")
WORKER = BASE / "worker.py"
HERE = Path(__file__).resolve().parent
CODE = Path("/opt/awtserver-notify") if Path(__file__).resolve() == WORKER else HERE.parent / "awtserver"
sys.path.insert(0, str(CODE))
sys.path.insert(0, str(HERE))

from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_notification_ntfy as sender

queue = sender.queue
ntfy = sender.ntfy
SERVICE = "awtserver-notify.service"
TIMER = "awtserver-notify.timer"
UNITS = Path("/run/systemd/system")
INPUT = queue.DOCKER_INPUT.parent
CONFIG = sender.POLL_POLICY.parent
PRIVATE = Path("/var/lib/awtserver-agent")
SENTINEL = PRIVATE / "synthetic-private-sentinel"
RECEIPT = sender.STATE / "synthetic-receipt.json"
POLICY = {"schema_version": 2, "host": "notify.example.ts.net",
          "topic": "synthetic", "access": "private_tailnet"}
SOURCES = {"schema_version": 1, "root": False, "aio": False, "systemd": False,
           "docker": {"expected_running": ["synthetic-app"], "maintenance_until_epoch": {}}}
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, check=True, timeout=45, **kwargs):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                            cwd="/", env=ENV, timeout=timeout, check=False, **kwargs)
    if check and result.returncode:
        print(result.stdout[:4096].decode(errors="replace"), flush=True)
        print(result.stderr[:4096].decode(errors="replace"), flush=True)
        raise subprocess.CalledProcessError(result.returncode, args)
    return result


def systemctl(*args, **kwargs):
    return run("/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password", *args, **kwargs)


def root_guard(confirmed):
    apply_guard(confirmed)
    require(platform.node() == "awtserver-agent-test" and platform.machine() == "x86_64",
            "Expected designated disposable guest")
    for path in (Path(__file__).resolve(), HERE / "pilot_migration_vm_acceptance.py"):
        pilot.trusted_bytes(path)
    from pilot_migration_vm_acceptance import offline_guest
    offline_guest()


def fresh():
    for path in (BASE, sender.INSTALL, sender.STATE, INPUT, CONFIG, PRIVATE):
        require(not os.path.lexists(path), "Existing fixture path; preserve evidence: " + str(path))
        pilot.trusted_directory(path.parent)
    pilot.trusted_directory(UNITS)
    for lookup in (pwd.getpwnam, grp.getgrnam):
        try:
            lookup(sender.ACCOUNT)
        except KeyError:
            pass
        else:
            raise ValueError("Existing notification identity")
    paths = run("/usr/bin/systemd-analyze", "unit-paths").stdout.decode("ascii").splitlines()
    require(bool(paths), "Missing systemd lookup paths")
    for unit in (SERVICE, TIMER):
        loaded = systemctl("show", "--property=LoadState", "--value", "--", unit, check=False)
        require(loaded.returncode in (0, 1) and loaded.stdout.strip() == b"not-found",
                "Existing or uncertain notification unit")
        for path in paths:
            require(Path(path).is_absolute(), "Unexpected unit lookup path")
            require(not os.path.lexists(Path(path) / unit)
                    and not os.path.lexists(Path(path) / (unit + ".d")),
                    "Existing unit file or override")


def write_json(path, value, gid):
    pilot.create_file(path, (json.dumps(value, sort_keys=True) + "\n").encode("ascii"))
    os.chown(path, 0, gid)
    path.chmod(0o640)


def publish_snapshot(gid, *, first):
    stamp = int(time.time())
    rows = [
        dict(name="synthetic-app", state="running", health="unhealthy",
             restart_count=8, exit_code=0, oom_killed=False,
             compose_project=None, compose_service=None),
        dict(name="synthetic-init", state="exited", health="none",
             restart_count=0, exit_code=0, oom_killed=False,
             compose_project=None, compose_service=None),
    ]
    value = {"schema_version": 1, "captured_at_epoch": stamp, "containers": rows}
    path = queue.DOCKER_INPUT
    if first:
        write_json(path, value, gid)
    else:
        old = queue.native.read_snapshot_data(path)
        require(stamp > old["captured_at_epoch"], "Capture timestamp did not advance")
        staged = INPUT / "docker.next"
        write_json(staged, value, gid)
        os.replace(staged, path)


def stage():
    service = pilot.trusted_bytes(HERE.parent / "docs/agent/systemd" / SERVICE)
    timer = pilot.trusted_bytes(HERE.parent / "docs/agent/systemd" / TIMER)
    original = (b"ExecStart=/usr/bin/python3 -I -B /opt/awtserver-notify/"
                b"awtserver_agent_notification_ntfy.py cycle --confirm-observation")
    require(service.count(original) == 1 and b"PrivateNetwork=" not in service,
            "Unexpected reviewed service template")
    service = service.replace(original, (
        b"ExecStart=/usr/bin/python3 -I -B /run/awtserver-notify-acceptance/worker.py --worker\n"
        b"PrivateNetwork=yes"))
    run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
        "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", sender.ACCOUNT)
    user = pwd.getpwnam(sender.ACCOUNT)
    group = grp.getgrnam(sender.ACCOUNT)
    require(user.pw_uid > 0 and user.pw_gid == group.gr_gid and group.gr_gid > 0,
            "Unexpected dedicated identity")
    for path in (BASE, sender.INSTALL, CONFIG, PRIVATE):
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    for name in sender.MODULES:
        raw = pilot.trusted_bytes(CODE / name)
        compile(raw, name, "exec")
        pilot.create_file(sender.INSTALL / name, raw)
    pilot.create_file(WORKER, pilot.trusted_bytes(Path(__file__).resolve()))
    pilot.create_file(SENTINEL, b"SYNTHETIC_PRIVATE_SENTINEL\n")
    sender.STATE.mkdir(mode=0o700)
    os.chown(sender.STATE, user.pw_uid, group.gr_gid)
    sender.STATE.chmod(0o700)
    INPUT.mkdir(mode=0o750)
    os.chown(INPUT, 0, group.gr_gid)
    INPUT.chmod(0o750)
    write_json(sender.POLL_POLICY, SOURCES, group.gr_gid)
    write_json(ntfy.POLICY, POLICY, group.gr_gid)
    publish_snapshot(group.gr_gid, first=True)
    pilot.create_file(UNITS / SERVICE, service)
    pilot.create_file(UNITS / TIMER, timer)
    systemctl("daemon-reload")
    return user, group, {SERVICE: service, TIMER: timer}


def worker_guard(confirmed):
    # Independent unprivileged VM guard: no production bypass outside
    # this staged synthetic worker. All actual policy readers are unchanged.
    ntfy.delivery.guard(confirmed)
    require(Path(__file__).resolve() == WORKER and CODE == sender.INSTALL,
            "Unexpected fixture worker path")
    user = pwd.getpwnam(sender.ACCOUNT)
    group = grp.getgrnam(sender.ACCOUNT)
    require(os.getuid() == os.geteuid() == user.pw_uid > 0
            and os.getgid() == os.getegid() == group.gr_gid == user.pw_gid
            and not set(os.getgroups()) - {group.gr_gid}, "Unexpected worker privileges")
    require(set(os.listdir("/sys/class/net")) == {"lo"}, "Worker network not isolated")
    require(not os.access(sender.POLL_POLICY, os.W_OK)
            and not os.access(sender.INSTALL, os.W_OK)
            and os.access(sender.STATE, os.W_OK), "Worker write isolation failed")
    # Synthetic marker is root-readable outside the service. The actual
    # unit's InaccessiblePaths must prevent even a read inside the service.
    try:
        with SENTINEL.open("rb") as stream:
            stream.read(1)
    except (PermissionError, FileNotFoundError, NotADirectoryError):
        pass
    else:
        raise ValueError("Private sentinel accessible inside service")
    require("NoNewPrivs:\t1" in Path("/proc/self/status").read_text().splitlines(),
            "Missing NoNewPrivileges")


def synthetic_publish(policy, body, title):
    require(policy == ntfy.validate_policy(POLICY)
            and title == "Awtserver: Container unhealthy", "Unexpected synthetic destination")
    text = body.decode("utf-8")
    require("synthetic-app: " in text and "unhealthy" in text
            and "synthetic-init" not in text and "SYNTHETIC_PRIVATE_SENTINEL" not in text,
            "Unexpected projected message")
    # Exactly one receipt is allowed in this scenario. An extra attempt
    # becomes uncertain, and the root acceptance check fails.
    fd = os.open(RECEIPT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump({"message": text, "title": title}, stream)
        stream.flush()
        os.fsync(stream.fileno())


def worker():
    worker_guard(True)
    try:
        sender.guard(True)
    except ValueError:
        pass
    else:
        raise ValueError("Production guard unexpectedly accepted disposable VM")
    sender.guard = worker_guard
    ntfy.publish_message = synthetic_publish
    return sender.main(["cycle", "--confirm-observation"])


def verify_unit(unit, templates):
    require(unit in templates and pilot.trusted_bytes(UNITS / unit) == templates[unit],
            "Fixture fragment changed")
    fields = "Id,Names,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,Result,ExecMainStatus,MainPID"
    result = systemctl("show", "--property=" + fields, "--", unit).stdout.decode("utf-8")
    info = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
    require(info.get("Id") == unit and info.get("Names") == unit
            and info.get("LoadState") == "loaded" and info.get("FragmentPath") == str(UNITS / unit)
            and info.get("DropInPaths") == "" and info.get("NeedDaemonReload") == "no",
            "Unexpected fixture unit identity")
    return info


def timestamp(unit, prop, templates):
    verify_unit(unit, templates)
    obj = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    interface = "Timer" if unit == TIMER else "Service"
    raw = run("/usr/bin/busctl", "--system", "--no-pager", "--timeout=5s", "get-property",
              "org.freedesktop.systemd1", obj, "org.freedesktop.systemd1." + interface,
              prop, timeout=10).stdout
    require(re.fullmatch(rb"t (0|[1-9][0-9]{0,19})\n", raw), "Invalid typed systemd timestamp")
    value = int(raw.split()[1])
    require(value <= time.monotonic_ns() // 1000, "Future monotonic timestamp")
    return value


def wait_tick(previous, templates):
    deadline = time.monotonic() + 100
    while time.monotonic() < deadline:
        tick = timestamp(TIMER, "LastTriggerUSecMonotonic", templates)
        if tick > previous:
            done = timestamp(SERVICE, "ExecMainExitTimestampMonotonic", templates)
            info = verify_unit(SERVICE, templates)
            if done >= tick and info.get("ActiveState") in ("inactive", "failed"):
                require(info["ActiveState"] == "inactive" and info.get("Result") == "success"
                        and info.get("ExecMainStatus") == "0", "Scheduled service failed")
                print(f"PASS: real timer trigger {tick}, completed invocation {done}", flush=True)
                return tick
        time.sleep(1)
    raise ValueError("No completed timer invocation within bounded observation window")


def listing(user):
    code = ("import sys,json;sys.path.insert(0,sys.argv[1]);"
            "from pathlib import Path;import awtserver_agent_notifications as q;"
            "print(json.dumps(q.list_pending(Path(sys.argv[2]))))")
    return json.loads(run("/usr/bin/python3", "-I", "-B", "-c", code,
                          str(sender.INSTALL), str(sender.STATE), user=user.pw_uid,
                          group=user.pw_gid, extra_groups=[]).stdout)


def accept():
    fresh()
    user, group, templates = stage()
    try:
        previous = timestamp(TIMER, "LastTriggerUSecMonotonic", templates)
        systemctl("start", "--", TIMER)
        tick = wait_tick(previous, templates)
        first = listing(user)
        require(first["pending_count"] == 0 and first["submission_counts"] == {}
                and not os.path.lexists(RECEIPT), "Single capture alerted")
        publish_snapshot(group.gr_gid, first=False)
        tick = wait_tick(tick, templates)
        second = listing(user)
        require(second["pending_count"] == 0 and second["submission_counts"] == {"submitted": 1},
                "Confirmed symptom not submitted once")
        meta = RECEIPT.lstat()
        require(stat.S_ISREG(meta.st_mode) and meta.st_uid == user.pw_uid
                and meta.st_nlink == 1 and stat.S_IMODE(meta.st_mode) == 0o600
                and 0 < meta.st_size <= 4096, "Invalid private receipt")
        original = RECEIPT.read_bytes()
        require(b"synthetic-app: " in original and b"unhealthy" in original,
                "Receipt lacks projected incident")
        wait_tick(tick, templates)
        require(listing(user)["submission_counts"] == {"submitted": 1}
                and RECEIPT.read_bytes() == original, "Duplicate scheduled submission")
        print("PASS: distinct captures, real fixed-path reads, isolated worker and durable deduplication",
              flush=True)
    finally:
        for unit in (TIMER, SERVICE):
            verify_unit(unit, templates)
            systemctl("stop", "--", unit)
        for unit in (TIMER, SERVICE):
            require(verify_unit(unit, templates).get("ActiveState") == "inactive",
                    "Fixture not quiescent")
        require(verify_unit(SERVICE, templates).get("MainPID") == "0", "Fixture main PID remains")
        journal = run("/usr/bin/journalctl", "-b", "--no-pager", "-o", "cat", "-n", "30",
                      "-u", SERVICE, check=False)
        print(journal.stdout[:8192].decode(errors="replace"), flush=True)
    print("AWTSERVER_NOTIFICATION_TIMER_VM=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--confirm-vm", action="store_true")
    mode.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker()
    root_guard(args.confirm_vm)
    accept()
    return 0


if __name__ == "__main__":
    sys.exit(main())
