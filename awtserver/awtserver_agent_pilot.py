"""Guarded monitor-only pilot lifecycle for disposable Debian 13 VMs.

No package installation, live OMV writes, service configuration changes on update,
repair or model execution.
Run only from a trusted, root-owned reviewed source checkout.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys

from awtserver import apply_guard

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "docs/agent/systemd").is_dir() else HERE.parent
ACCOUNT = "awtserver-agent"
CODE = Path("/opt/awtserver-agent")
STATE = Path("/var/lib/awtserver-agent")
UNITS = Path("/etc/systemd/system")
LOCK = Path("/run/lock/awtserver-agent-pilot.lock")
MODULE = "awtserver_agent_incidents.py"
MARKER = ".pilot-manifest.json"
MONITOR_MODULES = (
    MODULE, "awtserver_agent_native_status.py", "awtserver_agent_storage_pressure.py",
    "awtserver_agent_docker_status.py", "awtserver_agent_diagnostics.py",
    "awtserver_agent_services.py", "awtserver_agent_systemd_status.py",
    "awtserver_agent_backup_status.py", "awtserver_agent_readonly.py",
    "awtserver_agent_notifications.py", "awtserver_agent_scheduled.py",
)

SERVICE = "awtserver-agent-monitor.service"
TIMER = "awtserver-agent-monitor.timer"
UNIT_NAMES = (SERVICE, TIMER)
LIMIT = 1024 * 1024


def trusted_directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Directory is not canonical")
    for parent in (path, *path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Directory ancestry is not root-controlled")


def trusted_bytes(path: Path) -> bytes:
    trusted_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or info.st_nlink != 1):
            raise ValueError("Unsafe file ownership or type")
        data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("File exceeds size limit")
        return data


def create_file(path: Path, data: bytes) -> None:
    # Exclusive creation, no following or overwriting existing files.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o644)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          timeout=45, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                                           "LC_ALL": "C"}).stdout


def unit_info(unit: str) -> dict:
    if unit not in UNIT_NAMES:
        raise ValueError("Unknown unit")
    fields = ("Id", "Names", "LoadState", "FragmentPath", "DropInPaths",
              "NeedDaemonReload", "UnitFileState", "ActiveState", "Result",
              "ExecMainStatus")
    output = run("/usr/bin/systemctl", "show", unit,
                 "--property=" + ",".join(fields))
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def require_unit(unit: str) -> dict:
    info = unit_info(unit)
    if (info.get("Id") != unit or info.get("Names") != unit
            or info.get("LoadState") != "loaded"
            or info.get("FragmentPath") != str(UNITS / unit)
            or info.get("DropInPaths") != ""
            or info.get("NeedDaemonReload") != "no"):
        raise ValueError("Unexpected loaded unit identity or override: " + unit)
    return info


def dedicated_identity(name):
    user, group = pwd.getpwnam(name), grp.getgrnam(name)
    if (user.pw_uid <= 0 or group.gr_gid <= 0 or user.pw_gid != group.gr_gid
            or user.pw_dir != "/nonexistent" or user.pw_shell != "/usr/sbin/nologin"
            or set(os.getgrouplist(name, group.gr_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {name}
            or any(u.pw_gid == group.gr_gid and u.pw_name != name for u in pwd.getpwall())):
        raise ValueError("Unexpected dedicated account identity")
    return user.pw_uid, group.gr_gid


def exact_directory(path, uid, gid, mode):
    trusted_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, mode)):
        raise ValueError("Unexpected Agent directory")


def account_info():
    user = pwd.getpwnam(ACCOUNT)
    group = grp.getgrnam(ACCOUNT)
    if (user.pw_uid == 0 or group.gr_gid == 0 or user.pw_gid != group.gr_gid
            or user.pw_shell != "/usr/sbin/nologin"
            or user.pw_dir != "/nonexistent"
            or set(os.getgrouplist(ACCOUNT, user.pw_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {ACCOUNT}):
        raise ValueError("Unexpected pilot account identity or privileges")
    return user, group


def verify_state() -> None:
    trusted_directory(STATE.parent)
    user, group = account_info()
    info = STATE.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != user.pw_uid
            or info.st_gid != group.gr_gid or stat.S_IMODE(info.st_mode) != 0o700
            or STATE.resolve(strict=True) != STATE):
        raise ValueError("Unexpected pilot state directory")


def destinations(modules=None) -> dict:
    return {**{name: CODE / name for name in (modules if modules is not None else MONITOR_MODULES)},
            SERVICE: UNITS / SERVICE, TIMER: UNITS / TIMER}


def source_payloads() -> dict:
    source = ROOT / "awtserver" if (ROOT / "awtserver").is_dir() else ROOT
    paths = {**{name: source / name for name in MONITOR_MODULES},
             SERVICE: ROOT / "docs/agent/systemd" / SERVICE,
             TIMER: ROOT / "docs/agent/systemd" / TIMER}
    payloads = {name: trusted_bytes(path) for name, path in paths.items()}
    for name in MONITOR_MODULES:
        compile(payloads[name], name, "exec")
    run("/usr/bin/systemd-analyze", "verify", "--man=no",
        str(paths[SERVICE]), str(paths[TIMER]))
    return payloads


def retained_path():
    return STATE.with_name(STATE.name + ".retained.json")


def require_no_retained():
    if os.path.lexists(retained_path()):
        raise ValueError("Retained-state receipt exists; use verified reinstall or review interruption")


def require_program_absent():
    require_no_update_artifacts()
    for parent in (CODE.parent, STATE.parent, UNITS):
        trusted_directory(parent)
    for path in (CODE, UNITS / SERVICE, UNITS / TIMER):
        if os.path.lexists(path):
            raise ValueError("Existing pilot path; no overwrite: " + str(path))
    for unit in UNIT_NAMES:
        info = unit_info(unit)
        if (info.get("LoadState") != "not-found"
                or info.get("FragmentPath", "") or info.get("DropInPaths", "")
                or info.get("UnitFileState", "") or info.get("ActiveState") != "inactive"):
            raise ValueError("Existing or ambiguous systemd unit: " + unit)


def require_fresh() -> None:
    require_no_update_artifacts()
    require_no_retained()
    if os.path.lexists(STATE):
        raise ValueError("Existing pilot state; no automatic reuse")
    require_program_absent()
    for lookup in (pwd.getpwnam, grp.getgrnam):
        try:
            lookup(ACCOUNT)
        except KeyError:
            continue
        raise ValueError("Existing pilot user/group; no automatic reuse")


def retained_record(files):
    verify_state()
    info = STATE.lstat()
    # No root reads of user-owned ledger content, no chown or account reuse
    # based on names alone. A remounted/replaced directory needs review.
    return (json.dumps({"format": 1, "account": ACCOUNT,
                        "uid": info.st_uid, "gid": info.st_gid,
                        "device": info.st_dev, "inode": info.st_ino,
                        "units": {name: files[name] for name in UNIT_NAMES}},
                       sort_keys=True) + "\n").encode("ascii")


def update_paths():
    return (CODE.with_name(CODE.name + ".update-stage"),
            CODE.with_name(CODE.name + ".update-previous"))


def require_no_update_artifacts():
    if any(os.path.lexists(path) for path in update_paths()):
        raise ValueError("Interrupted pilot update; preserve staging and previous code for review")


def verify_program(directory):
    trusted_directory(directory)
    marker = json.loads(trusted_bytes(directory / MARKER))
    if (not isinstance(marker, dict) or set(marker) != {"format", "files"}
            or type(marker["format"]) is not int or marker["format"] not in (1, 2)
            or not isinstance(marker["files"], dict)):
        raise ValueError("Unrecognized pilot manifest")
    modules = (MODULE,) if marker["format"] == 1 else MONITOR_MODULES
    if (set(marker["files"]) != set(destinations(modules))
            or {p.name for p in directory.iterdir()} != set(modules) | {MARKER}):
        raise ValueError("Unrecognized program directory or manifest file set")
    paths = {**destinations(modules), **{name: directory / name for name in modules}}
    for name, path in paths.items():
        if digest(trusted_bytes(path)) != marker["files"][name]:
            raise ValueError("Managed file changed: " + name)
    return marker


def verify_install():
    marker = verify_program(CODE)
    verify_state()
    for unit in UNIT_NAMES:
        require_unit(unit)
    return marker


def require_installed():
    require_no_update_artifacts()
    require_no_retained()
    return verify_install()


def require_stopped():
    for unit in UNIT_NAMES:
        info = require_unit(unit)
        if info.get("ActiveState") != "inactive":
            raise ValueError("Stop the pilot before updating")
        if unit == TIMER and info.get("UnitFileState") != "disabled":
            raise ValueError("Disable the pilot timer before updating")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def lifecycle_lock():
    # Root-owned fixed lock, never delete or replace it.
    # /run/lock can be sticky/world-writable; O_NOFOLLOW and owner/type
    # verification are required before use.
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("Unsafe lifecycle lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def install(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    require_fresh()
    payloads = source_payloads()
    # Reserve the exact directory first. Any interrupted installation is
    # retained for inspection, never treated as a fresh installation.
    CODE.mkdir(mode=0o755)
    CODE.chmod(0o755)
    run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
        "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", ACCOUNT)
    user, group = account_info()
    STATE.mkdir(mode=0o700)
    os.chown(STATE, user.pw_uid, group.gr_gid)
    STATE.chmod(0o700)
    place_program(payloads)
    require_installed()
    print("Installed monitor-only pilot; timer not enabled.")


def place_program(payloads):
    # CODE reserved exclusively by the caller. State/account already verified.
    for name, path in destinations().items():
        create_file(path, payloads[name])
    marker = {"format": 2, "files": {name: digest(data) for name, data in payloads.items()}}
    create_file(CODE / MARKER, (json.dumps(marker, sort_keys=True) + "\n").encode())
    for directory in (CODE, CODE.parent, UNITS):
        sync_directory(directory)
    run("/usr/bin/systemctl", "daemon-reload")
    if verify_install() != marker:
        raise ValueError("Installed manifest differs")
    require_stopped()


def reinstall(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    require_program_absent()
    receipt = trusted_bytes(retained_path())
    payloads = source_payloads()
    files = {name: digest(data) for name, data in payloads.items()}
    if receipt != retained_record(files):
        raise ValueError("Retained state identity or unit payload differs")
    # Receipt remains present until all verification succeeds. A partial
    # reinstall cannot be mistaken for either an installed or a fresh pilot.
    CODE.mkdir(mode=0o755)
    CODE.chmod(0o755)
    place_program(payloads)
    if trusted_bytes(retained_path()) != receipt or retained_record(files) != receipt:
        raise ValueError("Retained state changed during reinstall")
    retained_path().unlink()
    sync_directory(STATE.parent)
    require_installed()
    print("Reinstalled monitor-only pilot; retained history and account, timer not enabled.")


def update(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    old = require_installed()
    payloads = source_payloads()
    new = {"format": 2, "files": {name: digest(data) for name, data in payloads.items()}}
    # No service configuration migration in a program-only update. Preserve
    # the existing sandbox, schedule, account, state and enablement.
    if any(new["files"][unit] != old["files"][unit] for unit in UNIT_NAMES):
        raise ValueError("Unit changes require a separately reviewed lifecycle migration")
    if old == new:
        print("Pilot program already up to date.")
        return
    require_stopped()
    stage, previous = update_paths()
    stage.mkdir(mode=0o755)
    stage.chmod(0o755)
    for name in MONITOR_MODULES:
        create_file(stage / name, payloads[name])
    create_file(stage / MARKER, (json.dumps(new, sort_keys=True) + "\n").encode())
    sync_directory(stage)
    sync_directory(CODE.parent)
    if verify_program(stage) != new or verify_install() != old:
        raise ValueError("Pilot update inputs changed")
    require_stopped()
    if os.path.lexists(previous):
        raise ValueError("Unexpected previous code path")
    CODE.rename(previous)
    sync_directory(CODE.parent)
    try:
        if os.path.lexists(CODE):
            raise ValueError("Unexpected program directory during update")
        stage.rename(CODE)
        sync_directory(CODE.parent)
    except Exception:
        # Only restore the exact old program if the original destination
        # remains vacant. Never overwrite a newly appearing entry.
        if not os.path.lexists(CODE) and verify_program(previous) == old:
            previous.rename(CODE)
            sync_directory(CODE.parent)
        raise
    if verify_install() != new or verify_program(previous) != old:
        raise ValueError("Pilot update verification failed; retain both versions")
    require_stopped()
    # Remove only the exact old verified program files, never the ledger.
    for name in ((MODULE,) if old["format"] == 1 else MONITOR_MODULES):
        (previous / name).unlink()
    (previous / MARKER).unlink()
    previous.rmdir()
    sync_directory(CODE.parent)
    require_installed()
    print("Updated pilot program; timer remains stopped, incident history preserved.")


def start(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    require_installed()
    # A real successful observation is required before enabling the timer.
    run("/usr/bin/systemctl", "start", SERVICE)
    observed = require_unit(SERVICE)
    if observed.get("Result") != "success" or observed.get("ExecMainStatus") != "0":
        raise ValueError("Monitor smoke check failed; timer not enabled by this command")
    run("/usr/bin/systemctl", "enable", "--now", TIMER)
    info = require_unit(TIMER)
    if info.get("UnitFileState") != "enabled" or info.get("ActiveState") != "active":
        raise ValueError("Timer activation not verified")
    print("Monitor timer enabled and active; observation only.")


def stop(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    require_installed()
    run("/usr/bin/systemctl", "disable", "--now", TIMER)
    run("/usr/bin/systemctl", "stop", SERVICE)
    for unit in UNIT_NAMES:
        if require_unit(unit).get("ActiveState") != "inactive":
            raise ValueError("Monitor stop not verified")
    if require_unit(TIMER).get("UnitFileState") != "disabled":
        raise ValueError("Timer disable not verified")
    print("Monitor stopped; incident history preserved.")


def uninstall(*, confirmed: bool = False) -> None:
    apply_guard(confirmed)
    stop(confirmed=confirmed)
    marker = require_installed()
    receipt = retained_record(marker["files"])
    for path in destinations((MODULE,) if marker["format"] == 1 else MONITOR_MODULES).values():
        path.unlink()
    (CODE / MARKER).unlink()
    CODE.rmdir()
    run("/usr/bin/systemctl", "daemon-reload")
    require_program_absent()
    for directory in (CODE.parent, UNITS):
        sync_directory(directory)
    if retained_record(marker["files"]) != receipt:
        raise ValueError("Retained state changed during uninstall")
    create_file(retained_path(), receipt)
    sync_directory(STATE.parent)
    print("Monitor code and units removed; account and state retained with reinstall receipt.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "status", "install", "update", "start", "stop", "uninstall", "reinstall"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-vm", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            print(json.dumps({unit: unit_info(unit) for unit in UNIT_NAMES}, indent=2))
        elif args.command == "plan" or not args.apply:
            print(json.dumps({"command": args.command, "apply": False,
                              "target": "disposable Debian 13 VM only",
                              "code": str(CODE), "state": str(STATE),
                              "account": ACCOUNT, "units": list(UNIT_NAMES),
                              "install_enables_timer": False,
                              "update_requires_stopped_timer": True,
                              "update_changes_units": False,
                              "uninstall_preserves_state_and_account": True,
                              "reinstall_requires_retained_receipt": True,
                              "production_authorized": False}, indent=2))
        else:
            apply_guard(args.confirm_vm)
            with lifecycle_lock():
                {"install": install, "update": update, "start": start, "stop": stop,
                 "uninstall": uninstall, "reinstall": reinstall}[args.command](confirmed=args.confirm_vm)
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # No arbitrary command output or environment data in error messages.
        print("ERROR: pilot lifecycle stopped: " + type(exc).__name__, file=sys.stderr)
        if isinstance(exc, ValueError):
            print(str(exc), file=sys.stderr)
        elif isinstance(exc, subprocess.CalledProcessError):
            print(f"Command failed: {Path(exc.cmd[0]).name}; exit status {exc.returncode}",
                  file=sys.stderr)
        print("Inspect exact pilot paths and unit state before retry; no automatic cleanup.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
