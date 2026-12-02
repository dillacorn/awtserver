"""Disposable VM-only privileged owner endpoint; no service repair authority."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import signal
import socket
import stat
import sys

CODE = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE))
import awtserver_agent_runtime_vm as runtime
import awtserver_agent_service_broker as bridge
import awtserver_agent_service_worker as worker
import awtserver_agent_service_ledger as ledger
import awtserver_agent_pilot as pilot

STATE = Path("/var/lib/awtserver-inference-vm/owner-state")
ENDPOINT = bridge.VM_OWNER_SOCKET
MARKER = "owner-pending"
MODE = "direct"


def guard():
    runtime.guard(True)
    pilot.trusted_bytes(CODE / "awtserver_agent_runtime_owner_vm.py")
    if os.geteuid() != 0:
        raise ValueError("Root VM owner required")
    pilot.trusted_directory(STATE)
    if stat.S_IMODE(STATE.stat().st_mode) != 0o700:
        raise ValueError("Expected preprovisioned private owner state")


@contextmanager
def gate():
    fd = os.open(STATE / "owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW |
                 os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("Unsafe owner lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def reserve(marker):
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                 os.O_CLOEXEC, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    bridge.sync_directory(STATE)


def ready():
    # No model or container creation during readiness.
    with runtime.runtime_lock():
        if not worker.available_ram():
            return False
        runtime.model_directory()
        if runtime.docker("info", "--format", "{{.CgroupVersion}}").strip() != b"2":
            return False
        runtime.staged_image()
        return not runtime.matching_ids()


class Owner:
    def __init__(self, allowed_uid):
        if (type(allowed_uid) is not int or allowed_uid <= 0
                or allowed_uid in (runtime.RUNTIME_UID, 65534)):
            raise ValueError("Expected dedicated nonroot broker UID")
        self.allowed_uid = allowed_uid

    def dispatch(self, request):
        guard()
        if type(request) is not dict or request.get("mode") != MODE:
            return dict(bridge.UNCERTAIN)
        if request == {"op": "ready", "mode": MODE}:
            evidence = None
        elif set(request) == {"op", "mode", "evidence"} and request["op"] == "investigate":
            evidence = bridge.eligible_evidence(request["evidence"])
        else:
            return dict(bridge.UNCERTAIN)
        with gate():
            marker = STATE / MARKER
            if os.path.lexists(marker):
                return dict(bridge.UNCERTAIN)
            if evidence is None:
                return {"status": "ready" if ready() else "not_ready"}
            reserve(marker)
            result = runtime.investigate(MODE, evidence, True, offline_import=True)
            if result == {"status": "not_started"}:
                pass
            elif (type(result) is dict and set(result) == {"status", "result"}
                  and result["status"] == "completed"):
                value = result["result"]
                if type(value) is not dict or value.get("model_mode") != MODE:
                    return dict(bridge.UNCERTAIN)
                ledger.result_summary(value, evidence)
                if len(ledger.encode(result).encode("ascii")) > ledger.MAX_RESULT:
                    return dict(bridge.UNCERTAIN)
            else:
                return dict(bridge.UNCERTAIN)
            # Runtime owner returns only after exact cleanup, or before start.
            marker.unlink()
            bridge.sync_directory(STATE)
            return result

    def serve(self, conn):
        conn.settimeout(5)
        try:
            if bridge.peer_uid(conn) != self.allowed_uid:
                return
            bridge.send(conn, self.dispatch(bridge.receive(conn, bridge.MAX_REQUEST)),
                        ledger.MAX_RESULT)
        except runtime.REFUSALS:
            # A lost or invalid response is not proof of cancellation.
            return


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    parser.add_argument("--broker-uid", type=int, required=True)
    args = parser.parse_args(argv)
    def stop(signum, frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        guard()
        if (os.environ.get("LISTEN_PID") != str(os.getpid())
                or os.environ.get("LISTEN_FDS") != "1"):
            raise ValueError("Requires one preprovisioned systemd socket")
        bridge.trusted_endpoint(ENDPOINT)
        instance = Owner(args.broker_uid)
        with socket.socket(fileno=3) as listener:
            if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_SEQPACKET
                    or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                    or listener.getsockname() != str(ENDPOINT)):
                raise ValueError("Unexpected owner listener")
            while True:
                conn, _ = listener.accept()
                with conn:
                    instance.serve(conn)
    except runtime.REFUSALS:
        print("ERROR: VM inference owner refused", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
