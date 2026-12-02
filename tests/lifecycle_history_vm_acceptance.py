"""Installed CLI, standalone monitor and history acceptance in one offline VM."""
from __future__ import annotations

import argparse
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import re
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "awtserver"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(CODE))

import awtserver
import awtserver_installer as installer
import awtserver_agent_pilot as pilot
import awtserver_agent_manage as manage
import awtserver_agent_components as components
import awtserver_agent_inference_enrollment_vm as inference
import awtserver_agent_runtime_vm as runtime
import awtserver_agent_service_worker as worker
import awtserver_agent_history_publisher as publisher
import awtserver_agent_service_cycle as cycle
import awtserver_agent_service_ledger as ledger
import awtserver_agent_notifications as queue
import awtserver_agent_readonly as readonly
from pilot_migration_vm_acceptance import offline_guest, require, run, ledger_hash

UNITS = Path("/run/systemd/system")
SERVICE = "awtserver-history-publisher.service"
TIMER = "awtserver-history-publisher.timer"
TARGET = "awtserver-lifecycle-fixture.service"
FRAGMENT = UNITS / TARGET
INVESTIGATION_CODE = Path("/opt/awtserver-investigation")
TARGET_BYTES = b"""[Unit]
Description=Disposable synthetic failed service
[Service]
Type=oneshot
User=nobody
ExecStart=/usr/bin/false
Restart=no
NoNewPrivileges=yes
PrivateNetwork=yes
"""
ACCOUNTS = ("awtserver-notify", "awtserver-investigation", "awtserver-mcp")
POLICY_FIXTURE = Path("/run/awtserver-lifecycle-policy")


def systemctl(*args, **kwargs):
    return run("/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password",
               *args, **kwargs)


def cli(*args):
    return run("/usr/bin/python3", "-I", "-B", str(installer.LINK), *args)


def agent(action, *args):
    return cli("agent", action, *args, "--apply", "--confirm-vm")


def fresh():
    for path in (installer.TARGET, installer.LINK, pilot.CODE, pilot.STATE,
                 pilot.retained_path(), *pilot.update_paths(), manage.CONFIG,
                 publisher.INSTALL, publisher.DIRECTORY, INVESTIGATION_CODE,
                 cycle.STATE, publisher.SOURCES["alerts"][1], FRAGMENT,
                 components.RECEIPTS, POLICY_FIXTURE,
                 *components.artifacts("history"), *components.artifacts("investigation")):
        require(not os.path.lexists(path), "Existing acceptance path; preserve evidence")
        pilot.trusted_directory(path.parent)
    for name in (pilot.ACCOUNT, *ACCOUNTS):
        for lookup in (pwd.getpwnam, grp.getgrnam):
            try:
                lookup(name)
            except KeyError:
                continue
            raise ValueError("Existing acceptance account or group")
    paths = run("/usr/bin/systemd-analyze", "unit-paths").stdout.decode("ascii").splitlines()
    require(bool(paths), "Unit lookup paths unavailable")
    for name in (pilot.SERVICE, pilot.TIMER, SERVICE, TIMER, TARGET, *components.units("investigation")):
        info = systemctl("show", "--property=LoadState", "--value", "--", name, check=False)
        require(info.returncode in (0, 1) and info.stdout.strip() == b"not-found",
                "Existing or uncertain fixture unit")
        for path in paths:
            require(Path(path).is_absolute()
                    and not os.path.lexists(Path(path) / name)
                    and not os.path.lexists(Path(path) / (name + ".d")),
                    "Existing fixture unit file or override")


def fixed_unit(unit, raw):
    path = UNITS / unit if unit == TARGET else components.UNIT_DIR / unit
    require(pilot.trusted_bytes(path) == raw, "Fixture unit bytes changed")
    fields = "Id,Names,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,Result,ExecMainStatus,MainPID,PrivateNetwork,NoNewPrivileges"
    info = dict(line.split("=", 1) for line in systemctl("show", "--property="+fields,
                "--", unit).stdout.decode("ascii").splitlines() if "=" in line)
    require(info.get("Id") == unit and info.get("Names") == unit
            and info.get("LoadState") == "loaded" and info.get("FragmentPath") == str(path)
            and info.get("DropInPaths") == "" and info.get("NeedDaemonReload") == "no",
            "Unexpected fixture unit identity")
    return info


