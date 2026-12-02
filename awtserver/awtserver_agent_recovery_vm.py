"""Root-local one-time approval and bounded recovery of a disposable test unit.

Not a production executor. No arbitrary targets, remote tool, model, scheduler,
automatic retries, policy mutation, or incident closure.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import time
import uuid

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))

from awtserver import apply_guard
import awtserver_agent_pilot as pilot

STATE = Path("/var/lib/awtserver-recovery-vm")
UNIT = "awtserver-agent-recovery-fixture.service"
FRAGMENT = Path("/run/systemd/system") / UNIT
ACTION = "start_failed_test_unit_v1"
TTL = 300
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
SYSTEMCTL = "/usr/bin/systemctl"
BUSCTL = "/usr/bin/busctl"
UNIT_OBJECT = "/org/freedesktop/systemd1/unit/awtserver_2dagent_2drecovery_2dfixture_2eservice"
FIXTURE = b"""[Unit]
Description=Awtserver isolated recovery fixture
DefaultDependencies=no
[Service]
Type=exec
User=nobody
ExecStart=/usr/bin/sleep infinity
Restart=no
NoNewPrivileges=yes
PrivateNetwork=yes
ProtectSystem=strict
ProtectHome=yes
RuntimeMaxSec=300
"""
PROPERTIES = ("Id", "Names", "LoadState", "FragmentPath", "DropInPaths",
              "NeedDaemonReload", "ActiveState", "SubState", "Result", "MainPID",
              "InvocationID", "StateChangeTimestampMonotonic", "Restart",
              "Type", "User")
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
RECORDS = ("proposal", "approval", "attempt", "outcome")


def guard(confirmed):
    apply_guard(confirmed)
    if platform.node() != "awtserver-agent-test" or platform.machine() != "x86_64":
        raise ValueError("Expected designated disposable VM")
    for name in ("awtserver.py", "awtserver_agent_pilot.py",
                 "awtserver_agent_recovery_vm.py"):
        pilot.trusted_bytes(CODE / name)
    pilot.trusted_directory(STATE)
    if stat.S_IMODE(STATE.stat().st_mode) != 0o700:
        raise ValueError("Expected existing private root state")


@contextmanager
def locked():
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate record field")
        value[key] = item
    return value


def path_for(name):
    if name not in RECORDS:
        raise ValueError("Unknown receipt")
    return STATE / (name + ".json")


def read(name):
    path = path_for(name)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or info.st_size > 4096):
        raise ValueError("Untrusted recovery receipt")
    return json.loads(pilot.trusted_bytes(path), object_pairs_hook=unique)


def exists(name):
    return os.path.lexists(path_for(name))


def write(fd, name, value):
    # Immutable receipts: an interrupted or partial write is a refusal on
    # subsequent invocation. Never overwrite, remove or automatically replay.
    raw = canonical(value) + b"\n"
    if len(raw) > 4096:
        raise ValueError("Receipt exceeds size limit")
    file_fd = os.open(path_for(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                      os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(file_fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(fd)


def boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
        raise ValueError("Missing boot identity")
    return value


def job_value():
    # systemctl's display formatting of the (uo) Job tuple is not the
    # numeric D-Bus contract. Query the exact loaded unit object directly.
    result = subprocess.run(
        [BUSCTL, "--system", "--no-pager", "--timeout=5s", "get-property",
         "org.freedesktop.systemd1", UNIT_OBJECT, "org.freedesktop.systemd1.Unit", "Job"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=ENV, timeout=5, check=True)
    if result.stdout not in (
            f'(uo) 0 "{UNIT_OBJECT}"\n'.encode("ascii"), b'(uo) 0 "/"\n'):
        raise ValueError("Fixture job absent-state not established")
    return "0"


def show():
    result = subprocess.run(
        [SYSTEMCTL, "--system", "--no-pager", "--no-ask-password", "--all",
         "show", "--property=" + ",".join(PROPERTIES), "--", UNIT],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=ENV, timeout=5, check=True)
    if len(result.stdout) > 8192:
        raise ValueError("Oversized fixture state")
    values = {}
    for line in result.stdout.decode("ascii").splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in PROPERTIES or key in values:
            raise ValueError("Unexpected fixture property")
        values[key] = value
    expected = {"Id": UNIT, "Names": UNIT, "LoadState": "loaded",
                "FragmentPath": str(FRAGMENT), "DropInPaths": "",
                "NeedDaemonReload": "no", "Restart": "no",
                "Type": "exec", "User": "nobody"}
    if (set(values) != set(PROPERTIES) or any(values[k] != v for k, v in expected.items())
            or not re.fullmatch(r"[0-9]{1,20}", values["MainPID"])
            or not re.fullmatch(r"[0-9]{1,20}", values["StateChangeTimestampMonotonic"])
            or not re.fullmatch(r"(?:[0-9a-f]{32})?", values["InvocationID"])):
        raise ValueError("Fixture identity or job state uncertain")
    values["Job"] = job_value()
    return values


def snapshot():
    if pilot.trusted_bytes(FRAGMENT) != FIXTURE:
        raise ValueError("Fixture fragment differs from reviewed bytes")
    first = show()
    boot = boot_id()
    second = show()
    if first != second or boot_id() != boot or pilot.trusted_bytes(FRAGMENT) != FIXTURE:
        raise ValueError("Fixture changed during observation")
    return {"boot": boot, "unit": first,
            "fragment_sha256": hashlib.sha256(FIXTURE).hexdigest()}


def failed(sample):
    unit = sample["unit"]
    return (unit["ActiveState"] == "failed" and unit["SubState"] == "failed"
            and unit["Result"] == "signal" and unit["MainPID"] == "0"
            and bool(HEX32.fullmatch(unit["InvocationID"])))


def proposal(nonce):
    value = read("proposal")
    now = int(time.time())
    if (type(value) is not dict or set(value) != {
            "schema", "action", "target", "nonce", "fingerprint", "issued_at", "expires_at"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or value["action"] != ACTION or value["target"] != UNIT
            or type(nonce) is not str or not HEX32.fullmatch(nonce) or value["nonce"] != nonce
            or type(value["fingerprint"]) is not str or not HEX64.fullmatch(value["fingerprint"])
            or type(value["issued_at"]) is not int or type(value["expires_at"]) is not int
            or value["expires_at"] - value["issued_at"] != TTL
            or not value["issued_at"] <= now < value["expires_at"]):
        raise ValueError("Approval proposal invalid or expired")
    return value


def verify_failed(value):
    sample = snapshot()
    if not failed(sample) or digest(sample) != value["fingerprint"]:
        raise ValueError("Approved failed state changed")
    return sample


def propose(confirmed):
    guard(confirmed)
    with locked() as fd:
        if any(exists(name) for name in RECORDS):
            raise ValueError("Existing recovery receipts require review")
        sample = snapshot()
        if not failed(sample):
            raise ValueError("Only reviewed fixture signal failure is eligible")
        now = int(time.time())
        value = {"schema": 1, "action": ACTION, "target": UNIT, "nonce": uuid.uuid4().hex,
                 "fingerprint": digest(sample), "issued_at": now, "expires_at": now + TTL}
        write(fd, "proposal", value)
        return {**value, "status": "awaiting_local_root_approval",
                "execution_authorized": False}


def approve(nonce, confirmed):
    guard(confirmed)
    with locked() as fd:
        if any(exists(name) for name in ("approval", "attempt", "outcome")):
            raise ValueError("Approval already recorded or consumed")
        value = proposal(nonce)
        verify_failed(value)
        now = int(time.time())
        if not value["issued_at"] <= now < value["expires_at"]:
            raise ValueError("Proposal expired during review")
        receipt = {"proposal_sha256": digest(value), "approved_at": now, "operator_uid": 0}
        write(fd, "approval", receipt)
        return {"status": "approved_locally", "target": UNIT, "nonce": nonce,
                "execution_authorized": False}


def verify_approval(value):
    receipt = read("approval")
    if (type(receipt) is not dict or set(receipt) != {"proposal_sha256", "approved_at", "operator_uid"}
            or receipt["proposal_sha256"] != digest(value)
            or type(receipt["operator_uid"]) is not int or receipt["operator_uid"] != 0
            or type(receipt["approved_at"]) is not int
            or not value["issued_at"] <= receipt["approved_at"] <= int(time.time())
            or receipt["approved_at"] >= value["expires_at"]):
        raise ValueError("Local approval receipt invalid")


def execute(nonce, confirmed):
    guard(confirmed)
    with locked() as fd:
        if exists("attempt") or exists("outcome"):
            raise ValueError("One-time approval already consumed; no replay")
        value = proposal(nonce)
        verify_approval(value)
        before = verify_failed(value)
        proposal(nonce)
        write(fd, "attempt", {"proposal_sha256": digest(value),
                              "attempted_at": int(time.time())})
        status = "uncertain_requires_review"
        try:
            # Recheck after the durable attempt reservation. Agent-owned lock
            # cannot constrain arbitrary external systemd clients. This is
            # ONLY the dedicated fixture in an isolated VM.
            proposal(nonce)
            verify_failed(value)
            subprocess.run([SYSTEMCTL, "--system", "--no-ask-password",
                            "--job-mode=fail", "start", "--", UNIT],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env=ENV, timeout=20, check=True)
            after = snapshot()
            unit = after["unit"]
            if (after["boot"] == before["boot"] and unit["ActiveState"] == "active"
                    and unit["SubState"] == "running" and unit["Result"] == "success"
                    and int(unit["MainPID"]) > 0 and HEX32.fullmatch(unit["InvocationID"])
                    and unit["InvocationID"] != before["unit"]["InvocationID"]):
                os.kill(int(unit["MainPID"]), 0)
                if snapshot() == after:
                    status = "fixture_running_observed"
        except (OSError, ValueError, subprocess.SubprocessError, KeyError):
            pass
        result = {"status": status, "target": UNIT, "finished_at": int(time.time()),
                  "application_health_verified": False, "incident_closure_authorized": False,
                  "execution_authorized": False}
        write(fd, "outcome", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("propose", "approve", "execute"))
    parser.add_argument("--nonce")
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "propose":
            if args.nonce is not None:
                raise ValueError("Proposal nonce is generated locally")
            result = propose(args.confirm_vm)
        else:
            result = (approve if args.command == "approve" else execute)(args.nonce, args.confirm_vm)
    except (OSError, ValueError, TypeError, KeyError, OverflowError,
            RecursionError, subprocess.SubprocessError):
        print("ERROR: recovery refused or uncertain; preserve local receipts", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] == "uncertain_requires_review")


if __name__ == "__main__":
    sys.exit(main())
