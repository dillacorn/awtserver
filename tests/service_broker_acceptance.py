"""Real Linux Unix credentials/worker acceptance, with a synthetic advisor.

--ci: disposable CI container, actual root-created socket/distinct UIDs,
      real private ledger, synthetic unit observation, no Docker or systemd.
--vm: explicit guarded disposable Debian 13 guest, actual systemd socket
      activation and actual synthetic service failure/recovery. No Ollama.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import grp
import os
from pathlib import Path
import pwd
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
CODE = HERE if (HERE / "awtserver_agent_service_broker.py").is_file() else HERE.parent / "awtserver"
sys.path.insert(0, str(CODE))
import awtserver_agent_service_broker as bridge
import awtserver_agent_service_worker as worker
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag
import awtserver_agent_pilot as pilot
from awtserver import apply_guard

MODULES = ("awtserver.py", "awtserver_agent_pilot.py", "awtserver_agent_incidents.py",
           "awtserver_agent_diagnostics.py", "awtserver_agent_services.py",
           "awtserver_agent_service_ledger.py", "awtserver_agent_service_worker.py",
           "awtserver_agent_service_broker.py")
VM_BASE = Path("/run/awtserver-agent-acceptance")
BROKER_STATE = Path("/run/awtserver-agent-acceptance-broker")
BROKER_ACCOUNT = "awtserver-agent-test-broker"
SOCKET_UNIT = "awtserver-agent-test-broker.socket"
BROKER_UNIT = "awtserver-agent-test-broker.service"
TARGET_UNIT = "awtserver-agent-test-failure.service"
UNITS = Path("/run/systemd/system")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def ordinary_account():
    user = pwd.getpwnam("nobody")
    require(user.pw_uid > 0 and user.pw_gid > 0, "Expected unprivileged fixture user")
    return user


def command(*args, timeout=30, check=True, **kwargs):
    return subprocess.run(args, capture_output=True, timeout=timeout, check=check,
                          env=ENV, **kwargs)


def stage(base, *, trusted):
    code = base / "code"
    code.mkdir(mode=0o755)
    for name in MODULES:
        source = CODE / name
        payload = pilot.trusted_bytes(source) if trusted else source.read_bytes()
        compile(payload, name, "exec")
        pilot.create_file(code / name, payload)
    source = Path(__file__).resolve()
    payload = pilot.trusted_bytes(source) if trusted else source.read_bytes()
    pilot.create_file(code / "service_broker_acceptance.py", payload)
    return code


def private_dir(path, uid, gid):
    path.mkdir(mode=0o700)
    os.chown(path, uid, gid)
    path.chmod(0o700)


def child_args(code, *args):
    return ("/usr/bin/python3", "-I", "-B", str(code / "service_broker_acceptance.py"), *args)


class FixtureRuntime:
    mode = "direct"

    def __init__(self, base, state):
        self.base = base
        self.state = state

    def ready(self):
        return True

    def investigate(self, evidence):
        with (self.state / "requests").open("ab") as stream:
            stream.write(b"1\n")
            stream.flush()
            os.fsync(stream.fileno())
        if (self.base / "uncertain").exists():
            return {"status": "uncertain"}
        return {"status": "completed", "result": {
            "observations": evidence, "decision": "escalate",
            "execution_authorized": False, "diagnostic_execution_authorized": False,
            "model_mode": "direct", "model_status": "advisory_only",
            "advice": diag.baseline_advice(evidence)}}


def serve(fd, base, state):
    require(os.geteuid() != 0, "Fixture broker must be unprivileged")
    user = ordinary_account()
    instance = bridge.Broker(state, user.pw_uid, FixtureRuntime(base, state))
    with socket.socket(fileno=fd) as listener:
        require(listener.family == socket.AF_UNIX and listener.type == socket.SOCK_SEQPACKET
                and listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN),
                "Unexpected listener")
        while True:
            conn, _ = listener.accept()
            with conn:
                instance.serve(conn)


def simulated_report(unit, maintenance, dependency):
    return {"unit": unit, "dependency_unit": dependency, "maintenance": maintenance,
            "unit_state": "failed", "unit_result": "exit-code", "inference_eligible": True,
            "execution_authorized": False, "application_health_verified": False,
            "diagnostic_evidence": {"health":"failed", "dependency":"unknown", "maintenance":maintenance,
                "restart":"unknown", "recent_change":"unknown", "service_error":"unknown",
                "unit_result":"exit-code", "dependency_unit_state":"not_configured",
                "observed_at_epoch":int(time.time())}}


def as_worker(code, *args, check=True):
    user = ordinary_account()
    return command(*child_args(code, *args), user=user.pw_uid, group=user.pw_gid,
                   extra_groups=[], check=check)


def check_completed(result):
    require(result["status"] == "investigation_finished", "Expected completed investigation")
    require(result["completion"]["outcome"]["status"] == "advisory_only", "Expected fixture advisory")
    require(result["execution_authorized"] is False
            and result["completion"]["incident_closure_authorized"] is False,
            "Unexpected authority")


def count(state):
    path = state / "requests"
    return path.read_bytes().count(b"1\n") if path.exists() else 0


def ci_acceptance():
    require(os.geteuid() == 0 and Path("/.dockerenv").is_file()
            and not Path("/var/run/docker.sock").exists()
            and not Path("/etc/gitea-runner").exists()
            and not Path("/etc/openmediavault").exists(),
            "Requires disposable CI container")
    user = ordinary_account()
    require(user.pw_uid != 65532 and user.pw_gid != 65532, "Expected distinct identities")
    with tempfile.TemporaryDirectory(prefix="awtserver-broker-ci.", dir="/run") as tmp:
        base = Path(tmp)
        base.chmod(0o755)
        code = stage(base, trusted=False)
        state = base / "broker"
        private_dir(state, 65532, 65532)
        private_dir(base / "worker", user.pw_uid, user.pw_gid)
        path = base / "inference.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(path))
            os.chown(path, 0, user.pw_gid)
            path.chmod(0o660)
            listener.listen(4)
            child = subprocess.Popen(child_args(code, "--serve-fd", str(listener.fileno()),
                                                "--base", str(base), "--broker-state", str(state)),
                                     pass_fds=(listener.fileno(),), user=65532, group=65532,
                                     extra_groups=[], env=ENV, stdin=subprocess.DEVNULL)
            try:
                # Client sees kernel credentials of the root-created listener,
                # while the broker verifies actual connecting UID.
                require(not bridge.BrokerRuntime(path, "direct").ready(), "Root peer incorrectly admitted")
                args = ("--ci-worker", "--base", str(base))
                first = diag.parse(as_worker(code, *args).stdout)
                check_completed(first)
                second = diag.parse(as_worker(code, *args).stdout)
                require(second["status"] == "already_investigated", "Duplicate inference")
                require(first["incident_id"] == second["incident_id"] and count(state) == 1,
                        "Unexpected request or episode count")
                with closing(sqlite3.connect((base / "worker" / ledger.DB_NAME).as_uri() + "?mode=ro", uri=True)) as db:
                    require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "Ledger integrity")
                    require(db.execute("SELECT count(*) FROM episodes").fetchone() == (1,), "Episode count")
                print("PASS: real Unix packet transport, distinct kernel peer UIDs, rejected root caller, single durable worker result")
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def unit_texts():
    return {
        SOCKET_UNIT: """[Unit]
