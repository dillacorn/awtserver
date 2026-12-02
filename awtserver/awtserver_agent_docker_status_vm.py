"""VM-only one-shot Docker status producer. No Docker mutation or scheduler."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import stat
import sys
import tempfile
import time

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))

from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_docker_inventory_vm as inventory
import awtserver_agent_docker_status as status

DIRECTORY = status.SNAPSHOT.parent
PRIVATE = DIRECTORY / "private"
CONFIG = PRIVATE / "docker-config"
SELECTION = PRIVATE / "docker-observation.json"
ID = re.compile(r"[0-9a-f]{64}")
FORMAT = ('[{{json .Id}},{{json .Name}},{{json .State.Status}},'
          '{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}},'
          '{{json .State.ExitCode}},{{json .RestartCount}},{{json .State.OOMKilled}}]')


def guard(confirmed):
    apply_guard(confirmed)
    if platform.node() != "awtserver-agent-test" or platform.machine() != "x86_64":
        raise ValueError("Expected designated disposable VM")
    for module in ("awtserver.py", "awtserver_agent_pilot.py",
                   "awtserver_agent_docker_inventory_vm.py", "awtserver_agent_docker_preview.py",
                   "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_status.py",
                   "awtserver_agent_native_status.py", "awtserver_agent_incidents.py",
                   "awtserver_agent_docker_status_vm.py"):
        pilot.trusted_bytes(CODE / module)
    for path in (DIRECTORY, PRIVATE, CONFIG):
        pilot.trusted_directory(path)
    if (stat.S_IMODE(PRIVATE.stat().st_mode) != 0o700
            or stat.S_IMODE(CONFIG.stat().st_mode) != 0o700 or any(CONFIG.iterdir())):
        raise ValueError("Expected private empty Docker CLI configuration")


def endpoint(deadline):
    pilot.trusted_directory(inventory.SOCKET.parent)
    info = inventory.SOCKET.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o007 or inventory.SOCKET.resolve(strict=True) != inventory.SOCKET):
        raise ValueError("Unexpected Docker socket")
    daemon = inventory.parse(inventory.docker("info", "--format", "{{json .ID}}",
                                             deadline=deadline, config=CONFIG))
    if type(daemon) is not str or not re.fullmatch(r"[A-Za-z0-9:-]{1,128}", daemon):
        raise ValueError("Invalid daemon identity")
    return info.st_dev, info.st_ino, info.st_ctime_ns, daemon


def validate_selection(value):
    if (type(value) is not dict or set(value) != {"schema_version", "containers"}
            or not status.native.integer(value["schema_version"], 1, 1)
            or type(value["containers"]) is not list
            or not 1 <= len(value["containers"]) <= status.MAX_CONTAINERS
            or any(not status.valid_name(name) for name in value["containers"])
            or len(set(value["containers"])) != len(value["containers"])):
        raise ValueError("Invalid Docker observation selection")
    return tuple(sorted(value["containers"]))


def read_selection():
    return validate_selection(status.native.read_snapshot_data(SELECTION, limit=status.MAX_BYTES))


def selected_snapshot(snapshot, selected):
    snapshot = status.validate_snapshot(snapshot)
    if ({row["name"] for row in snapshot["containers"]} != set(selected)
            or any(row[key] is not None for row in snapshot["containers"]
                   for key in ("compose_project", "compose_service"))):
        raise ValueError("Unapproved Docker observation fields or identities")
    return snapshot


def sample(deadline, selected):
    # No enumeration of unselected containers. Only exact locally reviewed
    # names enter the fixed CLI template; the model cannot choose targets.
    rows = inventory.inspect_rows("container", list(selected), FORMAT, deadline, config=CONFIG)
    result = {}
    names = set()
    for row in rows:
        if (type(row) is not list or len(row) != 7 or type(row[0]) is not str
                or not ID.fullmatch(row[0]) or row[0] in result
                or type(row[1]) is not str or not row[1].startswith("/")
                or row[1][1:] not in selected or row[1][1:] in names):
            raise ValueError("Unexpected inspection identity")
        name = row[1][1:]
        names.add(name)
        result[row[0]] = dict(name=name, state=row[2],
                              health="none" if row[3] is None else row[3],
                              exit_code=row[4], restart_count=row[5], oom_killed=row[6],
                              compose_project=None, compose_service=None)
    selected_snapshot(dict(schema_version=1, captured_at_epoch=1,
                           containers=list(result.values())), selected)
    return result


def publish(snapshot, selected, *, reader_gid=None, destination=None):
    # Only guarded local callers may select the independent output location.
    target = status.SNAPSHOT if destination is None else destination
    parent = DIRECTORY if destination is None else target.parent
    snapshot = selected_snapshot(snapshot, selected)
    if read_selection() != selected:
        raise ValueError("Docker observation selection changed")
    if os.path.lexists(target):
        if reader_gid is not None:
            info = target.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_gid != reader_gid or stat.S_IMODE(info.st_mode) != 0o640
                    or info.st_nlink != 1):
                raise ValueError("Unexpected existing snapshot permissions")
        old = selected_snapshot(
            status.read_snapshot() if destination is None else
            status.native.read_snapshot_data(target, limit=status.MAX_BYTES), selected)
        if old["captured_at_epoch"] > snapshot["captured_at_epoch"]:
            raise ValueError("Refusing older snapshot")
    payload = (json.dumps(snapshot, sort_keys=True) + "\n").encode("ascii")
    if len(payload) > status.MAX_BYTES:
        raise ValueError("Snapshot exceeds size limit")
    fd, name = tempfile.mkstemp(prefix=".docker-status-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            if reader_gid is None:
                os.fchmod(stream.fileno(), 0o644)
            else:
                os.fchown(stream.fileno(), 0, reader_gid)
                os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        os.replace(name, target)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def collect(confirmed):
    guard(confirmed)
    return collect_snapshot(publish)


def collect_snapshot(publisher):
    """Internal shared sampling logic; caller must enforce its own guard."""
    lock = os.open(PRIVATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selected = read_selection()
        start = time.time()
        deadline = time.monotonic() + 30
        before = endpoint(deadline)
        first = sample(deadline, selected)
        if (sample(deadline, selected) != first or endpoint(deadline) != before
                or read_selection() != selected):
            raise ValueError("Docker status changed during observation")
        now = time.time()
        if now < start or now - start > 30 or time.monotonic() > deadline:
            raise ValueError("Observation time uncertain")
        snapshot = status.validate_snapshot(dict(schema_version=1, captured_at_epoch=int(now),
                                                 containers=list(first.values())))
        publisher(snapshot, selected)
        return snapshot
    finally:
        os.close(lock)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        snapshot = collect(args.confirm_vm)
    except inventory.REFUSALS:
        print("ERROR: VM Docker status collection refused", file=sys.stderr)
        return 1
    print(json.dumps(dict(captured_at_epoch=snapshot["captured_at_epoch"],
                          container_count=len(snapshot["containers"]),
                          execution_authorized=False), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