def stamp(unit, field, templates):
    fixed_unit(unit, templates[unit])
    obj = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    interface = "Timer" if unit == TIMER else "Service"
    raw = run("/usr/bin/busctl", "--system", "--no-pager", "--timeout=5s",
              "get-property", "org.freedesktop.systemd1", obj,
              "org.freedesktop.systemd1."+interface, field, timeout=10).stdout
    match = re.fullmatch(rb"t (0|[1-9][0-9]{0,19})\n", raw)
    require(match is not None, "Invalid typed timer evidence")
    value = int(match[1])
    require(value <= time.monotonic_ns() // 1000, "Future monotonic time")
    return value


def wait_tick(previous, templates):
    deadline = time.monotonic() + 340
    while time.monotonic() < deadline:
        tick = stamp(TIMER, "LastTriggerUSecMonotonic", templates)
        if tick > previous:
            finished = stamp(SERVICE, "ExecMainExitTimestampMonotonic", templates)
            info = fixed_unit(SERVICE, templates[SERVICE])
            if finished >= tick and info["ActiveState"] in ("inactive", "failed"):
                require(info["ActiveState"] == "inactive" and info["Result"] == "success"
                        and info["ExecMainStatus"] == "0" and info["MainPID"] == "0",
                        "History publisher invocation failed")
                print(f"PASS: real history timer trigger {tick}; completed {finished}", flush=True)
                return
        time.sleep(2)
    raise ValueError("No completed history timer invocation")


def account(name):
    run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
        "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", name)
    uid, gid = publisher.dedicated_identity(name)
    return {"user": uid, "group": gid, "extra_groups": []}


def directory(path, identity, mode):
    path.mkdir(mode=mode)
    os.chown(path, identity["user"], identity["group"])
    path.chmod(mode)


def install_code(path, names):
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    for name in names:
        payload = pilot.trusted_bytes(CODE / name)
        compile(payload, name, "exec")
        pilot.create_file(path / name, payload)