Description=Disposable agent broker socket fixture
[Socket]
ListenSequentialPacket=/run/awtserver-agent-acceptance/inference.sock
SocketUser=root
SocketGroup=nogroup
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes
Service=awtserver-agent-test-broker.service
""",
        BROKER_UNIT: """[Unit]
Description=Disposable agent broker fixture (no model)
[Service]
Type=simple
User=awtserver-agent-test-broker
Group=awtserver-agent-test-broker
UMask=0077
RuntimeDirectory=awtserver-agent-acceptance-broker
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
ExecStart=/usr/bin/python3 -I -B /run/awtserver-agent-acceptance/code/service_broker_acceptance.py --serve-systemd
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateNetwork=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX
InaccessiblePaths=-/run/docker.sock -/run/containerd/containerd.sock
MemoryMax=128M
TasksMax=8
""",
        TARGET_UNIT: """[Unit]
Description=Disposable synthetic service failure fixture
[Service]
Type=oneshot
User=nobody
Group=nogroup
RemainAfterExit=yes
ExecStart=/usr/bin/test -f /run/awtserver-agent-acceptance/active
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateNetwork=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
""",
    }


def systemctl(*args, check=True):
    return command("/usr/bin/systemctl", *args, check=check)


def property_value(unit, name):
    return systemctl("show", unit, "--property=" + name, "--value").stdout.decode().strip()


def verify_unit(unit):
    require(property_value(unit, "LoadState") == "loaded"
            and property_value(unit, "FragmentPath") == str(UNITS / unit)
            and property_value(unit, "DropInPaths") == ""
            and property_value(unit, "NeedDaemonReload") == "no", "Unexpected fixture unit identity")


def vm_acceptance():
    apply_guard(True)
    require(socket.gethostname() == "awtserver-agent-test", "Expected designated disposable VM")
    pilot.trusted_directory(VM_BASE.parent)
    pilot.trusted_directory(UNITS)
    for path in (VM_BASE, BROKER_STATE, *(UNITS / unit for unit in unit_texts())):
        require(not os.path.lexists(path), "Existing fixture path; retain for review")
    for unit in unit_texts():
        require(property_value(unit, "LoadState") == "not-found", "Existing fixture unit")
    user = ordinary_account()
    require(user.pw_gid == grp.getgrnam("nogroup").gr_gid, "Unexpected fixture group")
    for lookup in (pwd.getpwnam, grp.getgrnam):
        try:
            lookup(BROKER_ACCOUNT)
        except KeyError:
            continue
        raise ValueError("Existing fixture account; no automatic reuse")
    # DynamicUser uses a /run/private symlink, incompatible with the ledger's
    # deliberate canonical-directory guard. A dedicated stable system user
    # keeps the directory canonical and its owner stable across restart.
    command("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", BROKER_ACCOUNT)
    account = pwd.getpwnam(BROKER_ACCOUNT)
    group = grp.getgrnam(BROKER_ACCOUNT)
    require(account.pw_uid not in (0, user.pw_uid) and group.gr_gid not in (0, user.pw_gid)
            and account.pw_gid == group.gr_gid
            and account.pw_dir == "/nonexistent" and account.pw_shell == "/usr/sbin/nologin"
            and set(os.getgrouplist(BROKER_ACCOUNT, group.gr_gid)) == {group.gr_gid}
            and not group.gr_mem, "Unexpected broker identity or privileges")
    VM_BASE.mkdir(mode=0o755)
    VM_BASE.chmod(0o755)
    code = stage(VM_BASE, trusted=True)
    state = VM_BASE / "worker"
    private_dir(state, user.pw_uid, user.pw_gid)
    for name, content in unit_texts().items():
        pilot.create_file(UNITS / name, content.encode("ascii"))
    command("/usr/bin/systemd-analyze", "verify", "--man=no", *(str(UNITS / u) for u in unit_texts()))
    systemctl("daemon-reload")
    for unit in unit_texts():
        verify_unit(unit)
    path = VM_BASE / "inference.sock"
    def poll(check=True):
        result = command("/usr/bin/python3", "-B", str(code / "awtserver_agent_service_worker.py"),
                         "--state-dir", str(state), TARGET_UNIT, "--maintenance", "no",
                         "--mode", "direct", "--runtime-socket", str(path), user=user.pw_uid,
                         group=user.pw_gid, extra_groups=[], check=check)
        return diag.parse(result.stdout)
    try:
        systemctl("start", SOCKET_UNIT)
        require(property_value(SOCKET_UNIT, "ActiveState") == "active", "Socket not active")
        probe = as_worker(code, "--probe", "--base", str(VM_BASE))
        require(diag.parse(probe.stdout) == {"ready":True}, "Broker startup not verified")
        require(BROKER_STATE.resolve(strict=True) == BROKER_STATE
                and BROKER_STATE.stat().st_uid == account.pw_uid
                and BROKER_STATE.stat().st_mode & 0o777 == 0o700,
                "Unexpected broker directory identity")
        require(not bridge.BrokerRuntime(path, "direct").ready(), "Root peer admitted")
        require(property_value(BROKER_UNIT, "ActiveState") == "active", "Broker stopped after denial")
        require(systemctl("start", TARGET_UNIT, check=False).returncode != 0, "Expected synthetic failure")
        first = poll()
        check_completed(first)
        require(first["observation"]["unit_state"] == "failed", "Real systemd failure not observed")
        require(poll()["status"] == "already_investigated" and count(BROKER_STATE) == 1,
                "Duplicate investigation")
        pilot.create_file(VM_BASE / "active", b"")
        systemctl("start", TARGET_UNIT)
        active = poll()
        require(active["status"] == "unit_active_observed_not_recovery_verified"
                and active["incident_closure_authorized"] is False, "Active state misclassified")
        systemctl("stop", TARGET_UNIT)
        (VM_BASE / "active").unlink()
        pilot.create_file(VM_BASE / "uncertain", b"")
        require(systemctl("start", TARGET_UNIT, check=False).returncode != 0, "Expected recurrence")
        pending = poll(check=False)
        require(pending["status"] == "inference_pending_reconciliation"
                and pending["incident_id"] != first["incident_id"], "Uncertain recurrence not reserved")
        require((BROKER_STATE / bridge.MARKER).is_file() and count(BROKER_STATE) == 2,
                "Uncertainty marker missing")
        systemctl("stop", BROKER_UNIT)
        require(property_value(SOCKET_UNIT, "ActiveState") == "active", "Socket unexpectedly stopped")
        probe = as_worker(code, "--probe", "--base", str(VM_BASE))
        require(diag.parse(probe.stdout) == {"ready":False}, "Restart lost uncertainty gate")
        require(property_value(BROKER_UNIT, "ActiveState") == "active"
                and (BROKER_STATE / bridge.MARKER).is_file(), "Broker did not restart with marker")
        require(poll()["status"] == "already_reserved" and count(BROKER_STATE) == 2,
                "Pending claim replayed")
        print("PASS: real systemd socket activation, unit failure/recovery/recurrence, peer denial, deduplication and durable interruption across broker restart")
    except Exception as error:
        if isinstance(error, subprocess.CalledProcessError):
            for name in ("stdout", "stderr"):
                data = getattr(error, name, None)
                if data:
                    print(name.upper() + ": " + data[:8192].decode(errors="replace"), flush=True)
        print("=== FIXTURE BROKER JOURNAL ===", flush=True)
        log = command("/usr/bin/journalctl", "-b", "--no-pager", "-n", "80",
                      "-u", BROKER_UNIT, "-u", SOCKET_UNIT, check=False)
        print(log.stdout.decode(errors="replace"), flush=True)
        raise
    finally:
        # Only fixture units whose exact identity is still verified are stopped.
        for unit in (SOCKET_UNIT, BROKER_UNIT, TARGET_UNIT):
            verify_unit(unit)
            systemctl("stop", unit)
        print("Fixture units stopped; /run fixture code and private evidence retained for review.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--ci", action="store_true")
    modes.add_argument("--confirm-vm", action="store_true")
    modes.add_argument("--serve-fd", type=int)
    modes.add_argument("--serve-systemd", action="store_true")
    modes.add_argument("--ci-worker", action="store_true")
    modes.add_argument("--probe", action="store_true")
    parser.add_argument("--base", type=Path)
    parser.add_argument("--broker-state", type=Path)
    args = parser.parse_args()
    if args.ci:
        ci_acceptance()
    elif args.confirm_vm:
        vm_acceptance()
    elif args.serve_fd is not None:
        serve(args.serve_fd, args.base, args.broker_state)
    elif args.serve_systemd:
        require(os.environ.get("LISTEN_PID") == str(os.getpid())
                and os.environ.get("LISTEN_FDS") == "1", "Expected systemd listener")
        serve(3, VM_BASE, BROKER_STATE)
    elif args.probe:
        print(json.dumps({"ready":bridge.BrokerRuntime(args.base / "inference.sock", "direct").ready()}))
    else:
        with patch.object(ledger.services, "observe", side_effect=simulated_report):
            print(json.dumps(worker.run_once(args.base / "worker", TARGET_UNIT, "no",
                runtime=bridge.BrokerRuntime(args.base / "inference.sock", "direct"))))


if __name__ == "__main__":
    main()
