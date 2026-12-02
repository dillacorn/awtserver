"""Optional scheduled publication of explicitly enrolled historical summaries.

Root is used only to select the existing dedicated export identities and
atomically publish validated snapshots. No database is opened as root,
no model, Docker access, repair, arbitrary command or destination.
"""
from __future__ import annotations

import argparse
import fcntl
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import stat
import subprocess
import sys
import tempfile
import time

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))

import awtserver
import awtserver_agent_pilot as pilot
import awtserver_agent_readonly as readonly

INSTALL = Path("/opt/awtserver-history-publisher")
POLICY = Path("/etc/awtserver-agent/history-publication.json")
DIRECTORY = Path("/var/lib/awtserver-status")
SOURCES = {
    "service": ("awtserver-investigation", Path("/var/lib/awtserver-investigation"),
                "awtserver_agent_service_ledger", readonly.HISTORY_SERVICE),
    "alerts": ("awtserver-notify", Path("/var/lib/awtserver-notify"),
               "awtserver_agent_notifications", readonly.HISTORY_ALERTS),
}
MODULES = (
    "awtserver.py", "awtserver_agent_pilot.py", "awtserver_agent_readonly.py",
    "awtserver_agent_incidents.py", "awtserver_agent_native_status.py",
    "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_status.py",
    "awtserver_agent_diagnostics.py", "awtserver_agent_services.py",
    "awtserver_agent_systemd_status.py", "awtserver_agent_backup_status.py",
    "awtserver_agent_service_ledger.py", "awtserver_agent_notifications.py",
    "awtserver_agent_history_publisher.py",
)
REFUSALS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError,
            subprocess.SubprocessError)
MAX_POLICY = 128 * 1024
MAX_EXPORT_AGE = 60


def dedicated_identity(name):
    user, group = pwd.getpwnam(name), grp.getgrnam(name)
    if (user.pw_uid <= 0 or group.gr_gid <= 0 or user.pw_gid != group.gr_gid
            or user.pw_dir != "/nonexistent" or user.pw_shell != "/usr/sbin/nologin"
            or set(os.getgrouplist(name, group.gr_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {name}
            or any(u.pw_gid == group.gr_gid and u.pw_name != name for u in pwd.getpwall())):
        raise ValueError("Unexpected history identity")
    return user.pw_uid, group.gr_gid


def exact_directory(path, uid, gid, mode):
    pilot.trusted_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, mode)):
        raise ValueError("Unexpected history directory")


def guard(confirmed, vm=False):
    if not confirmed or os.geteuid() != 0 or CODE != INSTALL or platform.machine() != "x86_64":
        raise ValueError("Expected approved installed history publisher")
    if vm:
        awtserver.apply_guard(True)
        if platform.node() != "awtserver-agent-test":
            raise ValueError("Expected designated disposable guest")
    else:
        info = awtserver.parse_os_release()
        if (platform.node() != "openmediavault" or info.get("ID") != "debian"
                or info.get("VERSION_ID") != "12"):
            raise ValueError("Expected designated OMV pilot host")
    exact_directory(INSTALL, 0, 0, 0o755)
    if {p.name for p in INSTALL.iterdir()} != set(MODULES):
        raise ValueError("Unexpected publisher code inventory")
    for name in MODULES:
        pilot.trusted_bytes(INSTALL / name)
    uid, gid = dedicated_identity("awtserver-mcp")
    exact_directory(DIRECTORY, 0, gid, 0o750)
    return uid, gid


def validate_policy(value):
    if (type(value) is not dict or set(value) != {"schema_version", "service", "alerts"}
            or not readonly.native.integer(value["schema_version"], 1, 1)):
        raise ValueError("Invalid publication policy")
    result = {}
    for source, cap in (("service", 64), ("alerts", 2048)):
        rows = value[source]
        if type(rows) is not list or len(rows) > cap:
            raise ValueError("Invalid publication selection")
        approved = set()
        for row in rows:
            if source == "service":
                if type(row) is not dict or set(row) != {"unit", "dependency_unit"}:
                    raise ValueError("Invalid service publication selection")
                unit = readonly.systemd_status.services.valid_unit(row["unit"])
                dep = row["dependency_unit"]
                if dep is not None and readonly.systemd_status.services.valid_unit(dep) == unit:
                    raise ValueError("Invalid dependency selection")
                key = (unit, dep)
            else:
                if type(row) is not dict or set(row) != {"kind", "target"}:
                    raise ValueError("Invalid alert publication selection")
                # Reuse the exact event kind/target validator.
                readonly.validate_history({"schema_version": 1, "captured_at_epoch": 1,
                    "entries": [{**row, "event_id": "0"*32, "observed_at": 1,
                                 "delivery_state": "pending"}], "more": False}, "alerts")
                key = (row["kind"], row["target"])
            if key in approved:
                raise ValueError("Duplicate publication selection")
            approved.add(key)
        result[source] = frozenset(approved)
    if not any(result.values()):
        raise ValueError("No history source enrolled")
    return result