def write_json(path, value, mode=0o644):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write((json.dumps(value, sort_keys=True) + "\n").encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    pilot.sync_directory(path.parent)


def python_as(identity, source, *args):
    return run("/usr/bin/python3", "-I", "-B", "-c", source, *args, **identity)


def monitor_acceptance():
    for relative in installer.file_list():
        pilot.trusted_bytes(installer.source_file(installer.ROOT, relative))
    installer.install(revision="offline-vm-fixture")
    require(installer.checked_install()["format"] == 3, "Expected full command payload")
    cli("agent", "install")
    require(not os.path.lexists(pilot.CODE), "Preview installed monitor")
    agent("install")
    agent("configure", "--mode", "systemd", "--unit", TARGET)
    status = json.loads(cli("agent", "status").stdout)
    require(status["monitor_installation"] == "verified_program_and_state",
            "Installed monitor status not verified")
    agent("enable")
    require(pilot.require_unit(pilot.TIMER)["ActiveState"] == "active", "Monitor not active")
    agent("disable")
    pilot.require_stopped()
    require(not os.path.lexists(pilot.STATE / readonly.incidents.DB_NAME),
            "Standalone monitor unexpectedly opened legacy AIO ledger")
    before = ledger_hash(queue.DB_NAME)
    agent("update")
    agent("uninstall")
    require(os.path.lexists(pilot.retained_path()) and not os.path.lexists(pilot.CODE),
            "Missing retained-state receipt")
    agent("reinstall")
    require(not os.path.lexists(pilot.retained_path()) and ledger_hash(queue.DB_NAME) == before,
            "Reinstall changed retained notification history")
    pilot.require_stopped()
    agent("enable")
    agent("disable")
    user, group = pilot.account_info()
    output = python_as({"user":user.pw_uid, "group":group.gr_gid, "extra_groups":[]},
        "import sys,json; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "import awtserver_agent_notifications as q; print(json.dumps(q.list_pending(Path(sys.argv[2]))))",
        str(pilot.CODE), str(pilot.STATE))
    events = json.loads(output.stdout)["events"]
    require(len(events) == 1 and events[0]["kind"] == "unit_failed" and events[0]["target"] == TARGET,
            "Standalone monitor deduplication failed")
    print("PASS: installed CLI, standalone configuration, activation, stop, update and retained-state reinstall", flush=True)


def history_acceptance():
    # Use the installed CLI to provision both components, not hand-built
    # program trees. The independent notify/MCP identities are fixtures.
    notify = account("awtserver-notify")
    mcp = account("awtserver-mcp")
    directory(publisher.SOURCES["alerts"][1], notify, 0o700)
    directory(publisher.DIRECTORY, {"user":0, "group":mcp["group"]}, 0o750)
    POLICY_FIXTURE.mkdir(mode=0o700)
    for name in ("history", "investigation"):
        cli("agent", "install", "--component", name)
        require(not os.path.lexists(components.spec(name)[0]), "Optional preview wrote code")
        agent("install", "--component", name)
        components.stopped(name)
    uid,gid = publisher.dedicated_identity("awtserver-investigation")
    investigation = {"user":uid,"group":gid,"extra_groups":[]}
    path = POLICY_FIXTURE/"investigation.json"
    write_json(path, {"schema_version":1, "mode":"off",
               "units":[{"unit":TARGET,"dependency":None,"maintenance":"no"}]}, 0o600)
    agent("configure", "--component", "investigation", "--policy-file", str(path))
    agent("enable", "--component", "investigation")
    agent("disable", "--component", "investigation")
    components.stopped("investigation")
    def observe():
        return json.loads(run("/usr/bin/python3", "-I", "-B",
            str(INVESTIGATION_CODE / "awtserver_agent_service_cycle.py"), **investigation).stdout)
    first = observe()
    require(first["units"][0]["status"] == "eligible_unreserved"
            and first["investigation"] is None, "Model-off incident observation failed")
    # Real systemd producer; one synthetic excluded alert tests disclosure.
    code = (
        "import sys,time; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "import awtserver_agent_notifications as q; d=Path(sys.argv[2]); "
        "r=q.poll_systemd(d); assert r['coverage_complete']; n=int(time.time())\n"
        "with q.transaction(d,create=False) as db:\n"
        "    q.enqueue_health(db,'synthetic-excluded.service',['unit_failed'],0,n,n,3)\n"
    )
    python_as(notify, code, str(publisher.INSTALL), str(publisher.SOURCES["alerts"][1]))
    second = observe()
    require(second["units"][0]["incident_id"] == first["units"][0]["incident_id"],
            "Investigation episode changed without recovery")
    path = POLICY_FIXTURE/"history.json"
    write_json(path, {"schema_version":1,
        "service":[{"unit":TARGET,"dependency_unit":None}],
        "alerts":[{"kind":"unit_failed","target":TARGET}]}, 0o600)
    agent("configure", "--component", "history", "--policy-file", str(path))
    templates = {u:pilot.trusted_bytes(components.UNIT_DIR/u) for u in (SERVICE,TIMER)}
    try:
        info = fixed_unit(SERVICE, templates[SERVICE])
        require(info["PrivateNetwork"] == "yes" and info["NoNewPrivileges"] == "yes",
                "Publisher sandbox properties missing")
        previous = stamp(TIMER, "LastTriggerUSecMonotonic", templates)
        agent("enable", "--component", "history")
        wait_tick(previous, templates)
        code = ("import sys,json; sys.path.insert(0,sys.argv[1]); "
                "import awtserver_agent_readonly as r; print(json.dumps(r.dispatch('observe_incident_history',{})))")
        report = json.loads(python_as(mcp, code, str(installer.TARGET)).stdout)
        require(report["observation_state"] == "historical_snapshot"
                and len(report["sources"]["service"]["entries"]) == 1
                and len(report["sources"]["alerts"]["entries"]) == 1
                and report["sources"]["alerts"]["more"] is True
                and len(report["correlations"]) == 1
                and report["correlations"][0]["identity_verified"] is False
                and "synthetic-excluded" not in repr(report)
                and report["execution_authorized"] is False, "Unexpected history projection")
        for path in (readonly.HISTORY_SERVICE, readonly.HISTORY_ALERTS):
            info = path.lstat()
            require(info.st_uid == 0 and info.st_gid == mcp["group"]
                    and info.st_mode & 0o777 == 0o640, "Invalid snapshot permissions")
        # Descriptor-only access tests: never read, write, or truncate.
        deny = ("import os,sys\n"
                "try: fd=os.open(sys.argv[1],int(sys.argv[2])|os.O_NOFOLLOW)\n"
                "except PermissionError: pass\n"
                "else: os.close(fd); raise SystemExit(1)\n")
        for path in (cycle.STATE / ledger.DB_NAME, publisher.SOURCES["alerts"][1] / queue.DB_NAME,
                     publisher.POLICY):
            python_as(mcp, deny, str(path), str(os.O_RDONLY))
        for path in (readonly.HISTORY_SERVICE, readonly.HISTORY_ALERTS):
            python_as(mcp, deny, str(path), str(os.O_WRONLY))
        print("PASS: real independent UID exports, disclosure filtering, correlation and private ledger denial", flush=True)
    finally:
        for unit in (TIMER, SERVICE):
            fixed_unit(unit, templates[unit])
        agent("disable", "--component", "history")
        components.stopped("history")
    inference_acceptance(investigation)
    # Hash only synthetic agent state inside this offline fixture, under
    # its normal owner. The production manager never reads private DBs.
    db = cycle.STATE / ledger.DB_NAME
    before = run("/usr/bin/sha256sum", str(db), **investigation).stdout
    for name in ("history","investigation"):
        agent("update", "--component", name)
        agent("uninstall", "--component", name)
        require(components.read_receipt(name)["retained"] is True,
                "Missing retained optional component receipt")
        agent("reinstall", "--component", name)
        components.stopped(name)
        require(components.read_receipt(name)["retained"] is False,
                "Optional component receipt not restored")
    require(run("/usr/bin/sha256sum", str(db), **investigation).stdout == before,
            "Optional component lifecycle changed investigation ledger")
    for name in ("history","investigation"):
        agent("uninstall", "--component", name)
        require(components.read_receipt(name)["retained"] is True,
                "Optional component final uninstall lost receipt")
    print("PASS: actual independent component install/configure/enable/disable/update/reinstall/uninstall", flush=True)


def inference_acceptance(investigation):
    # The standard consolidated fixture deliberately uses a 2 GiB guest.
    # Low-RAM refusal must be a real owner response, not a failed socket.
    require(not worker.available_ram(), "Low-memory fixture requires less than runtime headroom")
    provisioner=installer.TARGET/"awtserver_agent_inference_enrollment_vm.py"
    def action(name):
        return json.loads(run("/usr/bin/python3","-I","-B",str(provisioner),
                              name,"--apply","--confirm-vm",timeout=90).stdout)
    require(action("provision")["sockets_started"] is False,
            "Provision unexpectedly started listeners")
    inference.verify(active=False)
    require(action("activate")["model_started"] is False,
            "Socket activation unexpectedly started model")
    inference.verify()
    try:
        # Test the actual broker + root owner chain with a fixed typed
        # readiness request. No model creation or private data collection.
        code=("import sys,json; sys.path.insert(0,sys.argv[1]); "
              "from awtserver_agent_service_broker import BrokerRuntime; "
              "from awtserver_agent_service_cycle import SOCKET; "
              "r=BrokerRuntime(SOCKET,'direct',managed=True); "
              "print(json.dumps(r._call({'op':'ready','mode':'direct'},105)))")
        result=run("/usr/bin/python3","-I","-B","-c",code,str(INVESTIGATION_CODE),
                   timeout=115,**investigation)
        require(json.loads(result.stdout)=={"status":"not_ready"},
                "Expected confirmed low-memory owner refusal")
        # Worker must not be able to reach the root-owner listener.
        deny=("import socket,sys\n"
              "with socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as s:\n"
              "    try: s.connect(sys.argv[1])\n"
              "    except PermissionError: pass\n"
              "    else: raise SystemExit(1)\n")
        python_as(investigation,deny,str(inference.broker.VM_OWNER_SOCKET))
        def switch(mode):
            report=json.loads(cli("agent","model-mode","--component","investigation",
                                  "--model-mode",mode).stdout)
            value=json.loads(agent("model-mode","--component","investigation",
                                   "--model-mode",mode,"--expected-policy-sha256",
                                   report["expected_policy_sha256"]).stdout)
            require(value["current_mode"]==mode and value["timer_started"] is False,
                    "Unexpected model mode transition")
        switch("direct")
        result=run("/usr/bin/python3","-I","-B",
                   str(INVESTIGATION_CODE/"awtserver_agent_service_cycle.py"),
                   timeout=150,check=False,**investigation)
        report=json.loads(result.stdout)
        require(result.returncode==1 and report["investigation"]["status"]=="runtime_not_ready",
                "Scheduled direct cycle did not report runtime unavailable")
        code=("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
              "import awtserver_agent_service_ledger as l; "
              "assert not l.pending_reservation(Path(sys.argv[2]))")
        python_as(investigation,code,str(INVESTIGATION_CODE),str(cycle.STATE))
        require(not runtime.matching_ids(), "Low-memory refusal created inference container")
        switch("off")
        result=run("/usr/bin/python3","-I","-B",
                   str(INVESTIGATION_CODE/"awtserver_agent_service_cycle.py"),**investigation)
        require(json.loads(result.stdout)["investigation"] is None,
                "Rules-only observation did not resume")
        print("PASS: installed VM inference transport, real low-memory refusal, owner socket denial and model mode transitions",flush=True)
    finally:
        # This offline fixture has no model request; stop only exact
        # provisioned listeners/services after verifying no pending markers
        # or runtime container. Retain all files and state for evidence.
        inference.verify()
        inference.verify_receipt()
        require(not runtime.matching_ids(),"Unexpected inference container; preserve evidence")
        for unit in (inference.BROKER_SOCKET,inference.OWNER_SOCKET,
                     inference.BROKER_SERVICE,inference.OWNER_SERVICE):
            systemctl("stop","--",unit)
        inference.verify(active=False)


def accept(confirmed):
    awtserver.apply_guard(confirmed)
    require(platform.node() == "awtserver-agent-test" and platform.machine() == "x86_64",
            "Expected designated disposable guest")
    pilot.trusted_bytes(Path(__file__).resolve())
    offline_guest()
    fresh()
    inference.guard()
    inference.absent()
    inference.runtime_prerequisites()
    require(not worker.available_ram(),"Expected low-memory acceptance profile")
    pilot.create_file(FRAGMENT, TARGET_BYTES)
    systemctl("daemon-reload")
    fixed_unit(TARGET, TARGET_BYTES)
    try:
        result = systemctl("start", "--", TARGET, check=False)
        info = fixed_unit(TARGET, TARGET_BYTES)
        require(result.returncode != 0 and info["ActiveState"] == "failed"
                and info["Result"] == "exit-code", "Synthetic failure not observed")
        monitor_acceptance()
        history_acceptance()
        agent("uninstall")
        installer.uninstall()
        require(os.path.lexists(pilot.retained_path()) and os.path.lexists(pilot.STATE)
                and not os.path.lexists(installer.TARGET), "Final retained-state verification failed")
    finally:
        fixed_unit(TARGET, TARGET_BYTES)
        systemctl("stop", "--", TARGET)
        info = fixed_unit(TARGET, TARGET_BYTES)
        require(info["MainPID"] == "0" and info["ActiveState"] in ("inactive","failed"),
                "Synthetic target still running")
    print("AWTSERVER_LIFECYCLE_HISTORY_VM=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        accept(args.confirm_vm)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print("ERROR: consolidated lifecycle/history acceptance failed: " + type(error).__name__,
              file=sys.stderr)
        if isinstance(error, ValueError):
            print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
