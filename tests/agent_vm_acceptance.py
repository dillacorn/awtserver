"""Consolidated recovery and notification acceptance in a fresh disposable VM.

Actual kernel/systemd/filesystem readers, synthetic backup evidence. Optional
real local Exim mailbox receipt, never external delivery. No production writes.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone, timedelta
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

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "awtserver"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(CODE))

from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_notifications as queue
import awtserver_agent_notification_mail_vm as mail
import awtserver_agent_recovery_vm as recovery
import recovery_vm_acceptance as recovery_test

BASE = Path("/run/awtserver-notification-acceptance")
CONFIG = Path("/etc/awtserver-agent")
LOG = queue.incidents.AIO_LOG
SCHEDULE = queue.readonly.backup_status.SELECTION
SELECTION = queue.readonly.systemd_status.SELECTION
ACCOUNT = "awtserver-notify-test"
RECIPIENT = ACCOUNT + "@awtserver-agent-test.invalid"
MAILBOX = Path("/var/mail") / ACCOUNT
MODULES = (
    "awtserver.py", "awtserver_agent_pilot.py", "awtserver_agent_incidents.py",
    "awtserver_agent_native_status.py", "awtserver_agent_storage_pressure.py",
    "awtserver_agent_docker_status.py", "awtserver_agent_diagnostics.py",
    "awtserver_agent_services.py", "awtserver_agent_systemd_status.py",
    "awtserver_agent_backup_status.py", "awtserver_agent_readonly.py",
    "awtserver_agent_notifications.py", "awtserver_agent_notification_mail_vm.py",
)
FAILURE = "WARN: 'The array is NOT fully synced. Stopping the script.'"
COMPLETE = "INFO: '[COMPLETED] DIFF + SYNC + SCRUB Jobs (SnapRAID on fixture)'"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args, timeout=45, **kwargs):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          env=ENV, cwd="/", timeout=timeout, check=True, **kwargs)


def json_file(path, value):
    pilot.create_file(path, (json.dumps(value, sort_keys=True) + "\n").encode("ascii"))


def root_guard(confirmed):
    apply_guard(confirmed)
    require(platform.node() == "awtserver-agent-test" and platform.machine() == "x86_64",
            "Expected designated disposable Debian VM")
    pilot.trusted_bytes(Path(__file__).resolve())
    pilot.trusted_bytes(HERE / "recovery_vm_acceptance.py")
    for name in MODULES + ("awtserver_agent_recovery_vm.py",):
        pilot.trusted_bytes(CODE / name)


def loopback_only():
    require(set(os.listdir("/sys/class/net")) == {"lo"},
            "Real mail fixture requires a loopback-only guest")
    for family in ("-4", "-6"):
        routes = json.loads(command("/usr/sbin/ip", "-j", family, "route",
                                    "show", "table", "all").stdout)
        require(all(row.get("dev") == "lo" for row in routes),
                "Non-loopback route in mail fixture")


def fresh(with_mail):
    for path in (BASE, LOG, SCHEDULE, SELECTION, mail.POLICY):
        require(not os.path.lexists(path), "Existing fixture input; retain for review: " + str(path))
    pilot.trusted_directory(BASE.parent)
    pilot.trusted_directory(LOG.parent)
    pilot.trusted_directory(CONFIG.parent)
    if CONFIG.exists():
        pilot.trusted_directory(CONFIG)
    elif os.path.lexists(CONFIG):
        raise ValueError("Unexpected config path")
    recovery_test.fresh()
    if with_mail:
        loopback_only()
        binary, _ = mail.mail_binary()
        require(binary == Path("/usr/sbin/exim4"), "Expected existing Debian Exim local MTA")
        require(not os.path.lexists(MAILBOX), "Existing fixture mailbox")
        try:
            pwd.getpwnam(ACCOUNT)
        except KeyError:
            pass
        else:
            raise ValueError("Existing fixture mail account")


def stage(user):
    BASE.mkdir(mode=0o755)
    BASE.chmod(0o755)
    code = BASE / "code"
    code.mkdir(mode=0o755)
    code.chmod(0o755)
    for name in MODULES:
        raw = pilot.trusted_bytes(CODE / name)
        compile(raw, name, "exec")
        pilot.create_file(code / name, raw)
    state = BASE / "outbox"
    state.mkdir(mode=0o700)
    os.chown(state, user.pw_uid, user.pw_gid)
    state.chmod(0o700)
    if not CONFIG.exists():
        CONFIG.mkdir(mode=0o755)
        CONFIG.chmod(0o755)
    pilot.trusted_directory(CONFIG)
    due = datetime.now(timezone.utc) - timedelta(minutes=10)
    json_file(SCHEDULE, {"schema_version": 1, "timezone": "UTC",
                         "daily_time": due.strftime("%H:%M"), "grace_seconds": 60})
    json_file(SELECTION, {"schema_version": 1, "units": [recovery.UNIT]})
    pilot.create_file(LOG, log_line(FAILURE))
    return code, state


def log_line(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return f"[{stamp}] snapraid-aio-script.sh: {message}\n".encode("ascii")


def append_log(message):
    # Only the exclusively created synthetic fixture file, never a live log.
    before = LOG.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_uid == 0
            and before.st_nlink == 1 and stat.S_IMODE(before.st_mode) == 0o644
            and before.st_size < 4096, "Unexpected synthetic log")
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "ab") as stream:
        info = os.fstat(stream.fileno())
        require((info.st_dev, info.st_ino, info.st_size) ==
                (before.st_dev, before.st_ino, before.st_size), "Synthetic log changed")
        stream.write(log_line(message))
        stream.flush()
        os.fsync(stream.fileno())


def invoke(code, user, module, *args):
    require(module in MODULES, "Unexpected fixture module")
    # Python isolated mode with an explicit staged import path. No ambient
    # PYTHONPATH or user startup scripts, no mutable checkout imports.
    wrapper = ("import runpy,sys;sys.path.insert(0,sys.argv[1]);"
               "sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')")
    result = command("/usr/bin/python3", "-I", "-B", "-c", wrapper, str(code),
                     str(code / module), *args, user=user.pw_uid, group=user.pw_gid,
                     extra_groups=[])
    value = json.loads(result.stdout)
    require(value.get("execution_authorized") is False, "Unexpected observation authority")
    return value


def poll(code, user, state, action):
    return invoke(code, user, "awtserver_agent_notifications.py",
                  action, "--state-dir", str(state))


def events(code, user, state):
    return poll(code, user, state, "list-pending")["events"]


def backup_test(code, user, state):
    first = poll(code, user, state, "poll-aio")
    require(first["window_state"] == "failure_or_warning_reported_in_window"
            and first["queued_event_id"], "Synthetic backup failure not queued")
    require(poll(code, user, state, "poll-aio")["queued_event_id"] is None,
            "Duplicate backup notification")
    require(len(events(code, user, state)) == 1, "Unexpected backup events")
    return first["queued_event_id"]


def backup_recurrence(code, user, state):
    # Distinct whole-second timestamps avoid the intentionally conservative
    # same-timestamp warning/completion ambiguity.
    for marker, expected in ((COMPLETE, "completion_reported_in_window"),
                             (FAILURE, "failure_or_warning_reported_in_window")):
        time.sleep(1.1)
        append_log(marker)
        result = poll(code, user, state, "poll-aio")
        require(result["window_state"] == expected
                and bool(result["queued_event_id"]) == (marker == FAILURE),
                "Backup recurrence/suppression mismatch")
    print("PASS: real fixed-path synthetic backup log, durable deduplication and recurrence",
          flush=True)


def root_test(code, user, state):
    report = invoke(code, user, "awtserver_agent_readonly.py", "observe_root_storage")
    require(report["observation_state"] == "capacity_observed"
            and report["enrolled_policy"] is False
            and report["fstype"] in ("ext4", "xfs"), "Unsupported or unverified guest root")
    expected = {"root_" + kind for kind in report["pressure"]}
    first = poll(code, user, state, "poll-root")
    observed = {event["kind"] for event in events(code, user, state)
                if event["event_id"] in first["queued_event_ids"]}
    require(observed == expected, "Root notification differs from real observation")
    require(not poll(code, user, state, "poll-root")["queued_event_ids"],
            "Duplicate root notification or changed pressure")
    print("PASS: real guest root capacity observation and notification projection", flush=True)


def fixture_quiescent(before, after):
    # Both observations come from recovery.snapshot(), which independently
    # verifies exact loaded identity, fragment, no override and no queued job.
    # A stopped failed unit may retain its failure state; never reset-failed
    # merely to manufacture inactive status or erase evidence.
    unit = after["unit"]
    if (after["boot"] != before["boot"]
            or after["fragment_sha256"] != before["fragment_sha256"]
            or unit["MainPID"] != "0" or unit["Job"] != "0"):
        return False
    if (unit["ActiveState"], unit["SubState"]) == ("inactive", "dead"):
        return True
    return recovery.failed(before) and after == before


def service_test(code, user, state):
    # The recovery acceptance fixture is now stopped; only reuse its exact
    # reviewed runtime unit. No second recovery authorization is fabricated.
    require(recovery.snapshot()["unit"]["ActiveState"] == "inactive", "Fixture not stopped")
    try:
        for attempt in range(2):
            recovery_test.systemctl("start", "--", recovery.UNIT)
            require(recovery.snapshot()["unit"]["ActiveState"] == "active", "Fixture not running")
            require(not poll(code, user, state, "poll-systemd")["queued_event_ids"],
                    "Healthy fixture queued alert")
            recovery_test.systemctl("kill", "--kill-whom=main", "--signal=SIGKILL",
                                    "--", recovery.UNIT)
            recovery_test.wait_failed()
            result = poll(code, user, state, "poll-systemd")
            require(len(result["queued_event_ids"]) == 1, "Expected distinct failed-unit alert")
            require(not poll(code, user, state, "poll-systemd")["queued_event_ids"],
                    "Duplicate service failure notification")
            matching = [event for event in events(code, user, state)
                        if event["event_id"] in result["queued_event_ids"]]
            require(len(matching) == 1 and matching[0]["kind"] == "unit_failed"
                    and matching[0]["target"] == recovery.UNIT, "Incorrect service event")
        print("PASS: real selected-unit failure, deduplication and recurrence", flush=True)
    finally:
        before = recovery.snapshot()
        recovery_test.systemctl("stop", "--", recovery.UNIT)
        after = recovery.snapshot()
        print("Fixture cleanup observations: " + json.dumps(
            {"before": before["unit"], "after": after["unit"]}, sort_keys=True),
            flush=True)
        require(fixture_quiescent(before, after), "Fixture stop not verified")
        print("PASS: exact fixture quiescent, no main PID or queued job; failure evidence retained",
              flush=True)


def mailbox_bytes(uid):
    fd = os.open(MAILBOX, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == uid
                and info.st_nlink == 1 and not info.st_mode & 0o002
                and info.st_size <= 65536, "Unexpected fixture mailbox")
        return stream.read(65537)


def local_mail_test(code, user, state, event_id):
    loopback_only()
    # No real address or preexisting mailbox is used. The operator must have
    # provisioned the guest's existing local-only Exim transport beforehand.
    command("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", ACCOUNT)
    account = pwd.getpwnam(ACCOUNT)
    require(account.pw_uid > 0 and account.pw_gid > 0 and account.pw_uid != user.pw_uid
            and not os.path.lexists(MAILBOX), "Unexpected dedicated mail account")
    route = command("/usr/sbin/exim4", "-bt", RECIPIENT).stdout.decode("ascii")
    require(re.search(r"(?m)^\s*router = local_user, transport = mail_spool\s*$", route)
            and route.count("transport =") == 1, "Exim local mailbox route not verified")
    json_file(mail.POLICY, {"schema_version": 1, "recipient": RECIPIENT})
    loopback_only()
    result = invoke(code, user, "awtserver_agent_notification_mail_vm.py",
                    "--state-dir", str(state), "--confirm-vm")
    require(result["submission_state"] == "submitted" and result["event_id"] == event_id
            and result["delivery_verified"] is False, "Mail submission not confirmed")
    deadline = time.monotonic() + 30
    marker = f"Message-ID: <awtserver-{event_id}@awtserver.local>".encode("ascii")
    while time.monotonic() < deadline:
        if os.path.lexists(MAILBOX):
            data = mailbox_bytes(account.pw_uid)
            if data.count(marker) == 1 and b"native backup success not verified" in data:
                break
        time.sleep(0.2)
    else:
        raise ValueError("Independent local mailbox receipt not observed")
    repeat = invoke(code, user, "awtserver_agent_notification_mail_vm.py",
                    "--state-dir", str(state), "--confirm-vm")
    require(repeat["submission_state"] == "cooldown", "Immediate repeat not suppressed")
    listing = poll(code, user, state, "list-pending")
    require(listing["pending_count"] == 0 and listing["submission_counts"] == {"submitted": 1}
            and mailbox_bytes(account.pw_uid).count(marker) == 1, "Duplicate mail or invalid audit")
    loopback_only()
    print("PASS: actual local Exim submission, independent mailbox receipt and cooldown",
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    parser.add_argument("--confirm-local-mail", action="store_true",
                        help="Include preprovisioned local-only Exim mailbox acceptance")
    args = parser.parse_args()
    root_guard(args.confirm_vm)
    user = pwd.getpwnam("nobody")
    require(user.pw_uid > 0 and user.pw_gid > 0, "Unexpected fixture identity")
    fresh(args.confirm_local_mail)
    recovery_test.accept(True)
    code, state = stage(user)
    try:
        event = backup_test(code, user, state)
        if args.confirm_local_mail:
            local_mail_test(code, user, state, event)
        else:
            print("NOT RUN: real local mail receipt (explicit opt-in required)", flush=True)
        backup_recurrence(code, user, state)
        root_test(code, user, state)
        service_test(code, user, state)
    except subprocess.CalledProcessError as error:
        for name in ("stdout", "stderr"):
            data = getattr(error, name, None)
            if data:
                print(name.upper() + ": " + data[:8192].decode(errors="replace"), flush=True)
        raise
    print("Guest fixture files and private evidence retained; no production changes.", flush=True)
    print("AWTSERVER_AGENT_VM=" + ("PASS" if args.confirm_local_mail else "PASS_EXCEPT_MAIL"),
          flush=True)


if __name__ == "__main__":
    main()