def read_policy():
    before = POLICY.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1):
        raise ValueError("Expected private root publication policy")
    value = readonly.native.read_snapshot_data(POLICY, limit=MAX_POLICY)
    if readonly.native._snapshot_signature(before) != readonly.native._snapshot_signature(POLICY.lstat()):
        raise ValueError("Publication policy changed")
    return validate_policy(value)


def select_snapshot(value, source, approved, now):
    value = readonly.validate_history(value, source)
    if not 0 <= now - value["captured_at_epoch"] <= MAX_EXPORT_AGE:
        raise ValueError("Stale export")
    keys = ("unit", "dependency_unit") if source == "service" else ("kind", "target")
    rows = [row for row in value["entries"] if tuple(row[key] for key in keys) in approved]
    return readonly.validate_history({**value, "entries": rows,
        "more": value["more"] or len(rows) != len(value["entries"])}, source)


def run_export(source, identity):
    name, directory, module, _ = SOURCES[source]
    uid, gid = identity
    exact_directory(directory, uid, gid, 0o700)
    # Fixed source mapping, no shell or caller-supplied code/paths.
    # A regular temporary file plus child RLIMIT_FSIZE bounds output before
    # the parent reads it; the subprocess timeout bounds ordinary execution.
    program = (
        "import resource,sys,json; from pathlib import Path; "
        "resource.setrlimit(resource.RLIMIT_FSIZE,(131072,131072)); "
        "sys.path.insert(0," + repr(str(INSTALL)) + "); "
        "from " + module + " import export_history; "
        "print(json.dumps(export_history(Path(" + repr(str(directory)) + ")),sort_keys=True))"
    )
    with tempfile.TemporaryFile() as output:
        subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", program],
            user=uid, group=gid, extra_groups=[], stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.DEVNULL, cwd="/",
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C"},
            timeout=15, check=True)
        output.seek(0)
        raw = output.read(readonly.HISTORY_BYTES + 1)
    if not 0 < len(raw) <= readonly.HISTORY_BYTES:
        raise ValueError("Invalid export size")
    return json.loads(raw.decode("ascii"), object_pairs_hook=readonly.incidents._unique_pairs)


def publish_snapshot(value, source, gid):
    target = SOURCES[source][3]
    if target.parent != DIRECTORY:
        raise ValueError("Unexpected history destination")
    # Refuse foreign/symlink/malformed existing files. Never touch other status files.
    if os.path.lexists(target):
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != gid
                or stat.S_IMODE(info.st_mode) != 0o640 or info.st_nlink != 1):
            raise ValueError("Unexpected existing history snapshot")
        old = readonly.validate_history(readonly.native.read_snapshot_data(
            target, limit=readonly.HISTORY_BYTES), source)
        if old["captured_at_epoch"] > value["captured_at_epoch"]:
            raise ValueError("History timestamp regressed")
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(payload) > readonly.HISTORY_BYTES:
        raise ValueError("History publication exceeds limit")
    fd, name = tempfile.mkstemp(prefix=".history-", dir=DIRECTORY)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        os.replace(name, target)
        directory = os.open(DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def run(confirmed, *, vm=False):
    mcp_uid, gid = guard(confirmed, vm)
    policy = read_policy()
    identities = {}
    for source, approved in policy.items():
        if approved:
            identities[source] = dedicated_identity(SOURCES[source][0])
    if (len({mcp_uid, *(x[0] for x in identities.values())}) != len(identities) + 1
            or len({gid, *(x[1] for x in identities.values())}) != len(identities) + 1):
        raise ValueError("History identities must be independent")
    directory = os.open(DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = {}
        for source, approved in policy.items():
            if not approved:
                results[source] = "not_enrolled"
                continue
            try:
                if read_policy() != policy:
                    raise ValueError("Publication policy changed")
                raw = run_export(source, identities[source])
                value = select_snapshot(raw, source, approved, int(time.time()))
                if read_policy() != policy:
                    raise ValueError("Publication policy changed")
                publish_snapshot(value, source, gid)
                results[source] = "published"
            except REFUSALS:
                results[source] = "publication_refused"
        return {"sources": results, "execution_authorized": False,
                "incident_closure_authorized": False}
    finally:
        os.close(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    confirmation = parser.add_mutually_exclusive_group(required=True)
    confirmation.add_argument("--confirm-observation", action="store_true")
    confirmation.add_argument("--confirm-vm", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        report = run(True, vm=args.confirm_vm)
    except REFUSALS:
        print("ERROR: history publication refused", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return int("publication_refused" in report["sources"].values())


if __name__ == "__main__":
    sys.exit(main())
