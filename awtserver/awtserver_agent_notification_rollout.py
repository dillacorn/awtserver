"""Exact OMV notification rollout review, staging and explicit local cutover.

No remote execution authority, arbitrary destinations, credential export,
private database access, application changes or automatic activation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import time

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0,str(CODE))

import awtserver
import awtserver_agent_pilot as pilot
import awtserver_agent_pilot as identities
import awtserver_agent_notification_ntfy as sender
import awtserver_agent_docker_observer as observer
import awtserver_agent_docker_status_vm as collector
import awtserver_agent_docker_status as docker
import awtserver_agent_native_status as native

ROOT = CODE if (CODE / "docs/agent/systemd").is_dir() else CODE.parent
STAGE = Path("/opt/awtserver-notification-rollout.stage")
UNIT_DIR = Path("/etc/systemd/system")
OLD_SENDER = "140348ec3e6ffeef0a32af01857d29ff1c66e932"
OLD_OBSERVER = "46c72d3f146879a228aa7e64ac7f4edf80738adb"
PINS = {
    "sender": {
        "awtserver.py": "e63befee435e006fb27b33c1d8979627f1bd7f3a",
        "awtserver_agent_pilot.py": "b04da6a430ab6769b988c0421c855c33d3c0f4b6",
        "awtserver_agent_incidents.py": "126e20e8eecefc1b28820cd93a13c96223a54972",
        "awtserver_agent_native_status.py": "767e7f7178b871ba03b95925b83b5db19c825311",
        "awtserver_agent_storage_pressure.py": "57a0c7cb618bb372c20d18ac3e4e54a06d44eec3",
        "awtserver_agent_docker_status.py": "17c8c89addd83d3826a8fbace06ab63f965eb342",
        "awtserver_agent_diagnostics.py": "656cc77b4feb65b910c415623d5cd4240b15df86",
        "awtserver_agent_services.py": "049d71f7b446b2ca8f3fcfdb99325c29439332e3",
        "awtserver_agent_systemd_status.py": "a890c789c6c3ab18f92e5b2b4cd19f1f1f869935",
        "awtserver_agent_backup_status.py": "94d09982fa4708f6040a6d0b56bf7532966b1501",
        "awtserver_agent_readonly.py": "83c7cb33e00189873455575a875db09c614bc34c",
        "awtserver_agent_notifications.py": "d9095f9f484e3f5461449c1b0f09fec8d8a4e36a",
        "awtserver_agent_notification_mail_vm.py": "4b73a5f75f3554ae8782bc1d7ab70efb69652c24",
        "awtserver_agent_notification_ntfy_vm.py": "2b0ffe7033a76206168f09ce24c7d2f6c75d1ee5",
        "awtserver_agent_notification_ntfy.py": "6a6894bfeeae3cb155980d618e4da20e8da2fac1"
    },
    "units": {
        "awtserver-docker-observer.service": "f6a0d294bc26fad888ba0aa8d13084d967edca6b",
        "awtserver-docker-observer.timer": "0388b058d65a7f0f48a47fdfd5c671d595cef1f1"
    },
    "observer": {
        "awtserver.py": "e63befee435e006fb27b33c1d8979627f1bd7f3a",
        "awtserver_agent_pilot.py": "b04da6a430ab6769b988c0421c855c33d3c0f4b6",
        "awtserver_agent_docker_inventory_vm.py": "64dd34a2dec70efac1558a77461278e15b506564",
        "awtserver_agent_docker_preview.py": "3eca3ea5c6ffe766c4ad62889eb24efd8b3a13fa",
        "awtserver_agent_storage_pressure.py": "57a0c7cb618bb372c20d18ac3e4e54a06d44eec3",
        "awtserver_agent_docker_status.py": "17c8c89addd83d3826a8fbace06ab63f965eb342",
        "awtserver_agent_native_status.py": "767e7f7178b871ba03b95925b83b5db19c825311",
        "awtserver_agent_incidents.py": "126e20e8eecefc1b28820cd93a13c96223a54972",
        "awtserver_agent_docker_status_vm.py": "708d3d9e1d0f9a9d5552b7366f314d6ad72bf00e",
        "awtserver_agent_docker_observer.py": "e1dacecd272b7188e4acb76b306eea30644a5c9f"
    }
}
NEW_UNITS = ("awtserver-notify.service","awtserver-notify.timer")
OBSERVER_UNITS = ("awtserver-docker-observer.service","awtserver-docker-observer.timer")


def guard(confirmed):
    info = awtserver.parse_os_release()
    if (not confirmed or os.geteuid()!=0 or not awtserver.omv_present()
            or platform.machine()!="x86_64" or info.get("ID")!="debian"
            or info.get("VERSION_ID")!="12"):
        raise ValueError("Expected explicitly selected existing OMV pilot host")
    pilot.trusted_directory(CODE)
    pilot.trusted_directory(STAGE.parent)
    pilot.trusted_directory(UNIT_DIR)


def blob(raw):
    # Compare exact Git object identifiers from previously accepted source
    # commits; SHA256 is also recorded for the new review/staging plan.
    return hashlib.sha1(b"blob "+str(len(raw)).encode("ascii")+b"\0"+raw).hexdigest()


def verify_inventory(path, expected, mode):
    identities.exact_directory(path,0,0,mode)
    if {p.name for p in path.iterdir()} != set(expected):
        raise ValueError("Unexpected existing program inventory")
    for name,identity in expected.items():
        if blob(pilot.trusted_bytes(path/name)) != identity:
            raise ValueError("Existing code differs from accepted baseline: "+name)


def unit_info(unit):
    if unit not in (*NEW_UNITS,*OBSERVER_UNITS):
        raise ValueError("Unknown rollout unit")
    raw = pilot.run("/usr/bin/systemctl","show","--property=Id,Names,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,UnitFileState,MainPID,Result,ExecMainStatus","--",unit)
    return dict(line.split("=",1) for line in raw.splitlines() if "=" in line)


def verify_units():
    paths = pilot.run("/usr/bin/systemd-analyze","unit-paths").splitlines()
    if not paths or any(not Path(p).is_absolute() for p in paths):
        raise ValueError("Invalid unit search paths")
    for unit in OBSERVER_UNITS:
        info = unit_info(unit)
        if (info.get("Id")!=unit or info.get("Names")!=unit or info.get("LoadState")!="loaded"
                or info.get("FragmentPath")!=str(UNIT_DIR/unit)
                or info.get("DropInPaths")!="" or info.get("NeedDaemonReload")!="no"
                or blob(pilot.trusted_bytes(UNIT_DIR/unit))!=PINS["units"][unit]):
            raise ValueError("Existing observer unit differs from accepted baseline")
        if unit.endswith(".timer") and (info.get("ActiveState")!="active"
                or info.get("UnitFileState")!="enabled"):
            raise ValueError("Expected existing active observer timer")
    for unit in NEW_UNITS:
        info = unit_info(unit)
        if (info.get("LoadState")!="not-found" or info.get("ActiveState")!="inactive"
                or info.get("FragmentPath") or info.get("DropInPaths") or info.get("UnitFileState")):
            raise ValueError("Existing or uncertain notification scheduler")
        if any(os.path.lexists(Path(p)/unit) or os.path.lexists(Path(p)/(unit+".d")) for p in paths):
            raise ValueError("Existing notification unit or override")


def validate_transport(uid,gid):
    # Existing sender validates its own private policy. Neither root nor
    # this script opens, hashes, displays or copies credential contents.
    program = ("import sys; sys.path.insert(0,sys.argv[1]); "
               "import awtserver_agent_notification_ntfy as s; "
               "s.guard(True); s.ntfy.read_policy(); print('POLICY_OK')")
    result = subprocess.run(["/usr/bin/python3","-I","-B","-c",program,str(sender.INSTALL)],
                            user=uid,group=gid,extra_groups=[],stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,
                            check=False,cwd="/",env={"PATH":"/usr/bin:/bin","HOME":"/nonexistent","LC_ALL":"C"})
    if result.returncode!=0 or result.stdout!=b"POLICY_OK\n":
        raise ValueError("Existing sender identity or transport enrollment not verified")


def source_policy(snapshot,selected,excluded,now):
    snapshot = collector.selected_snapshot(snapshot,selected)
    if not 0<=now-snapshot["captured_at_epoch"]<=docker.MAX_AGE:
        raise ValueError("Existing Docker snapshot not fresh")
    if (type(excluded) is not list or len(set(excluded))!=len(excluded)
            or any(not docker.valid_name(name) or name not in selected for name in excluded)):
        raise ValueError("Invalid explicit stopped-container exclusion")
    rows = {row["name"]:row for row in snapshot["containers"]}
    stopped = {name for name,row in rows.items() if row["state"]!="running"}
    if stopped!=set(excluded) or any(rows[name]["state"] not in ("exited","created") for name in excluded):
        raise ValueError("Review all nonrunning selections explicitly; no implicit classification")
    expected = sorted(set(selected)-set(excluded))
    value = {"schema_version":2,"root":True,"resources":True,"aio":False,"systemd":False,
             "docker":{"expected_running":expected,"maintenance_until_epoch":{}}}
    sender.validate_sources(value)
    return value


def candidate():
    data = {}
    for kind,names in (("sender",sender.MODULES),("observer",observer.MODULES)):
        if set(names)!=set(PINS[kind]):
            raise ValueError("Candidate module inventory changed; review rollout migration")
        for name in names:
            raw = pilot.trusted_bytes(CODE/name)
            compile(raw,name,"exec")
            data[kind+"/"+name]=raw
    for unit in (*NEW_UNITS,*OBSERVER_UNITS):
        data["units/"+unit]=pilot.trusted_bytes(ROOT/"docs/agent/systemd"/unit)
    if blob(data["units/"+OBSERVER_UNITS[1]])!=PINS["units"][OBSERVER_UNITS[1]]:
        raise ValueError("Observer timer change not in scope")
    return data


def review(excluded, *, allow_stage=False):
    if ((not allow_stage and os.path.lexists(STAGE)) or
            any(os.path.lexists(p) for p in (sender.POLL_POLICY,observer.NOTIFY_INPUT))):
        raise ValueError("Existing staged rollout or enrollment; review rather than overwrite")
    verify_inventory(sender.INSTALL,PINS["sender"],0o755)
    verify_inventory(observer.INSTALL,PINS["observer"],0o700)
    verify_units()
    uid,gid = identities.dedicated_identity(sender.ACCOUNT)
    mcp_uid,mcp_gid = identities.dedicated_identity(observer.ACCOUNT)
    if uid==mcp_uid or gid==mcp_gid:
        raise ValueError("Notification and connector identities overlap")
    identities.exact_directory(sender.STATE,uid,gid,0o700)
    identities.exact_directory(collector.DIRECTORY,0,mcp_gid,0o750)
    identities.exact_directory(collector.PRIVATE,0,0,0o700)
    identities.exact_directory(collector.CONFIG,0,0,0o700)
    if any(collector.CONFIG.iterdir()):
        raise ValueError("Unexpected existing Docker CLI config")
    metadata = collector.SELECTION.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid!=0 or metadata.st_gid!=0
            or stat.S_IMODE(metadata.st_mode)!=0o600 or metadata.st_nlink!=1):
        raise ValueError("Unexpected Docker selection permissions")
    selected = collector.read_selection()
    info = docker.SNAPSHOT.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_gid!=mcp_gid
            or stat.S_IMODE(info.st_mode)!=0o640 or info.st_nlink!=1):
        raise ValueError("Unexpected Docker snapshot permissions")
    policy = source_policy(docker.read_snapshot(),selected,excluded,int(time.time()))
    if collector.read_selection()!=selected:
        raise ValueError("Docker selection changed")
    validate_transport(uid,gid)
    data = candidate()
    data["notification-sources.json"] = encode(policy)
    # Only code/unit/policy identities, never credential contents or ledger hashes.
    report = {"format":1,"sender_baseline":OLD_SENDER,"observer_baseline":OLD_OBSERVER,
              "sender_uid":uid,"sender_gid":gid,"connector_uid":mcp_uid,"connector_gid":mcp_gid,
              "selection_sha256":pilot.digest(encode(list(selected))),
              "state_identity":[sender.STATE.stat().st_dev,sender.STATE.stat().st_ino],
              "expected_running_count":len(policy["docker"]["expected_running"]),
              "explicit_excluded_count":len(excluded),
              "root":True,"resources":True,"aio":False,"systemd":False,
              "files":{name:pilot.digest(raw) for name,raw in sorted(data.items())},
              "live_changes_authorized":False,"activation_authorized":False}
    report["plan_sha256"]=pilot.digest(encode(report))
    return report,data


def encode(value):
    return (json.dumps(value,sort_keys=True,separators=(",",":"))+"\n").encode("ascii")


def stage(excluded,digest):
    if type(digest) is not str or len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Expected exact reviewed plan SHA256")
    with pilot.lifecycle_lock():
        report,data=review(excluded)
        if report["plan_sha256"]!=digest:
            raise ValueError("Rollout plan changed; review again")
        # Stage only under a new private root-owned directory. No live path
        # replacement, service state change, or credential access occurs.
        STAGE.mkdir(mode=0o700)
        STAGE.chmod(0o700)
        for kind in ("sender","observer","units"):
            (STAGE/kind).mkdir(mode=0o700)
        for name,raw in data.items():
            pilot.create_file(STAGE/name,raw)
        pilot.create_file(STAGE/"plan.json",encode(report))
        for path in (STAGE/"sender",STAGE/"observer",STAGE/"units",STAGE,STAGE.parent):
            pilot.sync_directory(path)
        for name,raw in data.items():
            if pilot.trusted_bytes(STAGE/name)!=raw:
                raise ValueError("Staged bytes changed; retain for review")
        return {**report,"stage":str(STAGE),"staged":True,"activated":False}


# Live changes require separate explicit local approval. This module is
# not installed into any agent service or exposed to a remote tool.
STARTED = "cutover-started.json"
COMPLETED = "cutover-completed.json"
ACTIVATION = "activation-requested.json"
ACTIVATED = "activation-verified.json"
RESTORED = "observer-restored.json"
OLD_UNIT = "observer-original.service"


def retained_payload(directory, report):
    """Read the exact enrolled payload, independent of later CLI updates."""
    names = {kind+"/"+name for kind, modules in
             (("sender", sender.MODULES), ("observer", observer.MODULES)) for name in modules}
    names.update("units/"+unit for unit in (*OBSERVER_UNITS,*NEW_UNITS))
    names.add("notification-sources.json")
    if set(report["files"]) != names:
        raise ValueError("Unexpected retained payload inventory")
    for kind in ("sender","observer","units"):
        identities.exact_directory(directory/kind,0,0,0o700)
        if {q.name for q in (directory/kind).iterdir()} != {
                n.split("/",1)[1] for n in names if n.startswith(kind+"/")}:
            raise ValueError("Unexpected retained program inventory")
    data = {name:pilot.trusted_bytes(directory/name) for name in names}
    if report["files"] != {name:pilot.digest(raw) for name,raw in sorted(data.items())}:
        raise ValueError("Retained payload changed")
    sender.validate_sources(json.loads(data["notification-sources.json"],
                                       object_pairs_hook=native._unique_pairs))
    return data


def staged_plan(digest, *, retained=False):
    identities.exact_directory(STAGE,0,0,0o700)
    for name in ("sender","observer","units"):
        identities.exact_directory(STAGE/name,0,0,0o700)
    report = json.loads(pilot.trusted_bytes(STAGE/"plan.json"),object_pairs_hook=native._unique_pairs)
    if (type(report) is not dict or report.get("plan_sha256")!=digest
            or type(digest) is not str or len(digest)!=64
            or pilot.digest(encode({k:v for k,v in report.items() if k!="plan_sha256"}))!=digest
            or report.get("sender_baseline")!=OLD_SENDER or report.get("observer_baseline")!=OLD_OBSERVER):
        raise ValueError("Invalid staged review receipt")
    if retained:
        data = retained_payload(STAGE, report)
    else:
        data = candidate()
        policy = sender.validate_sources(json.loads(pilot.trusted_bytes(STAGE/"notification-sources.json"),
                                                    object_pairs_hook=native._unique_pairs))
        data["notification-sources.json"] = encode(policy)
    if report["files"]!={name:pilot.digest(raw) for name,raw in sorted(data.items())}:
        raise ValueError("Staged candidate differs from reviewed source")
    for name,raw in data.items():
        if pilot.trusted_bytes(STAGE/name)!=raw:
            raise ValueError("Staged file changed")
    for kind in ("sender","observer","units"):
        if {q.name for q in (STAGE/kind).iterdir()}!={n.split("/",1)[1] for n in data if n.startswith(kind+"/")}:
            raise ValueError("Unexpected staged inventory")
    allowed = {"sender","observer","units","notification-sources.json","plan.json",
               STARTED,COMPLETED,ACTIVATION,ACTIVATED,RESTORED,OLD_UNIT,EARLY_RESTORED,EARLY_VERIFIED}
    if {q.name for q in STAGE.iterdir()}-allowed:
        raise ValueError("Foreign staged artifact")
    return report,data


def marker(name,digest):
    if name not in (STARTED,COMPLETED,ACTIVATION,ACTIVATED,RESTORED,EARLY_RESTORED,EARLY_VERIFIED):
        raise ValueError("Unknown rollout checkpoint")
    pilot.create_file(STAGE/name,encode({"plan_sha256":digest,"checkpoint":name}))
    pilot.sync_directory(STAGE)


def require_marker(name,digest):
    if pilot.trusted_bytes(STAGE/name)!=encode({"plan_sha256":digest,"checkpoint":name}):
        raise ValueError("Rollout checkpoint differs")


def side(path,suffix):
    return path.with_name(path.name+suffix)


def verified_new(path,kind,data,mode):
    expected = {name.split("/",1)[1]:blob(raw) for name,raw in data.items() if name.startswith(kind+"/")}
    verify_inventory(path,expected,mode)


def prepare_code(path,kind,data,mode):
    path.mkdir(mode=mode)
    path.chmod(mode)
    for name,raw in data.items():
        if name.startswith(kind+"/"):
            pilot.create_file(path/name.split("/",1)[1],raw)
    pilot.sync_directory(path)
    pilot.sync_directory(path.parent)
    verified_new(path,kind,data,mode)


def checked_unit(unit,raw):
    info=unit_info(unit)
    if (info.get("Id")!=unit or info.get("Names")!=unit or info.get("LoadState")!="loaded"
            or info.get("FragmentPath")!=str(UNIT_DIR/unit) or info.get("DropInPaths")!=""
            or info.get("NeedDaemonReload")!="no" or pilot.trusted_bytes(UNIT_DIR/unit)!=raw):
        raise ValueError("Unexpected installed rollout unit")
    return info


def ctl(*args):
    pilot.run("/usr/bin/systemctl","--system","--no-pager","--no-ask-password",*args)


def no_pending_job(unit):
    if unit not in (*NEW_UNITS,*OBSERVER_UNITS):
        raise ValueError("Unknown rollout unit")
    obj="/org/freedesktop/systemd1/unit/"+unit.replace("-","_2d").replace(".","_2e")
    raw=pilot.run("/usr/bin/busctl","--system","--no-pager","--timeout=5s",
                  "get-property","org.freedesktop.systemd1",obj,"org.freedesktop.systemd1.Unit","Job")
    return raw in (f'(uo) 0 "{obj}"\n','(uo) 0 "/"\n')


def wait_idle(unit,raw,seconds,*,allow_failed=False):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        row=checked_unit(unit,raw)
        quiet=("inactive","failed") if allow_failed else ("inactive",)
        if (row.get("ActiveState") in quiet and row.get("MainPID")=="0"
                and no_pending_job(unit) and checked_unit(unit,raw)==row):
            return
        if row.get("ActiveState") not in (*quiet,"activating","active","deactivating"):
            raise ValueError("Unexpected service state; preserve evidence")
        time.sleep(0.5)
    raise ValueError("Service did not quiesce; do not interrupt work")


def stopped_timer(unit,raw,enabled):
    row=checked_unit(unit,raw)
    if (row.get("ActiveState")!="inactive" or row.get("UnitFileState")!=enabled
            or not no_pending_job(unit)):
        raise ValueError("Timer not in expected stopped state")


def protected_policy(path,raw,gid):
    pilot.trusted_directory(path.parent)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o640)
    with os.fdopen(fd,"wb") as stream:
        os.fchown(stream.fileno(),0,gid)
        os.fchmod(stream.fileno(),0o640)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    pilot.sync_directory(path.parent)


def verify_policy(raw,gid):
    info=sender.POLL_POLICY.lstat()
    if ((info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode),info.st_nlink)!=(0,gid,0o640,1)
            or pilot.trusted_bytes(sender.POLL_POLICY)!=raw):
        raise ValueError("Source policy changed")


def current_identities(report):
    uid,gid=identities.dedicated_identity(sender.ACCOUNT)
    mcp_uid,mcp_gid=identities.dedicated_identity(observer.ACCOUNT)
    if (uid,gid,mcp_uid,mcp_gid)!=(report["sender_uid"],report["sender_gid"],report["connector_uid"],report["connector_gid"]):
        raise ValueError("Rollout account identity changed")
    identities.exact_directory(sender.STATE,uid,gid,0o700)
    identities.exact_directory(collector.DIRECTORY,0,mcp_gid,0o750)
    info=sender.STATE.stat()
    if [info.st_dev,info.st_ino]!=report["state_identity"]:
        raise ValueError("Private outbox directory identity changed")
    return uid,gid


def validate_input(report,raw):
    uid,gid=current_identities(report)
    verify_policy(raw,gid)
    identities.exact_directory(observer.NOTIFY_INPUT,0,gid,0o750)
    path=observer.NOTIFY_INPUT/"docker.json"
    info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or
            (info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode),info.st_nlink)!=(0,gid,0o640,1)):
        raise ValueError("Unexpected notification input permissions")
    selected=collector.read_selection()
    if pilot.digest(encode(list(selected)))!=report["selection_sha256"]:
        raise ValueError("Approved Docker selection changed")
    snapshot=collector.selected_snapshot(native.read_snapshot_data(path,limit=docker.MAX_BYTES),selected)
    if not 0<=int(time.time())-snapshot["captured_at_epoch"]<=docker.MAX_AGE:
        raise ValueError("Notification input stale")
    policy=sender.validate_sources(json.loads(raw))
    if not set(policy["docker"]["expected_running"])<=set(selected):
        raise ValueError("Expected-running selection changed")
    validate_transport(uid,gid)
    validate_sender_input(uid,gid)


def validate_sender_input(uid,gid):
    # Use the same bounded Docker schema/size limit as the scheduled poll.
    # No outbox read, raw data output or event submission.
    script=("import sys; sys.path.insert(0,sys.argv[1]); "
            "import awtserver_agent_notification_ntfy as s; "
            "s.guard(True); s.read_sources(); "
            "s.queue.readonly.docker_status.validate_snapshot(s.queue.native.read_snapshot_data("
            "s.queue.DOCKER_INPUT,limit=s.queue.readonly.docker_status.MAX_BYTES)); print('INPUT_OK')")
    result=subprocess.run(["/usr/bin/python3","-I","-B","-c",script,str(sender.INSTALL)],
                           user=uid,group=gid,extra_groups=[],stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,check=False,
                           cwd="/",env={"PATH":"/usr/bin:/bin","HOME":"/nonexistent","LC_ALL":"C"})
    if result.returncode!=0 or result.stdout!=b"INPUT_OK\n":
        raise ValueError("Unprivileged input verification failed")


def verify_cutover(report,data):
    require_marker(STARTED,report["plan_sha256"])
    for kind,path,mode in (("sender",sender.INSTALL,0o755),("observer",observer.INSTALL,0o700)):
        verified_new(path,kind,data,mode)
        verify_inventory(side(path,".rollout-original"),PINS[kind],mode)
        if os.path.lexists(side(path,".rollout-next")):
            raise ValueError("Interrupted program replacement")
    for unit in (*OBSERVER_UNITS,*NEW_UNITS):
        checked_unit(unit,data["units/"+unit])
    row=checked_unit(OBSERVER_UNITS[1],data["units/"+OBSERVER_UNITS[1]])
    if row.get("ActiveState")!="active" or row.get("UnitFileState")!="enabled":
        raise ValueError("Original observer timer not active")
    validate_input(report,data["notification-sources.json"])


def cutover(excluded,digest):
    with pilot.lifecycle_lock():
        report,data=staged_plan(digest)
        if any(os.path.lexists(STAGE/n) for n in (STARTED,COMPLETED,ACTIVATION,ACTIVATED,RESTORED,OLD_UNIT,EARLY_RESTORED,EARLY_VERIFIED)):
            raise ValueError("Existing cutover evidence; no automatic retry")
        fresh,fresh_data=review(excluded,allow_stage=True)
        if fresh!=report or fresh_data!=data:
            raise ValueError("Live baseline or review changed")
        uid,gid=current_identities(report)
        for path in (sender.INSTALL,observer.INSTALL):
            pilot.trusted_directory(path.parent)
            for suffix in (".rollout-original",".rollout-next"):
                if os.path.lexists(side(path,suffix)):
                    raise ValueError("Existing rollout program artifact")
        original=pilot.trusted_bytes(UNIT_DIR/OBSERVER_UNITS[0])
        next_unit=side(UNIT_DIR/OBSERVER_UNITS[0],".rollout-next")
        if os.path.lexists(next_unit):
            raise ValueError("Existing rollout unit artifact")
        pilot.trusted_directory(sender.POLL_POLICY.parent)
        pilot.trusted_directory(observer.NOTIFY_INPUT.parent)
        # Mark before any live modification. No retry of an interrupted
        # cutover: preserve all code copies and receipts for local review.
        marker(STARTED,digest)
        pilot.create_file(STAGE/OLD_UNIT,original)
        for kind,path,mode in (("sender",sender.INSTALL,0o755),("observer",observer.INSTALL,0o700)):
            prepare_code(side(path,".rollout-next"),kind,data,mode)
        pilot.create_file(next_unit,data["units/"+OBSERVER_UNITS[0]])
        # Keep enabled state of existing observer, wait for its bounded
        # collection rather than interrupt a running collection.
        ctl("stop", "--",OBSERVER_UNITS[1])
        stopped_timer(OBSERVER_UNITS[1],data["units/"+OBSERVER_UNITS[1]],"enabled")
        wait_idle(OBSERVER_UNITS[0],original,55)
        for kind,path,mode in (("sender",sender.INSTALL,0o755),("observer",observer.INSTALL,0o700)):
            verify_inventory(path,PINS[kind],mode)
            verified_new(side(path,".rollout-next"),kind,data,mode)
            path.rename(side(path,".rollout-original"))
            side(path,".rollout-next").rename(path)
            pilot.sync_directory(path.parent)
        if pilot.trusted_bytes(UNIT_DIR/OBSERVER_UNITS[0])!=original:
            raise ValueError("Observer unit changed")
        os.replace(next_unit,UNIT_DIR/OBSERVER_UNITS[0])
        for unit in NEW_UNITS:
            pilot.create_file(UNIT_DIR/unit,data["units/"+unit])
        pilot.sync_directory(UNIT_DIR)
        observer.NOTIFY_INPUT.mkdir(mode=0o750)
        os.chown(observer.NOTIFY_INPUT,0,gid)
        observer.NOTIFY_INPUT.chmod(0o750)
        pilot.sync_directory(observer.NOTIFY_INPUT.parent)
        protected_policy(sender.POLL_POLICY,data["notification-sources.json"],gid)
        pilot.run("/usr/bin/systemd-analyze","verify","--man=no",
                  *(str(UNIT_DIR/u) for u in (*OBSERVER_UNITS,*NEW_UNITS)))
        ctl("daemon-reload")
        for unit in (*OBSERVER_UNITS,*NEW_UNITS):
            checked_unit(unit,data["units/"+unit])
        stopped_timer(NEW_UNITS[1],data["units/"+NEW_UNITS[1]],"disabled")
        wait_idle(NEW_UNITS[0],data["units/"+NEW_UNITS[0]],5)
        # Existing observer only, no notification cycle or test message.
        ctl("start","--",OBSERVER_UNITS[0])
        row=checked_unit(OBSERVER_UNITS[0],data["units/"+OBSERVER_UNITS[0]])
        if row.get("Result")!="success" or row.get("ExecMainStatus")!="0":
            raise ValueError("Updated observer invocation failed")
        # Restore existing scheduling before checking the optional sender
        # input, so a failed input check cannot leave observation disabled.
        ctl("start","--",OBSERVER_UNITS[1])
        verify_cutover(report,data)
        marker(COMPLETED,digest)
        return {"cutover_verified":True,"notification_timer_enabled":False,
                "observer_timer_restored":True,"plan_sha256":digest}


def complete_cutover(digest):
    """Finish only an independently restored, fully installed late cutover."""
    with pilot.lifecycle_lock():
        report,data=staged_plan(digest)
        require_marker(STARTED,digest)
        if any(os.path.lexists(STAGE/n) for n in
               (COMPLETED,ACTIVATION,ACTIVATED,RESTORED,EARLY_RESTORED,EARLY_VERIFIED)):
            raise ValueError("Unexpected existing rollout checkpoint")
        if blob(pilot.trusted_bytes(STAGE/OLD_UNIT))!=PINS["units"][OBSERVER_UNITS[0]]:
            raise ValueError("Original observer fragment backup changed")
        if any(os.path.lexists(side(path,".rollout-candidate"))
               for path in (sender.INSTALL,observer.INSTALL)):
            raise ValueError("Unexpected retained recovery program")
        if os.path.lexists(side(UNIT_DIR/OBSERVER_UNITS[0],".rollout-next")):
            raise ValueError("Unexpected retained replacement unit")
        verify_cutover(report,data)
        stopped_timer(NEW_UNITS[1],data["units/"+NEW_UNITS[1]],"disabled")
        wait_idle(NEW_UNITS[0],data["units/"+NEW_UNITS[0]],5)
        wait_idle(OBSERVER_UNITS[0],data["units/"+OBSERVER_UNITS[0]],55)
        row=checked_unit(OBSERVER_UNITS[0],data["units/"+OBSERVER_UNITS[0]])
        if row.get("Result")!="success" or row.get("ExecMainStatus")!="0":
            raise ValueError("Observer invocation failed")
        verify_cutover(report,data)
        marker(COMPLETED,digest)
        return {"cutover_verified":True,"notification_timer_enabled":False,
                "observer_timer_restored":True,"plan_sha256":digest}


def activate(digest, *, resume=False):
    with pilot.lifecycle_lock():
        report,data=staged_plan(digest)
        require_marker(COMPLETED,digest)
        if os.path.lexists(STAGE/RESTORED):
            raise ValueError("Observer restoration requires separate review")
        if resume:
            require_marker(ACTIVATION,digest)
            require_marker(ACTIVATED,digest)
        elif os.path.lexists(STAGE/ACTIVATION) or os.path.lexists(STAGE/ACTIVATED):
            raise ValueError("Prior activation requires explicit resume or review")
        verify_cutover(report,data)
        stopped_timer(NEW_UNITS[1],data["units/"+NEW_UNITS[1]],"disabled")
        wait_idle(NEW_UNITS[0],data["units/"+NEW_UNITS[0]],5)
        if not resume:
            marker(ACTIVATION,digest)
        ctl("enable","--now","--",NEW_UNITS[1])
        row=checked_unit(NEW_UNITS[1],data["units/"+NEW_UNITS[1]])
        if row.get("ActiveState")!="active" or row.get("UnitFileState")!="enabled":
            raise ValueError("Notification activation unverified")
        if not resume:
            marker(ACTIVATED,digest)
        return {"notification_timer_enabled":True,"delivery_verified":False,
                "scheduled_cycle_verified":False,"plan_sha256":digest}


def pause_verified(data):
    for unit in NEW_UNITS:
        checked_unit(unit,data["units/"+unit])
    ctl("disable","--now","--",NEW_UNITS[1])
    stopped_timer(NEW_UNITS[1],data["units/"+NEW_UNITS[1]],"disabled")
    # Do not kill in-flight HTTP submission. An unresolved claim is
    # deliberately not reset even if the worker failed.
    wait_idle(NEW_UNITS[0],data["units/"+NEW_UNITS[0]],100,allow_failed=True)


def pause(digest):
    with pilot.lifecycle_lock():
        report,data=staged_plan(digest)
        require_marker(COMPLETED,digest)
        pause_verified(data)
        return {"notification_timer_enabled":False,"state_preserved":True,"plan_sha256":digest}


def restore_observer(digest):
    """Explicit rollback of completed cutover only. Keep compatible sender."""
    with pilot.lifecycle_lock():
        report,data=staged_plan(digest)
        require_marker(COMPLETED,digest)
        if os.path.lexists(STAGE/RESTORED):
            raise ValueError("Observer already restored")
        original=pilot.trusted_bytes(STAGE/OLD_UNIT)
        if blob(original)!=PINS["units"][OBSERVER_UNITS[0]]:
            raise ValueError("Original observer unit changed")
        path=observer.INSTALL
        previous=side(path,".rollout-original")
        retained=side(path,".rollout-candidate")
        unit_next=side(UNIT_DIR/OBSERVER_UNITS[0],".rollout-next")
        if os.path.lexists(retained) or os.path.lexists(unit_next):
            raise ValueError("Existing restoration artifact")
        verified_new(path,"observer",data,0o700)
        verify_inventory(previous,PINS["observer"],0o700)
        checked_unit(OBSERVER_UNITS[0],data["units/"+OBSERVER_UNITS[0]])
        checked_unit(OBSERVER_UNITS[1],data["units/"+OBSERVER_UNITS[1]])
        pause_verified(data)
        marker(RESTORED,digest)
        pilot.create_file(unit_next,original)
        ctl("stop","--",OBSERVER_UNITS[1])
        stopped_timer(OBSERVER_UNITS[1],data["units/"+OBSERVER_UNITS[1]],"enabled")
        wait_idle(OBSERVER_UNITS[0],data["units/"+OBSERVER_UNITS[0]],55)
        path.rename(retained)
        previous.rename(path)
        pilot.sync_directory(path.parent)
        os.replace(unit_next,UNIT_DIR/OBSERVER_UNITS[0])
        pilot.sync_directory(UNIT_DIR)
        ctl("daemon-reload")
        verify_inventory(path,PINS["observer"],0o700)
        checked_unit(OBSERVER_UNITS[0],original)
        ctl("start","--",OBSERVER_UNITS[0])
        row=checked_unit(OBSERVER_UNITS[0],original)
        if row.get("Result")!="success" or row.get("ExecMainStatus")!="0":
            raise ValueError("Original observer smoke failed")
        ctl("start","--",OBSERVER_UNITS[1])
        row=checked_unit(OBSERVER_UNITS[1],data["units/"+OBSERVER_UNITS[1]])
        if row.get("ActiveState")!="active" or row.get("UnitFileState")!="enabled":
            raise ValueError("Original observer timer restoration unverified")
        return {"observer_restored":True,"notification_timer_enabled":False,
                "sender_and_outbox_preserved":True,"plan_sha256":digest}


EARLY_RESTORED = "early-observer-recovery-started.json"
EARLY_VERIFIED = "early-observer-recovery-verified.json"


def inventory_state(path,kind,data,mode):
    """Classify only exact reviewed code, never open arbitrary files."""
    if not os.path.lexists(path):
        return "absent"
    for label,expected in (("original",PINS[kind]),
            ("candidate",{name.split("/",1)[1]:blob(raw) for name,raw in data.items()
                          if name.startswith(kind+"/")})):
        try:
            verify_inventory(path,expected,mode)
        except (OSError,ValueError):
            continue
        return label
    return "unverified"


def recoverable_layout(live,original,next_code):
    return ((live=="original" and original=="absent" and next_code in ("absent","candidate"))
            or (live=="absent" and original=="original" and next_code in ("absent","candidate"))
            or (live=="candidate" and original=="original" and next_code=="absent"))


def early_review(digest):
    report,data=staged_plan(digest)
    require_marker(STARTED,digest)
    if any(os.path.lexists(STAGE/n) for n in (COMPLETED,ACTIVATION,ACTIVATED,RESTORED,EARLY_RESTORED,EARLY_VERIFIED)):
        raise ValueError("Not an incomplete pre-activation cutover")
    current_identities(report)
    for unit in OBSERVER_UNITS:
        raw=pilot.trusted_bytes(UNIT_DIR/unit)
        if blob(raw)!=PINS["units"][unit]:
            raise ValueError("Original observer fragment changed")
        row=checked_unit(unit,raw)
        if unit.endswith(".timer") and (row.get("UnitFileState")!="enabled"
                or row.get("ActiveState") not in ("active","inactive")):
            raise ValueError("Original timer state uncertain")
    unit_paths=pilot.run("/usr/bin/systemd-analyze","unit-paths").splitlines()
    if not unit_paths or any(not Path(path).is_absolute() for path in unit_paths):
        raise ValueError("Invalid unit lookup paths")
    for unit in NEW_UNITS:
        info=unit_info(unit)
        if (os.path.lexists(UNIT_DIR/unit) or info.get("LoadState")!="not-found"
                or info.get("ActiveState")!="inactive" or info.get("FragmentPath")
                or info.get("DropInPaths") or info.get("UnitFileState")
                or any(os.path.lexists(Path(path)/unit) or os.path.lexists(Path(path)/(unit+".d"))
                       for path in unit_paths)):
            raise ValueError("Notification unit already exists; review partial deployment")
    if any(os.path.lexists(path) for path in (sender.POLL_POLICY,observer.NOTIFY_INPUT)):
        raise ValueError("Source enrollment already exists; review partial deployment")
    paths={}
    for kind,path,mode in (("observer",observer.INSTALL,0o700),("sender",sender.INSTALL,0o755)):
        paths[kind] = {key:inventory_state(target,kind,data,mode)
                       for key,target in (("live",path),("original",side(path,".rollout-original")),
                                           ("next",side(path,".rollout-next")),
                                           ("retained",side(path,".rollout-candidate")))}
    view=paths["observer"]
    if view["retained"]!="absent" or not recoverable_layout(view["live"],view["original"],view["next"]):
        raise ValueError("Observer program layout cannot be recovered automatically")
    return report,data,paths


def recovery_review(digest):
    _,_,paths=early_review(digest)
    return {"plan_sha256":digest,"program_layout":paths,"observer_recovery_supported":True,
            "sender_recovery_supported":False,"activation_authorized":False,
            "execution_authorized":False}


def recover_early_observer(digest):
    with pilot.lifecycle_lock():
        _,data,paths=early_review(digest)
        original=pilot.trusted_bytes(UNIT_DIR/OBSERVER_UNITS[0])
        timer=pilot.trusted_bytes(UNIT_DIR/OBSERVER_UNITS[1])
        if blob(original)!=PINS["units"][OBSERVER_UNITS[0]] or blob(timer)!=PINS["units"][OBSERVER_UNITS[1]]:
            raise ValueError("Original observer unit bytes changed")
        marker(EARLY_RESTORED,digest)
        ctl("stop","--",OBSERVER_UNITS[1])
        stopped_timer(OBSERVER_UNITS[1],timer,"enabled")
        wait_idle(OBSERVER_UNITS[0],original,55,allow_failed=True)
        path=observer.INSTALL
        view=paths["observer"]
        for key,target in (("live",path),("original",side(path,".rollout-original")),
                           ("next",side(path,".rollout-next")),("retained",side(path,".rollout-candidate"))):
            if inventory_state(target,"observer",data,0o700)!=view[key]:
                raise ValueError("Observer layout changed during recovery")
        if view["live"]=="candidate":
            path.rename(side(path,".rollout-candidate"))
            pilot.sync_directory(path.parent)
        if view["live"]!="original":
            side(path,".rollout-original").rename(path)
            pilot.sync_directory(path.parent)
        verify_inventory(path,PINS["observer"],0o700)
        ctl("start","--",OBSERVER_UNITS[0])
        row=checked_unit(OBSERVER_UNITS[0],original)
        if row.get("Result")!="success" or row.get("ExecMainStatus")!="0":
            raise ValueError("Recovered observer smoke failed")
        ctl("start","--",OBSERVER_UNITS[1])
        row=checked_unit(OBSERVER_UNITS[1],timer)
        if row.get("ActiveState")!="active" or row.get("UnitFileState")!="enabled":
            raise ValueError("Recovered observer timer not verified")
        marker(EARLY_VERIFIED,digest)
        return {"plan_sha256":digest,"observer_restored":True,
                "sender_layout":paths["sender"],"sender_modified":False,
                "notification_timer_enabled":False,"state_preserved":True}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("review","stage","cutover","complete-cutover","activate","resume","pause","restore-observer","recovery-review","recover-early-observer"))
    parser.add_argument("--exclude-stopped",action="append",default=[])
    parser.add_argument("--confirm-observation",action="store_true",required=True)
    parser.add_argument("--plan-digest")
    parser.add_argument("--confirm-live-change",action="store_true")
    args=parser.parse_args(argv)
    if (args.action!="review")!=(args.plan_digest is not None):
        parser.error("All actions except review require --plan-digest")
    if (args.action in ("cutover","complete-cutover","activate","resume","pause","restore-observer","recover-early-observer"))!=args.confirm_live_change:
        parser.error("Live actions require separate --confirm-live-change")
    if args.action not in ("review","stage","cutover") and args.exclude_stopped:
        parser.error("Exclusions only apply to initial rollout review/stage/cutover")
    os.umask(0o077)
    try:
        guard(args.confirm_observation)
        if args.action=="review":
            result=review(args.exclude_stopped)[0]
        elif args.action in ("stage","cutover"):
            result={"stage":stage,"cutover":cutover}[args.action](args.exclude_stopped,args.plan_digest)
        else:
            result={"complete-cutover":complete_cutover,"activate":activate,"resume":lambda digest:activate(digest,resume=True),
                    "pause":pause,"restore-observer":restore_observer,
                    "recovery-review":recovery_review,"recover-early-observer":recover_early_observer}[args.action](args.plan_digest)
    except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError):
        print("ERROR: notification rollout refused; preserve existing installation and staged evidence",file=sys.stderr)
        return 1
    print(json.dumps(result,sort_keys=True,indent=2))
    return 0


if __name__=="__main__":
    sys.exit(main())
