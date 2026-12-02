"""Local typed inference transport; no runtime provisioning or repair authority.

The trusted runtime owner supplies a root-created Unix SEQPACKET listener,
a dedicated private state directory and an isolated local runtime. The host
worker never enters the runtime namespace or receives a Docker credential.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import time

# Isolated Python (-I) excludes the script directory. The service is launched
# from the operator-provisioned trusted source, not a caller-selected path.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import awtserver_agent_diagnostics as diag
import awtserver_agent_service_ledger as ledger
import awtserver_agent_service_worker as worker

MAX_REQUEST = 4096
MARKER = "runtime-pending"
UNCERTAIN = {"status": "uncertain"}
VM_OWNER_SOCKET = Path("/run/awtserver-inference-owner/owner.sock")


def peer_uid(conn):
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                struct.calcsize("3i")))[1]


def receive(conn, limit):
    data, ancillary, flags, _ = conn.recvmsg(limit, 0)
    if not data or ancillary or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        raise ValueError("Invalid packet")
    return diag.parse(data)


def send(conn, value, limit):
    data = ledger.encode(value).encode("ascii")
    if len(data) > limit or conn.send(data) != len(data):
        raise ValueError("Invalid packet size")


def trusted_endpoint(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Expected canonical runtime socket")
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o007:
        raise ValueError("Expected root-owned restricted runtime socket")
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Unsafe runtime socket parent")


class BrokerRuntime:
    """Host-side adapter for the existing worker contract."""
    def __init__(self, path, mode, *, managed=False):
        if managed and mode != "direct":
            raise ValueError("Managed VM runtime supports direct mode only")
        self.managed = managed
        if mode not in worker.DEADLINES:
            raise ValueError("Explicit model mode required")
        self.path = Path(path)
        self.mode = mode

    def _call(self, request, timeout):
        try:
            trusted_endpoint(self.path)
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
                conn.settimeout(5)
                conn.connect(str(self.path))
                if peer_uid(conn) != 0:
                    raise ValueError("Runtime socket peer is not root-owned")
                send(conn, request, MAX_REQUEST)
                conn.settimeout(timeout)
                result = receive(conn, ledger.MAX_RESULT)
                return result if type(result) is dict else dict(UNCERTAIN)
        except worker.REFUSALS:
            return dict(UNCERTAIN)

    def ready(self):
        return self._call({"op": "ready", "mode": self.mode}, 105 if self.managed else 35) == {"status": "ready"}

    def investigate(self, evidence):
        return self._call({"op": "investigate", "mode": self.mode, "evidence": evidence},
                          500 if self.managed else worker.DEADLINES[self.mode] + 15)


class VMOwnerRuntime(BrokerRuntime):
    """Fixed local owner endpoint; direct mode only, no arbitrary target."""
    def __init__(self, mode):
        if mode != "direct":
            raise ValueError("VM owner supports direct mode only")
        super().__init__(VM_OWNER_SOCKET, mode)

    def ready(self):
        return self._call({"op": "ready", "mode": self.mode}, 90) == {"status": "ready"}

    def investigate(self, evidence):
        return self._call({"op": "investigate", "mode": self.mode, "evidence": evidence}, 480)


def eligible_evidence(value):
    evidence = diag.validate(value, int(time.time()))
    if "unit_result" not in evidence or diag.assess(evidence)["model_status"] != "not_requested":
        raise ValueError("Not an eligible failed-unit observation")
    return evidence


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Broker:
    """Single runtime gate; a pending marker survives broker restart.

    Only the trusted runtime owner may reconcile a left-over marker after
    independently proving server termination. There is no remote reset.
    """
    def __init__(self, directory, allowed_uid, runtime):
        self.directory = ledger.storage._private_directory(directory)
        if type(allowed_uid) is not int or allowed_uid <= 0 or allowed_uid == os.geteuid():
            raise ValueError("Expected separate unprivileged worker UID")
        self.allowed_uid = allowed_uid
        self.runtime = runtime

    def dispatch(self, request):
        if type(request) is not dict or request.get("mode") != self.runtime.mode:
            return dict(UNCERTAIN)
        op = request.get("op")
        if op == "ready" and set(request) == {"op", "mode"}:
            evidence = None
        elif op == "investigate" and set(request) == {"op", "mode", "evidence"}:
            evidence = eligible_evidence(request["evidence"])
        else:
            return dict(UNCERTAIN)
        with worker.worker_lock(self.directory) as acquired:
            marker = self.directory / MARKER
            if not acquired or os.path.lexists(marker):
                return dict(UNCERTAIN)
            if evidence is None:
                return {"status": "ready"} if self.runtime.ready() else {"status": "not_ready"}
            # Do not call the runtime unless the interruption marker is durable.
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            sync_directory(self.directory)
            result = self.runtime.investigate(evidence)
            if result == {"status": "not_started"}:
                pass
            elif (type(result) is dict and set(result) == {"status", "result"}
                  and result["status"] == "completed"):
                value = result["result"]
                if type(value) is not dict or value.get("model_mode") != self.runtime.mode:
                    return dict(UNCERTAIN)
                ledger.result_summary(value, evidence)
                # Return only the trusted bounded result; no added fields.
                if len(ledger.encode(result).encode("ascii")) > ledger.MAX_RESULT:
                    return dict(UNCERTAIN)
            else:
                return dict(UNCERTAIN)
            marker.unlink()
            sync_directory(self.directory)
            return result

    def serve(self, conn):
        conn.settimeout(5)
        try:
            if peer_uid(conn) != self.allowed_uid:
                return
            request = receive(conn, MAX_REQUEST)
            result = self.dispatch(request)
            send(conn, result, ledger.MAX_RESULT)
        except worker.REFUSALS:
            # A failed/lost response is uncertain, not a cancellation receipt.
            return


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--worker-uid", type=int, required=True)
    parser.add_argument("--mode", choices=tuple(worker.DEADLINES), required=True)
    parser.add_argument("--vm-owner", action="store_true", help="Use fixed disposable VM owner endpoint")
    args = parser.parse_args(argv)
    if args.vm_owner and args.mode != "direct":
        parser.error("VM owner supports direct mode only")
    try:
        if (os.environ.get("LISTEN_PID") != str(os.getpid())
                or os.environ.get("LISTEN_FDS") != "1"):
            raise ValueError("Requires one preprovisioned systemd socket")
        adapter = VMOwnerRuntime(args.mode) if args.vm_owner else worker.IsolatedRuntime(args.mode)
        broker = Broker(args.state_dir, args.worker_uid, adapter)
        with socket.socket(fileno=3) as listener:
            if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_SEQPACKET
                    or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                raise ValueError("Unexpected runtime listener")
            while True:
                conn, _ = listener.accept()
                with conn:
                    broker.serve(conn)
    except worker.REFUSALS:
        print("ERROR: inference broker refused", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
