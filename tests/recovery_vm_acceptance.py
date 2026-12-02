"""Real one-time recovery acceptance, exclusively in the designated disposable VM.

Creates one isolated runtime-only unit and private receipts; never installs a
scheduler or touches existing services. Retain guest evidence on failure.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import pwd
import stat
import subprocess
import sys
import time

SOURCE = Path(__file__).resolve()
CODE = SOURCE.parents[1] / "awtserver"
sys.path.insert(0, str(CODE))

from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_recovery_vm as recovery

BASE = Path("/run/awtserver-recovery-acceptance")
MODULES = ("awtserver.py", "awtserver_agent_pilot.py",
           "awtserver_agent_recovery_vm.py")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args, check=True, timeout=30, **kwargs):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          env=ENV, cwd="/", timeout=timeout, check=check, **kwargs)


def systemctl(*args, **kwargs):
    return command(recovery.SYSTEMCTL, "--system", "--no-pager",
                   "--no-ask-password", *args, **kwargs)


def fresh():
    for path in (BASE, recovery.STATE, recovery.FRAGMENT):
        require(not os.path.lexists(path), "Fixture path exists; preserve prior evidence: " + str(path))
        pilot.trusted_directory(path.parent)
    # Check the loaded manager and all unit lookup paths, not just our fragment.
    loaded = systemctl("show", "--property=LoadState", "--value", "--",
                       recovery.UNIT, check=False)
    require(loaded.returncode in (0, 1) and loaded.stdout.strip() == b"not-found",
            "Existing or uncertain unit identity")
    paths = command("/usr/bin/systemd-analyze", "unit-paths").stdout.decode("ascii").splitlines()
    require(bool(paths), "Unit search paths unavailable")
    for path in paths:
        require(Path(path).is_absolute(), "Unexpected unit search path")
        require(not os.path.lexists(Path(path) / recovery.UNIT)
                and not os.path.lexists(Path(path) / (recovery.UNIT + ".d")),
                "Existing unit file or override")


def stage():
    BASE.mkdir(mode=0o755)
    BASE.chmod(0o755)
    code = BASE / "code"
    code.mkdir(mode=0o755)
    code.chmod(0o755)
    for name in MODULES:
        data = pilot.trusted_bytes(CODE / name)
        compile(data, name, "exec")
        pilot.create_file(code / name, data)
    recovery.STATE.mkdir(mode=0o700)
    recovery.STATE.chmod(0o700)
    return code


def invoke(code, action, nonce=None, *, user=None, refused=False):
    args = ["/usr/bin/python3", "-I", "-B",
            str(code / "awtserver_agent_recovery_vm.py"), action, "--confirm-vm"]
    if nonce is not None:
        args.extend(("--nonce", nonce))
    identity = {} if user is None else {
        "user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    result = command(*args, check=False, timeout=50, **identity)
    if refused:
        require(result.returncode == 1 and not result.stdout
                and b"ERROR: recovery refused or uncertain" in result.stderr,
                "Expected application-level refusal")
        return None
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, args,
                                            output=result.stdout, stderr=result.stderr)
    value = json.loads(result.stdout)
    require(value["execution_authorized"] is False, "Unexpected returned authority")
    return value


def wait_failed():
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            sample = recovery.snapshot()
            if recovery.failed(sample):
                return sample
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
        time.sleep(0.2)
    raise ValueError("Expected stable signal failure not observed")


def report_failure(error):
    if isinstance(error, subprocess.CalledProcessError):
        for name in ("stdout", "stderr"):
            value = getattr(error, name, None)
            if value:
                print(name.upper() + ": " + value[:8192].decode(errors="replace"), flush=True)
    for args in ((recovery.SYSTEMCTL, "--system", "--no-pager", "show",
                  "--all", "--property=" + ",".join((*recovery.PROPERTIES, "Job")), "--", recovery.UNIT),
                 (recovery.BUSCTL, "--system", "--no-pager", "--timeout=5s", "get-property",
                  "org.freedesktop.systemd1", recovery.UNIT_OBJECT,
                  "org.freedesktop.systemd1.Unit", "Job"),
                 ("/usr/bin/journalctl", "-b", "--no-pager", "-n", "60", "-u", recovery.UNIT)):
        try:
            value = command(*args, check=False, timeout=10)
            print(value.stdout[:16384].decode(errors="replace"), flush=True)
        except (OSError, subprocess.SubprocessError):
            print("Fixture evidence query unavailable", flush=True)


def accept(confirmed):
    apply_guard(confirmed)
    require(platform.node() == "awtserver-agent-test" and platform.machine() == "x86_64",
            "Expected designated disposable VM")
    pilot.trusted_bytes(SOURCE)
    for name in MODULES:
        pilot.trusted_bytes(CODE / name)
    user = pwd.getpwnam("nobody")
    require(user.pw_uid > 0 and user.pw_gid > 0, "Expected ordinary fixture identity")
    fresh()
    code = stage()
    pilot.create_file(recovery.FRAGMENT, recovery.FIXTURE)
    # Keep fixture data even if verify/reload fails. No existing units are stopped.
    command("/usr/bin/systemd-analyze", "verify", "--man=no", str(recovery.FRAGMENT))
    systemctl("daemon-reload")
    try:
        loaded = recovery.snapshot()
        require(loaded["unit"]["ActiveState"] == "inactive", "Unexpected initial unit state")
    except Exception as error:
        report_failure(error)
        raise
    success = False
    try:
        systemctl("start", "--", recovery.UNIT)
        running = recovery.snapshot()
        require(running["unit"]["ActiveState"] == "active"
                and running["unit"]["SubState"] == "running"
                and int(running["unit"]["MainPID"]) > 0, "Fixture did not start")
        # Signal only the exact owned fixture, not a host process selected by input.
        systemctl("kill", "--kill-whom=main", "--signal=SIGKILL", "--", recovery.UNIT)
        failed = wait_failed()
        invoke(code, "propose", user=user, refused=True)
        require(not recovery.exists("proposal"), "Unprivileged proposal wrote receipt")
        proposed = invoke(code, "propose")
        nonce = proposed["nonce"]
        require(proposed["status"] == "awaiting_local_root_approval"
                and proposed["target"] == recovery.UNIT
                and proposed["fingerprint"] == recovery.digest(failed),
                "Proposal not bound to real failed state")
        invoke(code, "execute", nonce, refused=True)
        wrong = ("0" if nonce[0] != "0" else "1") + nonce[1:]
        invoke(code, "approve", wrong, refused=True)
        invoke(code, "approve", nonce, user=user, refused=True)
        require(not recovery.exists("approval") and not recovery.exists("attempt")
                and recovery.snapshot() == failed, "Refused request changed state")
        approved = invoke(code, "approve", nonce)
        require(approved["status"] == "approved_locally", "Local approval not recorded")
        invoke(code, "execute", nonce, user=user, refused=True)
        require(not recovery.exists("attempt") and recovery.snapshot() == failed,
                "Unprivileged execution changed state")
        result = invoke(code, "execute", nonce)
        require(result["status"] == "fixture_running_observed"
                and result["application_health_verified"] is False
                and result["incident_closure_authorized"] is False,
                "Independent executor postcheck failed")
        current = recovery.snapshot()
        require(current["boot"] == failed["boot"]
                and current["unit"]["ActiveState"] == "active"
                and current["unit"]["SubState"] == "running"
                and current["unit"]["InvocationID"] != failed["unit"]["InvocationID"],
                "New active invocation not independently verified")
        os.kill(int(current["unit"]["MainPID"]), 0)
        invoke(code, "execute", nonce, refused=True)
        require(recovery.snapshot() == current, "Replay changed fixture invocation")
        for name in recovery.RECORDS:
            recovery.read(name)
            info = recovery.path_for(name).stat()
            require(stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == 0,
                    "Receipt ownership or mode changed")
        require(recovery.read("outcome") == result, "Persistent outcome mismatch")
        success = True
    except Exception as error:
        report_failure(error)
        raise
    finally:
        # Never stop a unit if its reviewed loaded identity cannot be verified.
        # A failed cleanup leaves the bounded runtime fixture for guest review.
        recovery.snapshot()
        systemctl("stop", "--", recovery.UNIT)
        stopped = recovery.snapshot()
        require(stopped["unit"]["ActiveState"] == "inactive"
                and stopped["unit"]["MainPID"] == "0", "Fixture stop not verified")
        print("Fixture stopped; unit, source and receipts retained in guest.", flush=True)
    if success:
        print("PASS: real systemd failure, exact local approval, unprivileged refusal, "
              "verified new invocation and replay prevention", flush=True)
        print("AWTSERVER_RECOVERY_VM=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args()
    accept(args.confirm_vm)


if __name__ == "__main__":
    main()
