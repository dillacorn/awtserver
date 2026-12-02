"""Opt-in OMV pilot: one-shot publication of approved Docker health fields.

No installer, scheduler, Docker mutations, arbitrary arguments or model access.
The existing VM-only entry point and all other apply guards remain unchanged.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import stat
import sys

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))

from awtserver import parse_os_release, omv_present
import awtserver_agent_docker_status_vm as collector

INSTALL = Path("/opt/awtserver-docker-observer")
ACCOUNT = "awtserver-mcp"
NOTIFY_INPUT = Path("/var/lib/awtserver-notify-input")
MODULES = (
    "awtserver.py", "awtserver_agent_pilot.py",
    "awtserver_agent_docker_inventory_vm.py", "awtserver_agent_docker_preview.py",
    "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_status.py",
    "awtserver_agent_native_status.py", "awtserver_agent_incidents.py",
    "awtserver_agent_docker_status_vm.py", "awtserver_agent_docker_observer.py",
)


def require_directory(path, gid, mode):
    collector.pilot.trusted_directory(path)
    info = path.stat()
    if info.st_gid != gid or stat.S_IMODE(info.st_mode) != mode:
        raise ValueError("Unexpected observer directory permissions")


def guard(confirmed):
    if not confirmed or os.geteuid() != 0 or not omv_present() or platform.machine() != "x86_64":
        raise ValueError("Expected explicitly approved OMV pilot host")
    info = parse_os_release()
    if info.get("ID") != "debian" or info.get("VERSION_ID") != "12":
        raise ValueError("Unexpected pilot platform")
    if CODE != INSTALL:
        raise ValueError("Expected dedicated installed observer code")
    require_directory(INSTALL, 0, 0o700)
    if {path.name for path in INSTALL.iterdir()} != set(MODULES):
        raise ValueError("Unexpected installed observer inventory")
    for name in MODULES:
        collector.pilot.trusted_bytes(INSTALL / name)
    account = pwd.getpwnam(ACCOUNT)
    group = grp.getgrnam(ACCOUNT)
    if (account.pw_uid == 0 or group.gr_gid == 0 or account.pw_gid != group.gr_gid
            or set(os.getgrouplist(ACCOUNT, account.pw_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {ACCOUNT}):
        raise ValueError("Unexpected connector account or group")
    require_directory(collector.DIRECTORY, group.gr_gid, 0o750)
    require_directory(collector.PRIVATE, 0, 0o700)
    require_directory(collector.CONFIG, 0, 0o700)
    if any(collector.CONFIG.iterdir()):
        raise ValueError("Expected empty Docker CLI configuration")
    selection = collector.SELECTION.lstat()
    if (not stat.S_ISREG(selection.st_mode) or selection.st_uid != 0
            or selection.st_gid != 0 or selection.st_nlink != 1
            or stat.S_IMODE(selection.st_mode) != 0o600):
        raise ValueError("Expected private operator selection")
    return group.gr_gid


def publish_notification_input(snapshot, selected):
    # Directory presence is explicit local enrollment. Never grant the
    # sender the MCP group, private selection or Docker socket.
    if not os.path.lexists(NOTIFY_INPUT):
        return
    account = pwd.getpwnam("awtserver-notify")
    group = grp.getgrnam("awtserver-notify")
    if (account.pw_uid == 0 or group.gr_gid == 0 or account.pw_gid != group.gr_gid
            or set(os.getgrouplist(account.pw_name, account.pw_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {account.pw_name}
            or account.pw_dir != "/nonexistent" or account.pw_shell != "/usr/sbin/nologin"
            or any(user.pw_gid == group.gr_gid and user.pw_name != account.pw_name
                   for user in pwd.getpwall())):
        raise ValueError("Unexpected notification reader identity")
    require_directory(NOTIFY_INPUT, group.gr_gid, 0o750)
    if {p.name for p in NOTIFY_INPUT.iterdir()} - {"docker.json"}:
        raise ValueError("Unexpected notification input inventory")
    collector.publish(snapshot, selected, reader_gid=group.gr_gid,
                      destination=NOTIFY_INPUT / "docker.json")


def collect(confirmed):
    gid = guard(confirmed)

    def publish(snapshot, selected):
        collector.publish(snapshot, selected, reader_gid=gid)
        try:
            publish_notification_input(snapshot, selected)
        except collector.inventory.REFUSALS + (KeyError,):
            # Existing connector snapshot remains published. Failure of the
            # optional independent copy cannot break the existing monitor.
            print("ERROR: optional notification snapshot publication refused", file=sys.stderr)

    return collector.collect_snapshot(publish)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-observation", action="store_true", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        snapshot = collect(args.confirm_observation)
    except collector.inventory.REFUSALS:
        print("ERROR: OMV Docker observation refused", file=sys.stderr)
        return 1
    print(json.dumps(dict(captured_at_epoch=snapshot["captured_at_epoch"],
                          container_count=len(snapshot["containers"]),
                          execution_authorized=False), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
