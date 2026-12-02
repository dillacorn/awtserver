"""VM-only native status collector. Separate from the unprivileged MCP reader.

No install, scheduling, repair or production write authority. The operator
must provision a dedicated root-owned directory and enroll exact identities.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time

from awtserver import apply_guard
from awtserver_agent_pilot import trusted_directory
import awtserver_agent_native_status as native

DIRECTORY = native.SNAPSHOT.parent
POLICY = DIRECTORY / "policy.json"
BINARY = Path("/usr/bin/snapraid")
CONFIG = Path("/etc/snapraid.conf")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
CAPTURE_LIMIT = 32
MAX_BINARY = 64 * 1024 * 1024
MAX_CONFIG = 1024 * 1024
MIN_AVAILABLE_KIB = 4 * 1024 * 1024


def stable_bytes(path, limit):
    trusted_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or before.st_mode & 0o022 or before.st_nlink != 1
                or not 0 < before.st_size <= limit):
            raise ValueError("Untrusted source")
        raw = stream.read(limit + 1)
        signature = native._snapshot_signature
        if (len(raw) != before.st_size or signature(before) != signature(os.fstat(stream.fileno()))
                or signature(before) != signature(path.lstat())):
            raise ValueError("Source changed")
        return raw


def validate_policy(value):
    if type(value) is not dict or set(value) != {
            "schema_version", "config_target", "binary_sha256", "config_sha256"}:
        raise ValueError("Invalid enrollment schema")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("Invalid enrollment version")
    target = value["config_target"]
    if type(target) is not str or not (target == str(CONFIG) or
            re.fullmatch(r"/etc/snapraid/[A-Za-z0-9_.-]+\.conf", target)):
        raise ValueError("Unsupported config destination")
    for key in ("binary_sha256", "config_sha256"):
        if type(value[key]) is not str or not re.fullmatch(r"[a-f0-9]{64}", value[key]):
            raise ValueError("Invalid identity digest")
    return dict(value)


def require_identity(policy):
    trusted_directory(CONFIG.parent)
    link = CONFIG.lstat()
    target = CONFIG.resolve(strict=True)
    if link.st_uid != 0 or str(target) != policy["config_target"]:
        raise ValueError("Config identity drift")
    if not (stat.S_ISLNK(link.st_mode) or stat.S_ISREG(link.st_mode)):
        raise ValueError("Invalid configuration type")
    for path, limit, field in ((BINARY, MAX_BINARY, "binary_sha256"),
                               (target, MAX_CONFIG, "config_sha256")):
        if hashlib.sha256(stable_bytes(path, limit)).hexdigest() != policy[field]:
            raise ValueError("Enrolled source digest changed")
    if not BINARY.stat().st_mode & 0o111:
        raise ValueError("Binary not executable")


def require_idle():
    # This is only a preflight, not a shared lock with the backup scheduler.
    # Native locking must remain enabled. No automatic scheduling yet.
    for args in (("-x", "snapraid"), ("-f", "[s]napraid-aio-script\\.sh")):
        result = subprocess.run(["/usr/bin/pgrep", *args], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=5, env=ENV)
        if result.returncode != 1:
            raise ValueError("Active job or process probe failure")
    with open("/proc/meminfo", encoding="ascii") as stream:
        available = next((int(m.group(1)) for line in stream
                          if (m := re.fullmatch(r"MemAvailable:\s+([0-9]+) kB\n", line))), 0)
    if available < MIN_AVAILABLE_KIB:
        raise ValueError("Insufficient memory headroom")


def child_limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (native.MAX_OUTPUT, native.MAX_OUTPUT))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.nice(10)


def capture_status(stream):
    # Only registered native command. No shell or caller-controlled arguments.
    process = subprocess.Popen([str(BINARY), "-c", str(CONFIG), "status"],
                               stdin=subprocess.DEVNULL, stdout=stream,
                               stderr=subprocess.STDOUT, env=ENV, cwd="/",
                               start_new_session=True, preexec_fn=child_limits)
    complete = True
    try:
        process.wait(timeout=120)
    except subprocess.TimeoutExpired:
        complete = False
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
    stream.flush()
    os.fsync(stream.fileno())
    stream.seek(0)
    raw = stream.read(native.MAX_OUTPUT + 1)
    complete = complete and len(raw) < native.MAX_OUTPUT and process.returncode >= 0
    try:
        output = raw[:native.MAX_OUTPUT].decode("utf-8")
    except UnicodeError:
        output = ""
        complete = False
    return {"captured_at_epoch": int(time.time()), "status_exit": process.returncode,
            "capture_complete": complete, "status_output": output}


def publish_snapshot(snapshot, destination=None):
    # Called under the private collector lock; all parent directories are
    # trusted and not writable by the MCP identity. Refuse unrelated files.
    destination = native.SNAPSHOT if destination is None else destination
    trusted_directory(destination.parent)
    snapshot = native.validate_snapshot(snapshot)
    if os.path.lexists(destination):
        old = native.read_snapshot(destination)
        if old["captured_at_epoch"] > snapshot["captured_at_epoch"]:
            raise ValueError("Refusing older observation")
    raw = (json.dumps(snapshot, sort_keys=True) + "\n").encode("ascii")
    fd, name = tempfile.mkstemp(prefix=".native-status-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, destination)
        dir_fd = os.open(destination.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def collect(confirmed):
    apply_guard(confirmed)
    trusted_directory(DIRECTORY)
    private = DIRECTORY / "private"
    trusted_directory(private)
    if stat.S_IMODE(private.stat().st_mode) != 0o700:
        raise ValueError("Private evidence directory must be mode 0700")
    lock_fd = os.open(private / "collect.lock",
                      os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        meta = os.fstat(lock_fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0
                or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_nlink != 1):
            raise ValueError("Unsafe collector lock")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy = validate_policy(json.loads(stable_bytes(POLICY, 4096),
                                            object_pairs_hook=native._unique_pairs))
        if len(list(private.iterdir())) >= CAPTURE_LIMIT + 1:
            raise ValueError("Private evidence budget exhausted; operator review required")
        require_identity(policy)
        require_idle()
        fd, _ = tempfile.mkstemp(prefix="status-", suffix=".txt", dir=private)
        with os.fdopen(fd, "w+b") as stream:
            capture = capture_status(stream)
        require_identity(policy)
        # Refuse publication if policy changed during capture.
        if policy != validate_policy(json.loads(stable_bytes(POLICY, 4096),
                                                object_pairs_hook=native._unique_pairs)):
            raise ValueError("Enrollment changed during capture")
        snapshot = native.summarize_capture(capture)
        publish_snapshot(snapshot)
        return native.project_snapshot(snapshot, now=int(time.time()))
    finally:
        os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = collect(args.confirm_vm)
    except (ValueError, OSError, TypeError, KeyError, OverflowError, subprocess.SubprocessError):
        print("ERROR: Native status collection refused or failed; inspect local evidence.",
              file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result["observation_state"] != "status_reported_only")


if __name__ == "__main__":
    sys.exit(main())
