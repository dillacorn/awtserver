"""Independent optional component lifecycle, disposable Debian 13 VM only.

No adoption of unmanaged installations, model provisioning, external
credentials, Docker access, production writes or deletion of private state.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import pwd
import grp
import stat
import sys
import time

import awtserver_agent_pilot as pilot
import awtserver_agent_history_publisher as publisher
import awtserver_agent_service_cycle as cycle

COMMON = tuple(name for name in publisher.MODULES
               if name != "awtserver_agent_history_publisher.py")
INVESTIGATION = COMMON + ("awtserver_agent_service_cycle.py",
                          "awtserver_agent_service_worker.py",
                          "awtserver_agent_service_broker.py")
CATALOG = {
    "investigation": (Path("/opt/awtserver-investigation"), INVESTIGATION,
        "awtserver-investigation", cycle.STATE, cycle.POLICY),
    "history": (publisher.INSTALL, publisher.MODULES, None, None, publisher.POLICY),
}
ACTIONS = ("install", "enable", "disable", "update", "reinstall", "uninstall")
ROOT = pilot.ROOT
RECEIPTS = Path("/var/lib/awtserver-component-receipts")
UNIT_DIR = Path("/etc/systemd/system")


def spec(name):
    if name not in CATALOG:
        raise ValueError("Unknown optional component")
    code, modules, account, state, policy = CATALOG[name]
    stem = "awtserver-investigation" if name == "investigation" else "awtserver-history-publisher"
    return code, modules, account, state, policy, stem+".service", stem+".timer"


def receipt(name):
    spec(name)
    return RECEIPTS / (name + ".json")


def artifacts(name):
    code = spec(name)[0]
    return (code.with_name(code.name+".stage"), code.with_name(code.name+".previous"))


def guard(confirmed):
    pilot.apply_guard(confirmed)
    if platform.node() != "awtserver-agent-test" or platform.machine() != "x86_64":
        raise ValueError("Expected designated disposable guest")


def metadata(name):
    _, _, account, state, _, _, _ = spec(name)
    if account is None:
        return None
    uid, gid = publisher.dedicated_identity(account)
    publisher.exact_directory(state, uid, gid, 0o700)
    info = state.lstat()
    return {"uid":uid, "gid":gid, "device":info.st_dev, "inode":info.st_ino}


def units(name):
    return spec(name)[-2:]


def payloads(name):
    _, modules, _, _, _, service, timer = spec(name)
    source = ROOT / "awtserver" if (ROOT / "awtserver").is_dir() else ROOT
    result = {module: pilot.trusted_bytes(source/module) for module in modules}
    for module, raw in result.items():
        compile(raw, module, "exec")
    for unit in (service, timer):
        result[unit] = pilot.trusted_bytes(ROOT/"docs/agent/systemd"/unit)
    if name == "history":
        raw = result[service]
        if raw.count(b"--confirm-observation") != 1:
            raise ValueError("Unexpected publisher service template")
        result[service] = raw.replace(b"--confirm-observation", b"--confirm-vm")
    return result


def manifest(name, data, retained=False):
    return {"format":1,"component":name,"retained":retained,
            "state_identity":metadata(name),
            "files":{key:pilot.digest(raw) for key,raw in data.items()}}


def encode(value):
    return (json.dumps(value, sort_keys=True)+"\n").encode("ascii")


def info(unit):
    if unit not in {u for name in CATALOG for u in units(name)}:
        raise ValueError("Unknown component unit")
    raw = pilot.run("/usr/bin/systemctl", "show", "--property=Id,Names,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,UnitFileState,ActiveState,Result,ExecMainStatus,MainPID", "--", unit)
    return dict(line.split("=",1) for line in raw.splitlines() if "=" in line)


def loaded(unit):
    row = info(unit)
    if (row.get("Id") != unit or row.get("Names") != unit or row.get("LoadState") != "loaded"
            or row.get("FragmentPath") != str(UNIT_DIR/unit)
            or row.get("DropInPaths") != "" or row.get("NeedDaemonReload") != "no"):
        raise ValueError("Unexpected component unit identity")
    return row


def absent(name):
    code = spec(name)[0]
    for path in (code, *(UNIT_DIR/u for u in units(name)), *artifacts(name)):
        if os.path.lexists(path):
            raise ValueError("Existing optional component or interrupted update")
    for unit in units(name):
        row = info(unit)
        if (row.get("LoadState") != "not-found" or row.get("ActiveState") != "inactive"
                or row.get("FragmentPath") or row.get("DropInPaths") or row.get("UnitFileState")):
            raise ValueError("Existing or uncertain component unit")
        for path in pilot.run("/usr/bin/systemd-analyze", "unit-paths").splitlines():
            if (not Path(path).is_absolute() or os.path.lexists(Path(path)/unit)
                    or os.path.lexists(Path(path)/(unit+".d"))):
                raise ValueError("Existing component unit or override")


def read_receipt(name):
    raw = pilot.trusted_bytes(receipt(name))
    data = json.loads(raw)
    _, modules, _, _, _, service, timer = spec(name)
    if (type(data) is not dict or set(data) != {"format","component","retained","state_identity","files"}
            or type(data["format"]) is not int or data["format"] != 1
            or data["component"] != name or type(data["retained"]) is not bool
            or data["state_identity"] != metadata(name)
            or type(data["files"]) is not dict or set(data["files"]) != set((*modules,service,timer))
            or any(type(x) is not str or len(x)!=64 or any(c not in "0123456789abcdef" for c in x)
                   for x in data["files"].values())):
        raise ValueError("Invalid component receipt")
    return data


def verify_code(name, path, record):
    _, modules, _, _, _, _, _ = spec(name)
    publisher.exact_directory(path, 0, 0, 0o755)
    if {p.name for p in path.iterdir()} != set(modules):
        raise ValueError("Unexpected component code inventory")
    for module in modules:
        if pilot.digest(pilot.trusted_bytes(path/module)) != record["files"][module]:
            raise ValueError("Changed component program")


def installed(name):
    if any(os.path.lexists(p) for p in artifacts(name)):
        raise ValueError("Interrupted component update; preserve both versions")
    record = read_receipt(name)
    if record["retained"]:
        raise ValueError("Component not installed; retained receipt")
    verify_code(name, spec(name)[0], record)
    for unit in units(name):
        if pilot.digest(pilot.trusted_bytes(UNIT_DIR/unit)) != record["files"][unit]:
            raise ValueError("Changed component unit")
        loaded(unit)
    return record


def no_pending_job(unit):
    if unit not in {u for name in CATALOG for u in units(name)}:
        raise ValueError("Unknown component unit")
    obj="/org/freedesktop/systemd1/unit/"+unit.replace("-","_2d").replace(".","_2e")
    raw=pilot.run("/usr/bin/busctl","--system","--no-pager","--timeout=5s",
                  "get-property","org.freedesktop.systemd1",obj,"org.freedesktop.systemd1.Unit","Job")
    return raw in ('(uo) 0 "/"\n',f'(uo) 0 "{obj}"\n')


def quiet_timer(timer):
    row=loaded(timer)
    return (row.get("ActiveState")=="inactive" and row.get("UnitFileState")=="disabled"
            and no_pending_job(timer))


def quiet_service(service,*,allow_failed=False):
    row=loaded(service)
    states=("inactive","failed") if allow_failed else ("inactive",)
    return (row.get("ActiveState") in states and row.get("MainPID")=="0"
            and no_pending_job(service) and loaded(service)==row)


def stopped(name):
    service,timer=units(name)
    if not quiet_timer(timer) or not quiet_service(service):
        raise ValueError("Disable component and verify quiescence first")


def wait_quiet(name):
    service,timer=units(name)
    deadline=time.monotonic()+(930 if name=="investigation" else 60)
    while time.monotonic()<deadline:
        if not quiet_timer(timer):
            raise ValueError("Component timer still active or has pending job")
        if quiet_service(service,allow_failed=True):
            return loaded(service)["ActiveState"]
        time.sleep(0.5)
    raise ValueError("Component still executing; timer disabled, preserve pending evidence")


def write_receipt(name, value, *, previous=None):
    path = receipt(name)
    if previous is None:
        pilot.create_file(path, encode(value))
    else:
        if read_receipt(name) != previous:
            raise ValueError("Component receipt changed")
        stage = path.with_suffix(".next")
        pilot.create_file(stage, encode(value))
        os.replace(stage, path)
    pilot.sync_directory(RECEIPTS)


def place_code(name, path, data):
    _, modules, _, _, _, _, _ = spec(name)
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    for module in modules:
        pilot.create_file(path/module, data[module])
    pilot.sync_directory(path)
    pilot.sync_directory(path.parent)


def remove_code(name, path, record):
    verify_code(name, path, record)
    for module in spec(name)[1]:
        (path/module).unlink()
    path.rmdir()
    pilot.sync_directory(path.parent)


def prereq(name):
    if name == "history":
        _, gid = publisher.dedicated_identity("awtserver-mcp")
        publisher.exact_directory(publisher.DIRECTORY, 0, gid, 0o750)


def enroll_policy(name, value):
    if name == "investigation":
        mode,_ = cycle.validate_policy(value)
        if mode == "direct":
            from awtserver_agent_inference_enrollment_vm import verify
            verify()
    else:
        publisher.validate_policy(value)
    return value


def policy_bytes(name):
    path = spec(name)[4]
    expected = 0o644 if name == "investigation" else 0o600
    raw = pilot.trusted_bytes(path)
    st = path.lstat()
    if st.st_gid != 0 or stat.S_IMODE(st.st_mode) != expected:
        raise ValueError("Unexpected component policy permissions")
    return raw


def configured(name):
    return enroll_policy(name, json.loads(policy_bytes(name), object_pairs_hook=publisher.readonly.native._unique_pairs))


def model_mode_plan(mode):
    if mode not in ("off","direct"):
        raise ValueError("Explicit investigation model mode required")
    raw=policy_bytes("investigation")
    value=json.loads(raw,object_pairs_hook=publisher.readonly.native._unique_pairs)
    current,units=cycle.validate_policy(value)
    return {"current_mode":current,"requested_mode":mode,
            "expected_policy_sha256":pilot.digest(raw),
            "unit_count":len(units),"selection_preserved":True,
            "apply":False,"production_authorized":False}


def switch_model_mode(mode,digest,*,confirmed=False):
    guard(confirmed)
    if type(digest) is not str or len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Exact current policy digest required")
    with pilot.lifecycle_lock():
        installed("investigation")
        stopped("investigation")
        path=spec("investigation")[4]
        stage=path.with_name(path.name+".mode-next")
        if os.path.lexists(stage):
            raise ValueError("Interrupted model mode change; retain staged policy")
        raw=policy_bytes("investigation")
        if pilot.digest(raw)!=digest:
            raise ValueError("Investigation policy changed since review")
        value=json.loads(raw,object_pairs_hook=publisher.readonly.native._unique_pairs)
        current,units=cycle.validate_policy(value)
        if mode not in ("off","direct"):
            raise ValueError("Explicit investigation model mode required")
        desired={**value,"mode":mode}
        # Turning inference off never requires a functioning runtime.
        # Turning it on requires the independently verified VM enrollment.
        enroll_policy("investigation",desired)
        if mode!=current:
            pilot.create_file(stage,encode(desired))
            if policy_bytes("investigation")!=raw:
                raise ValueError("Policy changed during mode transition")
            stopped("investigation")
            os.replace(stage,path)
            pilot.sync_directory(path.parent)
        actual=json.loads(policy_bytes("investigation"),object_pairs_hook=publisher.readonly.native._unique_pairs)
        if cycle.validate_policy(actual)!=(mode,units) or actual!=desired:
            raise ValueError("Mode change not verified")
        stopped("investigation")
        return {"current_mode":mode,"selection_preserved":True,"timer_started":False,
                "production_authorized":False,"pending_claims_preserved":True}


def configure(name, source):
    installed(name)
    stopped(name)
    value = enroll_policy(name, json.loads(pilot.trusted_bytes(source),
                                         object_pairs_hook=publisher.readonly.native._unique_pairs))
    path = spec(name)[4]
    pilot.trusted_directory(path.parent.parent)
    if not os.path.lexists(path.parent):
        path.parent.mkdir(mode=0o755)
        path.parent.chmod(0o755)
    pilot.trusted_directory(path.parent)
    if os.path.lexists(path):
        if configured(name) != value:
            raise ValueError("Existing different policy; preserve for operator review")
        return
    mode = 0o644 if name == "investigation" else 0o600
    fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, mode)
    with os.fdopen(fd,"wb") as stream:
        os.fchmod(stream.fileno(),mode)
        stream.write(encode(value))
        stream.flush()
        os.fsync(stream.fileno())
    pilot.sync_directory(path.parent)
    if configured(name) != value:
        raise ValueError("Component policy verification failed")


def install(name, *, reinstall=False):
    code, _, account, state, _, service,timer = spec(name)
    absent(name)
    prereq(name)
    data = payloads(name)
    old = None
    if reinstall:
        old = read_receipt(name)
        if not old["retained"] or any(old["files"][u] != pilot.digest(data[u]) for u in units(name)):
            raise ValueError("Retained component receipt or units differ")
    else:
        if os.path.lexists(receipt(name)):
            raise ValueError("Existing component receipt")
        if account is not None:
            if os.path.lexists(state):
                raise ValueError("Existing private state")
            for lookup in (pwd.getpwnam,grp.getgrnam):
                try:
                    lookup(account)
                except KeyError:
                    continue
                raise ValueError("Existing component identity")
    if not os.path.lexists(RECEIPTS):
        RECEIPTS.mkdir(mode=0o700)
        RECEIPTS.chmod(0o700)
    publisher.exact_directory(RECEIPTS,0,0,0o700)
    # Reserve program path before account creation. Interrupted operations
    # leave evidence and cannot be adopted as a fresh installation.
    if account is not None and not reinstall:
        code.mkdir(mode=0o755)
        code.chmod(0o755)
        pilot.run("/usr/sbin/useradd","--system","--user-group","--no-create-home",
                  "--home-dir","/nonexistent","--shell","/usr/sbin/nologin",account)
        uid,gid = publisher.dedicated_identity(account)
        state.mkdir(mode=0o700)
        os.chown(state,uid,gid)
        state.chmod(0o700)
        for module in spec(name)[1]:
            pilot.create_file(code/module,data[module])
        pilot.sync_directory(code)
    else:
        place_code(name,code,data)
    for unit in (service,timer):
        pilot.create_file(UNIT_DIR/unit,data[unit])
    pilot.sync_directory(UNIT_DIR)
    pilot.run("/usr/bin/systemd-analyze","verify","--man=no",str(UNIT_DIR/service),str(UNIT_DIR/timer))
    pilot.run("/usr/bin/systemctl","daemon-reload")
    stopped(name)
    record = manifest(name,data)
    write_receipt(name,record,previous=old)
    if installed(name) != record:
        raise ValueError("Component installation verification failed")


def disable(name):
    installed(name)
    service,timer = units(name)
    pilot.run("/usr/bin/systemctl","disable","--now",timer)
    # Never cancel an in-flight inference or publication. A failed but
    # quiescent service is safe to leave disabled, not to call repaired.
    return wait_quiet(name)


def enable(name):
    installed(name)
    prereq(name)
    configured(name)
    stopped(name)
    service,timer = units(name)
    # Direct-mode smoke execution may legitimately exceed the ordinary
    # 45-second lifecycle command timeout. The unit retains its own bound.
    if name=="investigation":
        import subprocess
        subprocess.run(["/usr/bin/systemctl","start","--",service],
                       stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                       env={"PATH":"/usr/bin:/bin","LC_ALL":"C"},timeout=930,check=True)
    else:
        pilot.run("/usr/bin/systemctl","start",service)
    row = loaded(service)
    if row.get("ActiveState") != "inactive" or row.get("Result") != "success" or row.get("ExecMainStatus") != "0":
        raise ValueError("Component smoke check failed")
    pilot.run("/usr/bin/systemctl","enable","--now",timer)
    row = loaded(timer)
    if row.get("ActiveState") != "active" or row.get("UnitFileState") != "enabled":
        raise ValueError("Component timer activation unverified")


def update(name):
    old = installed(name)
    stopped(name)
    data = payloads(name)
    new = manifest(name,data)
    if any(old["files"][u] != new["files"][u] for u in units(name)):
        raise ValueError("Unit migration requires separate review")
    if old == new:
        return
    code = spec(name)[0]
    stage,previous = artifacts(name)
    place_code(name,stage,data)
    verify_code(name,stage,new)
    if installed_except_stage(name,old) is not True:
        raise ValueError("Component changed during update")
    stopped(name)
    code.rename(previous)
    pilot.sync_directory(code.parent)
    try:
        if os.path.lexists(code):
            raise ValueError("Unexpected component destination")
        stage.rename(code)
        pilot.sync_directory(code.parent)
    except Exception:
        if not os.path.lexists(code):
            verify_code(name,previous,old)
            previous.rename(code)
            pilot.sync_directory(code.parent)
        raise
    verify_code(name,code,new)
    verify_code(name,previous,old)
    stopped(name)
    write_receipt(name,new,previous=old)
    remove_code(name,previous,old)
    installed(name)


def installed_except_stage(name,old):
    if read_receipt(name) != old or os.path.lexists(artifacts(name)[1]):
        return False
    verify_code(name,spec(name)[0],old)
    for unit in units(name):
        if pilot.digest(pilot.trusted_bytes(UNIT_DIR/unit)) != old["files"][unit]:
            return False
        loaded(unit)
    return True


def uninstall(name):
    disable(name)
    old = installed(name)
    stopped(name)
    # Keep policy, owner, private DB and published snapshots. The latter
    # expire normally; disclosure withdrawal is a separate explicit action.
    remove_code(name,spec(name)[0],old)
    for unit in units(name):
        (UNIT_DIR/unit).unlink()
    pilot.sync_directory(UNIT_DIR)
    pilot.run("/usr/bin/systemctl","daemon-reload")
    absent(name)
    write_receipt(name,{**old,"retained":True},previous=old)


def preview(name,action):
    spec(name)
    if action not in (*ACTIONS,"configure","plan"):
        raise ValueError("Unknown component action")
    return {"component":name,"action":action,"apply":False,
            "target":"designated disposable Debian 13 VM only",
            "production_authorized":False,"state_preserved":True,
            "model_provisioning":False,"other_components_unchanged":True,
            "install_enables_timer":False,"policy_overwrite":False,
            "existing_unmanaged_installation":"refused"}


def apply(name,action,*,confirmed=False,source=None):
    guard(confirmed)
    preview(name,action)
    with pilot.lifecycle_lock():
        # Refuse interrupted receipt replacement even if program looks intact.
        if os.path.lexists(receipt(name).with_suffix(".next")):
            raise ValueError("Interrupted receipt replacement")
        if action == "configure":
            if source is None:
                raise ValueError("Explicit reviewed policy file required")
            configure(name,source)
        elif action == "reinstall":
            install(name,reinstall=True)
        elif action == "disable":
            final_state=disable(name)
            return {"component":name,"action":action,"completed":True,
                    "timer_disabled":True,"service_state":final_state,
                    "pending_claims_preserved":True,"production_authorized":False,
                    "execution_authorized":False}
        elif action in ACTIONS:
            {"install":install,"enable":enable,
             "update":update,"uninstall":uninstall}[action](name)
        else:
            raise ValueError("No mutation for this action")
    return {"component":name,"action":action,"completed":True,
            "production_authorized":False,"execution_authorized":False}
