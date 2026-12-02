"""Guarded OMV notification sender and explicitly enrolled advisory polling cycle."""
from __future__ import annotations

import argparse
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import sqlite3
import stat
import sys

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))

from awtserver import parse_os_release, omv_present
import awtserver_agent_pilot as pilot
import awtserver_agent_incidents as incidents
import awtserver_agent_notification_ntfy_vm as ntfy
import awtserver_agent_notifications as queue

INSTALL = Path("/opt/awtserver-notify")
STATE = Path("/var/lib/awtserver-notify")
ACCOUNT = "awtserver-notify"
POLL_POLICY = Path("/etc/awtserver-agent/notification-sources.json")
MODULES = (
    "awtserver.py", "awtserver_agent_pilot.py",
    "awtserver_agent_incidents.py", "awtserver_agent_native_status.py",
    "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_status.py",
    "awtserver_agent_diagnostics.py", "awtserver_agent_services.py",
    "awtserver_agent_systemd_status.py", "awtserver_agent_backup_status.py",
    "awtserver_agent_readonly.py", "awtserver_agent_notifications.py",
    "awtserver_agent_notification_mail_vm.py", "awtserver_agent_notification_ntfy_vm.py",
    "awtserver_agent_notification_ntfy.py",
)
TEST_MESSAGE = b"Test notification from Awtserver Agent. No incident or repair is implied."


def guard(confirmed):
    if (not confirmed or os.geteuid() == 0 or not omv_present()
            or platform.machine() != "x86_64" or CODE != INSTALL):
        raise ValueError("Expected approved unprivileged OMV notification sender")
    info = parse_os_release()
    if info.get("ID") != "debian" or info.get("VERSION_ID") != "12":
        raise ValueError("Unexpected pilot platform")
    user, group = pwd.getpwnam(ACCOUNT), grp.getgrnam(ACCOUNT)
    if (os.getuid() != user.pw_uid or os.geteuid() != user.pw_uid
            or os.getgid() != group.gr_gid or os.getegid() != group.gr_gid
            or user.pw_gid != group.gr_gid or group.gr_gid == 0
            or user.pw_dir != "/nonexistent" or user.pw_shell != "/usr/sbin/nologin"
            or set(os.getgroups()) - {group.gr_gid}
            or set(os.getgrouplist(ACCOUNT, group.gr_gid)) != {group.gr_gid}
            or set(group.gr_mem) - {ACCOUNT}
            or any(u.pw_gid == group.gr_gid and u.pw_name != ACCOUNT
                   for u in pwd.getpwall())):
        raise ValueError("Unexpected notification account privileges")
    pilot.trusted_directory(INSTALL)
    if (stat.S_IMODE(INSTALL.stat().st_mode) != 0o755
            or INSTALL.stat().st_gid != 0
            or {p.name for p in INSTALL.iterdir()} != set(MODULES)):
        raise ValueError("Unexpected installed notification inventory")
    for name in MODULES:
        pilot.trusted_bytes(INSTALL / name)
    pilot.trusted_directory(STATE.parent)
    incidents._private_directory(STATE)
    if STATE.stat().st_gid != group.gr_gid:
        raise ValueError("Unexpected private outbox group")
    # Existing mail/monitor accounts and ledgers remain separate.


def read_sources():
    before = POLL_POLICY.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
            or before.st_gid != os.getegid() or stat.S_IMODE(before.st_mode) != 0o640
            or before.st_nlink != 1):
        raise ValueError("Expected root-controlled notification source policy")
    value = ntfy.native.read_snapshot_data(POLL_POLICY, limit=65536)
    if ntfy.native._snapshot_signature(before) != ntfy.native._snapshot_signature(POLL_POLICY.lstat()):
        raise ValueError("Notification source policy changed")
    return validate_sources(value)


