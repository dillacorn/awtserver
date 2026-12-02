"""One-shot service investigation worker for an isolated, preprovisioned runtime.

No service changes, Docker access, runtime installation or remote execution.
An uncertain inference outcome deliberately leaves the durable claim pending.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
import time

import awtserver_agent_diagnostics as diag
import awtserver_agent_service_ledger as ledger

MIN_AVAILABLE_KIB = 8 * 1024 * 1024
LOCK_NAME = "service-worker.lock"
DEADLINES = {"direct": 150, "thinking": 420}
# These errors occur only after /api/chat returned and local_diagnosis
# verified unload. Generic runtime/protocol errors do NOT prove termination.
CLEAN_REJECTIONS = frozenset({
    "incomplete_or_wrong_model", "token_limit", "unexpected_stop_reason",
    "invalid_message", "unexpected_thinking_mode", "invalid_option", "empty_answer",
})
REFUSALS = (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error)


@contextmanager
def worker_lock(directory, *, lock_name=LOCK_NAME):
    directory = ledger.storage._private_directory(directory)
    fd = os.open(directory / lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW |
                 os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("Unsafe worker lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def available_ram():
    with open("/proc/meminfo", encoding="ascii") as stream:
        for line in stream:
            fields = line.split()
            if fields[:1] == ["MemAvailable:"] and len(fields) == 3 and fields[2] == "kB":
                return int(fields[1]) >= MIN_AVAILABLE_KIB
    return False


def preflight():
    """Local guard only; the external runtime owner must enforce cgroups and isolation."""
    if (os.geteuid() == 0 or {n for _, n in socket.if_nameindex()} != {"lo"}
            or not available_ram()):
        return False
    if any(Path(p).exists() for p in ("/run/docker.sock", "/var/run/docker.sock",
                                     "/dev/dri", "/dev/nvidiactl", "/dev/kfd")):
        return False
    if diag.api("/api/version")["version"] != diag.VERSION:
        return False
    entries = [x for x in diag.api("/api/tags")["models"] if x["name"] == diag.MODEL]
    return (len(entries) == 1 and entries[0]["digest"] == diag.DIGEST
            and diag.api("/api/ps")["models"] == [])


def child(mode):
    """Private child protocol; stdout contains only bounded validated JSON."""
    if mode not in ("probe", *DEADLINES):
        raise ValueError("Unknown child mode")
    if not preflight():
        return {"status": "not_started"}
    if mode == "probe":
        return {"status": "ready"}
    raw = sys.stdin.buffer.read(diag.MAX_INPUT + 1)
    if len(raw) > diag.MAX_INPUT:
        raise ValueError("Oversized evidence")
    evidence = diag.validate(diag.parse(raw), int(time.time()))
    # Recheck host headroom immediately before the request as well.
    if not available_ram():
        return {"status": "not_started"}
    value = diag.assess(evidence, True, thinking=mode == "thinking")
    if (value["model_status"] == "advisory_only" or
            (value["model_status"] == "unavailable_or_invalid" and
             value.get("model_error") in CLEAN_REJECTIONS)):
        return {"status": "completed", "result": value}
    # The client may have lost its response while the model was still running.
    return {"status": "uncertain"}


class IsolatedRuntime:
    """Fixed child command, no shell or runtime credentials.

    The caller must provision an exclusive CPU-only Ollama runtime in this
    network namespace with a hard server deadline and resource enforcement.
    Killing/reaping this child alone does not prove server-side cancellation.
    """
    def __init__(self, mode):
        if mode not in DEADLINES:
            raise ValueError("Explicit model mode required")
        self.mode = mode

    def _call(self, mode, evidence=None):
        args = [sys.executable, "-B", str(Path(__file__).resolve()), "_child", mode]
        data = b"" if evidence is None else ledger.encode(evidence).encode("ascii")
        try:
            response = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, check=True,
                                      timeout=30 if mode == "probe" else DEADLINES[mode],
                                      env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
            if len(response.stdout) > ledger.MAX_RESULT:
                return {"status": "uncertain"}
            value = diag.parse(response.stdout)
            if type(value) is not dict:
                return {"status": "uncertain"}
            return value
        except (subprocess.SubprocessError, *REFUSALS):
            return {"status": "uncertain"}

    def ready(self):
        return self._call("probe") == {"status": "ready"}

    def investigate(self, evidence):
        return self._call(self.mode, evidence)


def run_once(directory, unit, maintenance="unknown", dependency=None, runtime=None, *,
             policy_current=lambda: True):
    """Observe independently; reserve immediately before one eligible inference."""
    with worker_lock(directory) as acquired:
        if not acquired:
            return {"status": "worker_busy", "execution_authorized": False}
        if not policy_current():
            return {"status": "policy_changed", "execution_authorized": False}
        result = ledger.poll(directory, unit, maintenance, dependency)
        if result["status"] != "eligible_unreserved" or runtime is None:
            return result
        if not runtime.ready():
            return {**result, "status": "runtime_not_ready"}
        if not policy_current():
            return {**result, "status": "policy_changed"}
        # Preflight can take time. Re-observe, do not use the earlier sample.
        result = ledger.poll(directory, unit, maintenance, dependency, reserve=True)
        reservation = result["reservation"]
        if reservation is None:
            return result
        claim = reservation["claim_id"]
        pending = {**result, "status": "inference_pending_reconciliation"}
        try:
            if not policy_current():
                return {**result, "status": "policy_changed",
                        "completion": ledger.complete(directory, claim, interrupted=True)}
            reply = runtime.investigate(reservation["evidence"])
        except REFUSALS:
            return pending
        if type(reply) is not dict:
            return pending
        if reply == {"status": "not_started"}:
            # Trusted child exited without sending a model request.
            try:
                return {**result, "status": "investigation_finished",
                        "completion": ledger.complete(directory, claim, interrupted=True)}
            except REFUSALS:
                return pending
        if set(reply) != {"status", "result"} or reply["status"] != "completed":
            return pending
        # A completed reply is returned only after the trusted child has
        # stopped and confirmed unload. Never publish advice before a new poll.
        try:
            if not policy_current():
                raise ValueError("Investigation enrollment changed")
            fresh = ledger.poll(directory, unit, maintenance, dependency)
            if not policy_current():
                raise ValueError("Investigation enrollment changed")
            value = reply["result"]
            if type(value) is not dict or value.get("model_mode") != runtime.mode:
                raise ValueError("Unexpected model mode")
            completion = ledger.complete(directory, claim, value)
        except REFUSALS:
            # With confirmed termination, invalid/stale evidence is terminal.
            # If the ledger cannot be reached, keep its existing durable claim.
            try:
                completion = ledger.complete(directory, claim, interrupted=True)
            except REFUSALS:
                return pending
            return {**result, "status": "investigation_finished", "completion": completion}
        return {**result, "status": "investigation_finished",
                "latest_observation": fresh["observation"], "completion": completion}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("unit")
    parser.add_argument("--dependency")
    parser.add_argument("--maintenance", choices=("yes", "no", "unknown"), default="unknown")
    parser.add_argument("--mode", choices=tuple(DEADLINES),
                        help="Opt in only inside an independently provisioned isolated runtime")
    parser.add_argument("--runtime-socket", type=Path, help="Use a separately provisioned local broker")
    parser.add_argument("--vm-owner", action="store_true", help="Use managed VM broker deadlines")
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "_child":
        try:
            print(json.dumps(child(args[1]), separators=(",", ":")))
            return 0
        except REFUSALS:
            return 1
    opts = parser.parse_args(args)
    if opts.runtime_socket is not None and opts.mode is None:
        parser.error("--runtime-socket requires --mode")
    if opts.vm_owner and (opts.runtime_socket is None or opts.mode != "direct"):
        parser.error("--vm-owner requires --runtime-socket and --mode direct")
    try:
        if opts.runtime_socket is not None:
            from awtserver_agent_service_broker import BrokerRuntime
            runtime = BrokerRuntime(opts.runtime_socket, opts.mode, managed=opts.vm_owner)
        else:
            runtime = IsolatedRuntime(opts.mode) if opts.mode else None
        result = run_once(opts.state_dir, opts.unit, opts.maintenance, opts.dependency, runtime)
    except REFUSALS:
        print("ERROR: service investigation worker refused", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return int(result["status"] in ("inference_pending_reconciliation", "runtime_not_ready"))


if __name__ == "__main__":
    sys.exit(main())