def validate_sources(value):
    base = {"schema_version", "root", "aio", "systemd", "docker"}
    if type(value) is not dict or not ntfy.native.integer(value.get("schema_version"), 1, 2):
        raise ValueError("Invalid notification source policy")
    fields = base if value["schema_version"] == 1 else base | {"resources"}
    if (set(value) != fields
            or any(type(value[key]) is not bool for key in fields - {"schema_version", "docker"})
            or not any(value[key] for key in fields - {"schema_version"})):
        raise ValueError("Invalid notification source policy")
    docker = value["docker"]
    if docker is not None:
        if type(docker) is not dict or set(docker) != {"expected_running", "maintenance_until_epoch"}:
            raise ValueError("Invalid Docker notification policy")
        queue.validate_docker_selection(docker["expected_running"], docker["maintenance_until_epoch"])
    return value


def poll():
    sources = read_sources()
    commands = {
        "root": lambda: queue.poll_root(STATE, capacity_only=True),
        "resources": lambda: queue.poll_resources(STATE),
        "aio": lambda: queue.poll_aio(STATE),
        "systemd": lambda: queue.poll_systemd(STATE),
        "docker": lambda: queue.poll_docker(STATE, sources["docker"]["expected_running"],
                                             sources["docker"]["maintenance_until_epoch"]),
    }
    results = {}
    for name, command in commands.items():
        if not sources.get(name):
            continue
        try:
            results[name] = command()
        except ntfy.ERRORS + (sqlite3.Error,):
            results[name] = {"poll_failed": True}
    return {"poll_results": results,
            "poll_failed": any(item.get("poll_failed") for item in results.values()),
            "execution_authorized": False, "incident_closure_authorized": False}


def run(command, confirmed, *, retention_digest=None):
    guard(confirmed)
    if (command == "retention-apply") != (retention_digest is not None):
        raise ValueError("Expected explicit retention preview digest")
    if command == "history":
        return queue.history(STATE)
    if command == "export-history":
        return queue.export_history(STATE)
    if command == "retention-preview":
        return queue.retention_preview(STATE)
    if command == "retention-apply":
        return queue.retention_apply(STATE, retention_digest)
    if command == "test":
        policy = ntfy.read_policy()
        if ntfy.read_policy() != policy:
            raise ValueError("Ntfy enrollment changed")
        ntfy.publish_message(policy, TEST_MESSAGE, "Awtserver: test notification")
        return {"submission_state": "test_submitted", "delivery_verified": False,
                "execution_authorized": False, "incident_closure_authorized": False}
    if command == "deliver":
        return ntfy.submit_enrolled(STATE)
    if command == "poll":
        return poll()
    if command == "cycle":
        # Serialized poll and submission avoid normal scheduled overlap
        # between the queue transaction and durable delivery completion.
        try:
            result = poll()
        except ntfy.ERRORS + (sqlite3.Error,):
            result = {"poll_failed": True}
        try:
            result.update(ntfy.submit_enrolled(STATE, allow_distinct_after_interruption=True))
        except ntfy.ERRORS + (sqlite3.Error,):
            result["submission_state"] = "submission_needs_review"
        return {**result, "execution_authorized": False,
                "incident_closure_authorized": False}
    raise ValueError("Unknown notification action")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("test", "deliver", "poll", "cycle", "history",
                                           "export-history", "retention-preview", "retention-apply"))
    parser.add_argument("--confirm-observation", action="store_true", required=True)
    parser.add_argument("--retention-digest")
    args = parser.parse_args(argv)
    if (args.command == "retention-apply") != (args.retention_digest is not None):
        parser.error("retention-apply requires --retention-digest; not valid for other commands")
    os.umask(0o077)
    try:
        report = run(args.command, args.confirm_observation, retention_digest=args.retention_digest)
    except ntfy.ERRORS + (sqlite3.Error,):
        print("ERROR: notification submission refused or uncertain", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return int(bool(report.get("poll_failed")) or bool(report.get("prior_submissions_need_review")) or
               report.get("submission_state") in ("uncertain", "submission_needs_review"))


if __name__ == "__main__":
    sys.exit(main())
